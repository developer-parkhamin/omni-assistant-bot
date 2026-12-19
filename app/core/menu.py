from __future__ import annotations

from sqlalchemy import select

from app.adapters.base import ActionButton, UnifiedMessage, UnifiedReply
from app.core.wizard import HOME_BTN, clear_wizard, handle_wizard_input, start_wizard
from app.database.models import Habit
from app.database.session import AsyncSessionLocal
from app.plugins.base import registry


def build_home_menu() -> UnifiedReply:
    return UnifiedReply(
        text=(
            "🤖 [Omni 개인 비서 메인 메뉴]\n"
            "명령어를 외울 필요 없이 아래 버튼으로 바로 조작하세요!\n"
            "• 영수증/콜키퍼 캡처는 그냥 사진으로 보내시면 자동 분석됩니다.\n"
            "• 지출은 평소에 말하듯 보내도 자동 기록됩니다."
        ),
        buttons=[
            ActionButton("💰 가계부·구독·예산", "menu:finance"),
            ActionButton("📞 콜키퍼·연락·번역", "menu:comm"),
            ActionButton("📅 일정·할일·습관", "menu:prod"),
            ActionButton("🖥️ 서버·모니터링", "menu:monitor"),
            ActionButton("🌤️ 날씨·생활·AI", "menu:life"),
            ActionButton("📊 봇 상태", "act:status"),
        ],
    )


