from __future__ import annotations

from datetime import date, timedelta

import httpx
from sqlalchemy import func, select

from app.adapters.base import UnifiedMessage, UnifiedReply
from app.ai.gemini_client import gemini_service
from app.config import get_settings
from app.database.models import Habit, LedgerEntry, MemoBookmark, PriceAlert, TodoItem
from app.database.session import AsyncSessionLocal
from app.plugins.base import BasePlugin, PluginRegistry, registry


class WeatherUmbrellaPlugin(BasePlugin):
    plugin_id = "f41_weather_umbrella_alert"
    feature_number = 41
    category = "생활·학습·AI 유틸리티"
    title = "실시간 날씨 및 우산 필요 알림"
    commands = ("/weather", "/날씨")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        city = parts[1].strip() if len(parts) > 1 else get_settings().default_city
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get(f"https://wttr.in/{city}?format=j1")
                r.raise_for_status()
                cur = r.json()["current_condition"][0]
            temp = cur["temp_C"]
            desc = cur["weatherDesc"][0]["value"]
            precip = float(cur.get("precipMM", 0))
            umbrella = "☔ 비/눈 예보가 있으니 우산을 챙기세요!" if precip > 0 or "rain" in desc.lower() else "🌤️ 우산은 필요 없어 보입니다."
            return UnifiedReply(text=f"🌡️ [{city} 현재 날씨]\n• 기온: {temp}°C | 상태: {desc}\n• {umbrella}")
        except Exception as exc:  # noqa: BLE001
            return UnifiedReply(text=f"날씨 조회 실패: {exc}")


class PriceTargetAlertPlugin(BasePlugin):
    plugin_id = "f42_price_fx_target_alert"
    feature_number = 42
    category = "생활·학습·AI 유틸리티"
    title = "항공권/환율/관심 상품 목표가 도달 알림"
    commands = ("/alert", "/목표가")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split()
        async with AsyncSessionLocal() as session:
            if len(parts) >= 4 and parts[1] == "add":
                # /목표가 add USD/KRW 1350 below
                asset = parts[2].upper()
                target = float(parts[3])
                direction = parts[4] if len(parts) > 4 else "below"
                session.add(PriceAlert(asset_name=asset, target_value=target, direction=direction))
                await session.commit()
                return UnifiedReply(text=f"📈 목표가 알림 등록: {asset} {target:,.2f} ({direction})")
            rows = (await session.execute(select(PriceAlert).where(PriceAlert.active.is_(True)))).scalars().all()
            if not rows:
                return UnifiedReply(text="등록된 목표가 알림이 없습니다. 예: `/목표가 add THB/KRW 39.5 below`")
            lines = [f"• #{r.id} {r.asset_name} {r.direction} {r.target_value:,.2f}" for r in rows]
            return UnifiedReply(text="📈 [목표가 알림 목록]\n" + "\n".join(lines))


class DailyLanguageQuizPlugin(BasePlugin):
    plugin_id = "f43_daily_language_quiz"
    feature_number = 43
    category = "생활·학습·AI 유틸리티"
    title = "영어·태국어 오늘의 표현 및 미니 퀴즈"
    commands = ("/lang", "/단어")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        res = await gemini_service.generate_text(
            "실생활에서 유용한 오늘의 영어 표현 1개, 태국어 표현 1개(발음 표기 포함), 그리고 짧은 객관식 미니 퀴즈 1문제를 만들어주세요."
        )
        return UnifiedReply(text=f"📚 [오늘의 영어·태국어]\n{res}")


class WritingPolisherPlugin(BasePlugin):
    plugin_id = "f44_writing_polisher_drafts"
    feature_number = 44
    category = "생활·학습·AI 유틸리티"
    title = "문장 교정 및 상황별 이메일/DM 초안 작성"
    commands = ("/polish", "/초안")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        if len(parts) < 2:
            return UnifiedReply(text="사용법: `/초안 거래처에 일정 연기 정중하게 요청하는 이메일`")
        res = await gemini_service.generate_text(
            f"다음 요청에 맞춰 자연스럽고 격식에 맞는 이메일/DM 초안을 작성하세요:\n{parts[1]}"
        )
        return UnifiedReply(text=f"✍️ [문장 교정 & 초안]\n{res}")


class PdfDocQaPlugin(BasePlugin):
    plugin_id = "f45_pdf_doc_qa_summary"
    feature_number = 45
    category = "생활·학습·AI 유틸리티"
    title = "PDF/문서 파일 핵심 요약 및 Q&A"
    commands = ("/pdf",)

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        return UnifiedReply(text="📄 PDF 문서를 첨부해 보내시면(캡션에 질문 입력 가능) 핵심 요약 및 Q&A를 제공합니다.")


class ImageOcrTranslatePlugin(BasePlugin):
    plugin_id = "f46_image_ocr_translate"
    feature_number = 46
    category = "생활·학습·AI 유틸리티"
    title = "이미지 텍스트 추출(OCR) 및 번역"
    commands = ("/ocr",)

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        return UnifiedReply(text="🖼️ 캡션에 `/ocr`을 적어 이미지를 전송하면 텍스트 추출 후 한국어로 번역합니다.")


