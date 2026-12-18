from __future__ import annotations

import base64
import hashlib
import hmac
import logging

import httpx
from fastapi import Header, HTTPException, Request, status

from app.config import get_settings

logger = logging.getLogger(__name__)


def is_owner(platform: str, user_id: str) -> bool:
    """Enforce OWNER_ID whitelist per platform. Denies by default if configured."""
    settings = get_settings()
    allowed = settings.owner_set(platform)
    if not allowed:
        # Fail-closed in production; allow local dev only when explicitly set
        return settings.app_env == "development"
    return str(user_id) in allowed


def verify_webhook_secret(
    x_webhook_secret: str | None = Header(default=None, alias="X-Webhook-Secret"),
) -> None:
    settings = get_settings()
    if not x_webhook_secret or not hmac.compare_digest(
        x_webhook_secret, settings.webhook_secret_token
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook secret token",
        )


def verify_sms_webhook_secret(
    x_sms_secret: str | None = Header(default=None, alias="X-SMS-Secret"),
) -> None:
    settings = get_settings()
    if not x_sms_secret or not hmac.compare_digest(
        x_sms_secret, settings.sms_webhook_secret
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid SMS webhook secret",
        )


def verify_line_signature(body: bytes, signature: str | None) -> bool:
    settings = get_settings()
    if not settings.line_channel_secret or not signature:
        return False
    digest = hmac.new(
        settings.line_channel_secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(expected, signature)


def verify_github_signature(body: bytes, signature_256: str | None) -> bool:
    settings = get_settings()
    if not settings.github_webhook_secret or not signature_256:
        return False
    expected = (
        "sha256="
        + hmac.new(
            settings.github_webhook_secret.encode("utf-8"),
            body,
            hashlib.sha256,
        ).hexdigest()
    )
    return hmac.compare_digest(expected, signature_256)


async def verify_kakao_secret(request: Request) -> None:
    settings = get_settings()
    if not settings.kakao_skill_secret:
        return
    token = request.headers.get("X-Kakao-Secret") or request.query_params.get("secret")
    if not token or not hmac.compare_digest(token, settings.kakao_skill_secret):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Kakao skill secret",
        )


async def send_critical_telegram_alert(title: str, detail: str) -> None:
    """Send critical runtime errors or urgent keyword alerts straight to owner's Telegram."""
    settings = get_settings()
    if not settings.telegram_bot_token or not settings.telegram_alert_chat_id:
        logger.error("[ALERT-NO-TG] %s: %s", title, detail)
        return
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    payload = {
        "chat_id": settings.telegram_alert_chat_id,
        "text": f"🚨 [{title}]\n{detail[:3500]}",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(url, json=payload)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to send critical Telegram alert: %s", exc)
