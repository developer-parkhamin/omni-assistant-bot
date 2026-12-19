from __future__ import annotations

import logging
import re

from app.adapters.base import ActionButton, UnifiedMessage, UnifiedReply
from app.ai.gemini_client import gemini_service
from app.ai.prompts import SYSTEM_ASSISTANT_PROMPT
from app.ai.schemas import IntentClassification
from app.config import get_settings
from app.core.callkeeper import analyze_callkeeper_image, handle_callkeeper_callback
from app.core.ledger import analyze_receipt_image, convert_to_krw, parse_and_record_nlp_expense
from app.core.menu import build_home_menu, handle_menu_callback
from app.core.wizard import (
    clear_wizard,
    handle_wizard_input,
    has_active_wizard,
    parse_and_add_natural_todo,
    start_wizard,
)
from app.database.models import ConversationLog
from app.database.session import AsyncSessionLocal
from app.plugins.base import registry
from app.security import is_owner, send_critical_telegram_alert

logger = logging.getLogger(__name__)
URL_RE = re.compile(r"https?://\S+")
EXPENSE_FAST_RE = re.compile(r"\d[\d,]*\s*(원|바트|thb|달러|불|usd|엔|jpy|유로|eur|만원|천원)", re.IGNORECASE)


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


async def route_message(msg: UnifiedMessage) -> UnifiedReply:
    """Platform-agnostic core dispatcher shared by Telegram, LINE, and KakaoTalk."""
    settings = get_settings()

    # 1. OWNER_ID Whitelist Security Lock (Feature #50)
    if not is_owner(msg.platform, msg.user_id):
        logger.warning("Blocked unauthorized user %s on %s", msg.user_id, msg.platform)
        return UnifiedReply(text="🔒 관리자 전용 비서 봇입니다. 접근 권한이 없습니다.")

    try:
        # 2. Urgent keyword bypass alert (Feature #40)
        if msg.text and settings.is_plugin_enabled("f40_urgent_keyword_alert_router"):
            kws = settings.get_plugin_cfg("f40_urgent_keyword_alert_router").get("keywords", [])
            if any(kw.lower() in msg.text.lower() for kw in kws) and msg.platform != "telegram":
                await send_critical_telegram_alert(
                    f"긴급 키워드 감지 ({msg.platform.upper()})",
                    msg.text,
                )

        # 3. Interactive button callbacks (Menu / Wizard / CallKeeper)
        if msg.callback_data:
            if msg.callback_data.startswith("ck:"):
                return await handle_callkeeper_callback(msg.callback_data)
            if msg.callback_data.startswith(("menu:", "act:", "wiz:")):
                return await handle_menu_callback(msg)
            return UnifiedReply(text=f"처리할 수 없는 콜백: {msg.callback_data}", buttons=[ActionButton("🏠 메인 메뉴", "menu:home")])

        # 3.5. Zero-memorization bottom keyboard shortcuts + Menu triggers
        clean_text = (msg.text or "").strip()
        if clean_text.lower() in ("/start", "/menu", "메뉴", "홈", "시작", "menu", "home", "🏠 메인 메뉴"):
            clear_wizard(msg.platform, msg.user_id)
            return UnifiedReply(
                text=(
                    "🤖 [박하민 AI 비서]\n"
                    "아무것도 외울 필요 없습니다!\n"
                    "아래 고정 버튼을 누르거나, 그냥 평소처럼 말하거나 사진(영수증·부재중)을 보내세요."
                )
            )

        if clean_text == "💰 지출 기록":
            clear_wizard(msg.platform, msg.user_id)
            return start_wizard(msg.platform, msg.user_id, "expense_add")

        if clean_text == "✅ 할 일 추가":
            clear_wizard(msg.platform, msg.user_id)
            rep = start_wizard(msg.platform, msg.user_id, "todo_add")
            rep.buttons.insert(0, ActionButton("📋 내 할 일 목록 보기", "act:todo_list"))
            return rep

        if clean_text == "🔁 구독 관리":
            clear_wizard(msg.platform, msg.user_id)
            p = registry.get("f05_subscription_d3_alert")
            base_txt = (await p.handle(UnifiedMessage(platform=msg.platform, user_id=msg.user_id, chat_id=msg.chat_id, text="/구독"))).text if p else ""
            return UnifiedReply(
                text=base_txt,
                buttons=[ActionButton("➕ 새 구독 등록", "wiz:start:sub_add")],
            )

        if clean_text == "✈️ 항공편 알림":
            clear_wizard(msg.platform, msg.user_id)
            msg.callback_data = "act:flight_list"
            return await handle_menu_callback(msg)

        if clean_text == "🛡️ 스팸/번역":
            clear_wizard(msg.platform, msg.user_id)
            return UnifiedReply(
                text="🛡️ [스팸 조회 · 문자 번역]\n원하는 버튼을 누르세요 (부재중 캡처는 사진으로 바로 보내셔도 됩니다):",
                buttons=[
                    ActionButton("🛡️ 스팸/피싱 웹 조회", "wiz:start:spam"),
                    ActionButton("🌐 받은 문자 번역", "wiz:start:translate"),
                ],
            )

        if clean_text == "📊 이번달 요약":
            clear_wizard(msg.platform, msg.user_id)
            p = registry.get("f06_periodic_expense_reports")
            rep_txt = (await p.handle(UnifiedMessage(platform=msg.platform, user_id=msg.user_id, chat_id=msg.chat_id, text="/리포트 month"))).text if p else ""
            usd = await convert_to_krw(1.0, "USD")
            thb = await convert_to_krw(1.0, "THB")
            jpy = await convert_to_krw(100.0, "JPY")
            return UnifiedReply(
                text=f"{rep_txt}\n\n💱 [실시간 환율]\n• 1 USD = {usd:,.1f}원 | 1 THB = {thb:,.2f}원 | 100 JPY = {jpy:,.1f}원",
                buttons=[ActionButton("⚙️ 예산 설정", "wiz:start:budget_set")],
            )

        # 3.6. Active multi-step interactive input wizard
        if clean_text and has_active_wizard(msg.platform, msg.user_id) and not clean_text.startswith("/"):
            reply = await handle_wizard_input(msg)
            await _log_conversation(msg, reply.text)
            return reply

        # 4. Multimodal inputs (Image / Audio / Document)
        if msg.media_type == "image" and msg.media_bytes:
            reply = await _handle_image(msg)
            await _log_conversation(msg, reply.text)
            return reply

        if msg.media_type == "audio" and msg.media_bytes:
            # Feature #18: Voice Note STT + Summary
            transcript = await gemini_service.transcribe_audio(
                msg.media_bytes, msg.mime_type or "audio/ogg"
            )
            reply = UnifiedReply(text=f"🎙️ [음성 인식 및 요약]\n{transcript}")
            await _log_conversation(msg, reply.text)
            return reply

        if msg.media_type == "document" and msg.media_bytes:
            # Feature #45: PDF/Document Q&A & Summary
            question = msg.text.strip() or "이 문서의 핵심 내용을 구조화해 요약하고 중요 포인트를 정리하세요."
            ans = await gemini_service.analyze_document_bytes(
                msg.media_bytes, msg.mime_type or "application/pdf", question
            )
            reply = UnifiedReply(text=f"📄 [문서 분석 결과]\n{ans}")
            await _log_conversation(msg, reply.text)
            return reply

        # 5. Explicit slash command dispatch to 50 modular plugins
        plugin_reply = await registry.dispatch_command(msg)
        if plugin_reply is not None:
            if not plugin_reply.buttons:
                plugin_reply.buttons = [ActionButton("🏠 메인 메뉴", "menu:home")]
            await _log_conversation(msg, plugin_reply.text)
            return plugin_reply

        # 6. Auto-detect bare URLs (Feature #27 & #28)
        text = (msg.text or "").strip()
        if text and URL_RE.fullmatch(text):
            if "youtube.com" in text or "youtu.be" in text:
                yt = registry.get("f28_youtube_transcript_summary")
                if yt and yt.enabled:
                    msg.text = f"/yt {text}"
                    return await yt.handle(msg)
            url_p = registry.get("f27_url_summary_bookmark")
            if url_p and url_p.enabled:
                msg.text = f"/url {text}"
                return await url_p.handle(msg)

        # 7. Fast-path expense detection (1 Gemini call instead of 2 -> <1.5s reply!)
        if not text:
            return UnifiedReply(text="무엇을 도와드릴까요? `메뉴`를 눌러 전체 기능을 확인하세요.", buttons=[ActionButton("🏠 메인 메뉴", "menu:home")])

        if EXPENSE_FAST_RE.search(text) and len(text) <= 120:
            reply = await parse_and_record_nlp_expense(msg.platform, text)
            if not reply.buttons:
                reply.buttons = [ActionButton("📊 이번달 리포트", "act:report_month"), ActionButton("🏠 메인 메뉴", "menu:home")]
            await _log_conversation(msg, reply.text)
            return reply

        # 8. Natural language intent routing via Gemini Structured Output (Core B)
        intent = await gemini_service.generate_structured(
            f"사용자 메시지 의도를 분류하세요:\n{text}",
            IntentClassification,
            system_instruction=(
                "지출/결제/커피/식비/바트/원/달러/카드 등 가계부 기록이면 ledger_add, "
                "할 일/예약/미팅/약속/일정 추가(예: 내일 3시 치과, 금요일까지 제출, ~해야 해)면 todo_manage로 분류하세요."
            ),
        )

        if intent.intent == "ledger_add" and intent.confidence >= 0.65:
            reply = await parse_and_record_nlp_expense(msg.platform, text)
        elif intent.intent in ("todo_manage", "calendar_manage") and intent.confidence >= 0.65:
            reply = await parse_and_add_natural_todo(text)
        elif intent.intent == "ledger_report":
            rep = registry.get("f06_periodic_expense_reports")
            reply = await rep.handle(msg) if rep and rep.enabled else UnifiedReply(text="리포트 기능이 비활성화 상태입니다.")
        else:
            answer = await gemini_service.generate_text(
                text, system_instruction=SYSTEM_ASSISTANT_PROMPT
            )
            reply = UnifiedReply(text=answer, buttons=[ActionButton("🏠 메인 메뉴", "menu:home")])

        if not reply.buttons:
            reply.buttons = [ActionButton("🏠 메인 메뉴", "menu:home")]
        await _log_conversation(msg, reply.text)
        return reply

    except Exception as exc:  # noqa: BLE001
        logger.exception("Unhandled error in route_message: %s", exc)
        await send_critical_telegram_alert("메시지 처리 치명적 오류", f"platform={msg.platform}\nerr={exc}")
        return UnifiedReply(text=f"⚠️ 처리 중 오류가 발생했습니다. 관리자에게 알림을 전송했습니다.\n({type(exc).__name__})")


