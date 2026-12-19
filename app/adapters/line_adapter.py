from __future__ import annotations

import logging
from typing import Optional

import httpx

from app.adapters.base import MessengerAdapter, UnifiedMessage, UnifiedReply, clean_plain_text
from app.config import get_settings

logger = logging.getLogger(__name__)


class LineAdapter(MessengerAdapter):
    platform = "line"

    def __init__(self) -> None:
        self.settings = get_settings()

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.line_channel_access_token}",
            "Content-Type": "application/json",
        }

    async def download_content(self, message_id: str) -> tuple[bytes, str]:
        url = f"https://api-data.line.me/v2/bot/message/{message_id}/content"
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(url, headers={"Authorization": self._headers["Authorization"]})
            resp.raise_for_status()
            return resp.content, resp.headers.get("content-type", "application/octet-stream")

    async def parse_event(self, event: dict) -> Optional[UnifiedMessage]:
        source = event.get("source", {})
        user_id = source.get("userId", "")
        chat_id = source.get("groupId") or source.get("roomId") or user_id
        reply_token = event.get("replyToken")
        ev_type = event.get("type")

        if ev_type == "postback":
            return UnifiedMessage(
                platform="line",
                user_id=user_id,
                chat_id=chat_id,
                callback_data=event.get("postback", {}).get("data", ""),
                reply_token=reply_token,
            )

        if ev_type != "message":
            return None

        message = event.get("message", {})
        msg_type = message.get("type")

        if msg_type == "text":
            return UnifiedMessage(
                platform="line",
                user_id=user_id,
                chat_id=chat_id,
                text=message.get("text", ""),
                reply_token=reply_token,
            )

        if msg_type in ("image", "audio", "file"):
            data, mime = await self.download_content(message["id"])
            media_kind = "document" if msg_type == "file" else msg_type
            return UnifiedMessage(
                platform="line",
                user_id=user_id,
                chat_id=chat_id,
                media_type=media_kind,
                media_bytes=data,
                mime_type=mime,
                reply_token=reply_token,
            )
        return None

    async def send_reply(
        self,
        chat_id: str,
        reply: UnifiedReply,
        *,
        reply_token: Optional[str] = None,
    ) -> None:
        if not self.settings.line_channel_access_token:
            return

        msg_obj: dict = {"type": "text", "text": clean_plain_text(reply.text)[:4900]}
        if reply.buttons:
            msg_obj["quickReply"] = {
                "items": [
                    {
                        "type": "action",
                        "action": {
                            "type": "postback",
                            "label": btn.label[:20],
                            "data": btn.callback_data,
                        },
                    }
                    for btn in reply.buttons[:13]
                ]
            }

        async with httpx.AsyncClient(timeout=15.0) as client:
            if reply_token:
                url = "https://api.line.me/v2/bot/message/reply"
                payload = {"replyToken": reply_token, "messages": [msg_obj]}
            else:
                url = "https://api.line.me/v2/bot/message/push"
                payload = {"to": chat_id, "messages": [msg_obj]}
            resp = await client.post(url, headers=self._headers, json=payload)
            if resp.status_code >= 400:
                logger.error("LINE API error %s: %s", resp.status_code, resp.text)
