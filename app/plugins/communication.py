from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import desc, select

from app.adapters.base import UnifiedMessage, UnifiedReply
from app.ai.gemini_client import gemini_service
from app.core.callkeeper import send_custom_callkeeper_reply
from app.database.models import Contact, ConversationLog, TodoItem
from app.database.session import AsyncSessionLocal
from app.plugins.base import BasePlugin, PluginRegistry


class CallKeeperListPlugin(BasePlugin):
    plugin_id = "f11_callkeeper_whitelist_blacklist"
    feature_number = 11
    category = "콜키퍼·연락·커뮤니케이션"
    title = "부재중 화이트리스트/블랙리스트 관리"
    commands = ("/contact", "/연락처", "/ck_send")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=4)
        if parts[0].lower() == "/ck_send" and len(parts) >= 3:
            return await send_custom_callkeeper_reply(int(parts[1]), " ".join(parts[2:]))

        # /contact add 홍길동 010-1234-5678 whitelist
        async with AsyncSessionLocal() as session:
            if len(parts) >= 4 and parts[1] == "add":
                name, phone = parts[2], parts[3]
                status = parts[4] if len(parts) > 4 else "normal"
                row = (await session.execute(select(Contact).where(Contact.phone == phone))).scalar_one_or_none()
                if row:
                    row.name, row.list_status = name, status
                else:
                    session.add(Contact(name=name, phone=phone, list_status=status))
                await session.commit()
                return UnifiedReply(text=f"📇 연락처 저장: {name} ({phone}) [{status}]")
            rows = (await session.execute(select(Contact).limit(30))).scalars().all()
            if not rows:
                return UnifiedReply(text="등록된 연락처가 없습니다. 예: `/contact add 김팀장 010-1111-2222 whitelist`")
            lines = [f"• {c.name} ({c.phone}) [{c.list_status}]" for c in rows]
            return UnifiedReply(text="📇 [연락처 목록]\n" + "\n".join(lines))


class TimeBasedReplyModePlugin(BasePlugin):
    plugin_id = "f12_time_based_auto_reply_mode"
    feature_number = 12
    category = "콜키퍼·연락·커뮤니케이션"
    title = "시간대별(수면/업무/이동 중) 자동 응답 모드"
    commands = ("/mode", "/응답모드")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        cfg = self.config
        return UnifiedReply(
            text=f"⏰ 현재 자동응답 시간대 설정\n• 수면: {cfg.get('sleep_hours', [23, 7])}시\n• 업무: {cfg.get('work_hours', [9, 18])}시"
        )


class SpamGuardPlugin(BasePlugin):
    plugin_id = "f13_spam_phishing_ai_guard"
    feature_number = 13
    category = "콜키퍼·연락·커뮤니케이션"
    title = "스팸/보이스피싱 의심 번호 AI 판별"
    commands = ("/spam", "/스팸")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        query = msg.text.split(maxsplit=1)[1] if len(msg.text.split()) > 1 else ""
        if not query:
            return UnifiedReply(text="사용법: `/스팸 070-xxxx-xxxx 대출 안내 문자 내용`")
        res = await gemini_service.generate_text(
            f"다음 전화번호/메시지가 스팸 또는 보이스피싱인지 위험도(낮음/중간/높음)와 근거, 대처법을 간결히 답하세요:\n{query}"
        )
        return UnifiedReply(text=f"🛡️ [AI 스팸/피싱 판별]\n{res}")


class ContactHistorySummaryPlugin(BasePlugin):
    plugin_id = "f14_contact_history_summary"
    feature_number = 14
    category = "콜키퍼·연락·커뮤니케이션"
    title = "최근 연락 기록 요약"
    commands = ("/history", "/연락기록")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        if len(parts) < 2:
            return UnifiedReply(text="사용법: `/연락기록 홍길동`")
        name = parts[1].strip()
        async with AsyncSessionLocal() as session:
            logs = (
                await session.execute(
                    select(ConversationLog)
                    .where(ConversationLog.contact_name == name)
                    .order_by(desc(ConversationLog.created_at))
                    .limit(15)
                )
            ).scalars().all()
        if not logs:
            return UnifiedReply(text=f"'{name}'님과의 기록된 대화가 없습니다.")
        raw = "\n".join(f"[{l.created_at:%Y-%m-%d}] {l.message}" for l in logs)
        summary = await gemini_service.generate_text(f"다음 '{name}'님과의 최근 연락 기록을 핵심 위주로 요약하세요:\n{raw}")
        return UnifiedReply(text=f"🗂️ [{name} 연락 기록 요약]\n{summary}")


