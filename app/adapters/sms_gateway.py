from __future__ import annotations

import logging

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

from app.config import get_settings

logger = logging.getLogger(__name__)


class SmsGatewayClient:
    """Outbound SMS bridge for Android Tasker / MacroDroid HTTP Server webhook."""

    def __init__(self) -> None:
        self.settings = get_settings()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=8), reraise=True)
    async def send_sms(self, phone: str, message: str) -> dict:
        if not self.settings.sms_gateway_url:
            logger.warning("SMS_GATEWAY_URL not configured; dry-run SMS to %s: %s", phone, message)
            return {"status": "dry_run", "phone": phone, "message": message}

        headers = {
            "Content-Type": "application/json",
            "X-SMS-Token": self.settings.sms_gateway_token,
        }
        payload = {"phone": phone, "message": message}
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(self.settings.sms_gateway_url, headers=headers, json=payload)
            resp.raise_for_status()
            return {"status": "sent", "phone": phone, "http_status": resp.status_code}


sms_gateway = SmsGatewayClient()
