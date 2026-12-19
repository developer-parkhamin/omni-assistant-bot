from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional

from sqlalchemy import select

from app.adapters.base import ActionButton, UnifiedMessage, UnifiedReply
from app.core.ledger import parse_and_record_nlp_expense
from app.database.models import Budget, CalendarEvent, Contact, DDay, Subscription, TodoItem
from app.database.session import AsyncSessionLocal
from app.plugins.base import registry


@dataclass
class WizardState:
    flow: str
    step: int = 0
    data: dict = field(default_factory=dict)


# Active interactive input sessions keyed by (platform, user_id)
_WIZARDS: dict[tuple[str, str], WizardState] = {}

CANCEL_BTN = ActionButton("❌ 취소", "wiz:cancel")
HOME_BTN = ActionButton("🏠 메인 메뉴", "menu:home")


def has_active_wizard(platform: str, user_id: str) -> bool:
    return (platform, user_id) in _WIZARDS


def clear_wizard(platform: str, user_id: str) -> None:
    _WIZARDS.pop((platform, user_id), None)


def start_wizard(platform: str, user_id: str, flow: str) -> UnifiedReply:
    _WIZARDS[(platform, user_id)] = WizardState(flow=flow, step=1)

    prompts: dict[str, tuple[str, list[ActionButton]]] = {
        "sub_add": (
            "🔁 [구독 등록 1/4]\n구독 서비스 이름을 입력해 주세요.\n(예: ChatGPT, Netflix, Spotify)",
            [CANCEL_BTN],
        ),
        "expense_add": (
            "💰 [지출/수입 입력]\n내용을 편하게 입력하거나 영수증 사진을 보내주세요.\n(예: 세븐일레븐 커피 65바트 카드)",
            [CANCEL_BTN],
        ),
        "budget_set": (
            "🎯 [예산 설정 1/2]\n예산을 설정할 카테고리를 선택하세요:",
            [
                ActionButton("🍽️ 식비", "wiz:pick:식비"),
                ActionButton("☕ 카페", "wiz:pick:카페"),
                ActionButton("🚕 교통", "wiz:pick:교통"),
                ActionButton("🛍️ 쇼핑", "wiz:pick:쇼핑"),
                ActionButton("🏠 생활", "wiz:pick:생활"),
                ActionButton("🔁 구독", "wiz:pick:구독"),
                CANCEL_BTN,
            ],
        ),
        "contact_add": (
            "📇 [연락처 등록 1/3]\n이름을 입력해 주세요. (예: 김팀장)",
            [CANCEL_BTN],
        ),
        "todo_add": (
            "✅ [할 일 추가]\n추가할 할 일을 입력해 주세요.",
            [CANCEL_BTN],
        ),
        "habit_add": (
            "🔥 [습관 체크인 / 추가]\n체크인할 습관 이름을 입력해 주세요. (예: 운동, 물마시기, 영어공부)",
            [CANCEL_BTN],
        ),
        "memo_add": (
            "📝 [빠른 메모]\n저장할 메모나 아이디어를 입력해 주세요. (AI가 자동 태깅합니다)",
            [CANCEL_BTN],
        ),
        "dday_add": (
            "📆 [D-Day 등록 1/2]\nD-Day 제목을 입력해 주세요. (예: 방콕 여행)",
            [CANCEL_BTN],
        ),
        "cal_add": (
            "📅 [일정 등록 1/2]\n일정 날짜와 시간을 입력해 주세요.\n형식: `YYYY-MM-DD HH:MM` (예: `2026-12-25 14:00`)",
            [CANCEL_BTN],
        ),
        "translate": (
            "🌐 [한/영/태 번역 + 답장 추천]\n번역할 메시지를 붙여넣어 주세요.",
            [CANCEL_BTN],
        ),
        "summarize": (
            "📝 [긴 글 3줄 요약]\n요약할 카톡 대화나 이메일 본문을 붙여넣어 주세요.",
            [CANCEL_BTN],
        ),
        "spam": (
            "🛡️ [스팸/피싱 AI 판별]\n의심되는 전화번호나 문자 내용을 붙여넣어 주세요.",
            [CANCEL_BTN],
        ),
        "polish": (
            "✍️ [이메일/DM 초안 작성]\n어떤 상황의 메시지를 작성할지 입력해 주세요.\n(예: 거래처에 미팅 일정 변경 정중하게 요청)",
            [CANCEL_BTN],
        ),
        "diet": (
            "🥗 [식단/운동 기록]\n먹은 음식이나 운동 내용을 입력해 주세요.\n(예: 닭가슴살 샐러드, 아메리카노 / 러닝 30분)",
            [CANCEL_BTN],
        ),
    }

    text, buttons = prompts.get(flow, ("입력해 주세요:", [CANCEL_BTN]))
    return UnifiedReply(text=text, buttons=buttons)


