from __future__ import annotations

import logging
import re
from datetime import date, datetime
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.adapters.base import ActionButton, UnifiedMessage, UnifiedReply
from app.ai.gemini_client import gemini_service
from app.ai.prompts import SYSTEM_ASSISTANT_PROMPT
from app.ai.schemas import (
    IntentClassification,
    NaturalFlightRequest,
    NaturalSubscriptionItem,
)
from app.config import get_settings
from app.core.callkeeper import analyze_callkeeper_image, handle_callkeeper_callback
from app.core.coupons import (
    add_natural_trial_or_coupon,
    analyze_coupon_image,
    list_active_trials_coupons,
    mark_trial_coupon_done,
)
from app.core.ledger import analyze_receipt_image, convert_to_krw, parse_and_record_nlp_expense
from app.core.wizard import parse_and_add_natural_todo
from app.database.models import ConversationLog, FlightWatch, Subscription, TodoItem
from app.database.session import AsyncSessionLocal
from app.plugins.base import registry
from app.security import is_owner, send_critical_telegram_alert

logger = logging.getLogger(__name__)

EXPENSE_FAST_RE = re.compile(r"\d[\d,]*\s*(원|바트|thb|달러|불|usd|엔|jpy|유로|eur|만원|천원)", re.IGNORECASE)
PHONE_ONLY_RE = re.compile(r"^\+?[\d\-\s\(\)]{7,18}$")

# Pending phone number awaiting country selection: (platform, user_id) -> phone_number
_PENDING_PHONE: dict[tuple[str, str], str] = {}


async def _log_conversation(msg: UnifiedMessage, reply_text: str) -> None:
    try:
        async with AsyncSessionLocal() as session:
            session.add(
                ConversationLog(
                    platform=msg.platform,
                    user_id=msg.user_id,
                    role="user",
                    message=(msg.text or msg.callback_data or f"[{msg.media_type}]")[:1000],
                )
            )
            session.add(
                ConversationLog(
                    platform=msg.platform,
                    user_id=msg.user_id,
                    role="assistant",
                    message=reply_text[:1000],
                )
            )
            await session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Conversation log failed: %s", exc)


async def _lookup_phone_number(phone: str, country: str) -> UnifiedReply:
    prompt = (
        f"국가: {country}\n전화번호: {phone}\n\n"
        f"이 전화번호가 어떤 번호인지 조사해서 한국어로 간결하게 알려주세요:\n"
        f"1) 번호 유형/통신사/지역 (예: 서울 유선, 070 인터넷전화, 태국 모바일, 고객센터 등)\n"
        f"2) 알려진 공식 기관·기업 또는 스팸·보이스피싱 신고 이력 여부\n"
        f"3) 안전도(안전/주의/위험) 및 권장 대처"
    )
    info = await gemini_service.generate_with_search(prompt)
    return UnifiedReply(text=f"📞 [전화번호 조회: {phone} ({country})]\n{info}")


async def _handle_natural_subscription(text: str) -> UnifiedReply:
    item = await gemini_service.generate_structured(
        f"사용자의 구독 등록 요청을 JSON으로 파싱하세요. '영업일', '주말 건너뛰기' 언급이 있으면 skip_weekends=true로 설정하세요.\n입력: {text}",
        NaturalSubscriptionItem,
    )
    async with AsyncSessionLocal() as session:
        sub = Subscription(
            name=item.name,
            amount=item.amount,
            currency=item.currency.upper(),
            billing_day=item.billing_day,
            skip_weekends=item.skip_weekends,
        )
        session.add(sub)
        await session.commit()
    biz = "주말 시 다음 영업일 알림" if sub.skip_weekends else "매월 날짜 그대로 알림"
    return UnifiedReply(
        text=(
            f"🔁 [구독 등록 완료]\n"
            f"• 서비스: {sub.name}\n"
            f"• 금액: {sub.amount:,.2f} {sub.currency}\n"
            f"• 결제일: 매월 {sub.billing_day}일 ({biz})\n"
            f"결제 당일과 3일 전에 자동으로 알려드립니다."
        )
    )