async def handle_menu_callback(msg: UnifiedMessage) -> UnifiedReply:
    cb = msg.callback_data or ""

    # 1. Menu navigation
    if cb == "menu:home":
        clear_wizard(msg.platform, msg.user_id)
        return build_home_menu()

    if cb == "menu:finance":
        return UnifiedReply(
            text="💰 [가계부 · 구독 · 예산]\n원하는 기능을 누르세요:",
            buttons=[
                ActionButton("➕ 지출/수입 입력", "wiz:start:expense_add"),
                ActionButton("📊 오늘 지출", "act:report_today"),
                ActionButton("📊 이번달 리포트", "act:report_month"),
                ActionButton("💡 AI 절약 분석", "act:saving_tip"),
                ActionButton("🔁 구독 목록", "act:sub_list"),
                ActionButton("➕ 구독 등록", "wiz:start:sub_add"),
                ActionButton("🎯 예산 목록", "act:budget_list"),
                ActionButton("⚙️ 예산 설정", "wiz:start:budget_set"),
                ActionButton("🎯 저축 목표", "act:goal_list"),
                ActionButton("📁 CSV 내보내기", "act:export_csv"),
                HOME_BTN,
            ],
        )

    if cb == "menu:comm":
        return UnifiedReply(
            text="📞 [콜키퍼 · 연락 · 번역]\n원하는 기능을 누르세요:",
            buttons=[
                ActionButton("📇 연락처 목록", "act:contact_list"),
                ActionButton("➕ 연락처 등록", "wiz:start:contact_add"),
                ActionButton("🌐 한/영/태 번역", "wiz:start:translate"),
                ActionButton("📝 긴 글 3줄 요약", "wiz:start:summarize"),
                ActionButton("🛡️ 스팸/피싱 판별", "wiz:start:spam"),
                ActionButton("⏰ 자동응답 모드", "act:reply_mode"),
                HOME_BTN,
            ],
        )

    if cb == "menu:prod":
        return UnifiedReply(
            text="📅 [일정 · 할 일 · 습관 · 메모]\n원하는 기능을 누르세요:",
            buttons=[
                ActionButton("☀️ 모닝 브리핑", "act:briefing"),
                ActionButton("📋 할 일 목록", "act:todo_list"),
                ActionButton("➕ 할 일 추가", "wiz:start:todo_add"),
                ActionButton("🔥 습관 체크인", "act:habit_menu"),
                ActionButton("📅 다가오는 일정", "act:cal_list"),
                ActionButton("➕ 일정 추가", "wiz:start:cal_add"),
                ActionButton("📝 메모 보기", "act:memo_list"),
                ActionButton("➕ 빠른 메모", "wiz:start:memo_add"),
                ActionButton("📆 D-Day 목록", "act:dday_list"),
                ActionButton("➕ D-Day 추가", "wiz:start:dday_add"),
                ActionButton("🍅 25분 집중모드", "act:pomo"),
                HOME_BTN,
            ],
        )

    if cb == "menu:monitor":
        return UnifiedReply(
            text="🖥️ [서버 · 모니터링 · 백업]\n원하는 기능을 누르세요:",
            buttons=[
                ActionButton("🖥️ 서버 상태", "act:sys_stats"),
                ActionButton("🌐 웹 헬스체크", "act:web_ping"),
                ActionButton("🔐 SSL 점검", "act:ssl_check"),
                ActionButton("🤖 Gemini 비용", "act:gemini_usage"),
                ActionButton("📜 최근 로그", "act:bot_logs"),
                ActionButton("💾 DB 백업", "act:db_backup"),
                HOME_BTN,
            ],
        )

    if cb == "menu:life":
        return UnifiedReply(
            text="🌤️ [날씨 · 학습 · AI 유틸]\n원하는 기능을 누르세요:",
            buttons=[
                ActionButton("🌡️ 현재 날씨", "act:weather"),
                ActionButton("📚 오늘의 영어·태국어", "act:lang_quiz"),
                ActionButton("✍️ 이메일/DM 초안", "wiz:start:polish"),
                ActionButton("🥗 식단·운동 기록", "wiz:start:diet"),
                ActionButton("📈 주간 AI 인사이트", "act:insights"),
                ActionButton("💧 건강 루틴 설정", "act:health_routine"),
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

    # 3. Direct habit one-tap check-in menu
    if cb == "act:habit_menu":
        async with AsyncSessionLocal() as session:
            habits = (await session.execute(select(Habit))).scalars().all()
        buttons = [ActionButton(f"✅ {h.name} (🔥{h.streak}일)", f"act:habit_check:{h.name}") for h in habits[:8]]
        buttons.append(ActionButton("➕ 새 습관 등록/체크인", "wiz:start:habit_add"))
        buttons.append(HOME_BTN)
        return UnifiedReply(text="🔥 [습관 원탭 체크인]\n오늘 완료한 습관을 누르세요:", buttons=buttons)

    if cb.startswith("act:habit_check:"):
        habit_name = cb.split(":", 2)[2]
        p = registry.get("f24_habit_tracker_streak")
        if p:
            rep = await p.handle(
                UnifiedMessage(platform=msg.platform, user_id=msg.user_id, chat_id=msg.chat_id, text=f"/습관 {habit_name}")
            )
            rep.buttons = [ActionButton("🔥 습관 메뉴", "act:habit_menu"), HOME_BTN]
            return rep

    # 4. Direct plugin actions mapped from buttons
    action_map: dict[str, tuple[str, str, str]] = {
        "act:report_today": ("f06_periodic_expense_reports", "/리포트 오늘", "menu:finance"),
        "act:report_month": ("f06_periodic_expense_reports", "/리포트 month", "menu:finance"),
        "act:saving_tip": ("f07_fixed_vs_variable_feedback", "/절약분석", "menu:finance"),
        "act:sub_list": ("f05_subscription_d3_alert", "/구독", "menu:finance"),
        "act:budget_list": ("f04_category_budget_alerts", "/예산", "menu:finance"),
        "act:goal_list": ("f09_savings_goal_progress", "/저축", "menu:finance"),
        "act:export_csv": ("f10_expense_csv_excel_export", "/내보내기", "menu:finance"),
        "act:contact_list": ("f11_callkeeper_whitelist_blacklist", "/연락처", "menu:comm"),
        "act:reply_mode": ("f12_time_based_auto_reply_mode", "/응답모드", "menu:comm"),
        "act:briefing": ("f22_morning_briefing", "/브리핑", "menu:prod"),
        "act:todo_list": ("f29_todo_ai_prioritizer", "/할일", "menu:prod"),
        "act:cal_list": ("f21_calendar_nlp_sync", "/일정", "menu:prod"),
        "act:memo_list": ("f26_quick_memo_ai_tagging", "/메모", "menu:prod"),
        "act:dday_list": ("f30_dday_counter", "/디데이", "menu:prod"),
        "act:pomo": ("f25_pomodoro_focus_mode", "/집중 25", "menu:prod"),
        "act:sys_stats": ("f31_homeserver_system_stats", "/서버", "menu:monitor"),
        "act:web_ping": ("f33_website_api_healthcheck", "/헬스체크", "menu:monitor"),
        "act:ssl_check": ("f34_ssl_cert_expiry_alert", "/ssl", "menu:monitor"),
        "act:gemini_usage": ("f36_gemini_usage_cost_monitor", "/토큰", "menu:monitor"),
        "act:bot_logs": ("f37_bot_log_viewer", "/로그", "menu:monitor"),
        "act:db_backup": ("f38_scheduled_db_backup", "/백업", "menu:monitor"),
        "act:weather": ("f41_weather_umbrella_alert", "/날씨", "menu:life"),
        "act:lang_quiz": ("f43_daily_language_quiz", "/단어", "menu:life"),
        "act:insights": ("f49_weekly_monthly_ai_insights", "/인사이트", "menu:life"),
        "act:health_routine": ("f48_health_routine_reminders", "/건강루틴", "menu:life"),
        "act:status": ("f50_owner_lock_status_dashboard", "/status", "menu:home"),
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
