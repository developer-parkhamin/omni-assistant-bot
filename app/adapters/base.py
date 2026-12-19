from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Literal, Optional


def clean_plain_text(text: str) -> str:
    """Remove raw markdown symbols like **, __, ### so Telegram/LINE text looks clean."""
    if not text:
        return ""
    cleaned = text.replace("**", "").replace("__", "")
    cleaned = re.sub(r"^#{1,6}\s+", "", cleaned, flags=re.MULTILINE)
    return cleaned.strip()


@dataclass
class ActionButton:
    label: str
    callback_data: str


@dataclass
class UnifiedMessage:
    """Platform-agnostic incoming message from Telegram, LINE, or KakaoTalk."""

    platform: Literal["telegram", "line", "kakao"]
    user_id: str
    chat_id: str
    text: str = ""
    media_type: Optional[Literal["image", "audio", "document"]] = None
    media_bytes: Optional[bytes] = None
    mime_type: Optional[str] = None
    callback_data: Optional[str] = None
    reply_token: Optional[str] = None  # LINE replyToken
    metadata: dict = field(default_factory=dict)


@dataclass
class UnifiedReply:
    """Platform-agnostic outgoing response with optional interactive buttons, photo, or file."""

    text: str
    buttons: list[ActionButton] = field(default_factory=list)
    file_path: Optional[str] = None
    photo_path: Optional[str] = None
    audio_path: Optional[str] = None
    coupon_timer_id: Optional[int] = None
    coupon_timer_title: Optional[str] = None


class MessengerAdapter(ABC):
    platform: str

    @abstractmethod
    async def send_reply(
        self,
        chat_id: str,
        reply: UnifiedReply,
        *,
        reply_token: Optional[str] = None,
    ) -> None:
        """Send a response to the user on this platform."""