async def handle_wizard_input(msg: UnifiedMessage, picked_value: Optional[str] = None) -> UnifiedReply:
    key = (msg.platform, msg.user_id)
    state = _WIZARDS.get(key)
    if not state:
        return UnifiedReply(text="진행 중인 입력이 없습니다.", buttons=[HOME_BTN])

    value = (picked_value if picked_value is not None else (msg.text or "")).strip()
    if not value:
        return UnifiedReply(text="내용을 입력해 주세요.", buttons=[CANCEL_BTN])

    flow = state.flow

    # --- 1. Multi-step: Subscription Add ---
    if flow == "sub_add":
        if state.step == 1:
            state.data["name"] = value
            state.step = 2
            return UnifiedReply(
                text=f"🔁 [{value}] 구독 등록 2/4\n결제 금액 숫자만 입력하세요. (예: 20 또는 17000)",
                buttons=[CANCEL_BTN],
            )
        if state.step == 2:
            try:
                state.data["amount"] = float(value.replace(",", ""))
            except ValueError:
                return UnifiedReply(text="숫자만 입력해 주세요! (예: 20)", buttons=[CANCEL_BTN])
            state.step = 3
            return UnifiedReply(
                text="🔁 구독 등록 3/4\n결제 통화를 선택하세요:",
                buttons=[
                    ActionButton("🇰🇷 KRW (원)", "wiz:pick:KRW"),
                    ActionButton("🇹🇭 THB (바트)", "wiz:pick:THB"),
                    ActionButton("🇺🇸 USD (달러)", "wiz:pick:USD"),
                    ActionButton("🇯🇵 JPY (엔)", "wiz:pick:JPY"),
                    CANCEL_BTN,
                ],
            )
        if state.step == 3:
            state.data["currency"] = value.upper()
            state.step = 4
            return UnifiedReply(
                text="🔁 구독 등록 4/4\n매월 결제일(1~31) 숫자만 입력하세요. (예: 15)",
                buttons=[CANCEL_BTN],
            )
        if state.step == 4:
            try:
                day = max(1, min(31, int(value)))
            except ValueError:
                return UnifiedReply(text="1~31 사이 숫자를 입력해 주세요!", buttons=[CANCEL_BTN])
            async with AsyncSessionLocal() as session:
                sub = Subscription(
                    name=state.data["name"],
                    amount=state.data["amount"],
                    currency=state.data["currency"],
                    billing_day=day,
                )
                session.add(sub)
                await session.commit()
            clear_wizard(*key)
            return UnifiedReply(
                text=f"✅ 구독 등록 완료!\n• {sub.name}: {sub.amount:,.2f} {sub.currency} (매월 {sub.billing_day}일)\n결제 3일 전에 자동으로 알려드립니다.",
                buttons=[
                    ActionButton("🔁 구독 목록", "act:sub_list"),
                    ActionButton("➕ 또 등록", "wiz:start:sub_add"),
                    HOME_BTN,
                ],
            )

    # --- 2. Multi-step: Category Budget Set ---
    if flow == "budget_set":
        if state.step == 1:
            state.data["category"] = value
            state.step = 2
            return UnifiedReply(
                text=f"🎯 [{value}] 월 예산 금액(원)을 숫자만 입력하세요.\n(예: 500000)",
                buttons=[CANCEL_BTN],
            )
        if state.step == 2:
            try:
                limit_krw = float(value.replace(",", ""))
            except ValueError:
                return UnifiedReply(text="숫자만 입력해 주세요! (예: 500000)", buttons=[CANCEL_BTN])
            cat = state.data["category"]
            async with AsyncSessionLocal() as session:
                row = (await session.execute(select(Budget).where(Budget.category == cat))).scalar_one_or_none()
                if row:
                    row.monthly_limit_krw = limit_krw
                else:
                    session.add(Budget(category=cat, monthly_limit_krw=limit_krw))
                await session.commit()
            clear_wizard(*key)
            return UnifiedReply(
                text=f"✅ [{cat}] 월 예산이 {limit_krw:,.0f}원으로 설정되었습니다.\n80%·100% 도달 시 자동 경고합니다!",
                buttons=[ActionButton("📊 예산 목록", "act:budget_list"), HOME_BTN],
            )

    # --- 3. Multi-step: Contact Add ---
    if flow == "contact_add":
        if state.step == 1:
            state.data["name"] = value
            state.step = 2
            return UnifiedReply(
                text=f"📇 [{value}] 전화번호를 입력하세요. (예: 010-1234-5678)",
                buttons=[CANCEL_BTN],
            )
        if state.step == 2:
            state.data["phone"] = value
            state.step = 3
            return UnifiedReply(
                text="📇 콜키퍼 자동 처리 등급을 선택하세요:",
                buttons=[
                    ActionButton("⚡ 화이트리스트(자동답장)", "wiz:pick:whitelist"),
                    ActionButton("📇 일반(초안 추천)", "wiz:pick:normal"),
                    ActionButton("🚫 블랙리스트(자동무시)", "wiz:pick:blacklist"),
                    CANCEL_BTN,
                ],
            )
        if state.step == 3:
            name, phone, list_status = state.data["name"], state.data["phone"], value
            async with AsyncSessionLocal() as session:
                row = (await session.execute(select(Contact).where(Contact.phone == phone))).scalar_one_or_none()
                if row:
                    row.name, row.list_status = name, list_status
                else:
                    session.add(Contact(name=name, phone=phone, list_status=list_status))
                await session.commit()
            clear_wizard(*key)
            return UnifiedReply(
                text=f"✅ 연락처 저장 완료: {name} ({phone}) [{list_status}]",
                buttons=[ActionButton("📇 연락처 목록", "act:contact_list"), HOME_BTN],
            )

    # --- 4. Multi-step: D-Day Add ---
    if flow == "dday_add":
        if state.step == 1:
            state.data["title"] = value
            state.step = 2
            return UnifiedReply(
                text=f"📆 [{value}] 목표 날짜를 `YYYY-MM-DD` 형식으로 입력하세요.\n(예: 2027-01-15)",
                buttons=[CANCEL_BTN],
            )
        if state.step == 2:
            try:
                target = datetime.strptime(value, "%Y-%m-%d").date()
            except ValueError:
                return UnifiedReply(text="`YYYY-MM-DD` 형식으로 입력해 주세요! (예: 2027-01-15)", buttons=[CANCEL_BTN])
            async with AsyncSessionLocal() as session:
                session.add(DDay(title=state.data["title"], target_date=target))
                await session.commit()
            clear_wizard(*key)
            diff = (target - date.today()).days
            return UnifiedReply(
                text=f"✅ D-Day 등록 완료: {state.data['title']} ({target}, D-{diff})",
                buttons=[ActionButton("📆 D-Day 목록", "act:dday_list"), HOME_BTN],
            )

    # --- 5. Multi-step: Calendar Add ---
    if flow == "cal_add":
        if state.step == 1:
            try:
                dt = datetime.fromisoformat(value.replace(" ", "T"))
            except ValueError:
                return UnifiedReply(text="`YYYY-MM-DD HH:MM` 형식으로 입력해 주세요! (예: 2026-12-25 14:00)", buttons=[CANCEL_BTN])
            state.data["start_at"] = dt
            state.step = 2
            return UnifiedReply(text="📅 일정 제목을 입력해 주세요. (예: 치과 예약)", buttons=[CANCEL_BTN])
        if state.step == 2:
            async with AsyncSessionLocal() as session:
                ev = CalendarEvent(title=value, start_at=state.data["start_at"])
                session.add(ev)
                await session.commit()
            clear_wizard(*key)
            return UnifiedReply(
                text=f"✅ 일정 등록 완료: {state.data['start_at']:%Y-%m-%d %H:%M} | {value}",
                buttons=[ActionButton("📅 일정 보기", "act:cal_list"), HOME_BTN],
            )

    # --- Single-step input wizards ---
    clear_wizard(*key)

    if flow == "expense_add":
        rep = await parse_and_record_nlp_expense(msg.platform, value)
        rep.buttons.extend([ActionButton("📊 이번달 리포트", "act:report_month"), HOME_BTN])
        return rep

    if flow == "todo_add":
        async with AsyncSessionLocal() as session:
            session.add(TodoItem(title=value, priority=2))
            await session.commit()
        return UnifiedReply(
            text=f"✅ 할 일 추가 완료: {value}",
            buttons=[ActionButton("📋 할 일 목록", "act:todo_list"), ActionButton("➕ 또 추가", "wiz:start:todo_add"), HOME_BTN],
        )

    plugin_map = {
        "habit_add": ("f24_habit_tracker_streak", f"/습관 {value}"),
        "memo_add": ("f26_quick_memo_ai_tagging", f"/메모 {value}"),
        "translate": ("f17_multilingual_translate_reply", f"/번역 {value}"),
        "summarize": ("f19_long_text_3line_action_summary", f"/요약 {value}"),
        "spam": ("f13_spam_phishing_ai_guard", f"/스팸 {value}"),
        "polish": ("f44_writing_polisher_drafts", f"/초안 {value}"),
        "diet": ("f47_diet_workout_calorie_log", f"/식단 {value}"),
    }
    if flow in plugin_map:
        pid, cmd_text = plugin_map[flow]
        plugin = registry.get(pid)
        if plugin and plugin.enabled:
            sub_msg = UnifiedMessage(
                platform=msg.platform,
                user_id=msg.user_id,
                chat_id=msg.chat_id,
                text=cmd_text,
            )
            rep = await plugin.handle(sub_msg)
            rep.buttons.append(HOME_BTN)
            return rep

    return UnifiedReply(text="처리가 완료되었습니다.", buttons=[HOME_BTN])
