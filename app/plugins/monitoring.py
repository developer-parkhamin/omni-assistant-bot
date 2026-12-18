from __future__ import annotations

import asyncio
import shutil
import socket
import ssl
from datetime import date, datetime
from pathlib import Path

import httpx
import psutil
from sqlalchemy import func, select
from wakeonlan import send_magic_packet

from app.adapters.base import UnifiedMessage, UnifiedReply
from app.config import get_settings
from app.database.models import GeminiApiUsage
from app.database.session import AsyncSessionLocal
from app.plugins.base import BasePlugin, PluginRegistry


class HomeServerStatsPlugin(BasePlugin):
    plugin_id = "f31_homeserver_system_stats"
    feature_number = 31
    category = "서버·개발·자동화 모니터링"
    title = "홈서버 CPU·RAM·디스크·온도 상태 조회"
    commands = ("/sys", "/서버")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        cpu = psutil.cpu_percent(interval=0.4)
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage("/")
        temp_text = "N/A"
        if hasattr(psutil, "sensors_temperatures"):
            temps = psutil.sensors_temperatures() or {}
            for entries in temps.values():
                if entries:
                    temp_text = f"{entries[0].current:.1f}°C"
                    break
        return UnifiedReply(
            text=(
                f"🖥️ [홈서버 시스템 상태]\n"
                f"• CPU: {cpu:.1f}%\n"
                f"• RAM: {mem.percent:.1f}% ({mem.used / 1e9:.1f} / {mem.total / 1e9:.1f} GB)\n"
                f"• Disk: {disk.percent:.1f}% ({disk.free / 1e9:.1f} GB 여유)\n"
                f"• 온도: {temp_text}"
            )
        )


class DockerMonitorPlugin(BasePlugin):
    plugin_id = "f32_docker_container_monitor"
    feature_number = 32
    category = "서버·개발·자동화 모니터링"
    title = "Docker 컨테이너 상태 체크 및 재시작"
    commands = ("/docker",)

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        try:
            import docker

            client = docker.from_env()
            parts = msg.text.split()
            if len(parts) >= 3 and parts[1] == "restart":
                c = client.containers.get(parts[2])
                c.restart()
                return UnifiedReply(text=f"🔄 컨테이너 재시작 완료: {c.name}")
            containers = client.containers.list(all=True)
            lines = [f"• {c.name}: {c.status}" for c in containers]
            return UnifiedReply(text="🐳 [Docker 컨테이너 상태]\n" + ("\n".join(lines) or "없음"))
        except Exception as exc:  # noqa: BLE001
            return UnifiedReply(text=f"⚠️ Docker 소켓 접근 불가: {exc}")


class WebsiteHealthcheckPlugin(BasePlugin):
    plugin_id = "f33_website_api_healthcheck"
    feature_number = 33
    category = "서버·개발·자동화 모니터링"
    title = "웹사이트/API 200 OK 헬스체크"
    commands = ("/ping", "/헬스체크")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        urls = get_settings().parsed_monitor_urls()
        parts = msg.text.split()
        if len(parts) >= 2:
            urls = [parts[1]]
        if not urls:
            return UnifiedReply(text="모니터링 URL이 없습니다. `.env`의 `MONITOR_URLS`를 설정하거나 `/ping https://...` 실행")
        results = []
        async with httpx.AsyncClient(timeout=8.0) as client:
            for u in urls:
                try:
                    r = await client.get(u)
                    icon = "🟢" if r.status_code == 200 else "🔴"
                    results.append(f"{icon} {u} -> HTTP {r.status_code}")
                except Exception as exc:  # noqa: BLE001
                    results.append(f"🔴 {u} -> ERROR ({exc})")
        return UnifiedReply(text="🌐 [웹/API 헬스체크]\n" + "\n".join(results))


class SslExpiryPlugin(BasePlugin):
    plugin_id = "f34_ssl_cert_expiry_alert"
    feature_number = 34
    category = "서버·개발·자동화 모니터링"
    title = "SSL 인증서 만료 D-14 점검"
    commands = ("/ssl",)

    @staticmethod
    def check_domain_days(domain: str) -> int:
        ctx = ssl.create_default_context()
        with socket.create_connection((domain, 443), timeout=5) as sock:
            with ctx.wrap_socket(sock, server_hostname=domain) as ssock:
                cert = ssock.getpeercert()
        not_after = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z")
        return (not_after - datetime.utcnow()).days

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        domains = get_settings().parsed_ssl_domains()
        parts = msg.text.split()
        if len(parts) >= 2:
            domains = [parts[1]]
        if not domains:
            return UnifiedReply(text="사용법: `/ssl yourdomain.com`")
        lines = []
        for d in domains:
            try:
                days = await asyncio.to_thread(self.check_domain_days, d)
                icon = "⚠️" if days <= 14 else "🔒"
                lines.append(f"{icon} {d}: 만료까지 {days}일 남음")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"🔴 {d}: 확인 실패 ({exc})")
        return UnifiedReply(text="🔐 [SSL 인증서 점검]\n" + "\n".join(lines))


