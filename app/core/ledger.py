from __future__ import annotations

import logging
import time
from datetime import date, datetime
from typing import Optional

import httpx
from sqlalchemy import extract, func, select

from app.adapters.base import UnifiedReply
from app.ai.gemini_client import gemini_service
from app.ai.prompts import LEDGER_NLP_PROMPT, RECEIPT_VISION_PROMPT
from app.ai.schemas import LedgerItem, ReceiptParseResult
from app.config import get_settings
from app.core.sheets_sync import sync_ledger_rows_to_google_sheets
from app.database.models import Budget, LedgerEntry
from app.database.session import AsyncSessionLocal

logger = logging.getLogger(__name__)

# Fallback FX rates to KRW if external FX API is temporarily unreachable
FALLBACK_FX_TO_KRW = {
    "KRW": 1.0,
    "USD": 1380.0,
    "THB": 40.5,
    "JPY": 9.2,
    "EUR": 1500.0,
}


# 1-hour in-memory FX cache to keep expense logging instant (<1s)
_FX_CACHE: dict[str, tuple[float, float]] = {}  # currency -> (rate_to_krw, expires_at)


async def convert_to_krw(amount: float, currency: str) -> float:
    """Feature #1: Real-time multi-currency FX conversion to KRW (with 1h cache)."""
    cur = (currency or "KRW").upper()
    if cur == "KRW":
        return round(amount, 0)
    now = time.monotonic()
    cached = _FX_CACHE.get(cur)
    if cached and cached[1] > now:
        return round(amount * cached[0], 0)
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(f"{settings.exchange_rate_api_url}/{cur}")
            resp.raise_for_status()
            rates = resp.json().get("rates", {})
            if "KRW" in rates:
                rate = float(rates["KRW"])
                _FX_CACHE[cur] = (rate, now + 3600)
                return round(amount * rate, 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("FX API fallback used for %s: %s", cur, exc)
    return round(amount * FALLBACK_FX_TO_KRW.get(cur, 1.0), 0)


async def _check_budget_alert(session, category: str) -> Optional[str]:
    """Feature #4: Check monthly category budget (80% warning / 100% exceeded)."""
    budget = (
        await session.execute(select(Budget).where(Budget.category == category))
    ).scalar_one_or_none()
    if not budget or budget.monthly_limit_krw <= 0:
        return None

    today = date.today()
    total = (
        await session.execute(
            select(func.coalesce(func.sum(LedgerEntry.amount_krw), 0.0)).where(
                LedgerEntry.category == category,
                LedgerEntry.entry_type == "expense",
                extract("year", LedgerEntry.occurred_on) == today.year,
                extract("month", LedgerEntry.occurred_on) == today.month,
            )
        )
    ).scalar_one()

    pct = (total / budget.monthly_limit_krw) * 100
    if pct >= 100:
        return f"🚨 [{category}] 월 예산 100% 초과! ({total:,.0f} / {budget.monthly_limit_krw:,.0f}원, {pct:.1f}%)"
    if pct >= 80:
        return f"⚠️ [{category}] 월 예산 80% 도달 ({total:,.0f} / {budget.monthly_limit_krw:,.0f}원, {pct:.1f}%)"
    return None


async def save_ledger_items(
    platform: str,
    items: list[LedgerItem],
    raw_text: str = "",
) -> UnifiedReply:
    lines: list[str] = []
    alerts: list[str] = []
    sheet_rows: list[dict] = []

    async with AsyncSessionLocal() as session:
        for item in items:
            try:
                dt = datetime.strptime(item.occurred_on, "%Y-%m-%d").date()
            except ValueError:
                dt = date.today()
            krw = await convert_to_krw(item.amount, item.currency)
            entry = LedgerEntry(
                platform=platform,
                entry_type=item.entry_type,
                merchant=item.merchant,
                item_name=item.item_name,
                category=item.category,
                is_fixed_cost=item.is_fixed_cost,
                amount=item.amount,
                currency=item.currency.upper(),
                amount_krw=krw,
                payment_method=item.payment_method,
                occurred_on=dt,
                raw_text=raw_text[:500] if raw_text else None,
            )
            session.add(entry)
            await session.flush()

            sheet_rows.append(
                {
                    "date": dt.isoformat(),
                    "type": "수입" if entry.entry_type == "income" else "지출",
                    "merchant": entry.merchant,
                    "item": entry.item_name or "",
                    "category": entry.category,
                    "amount": entry.amount,
                    "currency": entry.currency,
                    "amount_krw": entry.amount_krw,
                    "payment_method": entry.payment_method,
                    "fixed_cost": "고정비" if entry.is_fixed_cost else "변동비",
                    "platform": platform,
                }
            )

            fx_note = f" (≈ {krw:,.0f}원)" if entry.currency != "KRW" else ""
            fixed_tag = " [고정비]" if entry.is_fixed_cost else ""
            lines.append(
                f"• {dt} | {entry.merchant}"
                + (f" ({entry.item_name})" if entry.item_name else "")
                + f" | {entry.amount:,.2f} {entry.currency}{fx_note} | {entry.category}{fixed_tag} | {entry.payment_method}"
            )
            alert = await _check_budget_alert(session, entry.category)
            if alert and alert not in alerts:
                alerts.append(alert)
        await session.commit()

    synced = await sync_ledger_rows_to_google_sheets(sheet_rows)
    sheet_note = "\n📊 Google Sheets 자동 동기화 완료!" if synced else ""
    body = "💰 [가계부 자동 기록 완료]\n" + "\n".join(lines) + sheet_note
    if alerts:
        body += "\n\n" + "\n".join(alerts)
    return UnifiedReply(text=body)


async def parse_and_record_nlp_expense(platform: str, text: str) -> UnifiedReply:
    prompt = LEDGER_NLP_PROMPT.format(today_iso=date.today().isoformat()) + f"\n\n입력: {text}"
    item = await gemini_service.generate_structured(prompt, LedgerItem)
    return await save_ledger_items(platform, [item], raw_text=text)


async def analyze_receipt_image(
    platform: str,
    image_bytes: bytes,
    mime_type: str,
) -> Optional[UnifiedReply]:
    """Feature #2: Analyze receipt / payment notification screenshot & split items."""
    prompt = RECEIPT_VISION_PROMPT.format(today_iso=date.today().isoformat())
    result = await gemini_service.analyze_image_structured(
        image_bytes=image_bytes,
        mime_type=mime_type,
        prompt=prompt,
        schema_cls=ReceiptParseResult,
    )
    if not result.is_receipt or not result.items:
        return None
    return await save_ledger_items(platform, result.items, raw_text=result.summary)
