from __future__ import annotations

import logging
from typing import Optional

import httpx

from app.adapters.base import MessengerAdapter, UnifiedMessage, UnifiedReply
from app.config import get_settings

logger = logging.getLogger(__name__)


class KakaoAdapter(MessengerAdapter):
    """KakaoTalk OpenBuilder Skill Server v2.0 + Outbound Notify Gateway Adapter."""

    platform = "kakao"

    def __init__(self) -> None:
        self.settings = get_settings()

    def parse_skill_request(self, payload: dict) -> UnifiedMessage:
        user_req = payload.get("userRequest", {})
        user = user_req.get("user", {})
        user_id = user.get("id", "unknown")
        utterance = user_req.get("utterance", "").strip()
        callback_data = None
        if utterance.startswith("cb:"):
            callback_data = utterance[3:]
            utterance = ""
        return UnifiedMessage(
            platform="kakao",
            user_id=user_id,
            chat_id=user_id,
            text=utterance,
            callback_data=callback_data,
            metadata={"block": user_req.get("block", {})},
        )

    def format_skill_response(self, reply: UnifiedReply) -> dict:
        """Build KakaoTalk OpenBuilder v2.0 JSON response."""
        quick_replies = [
            {
                "label": btn.label[:14],
                "action": "message",
                "messageText": f"cb:{btn.callback_data}",
            }
            for btn in reply.buttons[:10]
        ]
        body: dict = {
            "version": "2.0",
            "template": {
                "outputs": [{"simpleText": {"text": reply.text[:1000]}}],
            },
        }
        if quick_replies:
            body["template"]["quickReplies"] = quick_replies
        return body

    async def send_reply(
        self,
        chat_id: str,
        reply: UnifiedReply,
        *,
        reply_token: Optional[str] = None,
    ) -> None:
        """Outbound push via configured Kakao Alimtalk / Biz / Relay webhook."""
        if not self.settings.kakao_notify_webhook_url:
            logger.info("Kakao outbound webhook not configured; skipping push to %s", chat_id)
            return
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(
                self.settings.kakao_notify_webhook_url,
                json={"user_id": chat_id, "text": reply.text},
            )
