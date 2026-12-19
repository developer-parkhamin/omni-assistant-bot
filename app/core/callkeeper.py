from __future__ import annotations

from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import desc, or_, select

from app.adapters.base import ActionButton, UnifiedReply
from app.adapters.sms_gateway import sms_gateway
from app.ai.gemini_client import gemini_service
from app.ai.prompts import CALLKEEPER_VISION_PROMPT
from app.ai.schemas import CallKeeperExtraction, CallKeeperReplyDrafts
from app.config import get_settings
from app.database.models import CallKeeperEvent, Contact, ConversationLog
from app.database.session import AsyncSessionLocal


def _normalize_phone(phone: Optional[str]) -> str:
    if not phone:
        return ""
    return "".join(ch for ch in phone if ch.isdigit())


def _current_time_mode() -> str:
    settings = get_settings()
    tz = ZoneInfo(settings.default_timezone)
    hour = datetime.now(tz).hour
    cfg = settings.get_plugin_cfg("f12_time_based_auto_reply_mode")
    sleep_start, sleep_end = cfg.get("sleep_hours", [23, 7])
    work_start, work_end = cfg.get("work_hours", [9, 18])

    if hour >= sleep_start or hour < sleep_end:
        return "수면 중 (익일 오전 회신)"
    if work_start <= hour < work_end:
        return "업무/회의 중 (확인 후 즉시 회신)"
    return "이동/개인 시간 (잠시 후 회신)"