class DeployWebhookPlugin(BasePlugin):
    plugin_id = "f35_github_vercel_deploy_webhook"
    feature_number = 35
    category = "서버·개발·자동화 모니터링"
    title = "GitHub/Vercel 배포 웹훅 알림"
    commands = ("/deploy_info",)

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        base = get_settings().base_url.rstrip("/")
        return UnifiedReply(text=f"🚀 GitHub/Vercel Webhook URL:\n`{base}/webhook/deploy` (Header: `X-Hub-Signature-256` 또는 `X-Webhook-Secret`)")


class GeminiUsageMonitorPlugin(BasePlugin):
    plugin_id = "f36_gemini_usage_cost_monitor"
    feature_number = 36
    category = "서버·개발·자동화 모니터링"
    title = "Gemini API 일일 호출량 및 예상 토큰 비용"
    commands = ("/usage", "/토큰")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        today_start = datetime.combine(date.today(), datetime.min.time())
        async with AsyncSessionLocal() as session:
            row = (
                await session.execute(
                    select(
                        func.count(GeminiApiUsage.id),
                        func.coalesce(func.sum(GeminiApiUsage.input_tokens), 0),
                        func.coalesce(func.sum(GeminiApiUsage.output_tokens), 0),
                        func.coalesce(func.sum(GeminiApiUsage.estimated_cost_usd), 0.0),
                    ).where(GeminiApiUsage.created_at >= today_start)
                )
            ).one()
        calls, in_t, out_t, cost = row
        return UnifiedReply(
            text=(
                f"🤖 [오늘 Gemini API 사용량]\n"
                f"• 호출 수: {calls}회\n"
                f"• 입력/출력 토큰: {in_t:,} / {out_t:,}\n"
                f"• 예상 비용: ${cost:.5f} USD"
            )
        )


class BotLogViewerPlugin(BasePlugin):
    plugin_id = "f37_bot_log_viewer"
    feature_number = 37
    category = "서버·개발·자동화 모니터링"
    title = "봇 자체 최근 로그 50줄 확인"
    commands = ("/logs", "/로그")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        log_path = Path(get_settings().log_file_path)
        if not log_path.exists():
            return UnifiedReply(text="로그 파일이 아직 생성되지 않았습니다.")
        n = self.config.get("default_lines", 50)
        lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()[-n:]
        return UnifiedReply(text="📜 [최근 봇 로그]\n" + "\n".join(lines)[-3800:])


class DbBackupPlugin(BasePlugin):
    plugin_id = "f38_scheduled_db_backup"
    feature_number = 38
    category = "서버·개발·자동화 모니터링"
    title = "정기 DB 압축 백업"
    commands = ("/backup", "/백업")

    @staticmethod
    def run_backup() -> Path:
        settings = get_settings()
        target_dir = Path(settings.backup_target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        archive_base = target_dir / f"omni_backup_{stamp}"
        src = Path("data")
        zip_path = Path(shutil.make_archive(str(archive_base), "zip", root_dir=src, base_dir="."))
        return zip_path

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        zip_path = await asyncio.to_thread(self.run_backup)
        return UnifiedReply(text=f"💾 DB 백업 완료: `{zip_path.name}`", file_path=str(zip_path))


class WakeOnLanPlugin(BasePlugin):
    plugin_id = "f39_wake_on_lan"
    feature_number = 39
    category = "서버·개발·자동화 모니터링"
    title = "원격 PC Wake-on-LAN(WOL) 신호 전송"
    commands = ("/wol",)

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        devices = get_settings().parsed_wol_devices()
        parts = msg.text.split()
        if len(parts) < 2:
            return UnifiedReply(text=f"등록된 WOL 기기: {list(devices.keys())}\n사용법: `/wol main-pc`")
        mac = devices.get(parts[1]) or parts[1]
        send_magic_packet(mac)
        return UnifiedReply(text=f"⚡ WOL 매직 패킷 전송 완료: {parts[1]} ({mac})")


class UrgentKeywordRouterPlugin(BasePlugin):
    plugin_id = "f40_urgent_keyword_alert_router"
    feature_number = 40
    category = "서버·개발·자동화 모니터링"
    title = "특정 키워드 감지 시 긴급 알림 우회 발송"
    commands = ("/urgent_keywords",)

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        kws = self.config.get("keywords", [])
        return UnifiedReply(text=f"🚨 감시 중인 긴급 키워드: {', '.join(kws)}")


def register_monitoring_plugins(reg: PluginRegistry) -> None:
    for cls in (
        HomeServerStatsPlugin,
        DockerMonitorPlugin,
        WebsiteHealthcheckPlugin,
        SslExpiryPlugin,
        DeployWebhookPlugin,
        GeminiUsageMonitorPlugin,
        BotLogViewerPlugin,
        DbBackupPlugin,
        WakeOnLanPlugin,
        UrgentKeywordRouterPlugin,
    ):
        reg.register(cls())