async def _handle_image(msg: UnifiedMessage) -> UnifiedReply:
    assert msg.media_bytes is not None
    mime = msg.mime_type or "image/jpeg"
    caption = (msg.text or "").strip().lower()

    # Feature #46: Explicit OCR & Translate
    if caption.startswith("/ocr"):
        res = await gemini_service.analyze_image_text(
            msg.media_bytes,
            mime,
            "이미지의 모든 텍스트를 정확히 추출(OCR)하고 한국어로 자연스럽게 번역하세요.",
        )
        return UnifiedReply(text=f"🖼️ [이미지 OCR & 번역]\n{res}")

    # Core A: Try CallKeeper Vision first
    ck_reply = await analyze_callkeeper_image(msg.platform, msg.media_bytes, mime)
    if ck_reply is not None:
        return ck_reply

    # Core B / Feature #2: Try Receipt / Payment screenshot
    rc_reply = await analyze_receipt_image(msg.platform, msg.media_bytes, mime)
    if rc_reply is not None:
        return rc_reply

    # Fallback: General multimodal image description/OCR
    desc = await gemini_service.analyze_image_text(
        msg.media_bytes,
        mime,
        msg.text or "이 이미지의 핵심 내용을 한국어로 간결하게 설명하고, 텍스트가 있다면 요약하세요.",
    )
    return UnifiedReply(text=f"🖼️ [이미지 분석]\n{desc}")