async def analyze_callkeeper_image(
    platform: str,
    image_bytes: bytes,
    mime_type: str,
) -> Optional[UnifiedReply]:
    """Core A: Analyze CallKeeper screenshot -> match DB -> draft 3 tones -> auto-send or prompt."""
    extracted: CallKeeperExtraction = await gemini_service.analyze_image_structured(
        image_bytes=image_bytes,
        mime_type=mime_type,
        prompt=CALLKEEPER_VISION_PROMPT,
        schema_cls=CallKeeperExtraction,
    )
    if not extracted.is_callkeeper_screenshot:
        return None

    norm_phone = _normalize_phone(extracted.caller_phone)
    contact: Optional[Contact] = None
    recent_history: list[str] = []

    async with AsyncSessionLocal() as session:
        if norm_phone or extracted.caller_name:
            filters = []
            if extracted.caller_phone:
                filters.append(Contact.phone == extracted.caller_phone)
            if norm_phone:
                filters.append(Contact.phone.contains(norm_phone[-8:]))
            if extracted.caller_name:
                filters.append(Contact.name == extracted.caller_name)
            stmt = select(Contact).where(or_(*filters)).limit(1)
            contact = (await session.execute(stmt)).scalar_one_or_none()

        if contact:
            hist_stmt = (
                select(ConversationLog)
                .where(ConversationLog.contact_name == contact.name)
                .order_by(desc(ConversationLog.created_at))
                .limit(5)
            )
            logs = (await session.execute(hist_stmt)).scalars().all()
            recent_history = [f"- {l.message[:80]}" for l in logs]

        # Feature #11: Blacklist auto-ignore
        if contact and contact.list_status == "blacklist":
            ev = CallKeeperEvent(
                platform=platform,
                caller_name=extracted.caller_name or contact.name,
                caller_phone=extracted.caller_phone,
                call_time_text=extracted.call_time,
                carrier_or_app=extracted.carrier_or_platform,
                missed_count=extracted.missed_count,
                is_spam_suspected=True,
                spam_reason="블랙리스트 등록 번호",
                matched_contact_id=contact.id,
                status="ignored",
            )
            session.add(ev)
            await session.commit()
            return UnifiedReply(
                text=f"🚫 블랙리스트 번호({contact.name} / {extracted.caller_phone}) 부재중이 자동 무시 처리되었습니다."
            )

        # Generate 3-tone reply drafts with time-mode context (Feature #12)
        time_mode = _current_time_mode()
        contact_context = (
            f"등록 연락처: {contact.name} (관계: {contact.relationship}, 회사: {contact.company or '-'}, 메모: {contact.notes or '-'})\n"
            f"최근 대화:\n" + ("\n".join(recent_history) if recent_history else "없음")
            if contact
            else "미등록 번호 (신규 발신자)"
        )
        draft_prompt = (
            f"부재중 전화 정보:\n"
            f"- 발신자: {extracted.caller_name or '미상'}\n"
            f"- 번호: {extracted.caller_phone or '미상'}\n"
            f"- 시간: {extracted.call_time or '방금'}\n"
            f"- 부재중 횟수: {extracted.missed_count}회\n"
            f"- 스팸 의심: {extracted.is_spam_suspected} ({extracted.spam_reason or '-'})\n"
            f"- 현재 사용자 상태: {time_mode}\n"
            f"- {contact_context}\n\n"
            f"위 맥락에 맞춰 바로 SMS로 보낼 수 있는 한국어 답장 초안 3가지를 작성하세요."
        )
        drafts = await gemini_service.generate_structured(draft_prompt, CallKeeperReplyDrafts)

        ev = CallKeeperEvent(
            platform=platform,
            caller_name=contact.name if contact else extracted.caller_name,
            caller_phone=extracted.caller_phone or (contact.phone if contact else None),
            call_time_text=extracted.call_time,
            carrier_or_app=extracted.carrier_or_platform,
            missed_count=extracted.missed_count,
            is_spam_suspected=extracted.is_spam_suspected,
            spam_reason=extracted.spam_reason,
            matched_contact_id=contact.id if contact else None,
            draft_business=drafts.business,
            draft_friendly=drafts.friendly,
            draft_decline=drafts.decline_or_reschedule,
            status="pending",
        )
        session.add(ev)
        await session.commit()
        await session.refresh(ev)

        # Feature #11: Whitelist auto-reply
        if contact and contact.list_status == "whitelist" and ev.caller_phone and not extracted.is_spam_suspected:
            auto_msg = contact.auto_reply_template or drafts.friendly
            await sms_gateway.send_sms(ev.caller_phone, auto_msg)
            ev.selected_reply = auto_msg
            ev.status = "auto_sent"
            ev.sent_at = datetime.utcnow()
            await session.commit()
            return UnifiedReply(
                text=(
                    f"⚡ [화이트리스트 자동 발송 완료]\n"
                    f"• 대상: {contact.name} ({ev.caller_phone})\n"
                    f"• 시간/횟수: {ev.call_time_text or '-'} ({ev.missed_count}회)\n"
                    f"• 발송 내용: {auto_msg}"
                )
            )

    spam_badge = f"⚠️ 스팸 의심 ({extracted.spam_reason})" if extracted.is_spam_suspected else "✅ 정상 추정"
    match_badge = f"📇 등록됨: {contact.name} ({contact.relationship})" if contact else "❓ 미등록 번호"
    text = (
        f"📞 [콜키퍼 캡처 분석 결과 #{ev.id}]\n"
        f"• 발신자: {ev.caller_name or '미상'} / {ev.caller_phone or '번호없음'}\n"
        f"• 시간·플랫폼: {ev.call_time_text or '-'} ({ev.carrier_or_app or '-'})\n"
        f"• 부재중 횟수: {ev.missed_count}회 | {spam_badge}\n"
        f"• 연락처 매칭: {match_badge}\n"
        f"• 현재 모드: {time_mode}\n\n"
        f"1️⃣ [비즈니스]\n{drafts.business}\n\n"
        f"2️⃣ [친근함]\n{drafts.friendly}\n\n"
        f"3️⃣ [거절/재연락]\n{drafts.decline_or_reschedule}\n\n"
        f"직접 수정 후 발송하려면: `/ck_send {ev.id} 보낼 내용`"
    )
    buttons = [
        ActionButton("🛡️ 스팸/피싱 웹 정밀조회", f"ck:spamcheck:{ev.id}"),
        ActionButton("📤 1번 발송(비즈니스)", f"ck:send:{ev.id}:business"),
        ActionButton("📤 2번 발송(친근함)", f"ck:send:{ev.id}:friendly"),
        ActionButton("📤 3번 발송(거절/안내)", f"ck:send:{ev.id}:decline"),
        ActionButton("🙈 무시", f"ck:ignore:{ev.id}"),
        ActionButton("🏠 메인 메뉴", "menu:home"),
    ]
    return UnifiedReply(text=text, buttons=buttons)