class FollowupReminderPlugin(BasePlugin):
    plugin_id = "f15_followup_contact_reminder"
    feature_number = 15
    category = "콜키퍼·연락·커뮤니케이션"
    title = "연락해야 할 사람 리마인더(Follow-up)"
    commands = ("/followup", "/팔로업")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        if len(parts) < 2:
            return UnifiedReply(text="사용법: `/팔로업 김대표님 계약서 회신 확인`")
        async with AsyncSessionLocal() as session:
            session.add(TodoItem(title=f"[Follow-up] {parts[1]}", priority=2))
            await session.commit()
        return UnifiedReply(text=f"🔔 팔로업 리마인더가 등록되었습니다: {parts[1]}")


class BirthdayAnniversaryPlugin(BasePlugin):
    plugin_id = "f16_birthday_anniversary_alert"
    feature_number = 16
    category = "콜키퍼·연락·커뮤니케이션"
    title = "생일/기념일 D-1 알림 및 축하 문구 생성"
    commands = ("/bday", "/생일")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split()
        async with AsyncSessionLocal() as session:
            if len(parts) >= 3:
                name, bday_str = parts[1], parts[2]
                bday = datetime.strptime(bday_str, "%Y-%m-%d").date()
                row = (await session.execute(select(Contact).where(Contact.name == name))).scalar_one_or_none()
                if row:
                    row.birthday = bday
                else:
                    session.add(Contact(name=name, phone=f"unknown-{name}", birthday=bday))
                await session.commit()
                return UnifiedReply(text=f"🎂 {name}님의 생일({bday})을 등록했습니다. D-1에 축하 문구와 함께 알려드립니다.")
            rows = (await session.execute(select(Contact).where(Contact.birthday.is_not(None)))).scalars().all()
            if not rows:
                return UnifiedReply(text="등록된 생일이 없습니다. 예: `/생일 민수 1995-05-12`")
            lines = [f"• {c.name}: {c.birthday}" for c in rows]
            return UnifiedReply(text="🎂 [생일/기념일 목록]\n" + "\n".join(lines))


class MultilingualTranslateReplyPlugin(BasePlugin):
    plugin_id = "f17_multilingual_translate_reply"
    feature_number = 17
    category = "콜키퍼·연락·커뮤니케이션"
    title = "한/영/태 메시지 즉시 번역 + 자연스러운 답장 추천"
    commands = ("/tr", "/번역")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        if len(parts) < 2:
            return UnifiedReply(text="사용법: `/번역 สวัสดีครับ พรุ่งนี้ว่างไหมครับ`")
        res = await gemini_service.generate_text(
            f"다음 메시지(한국어/영어/태국어)를 한국어로 자연스럽게 번역하고, 상대 언어에 맞는 자연스러운 답장 2가지를 추천하세요:\n{parts[1]}"
        )
        return UnifiedReply(text=f"🌐 [번역 & 답장 추천]\n{res}")


class VoiceNoteSttPlugin(BasePlugin):
    plugin_id = "f18_voice_note_stt_summary"
    feature_number = 18
    category = "콜키퍼·연락·커뮤니케이션"
    title = "음성 메시지 STT 변환 및 핵심 요약"
    commands = ("/voice",)

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        return UnifiedReply(text="🎙️ 텔레그램/라인으로 음성 메시지(Voice Note)를 보내시면 자동으로 텍스트 변환 및 3줄 요약해 드립니다.")


class LongTextSummaryPlugin(BasePlugin):
    plugin_id = "f19_long_text_3line_action_summary"
    feature_number = 19
    category = "콜키퍼·연락·커뮤니케이션"
    title = "긴 카톡/메일 3줄 요약 및 액션 아이템 추출"
    commands = ("/sum", "/요약")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        if len(parts) < 2:
            return UnifiedReply(text="사용법: `/요약 <긴 대화 또는 이메일 본문>`")
        res = await gemini_service.generate_text(
            f"다음 내용을 1) 핵심 3줄 요약, 2) 내가 해야 할 액션 아이템(체크리스트)으로 정리하세요:\n{parts[1]}"
        )
        return UnifiedReply(text=f"📝 [3줄 요약 & 액션 아이템]\n{res}")


class MissedCallEscalationPlugin(BasePlugin):
    plugin_id = "f20_missed_call_escalation"
    feature_number = 20
    category = "콜키퍼·연락·커뮤니케이션"
    title = "부재중 미확인 시 2차 재알림 에스컬레이션"
    commands = ("/escalation",)

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        mins = self.config.get("escalate_after_minutes", 30)
        return UnifiedReply(text=f"⏱️ 미처리 콜키퍼 부재중은 {mins}분 경과 시 자동으로 2차 재알림이 발송됩니다.")


def register_communication_plugins(reg: PluginRegistry) -> None:
    for cls in (
        CallKeeperListPlugin,
        TimeBasedReplyModePlugin,
        SpamGuardPlugin,
        ContactHistorySummaryPlugin,
        FollowupReminderPlugin,
        BirthdayAnniversaryPlugin,
        MultilingualTranslateReplyPlugin,
        VoiceNoteSttPlugin,
        LongTextSummaryPlugin,
        MissedCallEscalationPlugin,
    ):
        reg.register(cls())
