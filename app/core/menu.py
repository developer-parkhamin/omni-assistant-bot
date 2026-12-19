from __future__ import annotations

from sqlalchemy import select

from app.adapters.base import ActionButton, UnifiedMessage, UnifiedReply
from app.ai.gemini_client import gemini_service
from app.core.ledger import convert_to_krw
from app.core.wizard import HOME_BTN, clear_wizard, handle_wizard_input, start_wizard
from app.database.models import FlightWatch, TodoItem
from app.database.session import AsyncSessionLocal
from app.plugins.base import registry


def build_home_menu() -> UnifiedReply:
    return UnifiedReply(
        text=(
            "🤖 [박하민 AI 비서]\n"
            "• 영수증/콜키퍼 사진 → 바로 보내면 자동 분석\n"
            "• 지출/할 일 → 말하듯 보내면 자동 기록 (구글 시트·캘린더 연동)"
        ),
        buttons=[
            ActionButton("💰 가계부·구독·환율", "menu:finance"),
            ActionButton("✅ 할 일·캘린더", "menu:todo"),
            ActionButton("📞 콜키퍼·스팸·번역", "menu:comm"),
            ActionButton("✈️ 항공편 가격 알림", "menu:flight"),
        ],
    )


async def _render_todo_list() -> UnifiedReply:
    async with AsyncSessionLocal() as session:
        todos = (
            await session.execute(
                select(TodoItem)
                .where(TodoItem.done.is_(False))
                .order_by(TodoItem.due_at.asc().nulls_last(), TodoItem.priority, TodoItem.id)
                .limit(10)
            )
        ).scalars().all()

    if not todos:
        return UnifiedReply(
            text="✅ 남은 할 일이 없습니다!\n말하듯 입력하거나 아래 버튼으로 추가해 보세요.",
            buttons=[ActionButton("➕ 할 일 추가", "wiz:start:todo_add"), HOME_BTN],
        )

    lines = []
    buttons = []
    for t in todos:
        due = f" ({t.due_at:%m/%d %H:%M})" if t.due_at else ""
        lines.append(f"• #{t.id} {t.title}{due}")
        if len(buttons) < 4:
            buttons.append(ActionButton(f"✅ #{t.id} 완료", f"act:todo_done:{t.id}"))
    buttons.extend([ActionButton("➕ 할 일 추가", "wiz:start:todo_add"), HOME_BTN])
    return UnifiedReply(text="📋 [할 일 · 일정 목록]\n" + "\n".join(lines), buttons=buttons)


