from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


async def sync_event_to_google_calendar(
    title: str,
    start_at: datetime,
    duration_minutes: int = 60,
    description: str = "",
) -> bool:
    """Create a Google Calendar event via Google Apps Script Web App URL (zero OAuth setup)."""
    settings = get_settings()
    url = (settings.google_calendar_webhook_url or settings.google_sheets_webhook_url or "").strip()
    if not url:
        return False
    end_at = start_at + timedelta(minutes=max(15, duration_minutes))
    payload = {
        "action": "calendar_create",
        "title": title,
        "start_iso": start_at.isoformat(),
        "end_iso": end_at.isoformat(),
        "description": description or "박하민 AI 비서에서 자동 등록됨",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json() if "json" in resp.headers.get("content-type", "") else {}
            return bool(data.get("calendar_ok", data.get("ok", True)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Google Calendar sync skipped/failed: %s", exc)
        return False
