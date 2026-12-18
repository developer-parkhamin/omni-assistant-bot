from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from app.adapters.base import UnifiedMessage
from app.config import get_settings
from app.database.models import CallKeeperEvent, Contact, Subscription
from app.database.session import AsyncSessionLocal
from app.plugins.base import registry
from app.plugins.monitoring import DbBackupPlugin, SslExpiryPlugin
from app.security import send_critical_telegram_alert

logger = logging.getLogger(__name__)
scheduler = AsyncIOScheduler()


async def job_morning_briefing() -> None:
    """Feature #22: Daily morning briefing."""
    p = registry.get("f22_morning_briefing")
    if not p or not p.enabled:
        return
    dummy = UnifiedMessage(platform="telegram", user_id="system", chat_id="system", text="/briefing")
    reply = await p.handle(dummy)
    await send_critical_telegram_alert("모닝 브리핑", reply.text)


async def job_subscription_d3_check() -> None:
    """Feature #5: Subscription billing D-3 reminder."""
    settings = get_settings()
    if not settings.is_plugin_enabled("f05_subscription_d3_alert"):
        return
    target_day = (date.today() + timedelta(days=3)).day
    async with AsyncSessionLocal() as session:
        subs = (
            await session.execute(
                select(Subscription).where(Subscription.active.is_(True), Subscription.billing_day == target_day)
            )
        ).scalars().all()
    if subs:
        lines = [f"• {s.name}: {s.amount:,.2f} {s.currency} (매월 {s.billing_day}일)" for s in subs]
        await send_critical_telegram_alert("구독 결제 D-3 알림", "\n".join(lines))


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
        await send_critical_telegram_alert("생일 D-1 알림", f"내일 생일: {names}\n`/초안 {names} 생일 축하 메시지`로 문구를 생성하세요.")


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

    mb_cfg = settings.get_plugin_cfg("f22_morning_briefing")
    scheduler.add_job(
        job_morning_briefing,
        "cron",
        hour=mb_cfg.get("hour", 7),
        minute=mb_cfg.get("minute", 30),
        timezone=tz,
        id="morning_briefing",
        replace_existing=True,
    )
    scheduler.add_job(job_subscription_d3_check, "cron", hour=9, minute=0, timezone=tz, id="sub_d3", replace_existing=True)
    scheduler.add_job(job_birthday_d1_check, "cron", hour=9, minute=5, timezone=tz, id="bday_d1", replace_existing=True)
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
