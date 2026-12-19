from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.adapters.kakao_adapter import KakaoAdapter
from app.adapters.line_adapter import LineAdapter
from app.adapters.telegram_adapter import TelegramAdapter
from app.config import get_settings
from app.core.router import route_message
from app.core.scheduler import start_scheduler, stop_scheduler
from app.database.session import init_db
from app.plugins.base import register_all_plugins, registry
from app.security import (
    send_critical_telegram_alert,
    verify_github_signature,
    verify_kakao_secret,
    verify_line_signature,
)


def _setup_logging() -> None:
    settings = get_settings()
    log_path = Path(settings.log_file_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8"),
        ],
    )


_setup_logging()
logger = logging.getLogger(__name__)

telegram_adapter = TelegramAdapter(message_handler=route_message)
line_adapter = LineAdapter()
kakao_adapter = KakaoAdapter()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    register_all_plugins()
    logger.info("Registered %d modular plugins.", len(registry.all_plugins()))
    start_scheduler()
    await telegram_adapter.start()
    yield
    await telegram_adapter.stop()
    stop_scheduler()


app = FastAPI(
    title="Omni Assistant Bot (Telegram · LINE · KakaoTalk)",
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("Global unhandled exception on %s: %s", request.url.path, exc)
    await send_critical_telegram_alert("FastAPI 전역 예외", f"path={request.url.path}\n{exc}")
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@app.get("/")
async def root():
    return {"service": "omni-assistant-bot", "status": "ok", "health": "/health"}


@app.get("/health")
async def healthcheck():
    return {
        "status": "ok",
        "plugins_loaded": len(registry.all_plugins()),
        "plugins_enabled": len(registry.enabled_plugins()),
    }


@app.post("/webhook/telegram")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    settings = get_settings()
    if x_telegram_bot_api_secret_token != settings.webhook_secret_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Telegram secret token")
    payload = await request.json()
    # Process asynchronously so Telegram receives 200 OK immediately without timeout/retries
    asyncio.create_task(telegram_adapter.process_webhook_update(payload))
    return {"ok": True}


@app.post("/webhook/line")
async def line_webhook(
    request: Request,
    x_line_signature: str | None = Header(default=None),
):
    body = await request.body()
    if not verify_line_signature(body, x_line_signature):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid LINE signature")
    data = await request.json()
    for event in data.get("events", []):
        msg = await line_adapter.parse_event(event)
        if msg:
            reply = await route_message(msg)
            await line_adapter.send_reply(msg.chat_id, reply, reply_token=msg.reply_token)
    return {"ok": True}


@app.post("/webhook/kakao", dependencies=[Depends(verify_kakao_secret)])
async def kakao_skill_webhook(request: Request):
    payload = await request.json()
    msg = kakao_adapter.parse_skill_request(payload)
    reply = await route_message(msg)
    return kakao_adapter.format_skill_response(reply)


@app.post("/webhook/deploy")
async def deploy_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None),
    x_webhook_secret: str | None = Header(default=None),
):
    """Feature #35: GitHub / Vercel deployment webhook notifications."""
    body = await request.body()
    settings = get_settings()
    valid_gh = verify_github_signature(body, x_hub_signature_256)
    valid_secret = x_webhook_secret == settings.webhook_secret_token
    if not (valid_gh or valid_secret):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid deploy webhook auth")
    data = await request.json()
    summary = f"Repo/Project: {data.get('repository', {}).get('full_name') or data.get('name', 'unknown')}\nEvent: {data.get('action') or data.get('type', 'deploy')}"
    await send_critical_telegram_alert("배포 웹훅 알림", summary)
    return {"ok": True}