async def _handle_natural_subscription_cancel(text: str, target_name: str | None = None) -> UnifiedReply:
    async with AsyncSessionLocal() as session:
        subs = (await session.execute(select(Subscription).where(Subscription.active.is_(True)))).scalars().all()
        if not subs:
            return UnifiedReply(text="📭 현재 등록된 활성 구독이 없습니다.")

        query = (target_name or text).lower()
        matched = [s for s in subs if s.name.lower() in query or (target_name and target_name.lower() in s.name.lower())]

        if not matched:
            lines = [f"• {s.name}: {s.amount:,.2f} {s.currency} (매월 {s.billing_day}일)" for s in subs]
            return UnifiedReply(
                text=(
                    "어떤 구독을 취소할지 정확히 찾지 못했습니다.\n"
                    "아래 목록 중 이름을 포함해 말씀해 주세요 (예: `넷플릭스 구독 취소`):\n\n"
                    + "\n".join(lines)
                )
            )

        cancelled_lines = []
        for s in matched:
            s.active = False
            cancelled_lines.append(f"• {s.name} ({s.amount:,.2f} {s.currency}, 매월 {s.billing_day}일)")
        await session.commit()

    return UnifiedReply(
        text="🗑️ [구독 취소 완료]\n" + "\n".join(cancelled_lines) + "\n\n앞으로 해당 구독 결제 알림은 발송되지 않습니다."
    )


async def _handle_natural_flight(text: str) -> UnifiedReply:
    today_iso = date.today().isoformat()
    req = await gemini_service.generate_structured(
        f"오늘 날짜: {today_iso}\n"
        f"사용자의 항공편 가격 조회 또는 매일 알림 요청을 JSON으로 파싱하세요.\n"
        f"- 공항은 IATA 3자리 코드로 변환(인천=ICN, 김포=GMP, 방콕=BKK, 도쿄=NRT, 오사카=KIX 등).\n"
        f"- '매일 N시', '알림' 등 반복 알림 의도가 있으면 notify_hour(0~23)를 채우고, 단순 즉시 조회면 null로 두세요.\n"
        f"입력: {text}",
        NaturalFlightRequest,
    )
    route = f"{req.origin.upper()}-{req.destination.upper()}"
    saved_note = ""
    if req.notify_hour is not None:
        async with AsyncSessionLocal() as session:
            fw = FlightWatch(
                route=route,
                travel_date=req.travel_date,
                target_price_krw=req.target_price_krw,
                notify_hour=max(0, min(23, req.notify_hour)),
            )
            session.add(fw)
            await session.commit()
        saved_note = f"\n🔔 매일 {req.notify_hour:02d}:00(KST) 자동 가격 알림도 등록했습니다!"

    q = quote_plus(f"Flights from {req.origin.upper()} to {req.destination.upper()} on {req.travel_date}")
    google_flights_url = f"https://www.google.com/travel/flights?q={q}"

    price_info = await gemini_service.generate_with_search(
        f"노선: {route}, 출발일: {req.travel_date}, 목표가: {req.target_price_krw:,.0f}원.\n"
        f"이 노선의 예상/최저가 항공권 가격대(원화 KRW 기준), 주요 직항 항공사(대한항공, 아시아나, 타이항공, 진에어, 제주항공 등), "
        f"예약 팁을 한국어로 4줄 이내로 간결하게 정리하세요."
    )
    return UnifiedReply(
        text=(
            f"✈️ [항공편 가격 조회: {route} / {req.travel_date}]\n"
            f"{price_info}\n\n"
            f"🔗 실시간 최저가 확인: {google_flights_url}{saved_note}"
        )
    )


