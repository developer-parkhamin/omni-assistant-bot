from __future__ import annotations

import logging
import re

from app.adapters.base import ActionButton, UnifiedMessage, UnifiedReply
from app.ai.gemini_client import format_gemini_error_ko, gemini_service
from app.core.agent import run_gemini_agent
from app.core.callkeeper import analyze_callkeeper_image, handle_callkeeper_callback
from app.core.coupons import analyze_coupon_image, handle_coupon_callback
from app.core.ledger import analyze_receipt_image
from app.database.models import ConversationLog
from app.database.session import AsyncSessionLocal
from app.security import is_owner, send_critical_telegram_alert

logger = logging.getLogger(__name__)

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


async def route_message(msg: UnifiedMessage) -> UnifiedReply:
    """Universal Gemini Function-Calling Agent router shared by Telegram & LINE."""
    if not is_owner(msg.platform, msg.user_id):
        logger.warning("Blocked unauthorized user %s on %s", msg.user_id, msg.platform)
        return UnifiedReply(text="🔒 박하민 AI 비서는 관리자 전용입니다.")

    try:
        # 1. Minimal callbacks (coupon check, phone country pick, CallKeeper screenshot actions)
        if msg.callback_data:
            if msg.callback_data.startswith("cp:"):
                return await handle_coupon_callback(msg.callback_data)
            if msg.callback_data.startswith("ck:"):
                return await handle_callkeeper_callback(msg.callback_data)
            if msg.callback_data.startswith("phone:"):
                country = msg.callback_data.split(":", 1)[1]
                phone = _PENDING_PHONE.pop((msg.platform, msg.user_id), None)
                if not phone:
                    return UnifiedReply(text="조회할 전화번호를 다시 입력해 주세요.")
                return await _lookup_phone_number(phone, country)
            return UnifiedReply(text="원하시는 내용을 그냥 편하게 말씀해 주세요!")

        # 2. Multimodal inputs (Gifticon/Coupon, Receipt, CallKeeper Photo, Voice, PDF)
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
                    "버튼이나 명령어 없이 어떤 말이든 편하게 보내시면 AI가 직접 도구를 실행해 처리합니다:\n\n"
                    "• 💰 가계부: `스타벅스 4500원 카드`, `이번달 얼마 썼어?` / 영수증 사진\n"
                    "• ✅ 할 일: `내일 3시 치과 예약`, `할 일 목록`, `치과 할 일 삭제해줘`\n"
                    "• 🔁 구독: `넷플릭스 17000원 매월 15일 영업일 건너뛰고 등록`, `구독 목록`, `넷플릭스 구독 취소`\n"
                    "• ⏳ 무료체험·쿠폰: `유튜브 30일 무료체험`, `쿠폰 목록`, `메가커피 쿠폰 썼어` / 기프티콘 사진\n"
                    "• ✈️ 항공편: `인천 방콕 1월 15일 항공편 알려줘`, `항공편 목록`, `항공편 삭제`\n"
                    "• 📞 번호 조회: 전화번호 입력 → 국가 선택\n"
                    "• ☀️ 매일 아침 8시(KST) 일정·할 일·환율·구독·만료 종합 리포트 자동 발송!"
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

        # 4. Universal Gemini Function-Calling Agent handles EVERYTHING naturally!
        reply = await run_gemini_agent(text, msg.platform)
        await _log_conversation(msg, reply.text)
        return reply

    except Exception as exc:  # noqa: BLE001
        logger.exception("Unhandled error in route_message: %s", exc)
        friendly = format_gemini_error_ko(exc)
        return UnifiedReply(text=friendly)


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
