from __future__ import annotations

import asyncio
import calendar
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import func, select

from app.adapters.base import UnifiedMessage
from app.ai.gemini_client import gemini_service
from app.config import get_settings
from app.core.ledger import convert_to_krw
from app.database.models import CallKeeperEvent, Contact, FlightWatch, LedgerEntry, Subscription, TrialCoupon
from app.database.session import AsyncSessionLocal
from app.plugins.base import registry
from app.plugins.monitoring import DbBackupPlugin, SslExpiryPlugin
from app.security import send_critical_telegram_alert

logger = logging.getLogger(__name__)
scheduler = AsyncIOScheduler()


def _effective_billing_date(year: int, month: int, billing_day: int, skip_weekends: bool) -> date:
    """Compute actual billing date in (year, month), shifting Sat/Sun to Monday if skip_weekends=True."""
    last_day = calendar.monthrange(year, month)[1]
    d = date(year, month, min(billing_day, last_day))
    if skip_weekends:
        while d.weekday() >= 5:  # 5=Sat, 6=Sun
            d += timedelta(days=1)
    return d


async def job_morning_briefing() -> None:
    """Feature #22 + Morning FX Report: Daily 08:00 KST briefing with live FX rates, schedule & todos."""
    p = registry.get("f22_morning_briefing")
    if not p or not p.enabled:
        return
    dummy = UnifiedMessage(platform="telegram", user_id="system", chat_id="system", text="/briefing")
    reply = await p.handle(dummy)

    # Append live morning FX rates (USD, THB, JPY -> KRW)
    usd = await convert_to_krw(1.0, "USD")
    thb = await convert_to_krw(1.0, "THB")
    jpy = await convert_to_krw(100.0, "JPY")
    fx_block = (
        f"\n\n💱 [오늘의 아침 환율]\n"
        f"• 🇺🇸 1 USD = {usd:,.1f}원\n"
        f"• 🇹🇭 1 THB = {thb:,.2f}원\n"
        f"• 🇯🇵 100 JPY = {jpy:,.1f}원"
    )
    await send_critical_telegram_alert("박하민 AI 비서 모닝 리포트", reply.text + fx_block)


async def job_daily_expense_report() -> None:
    """Daily 22:00 KST spending summary report."""
    today = date.today()
    month_start = today.replace(day=1)
    async with AsyncSessionLocal() as session:
        today_sum = (
            await session.execute(
                select(func.coalesce(func.sum(LedgerEntry.amount_krw), 0.0)).where(
                    LedgerEntry.entry_type == "expense", LedgerEntry.occurred_on == today
                )
            )
        ).scalar_one()
        month_sum = (
            await session.execute(
                select(func.coalesce(func.sum(LedgerEntry.amount_krw), 0.0)).where(
                    LedgerEntry.entry_type == "expense", LedgerEntry.occurred_on >= month_start
                )
            )
        ).scalar_one()
    await send_critical_telegram_alert(
        "박하민 AI 비서 일일 지출 리포트",
        f"📅 {today} 마감 요약\n• 오늘 총 지출: {today_sum:,.0f}원\n• 이번 달 누적 지출: {month_sum:,.0f}원",
    )


async def job_subscription_alerts() -> None:
    """Subscription D-Day (with business-day skip support) & D-3 reminder."""
    settings = get_settings()
    if not settings.is_plugin_enabled("f05_subscription_d3_alert"):
        return
    tz = ZoneInfo(settings.default_timezone)
    today = datetime.now(tz).date()
    in_3_days = today + timedelta(days=3)

    async with AsyncSessionLocal() as session:
        subs = (await session.execute(select(Subscription).where(Subscription.active.is_(True)))).scalars().all()

    due_today: list[str] = []
    due_d3: list[str] = []

    for s in subs:
        # Check current month (and previous month in case a weekend shift spilled into the 1st/2nd)
        candidates = [_effective_billing_date(today.year, today.month, s.billing_day, s.skip_weekends)]
        prev_month_day = today.replace(day=1) - timedelta(days=1)
        candidates.append(_effective_billing_date(prev_month_day.year, prev_month_day.month, s.billing_day, s.skip_weekends))
        next_month_day = (today.replace(day=28) + timedelta(days=4))
        candidates.append(_effective_billing_date(next_month_day.year, next_month_day.month, s.billing_day, s.skip_weekends))

        biz_tag = " [영업일 적용]" if s.skip_weekends else ""
        label = f"• {s.name}: {s.amount:,.2f} {s.currency} (매월 {s.billing_day}일{biz_tag})"
        if today in candidates:
            due_today.append(label)
        elif in_3_days in candidates:
            due_d3.append(label)

    if due_today:
        await send_critical_telegram_alert("오늘 구독 결제일 알림 (D-Day)", "\n".join(due_today))
    if due_d3:
        await send_critical_telegram_alert("구독 결제 예정 알림 (D-3)", "\n".join(due_d3))


