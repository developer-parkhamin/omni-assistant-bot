from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


async def sync_ledger_rows_to_google_sheets(rows: list[dict[str, Any]]) -> bool:
    """Append newly recorded ledger entries to Google Sheets via Apps Script Web App URL."""
    url = (get_settings().google_sheets_webhook_url or "").strip()
    if not url or not rows:
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            resp = await client.post(url, json={"rows": rows})
            resp.raise_for_status()
            return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Google Sheets sync skipped/failed: %s", exc)
        return False