async def route_message(msg: UnifiedMessage) -> UnifiedReply:
    """100% natural-language unified dispatcher shared by Telegram & LINE."""
    if not is_owner(msg.platform, msg.user_id):
        logger.warning("Blocked unauthorized user %s on %s", msg.user_id, msg.platform)
        return UnifiedReply(text="🔒 박하민 AI 비서는 관리자 전용입니다.")

    try:
        # 1. Minimal callbacks (ONLY phone country pick & CallKeeper screenshot actions)
        if msg.callback_data:
            if msg.callback_data.startswith("ck:"):
                return await handle_callkeeper_callback(msg.callback_data)
            if msg.callback_data.startswith("phone:"):
                country = msg.callback_data.split(":", 1)[1]
                phone = _PENDING_PHONE.pop((msg.platform, msg.user_id), None)
                if not phone:
                    return UnifiedReply(text="조회할 전화번호를 다시 입력해 주세요.")
                return await _lookup_phone_number(phone, country)
            return UnifiedReply(text="원하시는 내용을 그냥 편하게 말씀해 주세요!")

        # 2. Multimodal inputs (Receipt / CallKeeper Photo, Voice Note, PDF)
        if msg.media_type == "image" and msg.media_bytes:
            reply = await _handle_image(msg)
            await _log_conversation(msg, reply.text)
            return reply

        if msg.media_type == "audio" and msg.media_bytes:
            transcript = await gemini_service.transcribe_audio(
                msg.media_bytes, msg.mime_type or "audio/ogg"
            )
            reply = UnifiedReply(text=f"🎙️ [음성 요약]\n{transcript}")
            await _log_conversation(msg, reply.text)
            return reply

        if msg.media_type == "document" and msg.media_bytes:
            question = msg.text.strip() or "이 문서의 핵심 내용을 한국어로 간결하게 요약하세요."
            ans = await gemini_service.analyze_document_bytes(
                msg.media_bytes, msg.mime_type or "application/pdf", question
            )
            reply = UnifiedReply(text=f"📄 [문서 요약]\n{ans}")
            await _log_conversation(msg, reply.text)
            return reply

        text = (msg.text or "").strip()
        if not text or text.lower() in ("/start", "/menu", "메뉴", "도움말", "/help"):
            return UnifiedReply(
                text=(
                    "🤖 안녕하세요, **박하민 AI 비서**입니다!\n"
                    "버튼이나 명령어 없이 그냥 말하듯 보내시면 알아서 처리합니다:\n\n"
                    "• 💰 지출: `스타벅스 커피 4500원 카드` 또는 영수증 사진 전송 (구글 시트 자동 저장)\n"
                    "• ✅ 할 일: `내일 오후 3시 치과 예약` (구글 캘린더 자동 등록)\n"
                    "• 🔁 구독: `넷플릭스 17000원 매월 15일 영업일 건너뛰고 구독 등록` / `넷플릭스 구독 취소`\n"
                    "• ⏳ 무료체험·쿠폰: `유튜브 30일 무료체험` 또는 메가커피 등 기프티콘 사진 전송 (만료 자동 알림)\n"
                    "• ✈️ 항공편: `인천 방콕 1월 15일 항공편 가격 알려줘`\n"
                    "• 📞 번호 조회: 전화번호 입력 → 국가 선택 시 어떤 번호인지 조회\n"
                    "• ☀️ 매일 아침 8시(KST) 일정·할 일·환율·구독 종합 리포트 자동 발송!"
                )
            )

        # 3. Direct phone number detection -> ask country (3 clean buttons)
        if PHONE_ONLY_RE.fullmatch(text):
            _PENDING_PHONE[(msg.platform, msg.user_id)] = text
            return UnifiedReply(
                text=f"📞 `{text}`\n어느 국가의 번호인가요? 선택하시면 어떤 번호인지 바로 조회해 드립니다.",
                buttons=[
                    ActionButton("🇰🇷 한국", "phone:한국"),
                    ActionButton("🇹🇭 태국", "phone:태국"),
                    ActionButton("🌍 기타 국가", "phone:해외/기타"),
                ],
            )

        # 4. Fast-path expense recording (1 Gemini call -> <1.5s!)
        if EXPENSE_FAST_RE.search(text) and not any(k in text for k in ("구독", "항공", "비행기", "환율", "얼마야")):
            reply = await parse_and_record_nlp_expense(msg.platform, text)
            await _log_conversation(msg, reply.text)
            return reply

        # 5. Unified natural-language intent classification
        intent = await gemini_service.generate_structured(
            f"사용자 메시지 의도를 분류하세요:\n{text}",
            IntentClassification,
            system_instruction=(
                "분류 기준:\n"
                "- ledger_add: 지출/수입 기록 (예: 커피 4500원, 세븐일레븐 65바트)\n"
                "- ledger_report: 지출 요약/얼마 썼는지 조회\n"
                "- todo_add: 할 일/예약/미팅/일정 등록 (예: 내일 3시 치과)\n"
                "- todo_list: 남은 할 일 목록 조회\n"
                "- sub_add: 정기 구독 등록 (예: 넷플릭스 매월 15일)\n"
                "- sub_cancel: 구독 취소/해지/삭제 (예: 넷플릭스 구독 취소, ChatGPT 해지). target_name에 서비스명 추출\n"
                "- sub_list: 구독 목록 조회\n"
                "- trial_coupon_add: 무료 체험 등록 또는 쿠폰/기프티콘 등록 (예: 유튜브 30일 무료체험, 메가커피 쿠폰 2월 10일까지)\n"
                "- trial_coupon_list: 무료 체험 / 쿠폰 / 기프티콘 목록 조회\n"
                "- trial_coupon_done: 무료 체험 해지 완료 또는 쿠폰 사용 완료 (예: 메가커피 쿠폰 썼어, 유튜브 무료체험 해지함). target_name에 이름 추출\n"
                "- flight_request: 항공편/비행기 가격 조회 또는 알림 등록\n"
                "- fx_check: 환율 조회\n"
                "- phone_lookup: 전화번호 조회 요청\n"
                "- general_chat: 그 외 일반 대화"
            ),
        )

        if intent.intent == "ledger_add":
            reply = await parse_and_record_nlp_expense(msg.platform, text)
        elif intent.intent == "ledger_report":
            p = registry.get("f06_periodic_expense_reports")
            reply = await p.handle(UnifiedMessage(platform=msg.platform, user_id=msg.user_id, chat_id=msg.chat_id, text="/리포트 month"))
        elif intent.intent == "todo_add":
            reply = await parse_and_add_natural_todo(text)
        elif intent.intent == "todo_list":
            async with AsyncSessionLocal() as session:
                todos = (await session.execute(select(TodoItem).where(TodoItem.done.is_(False)).limit(15))).scalars().all()
            if not todos:
                reply = UnifiedReply(text="✅ 남은 할 일이 없습니다!")
            else:
                lines = [f"• {t.title}" + (f" ({t.due_at:%m/%d %H:%M})" if t.due_at else "") for t in todos]
                reply = UnifiedReply(text="📋 [남은 할 일]\n" + "\n".join(lines))
        elif intent.intent == "sub_add":
            reply = await _handle_natural_subscription(text)
        elif intent.intent == "sub_cancel":
            reply = await _handle_natural_subscription_cancel(text, intent.target_name)
        elif intent.intent == "sub_list":
            p = registry.get("f05_subscription_d3_alert")
            reply = await p.handle(UnifiedMessage(platform=msg.platform, user_id=msg.user_id, chat_id=msg.chat_id, text="/구독"))
        elif intent.intent == "trial_coupon_add":
            reply = await add_natural_trial_or_coupon(text)
        elif intent.intent == "trial_coupon_list":
            reply = await list_active_trials_coupons()
        elif intent.intent == "trial_coupon_done":
            reply = await mark_trial_coupon_done(text, intent.target_name)
        elif intent.intent == "flight_request":
            reply = await _handle_natural_flight(text)
        elif intent.intent == "fx_check":
            usd = await convert_to_krw(1.0, "USD")
            thb = await convert_to_krw(1.0, "THB")
            jpy = await convert_to_krw(100.0, "JPY")
            reply = UnifiedReply(
                text=f"💱 [실시간 환율]\n• 🇺🇸 1 USD = {usd:,.1f}원\n• 🇹🇭 1 THB = {thb:,.2f}원\n• 🇯🇵 100 JPY = {jpy:,.1f}원"
            )
        elif intent.intent == "phone_lookup" and intent.phone_number:
            if intent.country_hint:
                reply = await _lookup_phone_number(intent.phone_number, intent.country_hint)
            else:
                _PENDING_PHONE[(msg.platform, msg.user_id)] = intent.phone_number
                reply = UnifiedReply(
                    text=f"📞 `{intent.phone_number}`\n어느 국가의 번호인가요?",
                    buttons=[
                        ActionButton("🇰🇷 한국", "phone:한국"),
                        ActionButton("🇹🇭 태국", "phone:태국"),
                        ActionButton("🌍 기타 국가", "phone:해외/기타"),
                    ],
                )
        else:
            answer = await gemini_service.generate_text(text, system_instruction=SYSTEM_ASSISTANT_PROMPT)
            reply = UnifiedReply(text=answer)

        await _log_conversation(msg, reply.text)
        return reply

    except Exception as exc:  # noqa: BLE001
        logger.exception("Unhandled error in route_message: %s", exc)
        await send_critical_telegram_alert("메시지 처리 오류", f"platform={msg.platform}\nerr={exc}")
        return UnifiedReply(text=f"⚠️ 처리 중 오류가 발생했습니다: {type(exc).__name__}")


async def _handle_image(msg: UnifiedMessage) -> UnifiedReply:
    assert msg.media_bytes is not None
    mime = msg.mime_type or "image/jpeg"

    # 1. Coupon / Gifticon check (Megacoffee, Starbucks, mobile vouchers)
    cp_reply = await analyze_coupon_image(msg.media_bytes, mime)
    if cp_reply is not None:
        return cp_reply

    # 2. Receipt / Payment screenshot
    rc_reply = await analyze_receipt_image(msg.platform, msg.media_bytes, mime)
    if rc_reply is not None:
        return rc_reply

    # 3. CallKeeper missed call screenshot
    ck_reply = await analyze_callkeeper_image(msg.platform, msg.media_bytes, mime)
    if ck_reply is not None:
        return ck_reply

    desc = await gemini_service.analyze_image_text(
        msg.media_bytes,
        mime,
        msg.text or "이 이미지의 핵심 내용을 한국어로 간결하게 설명하세요.",
    )
    return UnifiedReply(text=f"🖼️ [이미지 분석]\n{desc}")