async def job_trial_coupon_expiry_check() -> None:
    """Daily 09:00 KST alert for expiring free trials (D-3, D-1, D-Day) & gifticons/coupons (D-7, D-3, D-1, D-Day)."""
    tz = ZoneInfo(get_settings().default_timezone)
    today = datetime.now(tz).date()
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(select(TrialCoupon).where(TrialCoupon.used.is_(False)))).scalars().all()

    alerts: list[str] = []
    for r in rows:
        diff = (r.expires_on - today).days
        if r.kind == "trial" and diff in (3, 1, 0):
            when = "오늘 유료 결제 전환!" if diff == 0 else f"D-{diff} (곧 유료 전환)"
            alerts.append(f"⏳ [무료체험 해지 주의] {r.title} — {when} ({r.expires_on})")
        elif r.kind == "coupon" and diff in (7, 3, 1, 0):
            when = "오늘 만료!" if diff == 0 else f"D-{diff}"
            alerts.append(f"🎟️ [쿠폰 만료 임박] {r.title} — {when} ({r.expires_on})")

    if alerts:
        await send_critical_telegram_alert("박하민 AI 비서 만료/해지 알림", "\n".join(alerts))


async def job_flight_watch_hourly() -> None:
    """Check FlightWatch items scheduled for the current KST hour and send live flight price report."""
    tz = ZoneInfo(get_settings().default_timezone)
    current_hour = datetime.now(tz).hour
    async with AsyncSessionLocal() as session:
        watches = (
            await session.execute(
                select(FlightWatch).where(FlightWatch.active.is_(True), FlightWatch.notify_hour == current_hour)
            )
        ).scalars().all()

    for fw in watches:
        try:
            report = await gemini_service.generate_with_search(
                f"'{fw.route}' 노선, 출발일 '{fw.travel_date}' 기준 현재 최저가 항공권 가격대(원화 KRW), "
                f"주요 항공사, 목표가({fw.target_price_krw:,.0f}원) 대비 구매 추천 여부를 4줄 이내로 한국어로 정리하세요."
            )
            await send_critical_telegram_alert(f"✈️ 항공편 가격 리포트 ({fw.route} / {fw.travel_date})", report)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Flight watch failed for #%s: %s", fw.id, exc)


async def job_callkeeper_escalation() -> None:
    """Feature #20: Escalate unacknowledged missed calls after configured minutes."""
    settings = get_settings()
    if not settings.is_plugin_enabled("f20_missed_call_escalation"):
        return
    mins = settings.get_plugin_cfg("f20_missed_call_escalation").get("escalate_after_minutes", 30)
    cutoff = datetime.utcnow() - timedelta(minutes=mins)
    async with AsyncSessionLocal() as session:
        pending = (
            await session.execute(
                select(CallKeeperEvent).where(
                    CallKeeperEvent.status == "pending",
                    CallKeeperEvent.escalated.is_(False),
                    CallKeeperEvent.created_at <= cutoff,
                )
            )
        ).scalars().all()
        for ev in pending:
            ev.escalated = True
            await send_critical_telegram_alert(
                f"부재중 미확인 재알림 #{ev.id}",
                f"발신자: {ev.caller_name or '미상'} ({ev.caller_phone or '-'})\n{mins}분 이상 미처리 상태입니다.",
            )
        await session.commit()