async def handle_menu_callback(msg: UnifiedMessage) -> UnifiedReply:
    cb = msg.callback_data or ""

    # 1. Clean 4-category menu navigation
    if cb == "menu:home":
        clear_wizard(msg.platform, msg.user_id)
        return build_home_menu()

    if cb == "menu:finance":
        return UnifiedReply(
            text="💰 [가계부 · 구독 · 환율]",
            buttons=[
                ActionButton("➕ 지출/수입 입력", "wiz:start:expense_add"),
                ActionButton("📊 이번달 리포트", "act:report_month"),
                ActionButton("🔁 구독 목록", "act:sub_list"),
                ActionButton("➕ 구독 등록", "wiz:start:sub_add"),
                ActionButton("💱 실시간 환율", "act:fx_now"),
                ActionButton("⚙️ 예산 설정", "wiz:start:budget_set"),
                HOME_BTN,
            ],
        )

    if cb == "menu:todo":
        return UnifiedReply(
            text="✅ [할 일 · 구글 캘린더]\n자연어로 '내일 오후 3시 치과'처럼 바로 보내셔도 등록됩니다.",
            buttons=[
                ActionButton("📋 할 일 목록", "act:todo_list"),
                ActionButton("➕ 할 일 추가", "wiz:start:todo_add"),
                HOME_BTN,
            ],
        )

    if cb == "menu:comm":
        return UnifiedReply(
            text="📞 [콜키퍼 · 스팸 조회 · 문자 번역]",
            buttons=[
                ActionButton("🛡️ 스팸/피싱 웹 조회", "wiz:start:spam"),
                ActionButton("🌐 문자 번역", "wiz:start:translate"),
                ActionButton("📇 연락처 목록", "act:contact_list"),
                ActionButton("➕ 연락처 등록", "wiz:start:contact_add"),
                HOME_BTN,
            ],
        )

    if cb == "menu:flight":
        return UnifiedReply(
            text="✈️ [항공편 가격 알림]\n노선과 알림 시각을 등록하면 매일 자동으로 최신 가격을 알려드립니다.",
            buttons=[
                ActionButton("➕ 항공편 등록", "wiz:start:flight_add"),
                ActionButton("📋 항공편 목록", "act:flight_list"),
                HOME_BTN,
            ],
        )

    # 2. Wizard actions
    if cb == "wiz:cancel":
        clear_wizard(msg.platform, msg.user_id)
        return UnifiedReply(text="❌ 입력을 취소했습니다.", buttons=[HOME_BTN])

    if cb.startswith("wiz:start:"):
        flow = cb.split(":", 2)[2]
        return start_wizard(msg.platform, msg.user_id, flow)

    if cb.startswith("wiz:pick:"):
        val = cb.split(":", 2)[2]
        return await handle_wizard_input(msg, picked_value=val)

    # 3. Direct interactive actions
    if cb == "act:todo_list":
        return await _render_todo_list()

    if cb.startswith("act:todo_done:"):
        todo_id = int(cb.split(":", 2)[2])
        async with AsyncSessionLocal() as session:
            item = await session.get(TodoItem, todo_id)
            if item:
                item.done = True
                await session.commit()
        return await _render_todo_list()

    if cb == "act:fx_now":
        usd = await convert_to_krw(1.0, "USD")
        thb = await convert_to_krw(1.0, "THB")
        jpy = await convert_to_krw(100.0, "JPY")
        return UnifiedReply(
            text=(
                f"💱 [실시간 환율 (KRW 기준)]\n"
                f"• 🇺🇸 1 USD = {usd:,.1f}원\n"
                f"• 🇹🇭 1 THB = {thb:,.2f}원\n"
                f"• 🇯🇵 100 JPY = {jpy:,.1f}원"
            ),
            buttons=[ActionButton("⬅️ 가계부", "menu:finance"), HOME_BTN],
        )

    if cb == "act:flight_list":
        async with AsyncSessionLocal() as session:
            watches = (await session.execute(select(FlightWatch).where(FlightWatch.active.is_(True)))).scalars().all()
        if not watches:
            return UnifiedReply(
                text="✈️ 등록된 항공편 알림이 없습니다.",
                buttons=[ActionButton("➕ 항공편 등록", "wiz:start:flight_add"), HOME_BTN],
            )
        lines = [
            f"• #{w.id} {w.route} ({w.travel_date}) | 목표: {w.target_price_krw:,.0f}원 | 매일 {w.notify_hour:02d}:00"
            for w in watches
        ]
        buttons = [ActionButton(f"🔍 #{w.id} {w.route} 조회", f"act:flight_now:{w.id}") for w in watches[:4]]
        buttons.extend([ActionButton("➕ 추가 등록", "wiz:start:flight_add"), HOME_BTN])
        return UnifiedReply(text="✈️ [등록된 항공편 알림]\n" + "\n".join(lines), buttons=buttons)

    if cb.startswith("act:flight_now:"):
        fw_id = int(cb.split(":", 2)[2])
        async with AsyncSessionLocal() as session:
            fw = await session.get(FlightWatch, fw_id)
        if not fw:
            return UnifiedReply(text="항공편 알림을 찾을 수 없습니다.", buttons=[HOME_BTN])
        res = await gemini_service.generate_with_search(
            f"'{fw.route}' 노선, 출발일 '{fw.travel_date}' 기준 현재 최저가 항공권 가격대(원화 KRW), 주요 항공사, "
            f"목표가({fw.target_price_krw:,.0f}원) 대비 추천 여부를 웹 검색해서 한국어로 4줄 이내로 정리하세요."
        )
        return UnifiedReply(
            text=f"✈️ [{fw.route} / {fw.travel_date} 가격 조회]\n{res}",
            buttons=[ActionButton("✈️ 항공편 목록", "act:flight_list"), HOME_BTN],
        )

    # 4. Core plugin actions
    action_map: dict[str, tuple[str, str, str]] = {
        "act:report_month": ("f06_periodic_expense_reports", "/리포트 month", "menu:finance"),
        "act:sub_list": ("f05_subscription_d3_alert", "/구독", "menu:finance"),
        "act:budget_list": ("f04_category_budget_alerts", "/예산", "menu:finance"),
        "act:contact_list": ("f11_callkeeper_whitelist_blacklist", "/연락처", "menu:comm"),
    }

    if cb in action_map:
        pid, cmd_text, back_menu = action_map[cb]
        plugin = registry.get(pid)
        if plugin and plugin.enabled:
            rep = await plugin.handle(
                UnifiedMessage(platform=msg.platform, user_id=msg.user_id, chat_id=msg.chat_id, text=cmd_text)
            )
            if not rep.buttons:
                rep.buttons = [ActionButton("⬅️ 뒤로", back_menu), HOME_BTN]
            return rep

    return build_home_menu()