class DietWorkoutCaloriePlugin(BasePlugin):
    plugin_id = "f47_diet_workout_calorie_log"
    feature_number = 47
    category = "생활·학습·AI 유틸리티"
    title = "식단/운동 기록 및 칼로리 추정"
    commands = ("/diet", "/식단", "/운동")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        if len(parts) < 2:
            return UnifiedReply(text="사용법: `/식단 닭가슴살 샐러드, 아메리카노` 또는 `/운동 러닝 30분`")
        est = await gemini_service.generate_text(
            f"다음 식단/운동 기록의 대략적인 섭취 또는 소모 칼로리(kcal)와 짧은 건강 피드백을 3줄 이내로 답하세요:\n{parts[1]}"
        )
        async with AsyncSessionLocal() as session:
            session.add(MemoBookmark(kind="diet", content=f"{parts[1]} -> {est}", tags="#건강"))
            await session.commit()
        return UnifiedReply(text=f"🥗 [식단/운동 기록]\n{est}")


class HealthRoutinePlugin(BasePlugin):
    plugin_id = "f48_health_routine_reminders"
    feature_number = 48
    category = "생활·학습·AI 유틸리티"
    title = "물 마시기·스트레칭·카페인 컷오프 루틴 알림"
    commands = ("/health_routine", "/건강루틴")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        cfg = self.config
        return UnifiedReply(
            text=(
                f"💧 [건강 루틴 알림 설정]\n"
                f"• 물 마시기/스트레칭 주기: {cfg.get('water_interval_hours', 2)}시간마다\n"
                f"• 카페인 컷오프 알림: 매일 {cfg.get('caffeine_cutoff_hour', 15)}:00"
            )
        )


class WeeklyInsightsPlugin(BasePlugin):
    plugin_id = "f49_weekly_monthly_ai_insights"
    feature_number = 49
    category = "생활·학습·AI 유틸리티"
    title = "주간/월간 활동 데이터 종합 AI 인사이트"
    commands = ("/insights", "/인사이트")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        since = date.today() - timedelta(days=7)
        async with AsyncSessionLocal() as session:
            spend = (
                await session.execute(
                    select(func.coalesce(func.sum(LedgerEntry.amount_krw), 0.0)).where(
                        LedgerEntry.entry_type == "expense", LedgerEntry.occurred_on >= since
                    )
                )
            ).scalar_one()
            habits = (await session.execute(select(Habit))).scalars().all()
            open_todos = (
                await session.execute(select(func.count(TodoItem.id)).where(TodoItem.done.is_(False)))
            ).scalar_one()
        habit_str = ", ".join(f"{h.name}({h.streak}일)" for h in habits) or "없음"
        res = await gemini_service.generate_text(
            f"최근 7일 요약 데이터 -> 총 지출: {spend:,.0f}원, 습관 연속일: {habit_str}, 미완료 할 일: {open_todos}개. "
            f"이 데이터를 바탕으로 다음 주 실행 인사이트 3가지를 작성하세요."
        )
        return UnifiedReply(text=f"📈 [주간 종합 AI 인사이트]\n{res}")


class OwnerDashboardPlugin(BasePlugin):
    plugin_id = "f50_owner_lock_status_dashboard"
    feature_number = 50
    category = "생활·학습·AI 유틸리티"
    title = "관리자 전용 잠금 및 전체 봇 상태 대시보드"
    commands = ("/status", "/대시보드", "/help", "/메뉴")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        all_p = registry.all_plugins()
        enabled_cnt = sum(1 for p in all_p if p.enabled)
        settings = get_settings()
        lines = [
            f"🤖 [Omni Assistant Bot 대시보드]",
            f"• 환경: {settings.app_env} | 모델: `{settings.gemini_model_fast}`",
            f"• 활성 플러그인: {enabled_cnt} / {len(all_p)}개",
            f"• 타임존: {settings.default_timezone} / {settings.secondary_timezone}",
            "",
            "📌 주요 명령어:",
            "• 가계부: 자연어 입력 (예: `어제 세븐일레븐 커피 65바트 카드`) | `/리포트` `/예산` `/구독` `/정산` `/저축` `/내보내기`",
            "• 콜키퍼: 캡처 이미지 전송 | `/연락처` `/스팸` `/연락기록` `/팔로업` `/번역` `/요약`",
            "• 비서: `/일정` `/브리핑` `/회고` `/습관` `/집중` `/메모` `/링크` `/유튜브` `/할일` `/디데이`",
            "• 모니터링: `/서버` `/docker` `/헬스체크` `/ssl` `/토큰` `/로그` `/백업` `/wol`",
            "• 생활/AI: `/날씨` `/목표가` `/단어` `/초안` `/식단` `/인사이트` `/status`",
        ]
        return UnifiedReply(text="\n".join(lines))


def register_lifestyle_plugins(reg: PluginRegistry) -> None:
    for cls in (
        WeatherUmbrellaPlugin,
        PriceTargetAlertPlugin,
        DailyLanguageQuizPlugin,
        WritingPolisherPlugin,
        PdfDocQaPlugin,
        ImageOcrTranslatePlugin,
        DietWorkoutCaloriePlugin,
        HealthRoutinePlugin,
        WeeklyInsightsPlugin,
        OwnerDashboardPlugin,
    ):
        reg.register(cls())