async def job_birthday_d1_check() -> None:
    """Feature #16: Birthday D-1 reminder."""
    settings = get_settings()
    if not settings.is_plugin_enabled("f16_birthday_anniversary_alert"):
        return
    tomorrow = date.today() + timedelta(days=1)
    async with AsyncSessionLocal() as session:
        contacts = (await session.execute(select(Contact).where(Contact.birthday.is_not(None)))).scalars().all()
    matches = [c for c in contacts if c.birthday and c.birthday.month == tomorrow.month and c.birthday.day == tomorrow.day]
    if matches:
        names = ", ".join(c.name for c in matches)
        await send_critical_telegram_alert("생일 D-1 알림", f"내일 생일: {names}\n메뉴에서 축하 문구를 생성하세요.")


async def job_website_healthcheck() -> None:
    """Feature #33: Periodic website/API 200 OK monitor."""
    settings = get_settings()
    if not settings.is_plugin_enabled("f33_website_api_healthcheck"):
        return
    urls = settings.parsed_monitor_urls()
    if not urls:
        return
    async with httpx.AsyncClient(timeout=8.0) as client:
        for url in urls:
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    await send_critical_telegram_alert("웹/API 장애 감지", f"{url} -> HTTP {resp.status_code}")
            except Exception as exc:  # noqa: BLE001
                await send_critical_telegram_alert("웹/API 연결 실패", f"{url} -> {exc}")


async def job_ssl_expiry_check() -> None:
    """Feature #34: SSL certificate D-14 expiry check."""
    settings = get_settings()
    if not settings.is_plugin_enabled("f34_ssl_cert_expiry_alert"):
        return
    for domain in settings.parsed_ssl_domains():
        try:
            days = await asyncio.to_thread(SslExpiryPlugin.check_domain_days, domain)
            if days <= 14:
                await send_critical_telegram_alert("SSL 인증서 만료 임박", f"{domain}: {days}일 남음")
        except Exception as exc:  # noqa: BLE001
            logger.warning("SSL check failed for %s: %s", domain, exc)


async def job_db_backup() -> None:
    """Feature #38: Scheduled nightly DB zip backup."""
    if not get_settings().is_plugin_enabled("f38_scheduled_db_backup"):
        return
    try:
        zip_path = await asyncio.to_thread(DbBackupPlugin.run_backup)
        logger.info("Scheduled DB backup created: %s", zip_path)
    except Exception as exc:  # noqa: BLE001
        await send_critical_telegram_alert("DB 백업 실패", str(exc))


def start_scheduler() -> None:
    settings = get_settings()
    tz = ZoneInfo(settings.default_timezone)

    scheduler.add_job(job_morning_briefing, "cron", hour=8, minute=0, timezone=tz, id="morning_briefing", replace_existing=True)
    scheduler.add_job(job_subscription_alerts, "cron", hour=9, minute=0, timezone=tz, id="sub_alerts", replace_existing=True)
    scheduler.add_job(job_trial_coupon_expiry_check, "cron", hour=9, minute=1, timezone=tz, id="trial_coupon_alerts", replace_existing=True)
    scheduler.add_job(job_birthday_d1_check, "cron", hour=9, minute=5, timezone=tz, id="bday_d1", replace_existing=True)
    scheduler.add_job(job_daily_expense_report, "cron", hour=22, minute=0, timezone=tz, id="daily_expense", replace_existing=True)
    scheduler.add_job(job_flight_watch_hourly, "cron", minute=0, timezone=tz, id="flight_hourly", replace_existing=True)
    scheduler.add_job(job_callkeeper_escalation, "interval", minutes=5, id="ck_escalation", replace_existing=True)
    scheduler.add_job(
        job_website_healthcheck,
        "interval",
        minutes=settings.get_plugin_cfg("f33_website_api_healthcheck").get("interval_minutes", 5),
        id="web_health",
        replace_existing=True,
    )
    scheduler.add_job(job_ssl_expiry_check, "cron", hour=10, minute=0, timezone=tz, id="ssl_check", replace_existing=True)
    scheduler.add_job(job_db_backup, "cron", hour=3, minute=0, timezone=tz, id="db_backup", replace_existing=True)

    scheduler.start()
    logger.info("APScheduler started (timezone=%s)", settings.default_timezone)


def stop_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