async def handle_callkeeper_callback(callback_data: str) -> UnifiedReply:
    """Handle [스팸정밀조회], [발송], [무시] inline button callbacks."""
    parts = callback_data.split(":")
    if len(parts) < 3:
        return UnifiedReply(text="잘못된 콜키퍼 액션입니다.")

    action = parts[1]
    event_id = int(parts[2])
    async with AsyncSessionLocal() as session:
        ev = await session.get(CallKeeperEvent, event_id)
        if not ev:
            return UnifiedReply(text=f"콜키퍼 이벤트 #{event_id}를 찾을 수 없습니다.")

        if action == "spamcheck":
            target = ev.caller_phone or ev.caller_name or "알 수 없음"
            report = await gemini_service.generate_with_search(
                f"전화번호 '{target}' (발신표시: {ev.caller_name or '없음'})에 대해 한국/해외 스팸, 보이스피싱, 대출권유, 텔레마케팅 신고 이력이나 공식 기관 번호 여부를 웹 검색해서 "
                f"1) 위험도(안전/주의/위험), 2) 검색된 신고·기관 정보, 3) 권장 대처를 4줄 이내로 한국어로 정리하세요."
            )
            return UnifiedReply(
                text=f"🛡️ [스팸/피싱 웹 정밀조회: {target}]\n{report}",
                buttons=[
                    ActionButton("🙈 무시 처리", f"ck:ignore:{ev.id}"),
                    ActionButton("🏠 메인 메뉴", "menu:home"),
                ],
            )

        if action == "ignore":
            ev.status = "ignored"
            await session.commit()
            return UnifiedReply(text=f"🙈 콜키퍼 #{event_id} ({ev.caller_phone or ev.caller_name}) 무시 처리했습니다.")

        if action == "send":
            tone = parts[3] if len(parts) > 3 else "business"
            msg_map = {
                "business": ev.draft_business,
                "friendly": ev.draft_friendly,
                "decline": ev.draft_decline,
            }
            message = msg_map.get(tone) or ev.draft_business or ""
            if not ev.caller_phone:
                return UnifiedReply(text="발신 전화번호가 추출되지 않아 SMS를 보낼 수 없습니다.")
            result = await sms_gateway.send_sms(ev.caller_phone, message)
            ev.selected_reply = message
            ev.status = "sent"
            ev.sent_at = datetime.utcnow()
            await session.commit()
            return UnifiedReply(
                text=(
                    f"✅ SMS 발송 완료 ({result['status']})\n"
                    f"• 수신: {ev.caller_name or ''} ({ev.caller_phone})\n"
                    f"• 내용: {message}"
                )
            )
    return UnifiedReply(text="지원하지 않는 콜키퍼 명령입니다.")


async def send_custom_callkeeper_reply(event_id: int, custom_text: str) -> UnifiedReply:
    async with AsyncSessionLocal() as session:
        ev = await session.get(CallKeeperEvent, event_id)
        if not ev or not ev.caller_phone:
            return UnifiedReply(text="해당 이벤트 또는 전화번호를 찾을 수 없습니다.")
        res = await sms_gateway.send_sms(ev.caller_phone, custom_text)
        ev.selected_reply = custom_text
        ev.status = "sent"
        ev.sent_at = datetime.utcnow()
        await session.commit()
        return UnifiedReply(text=f"✅ 수정 답장 발송 완료 ({res['status']}): {ev.caller_phone}\n\"{custom_text}\"")
