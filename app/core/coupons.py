from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select

from app.adapters.base import ActionButton, UnifiedReply
from app.ai.gemini_client import gemini_service
from app.ai.schemas import CouponExtraction, NaturalTrialCouponItem
from app.database.models import TrialCoupon
from app.database.session import AsyncSessionLocal

logger = logging.getLogger(__name__)

# Active 240s coupon usage countdown tasks keyed by coupon_id
_ACTIVE_TIMERS: dict[int, asyncio.Task] = {}

COUPON_VISION_PROMPT = """이 이미지가 기프티콘, 모바일 쿠폰, 커피 교환권(메가커피·스타벅스·투썸 등), 할인권인지 판별하고 JSON으로 추출하세요.
- 오늘 날짜 기준일: {today_iso}
- 유효기간(expires_on)은 반드시 YYYY-MM-DD 형식으로 추출하세요 (예: 2027.02.15 -> 2027-02-15).
- price_krw: 쿠폰에 적힌 금액 또는 해당 메뉴의 대략적인 한국 정가(원)를 숫자로 추정하세요 (예: 메가커피 아메리카노=2000, 스타벅스 아메리카노=4500, 치킨=20000).
- 바코드 번호나 쿠폰 번호가 보이면 code에 넣으세요.
- 영수증(이미 결제된 내역)이거나 일반 사진이면 is_coupon=false로 반환하세요.
"""


def _coupon_storage_dir() -> Path:
    base = Path("/app/data/coupons") if Path("/app/data").exists() else Path("data/coupons")
    base.mkdir(parents=True, exist_ok=True)
    return base


def render_barcode_png(code: str, filename_stem: str) -> Optional[str]:
    """Generate a high-contrast scannable Code128 barcode PNG from a coupon number."""
    digits = "".join(ch for ch in (code or "") if ch.isalnum())
    if not digits:
        return None
    try:
        import barcode
        from barcode.writer import ImageWriter

        code128 = barcode.get("code128", digits, writer=ImageWriter())
        out_base = _coupon_storage_dir() / filename_stem
        saved_path = code128.save(
            str(out_base),
            options={
                "module_width": 0.4,
                "module_height": 18.0,
                "quiet_zone": 6.0,
                "font_size": 12,
                "text_distance": 5.0,
                "background": "white",
                "foreground": "black",
            },
        )
        return str(saved_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Barcode PNG generation failed for %s: %s", code, exc)
        return None


def _render_progress_bar(remaining: int, total: int = 240) -> str:
    filled = max(0, min(10, round((remaining / total) * 10)))
    return "🟩" * filled + "⬜" * (10 - filled)


def build_coupon_check_text(title: str, remaining: int, total: int = 240) -> str:
    bar = _render_progress_bar(remaining, total)
    mins, secs = divmod(remaining, 60)
    time_str = f"{mins}분 {secs:02d}초" if mins else f"{secs}초"
    return (
        f"🎟️ [{title}] 사용하셨나요?\n"
        f"{bar} ⏱️ {time_str} 남음\n"
        f"(시간 내 선택하지 않으면 자동으로 '미사용'으로 보관됩니다)"
    )


def cancel_coupon_timer(coupon_id: int) -> None:
    task = _ACTIVE_TIMERS.pop(coupon_id, None)
    if task and not task.done():
        task.cancel()


async def start_coupon_countdown_timer(
    bot: Any,
    chat_id: int,
    message_id: int,
    coupon_id: int,
    title: str,
    total_seconds: int = 240,
    step_seconds: int = 5,
) -> None:
    """Resource-optimized 240s countdown (edits every 5s to avoid Telegram 429 rate limits & save CPU)."""
    cancel_coupon_timer(coupon_id)

    async def _runner() -> None:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ 사용 완료 (썼어요!)", callback_data=f"cp:used:{coupon_id}"),
                    InlineKeyboardButton("❌ 안 썼어요 (보관)", callback_data=f"cp:keep:{coupon_id}"),
                ]
            ]
        )
        try:
            remaining = total_seconds
            while remaining > 0:
                await asyncio.sleep(step_seconds)
                remaining = max(0, remaining - step_seconds)
                if remaining == 0:
                    break
                try:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=message_id,
                        text=build_coupon_check_text(title, remaining, total_seconds),
                        reply_markup=markup,
                    )
                except Exception as exc:  # noqa: BLE001
                    if "message is not modified" not in str(exc).lower():
                        logger.debug("Timer edit skipped: %s", exc)

            # Timeout reached -> keep as UNUSED automatically
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=(
                        f"⏱️ [240초 종료 · 미사용 보관]\n"
                        f"• {title}\n"
                        f"체크하지 않으셔서 **안 쓴 쿠폰**으로 그대로 보관했습니다!"
                    ),
                )
            except Exception:  # noqa: BLE001
                pass
        except asyncio.CancelledError:
            return
        finally:
            _ACTIVE_TIMERS.pop(coupon_id, None)

    _ACTIVE_TIMERS[coupon_id] = asyncio.create_task(_runner())


async def handle_coupon_callback(callback_data: str) -> UnifiedReply:
    parts = callback_data.split(":")
    if len(parts) < 3:
        return UnifiedReply(text="잘못된 쿠폰 액션입니다.")
    action, coupon_id = parts[1], int(parts[2])
    cancel_coupon_timer(coupon_id)

    async with AsyncSessionLocal() as session:
        row = await session.get(TrialCoupon, coupon_id)
        if not row:
            return UnifiedReply(text="해당 쿠폰을 찾을 수 없습니다.")
        if action == "used":
            row.used = True
            await session.commit()
            return UnifiedReply(text=f"✅ [{row.title}] **사용 완료** 처리했습니다! (더 이상 목록/알림에 뜨지 않습니다)")
        if action == "keep":
            row.used = False
            await session.commit()
            return UnifiedReply(text=f"📦 [{row.title}] **미사용(보관)**으로 유지했습니다! 다음에 또 꺼내 쓰세요.")
    return UnifiedReply(text="처리되었습니다.")


async def analyze_coupon_image(image_bytes: bytes, mime_type: str) -> Optional[UnifiedReply]:
    """Detect & save gifticon/coupon screenshot + original image file + price + expiry."""
    today = date.today()
    extracted: CouponExtraction = await gemini_service.analyze_image_structured(
        image_bytes=image_bytes,
        mime_type=mime_type,
        prompt=COUPON_VISION_PROMPT.format(today_iso=today.isoformat()),
        schema_cls=CouponExtraction,
    )
    if not extracted.is_coupon:
        return None

    try:
        exp = datetime.strptime(extracted.expires_on, "%Y-%m-%d").date() if extracted.expires_on else today + timedelta(days=30)
    except ValueError:
        exp = today + timedelta(days=30)

    brand = extracted.brand or ""
    title = extracted.title or "모바일 쿠폰"
    display = f"{brand} {title}".strip() if brand and brand not in title else title

    async with AsyncSessionLocal() as session:
        row = TrialCoupon(
            kind="coupon",
            brand=brand or None,
            title=display,
            price_krw=float(extracted.price_krw or 0),
            expires_on=exp,
            code=extracted.code,
        )
        session.add(row)
        await session.flush()

        img_path = _coupon_storage_dir() / f"coupon_{row.id}.jpg"
        img_path.write_bytes(image_bytes)
        row.image_path = str(img_path)
        await session.commit()

    dday = (exp - today).days
    price_line = f"\n• 예상 가치: {row.price_krw:,.0f}원" if row.price_krw > 0 else ""
    code_line = f"\n• 쿠폰번호: `{extracted.code}`" if extracted.code else ""
    return UnifiedReply(
        text=(
            f"🎟️ [기프티콘/쿠폰 저장 완료]\n"
            f"• 품목: {display}{price_line}\n"
            f"• 유효기간: {exp} (D-{dday}){code_line}\n\n"
            f"필요할 때 **'{brand or display} 쿠폰 줘'**라고 말씀하시면 가장 최적의 쿠폰 사진을 바로 꺼내드립니다!"
        )
    )


async def find_best_coupon(brand: Optional[str] = None, target_price_krw: float = 0.0) -> Optional[TrialCoupon]:
    """Pick optimal unused coupon considering BOTH price fit (for expensive orders) AND earliest expiry."""
    today = date.today()
    async with AsyncSessionLocal() as session:
        rows = (
            await session.execute(
                select(TrialCoupon)
                .where(TrialCoupon.kind == "coupon", TrialCoupon.used.is_(False))
                .order_by(TrialCoupon.expires_on.asc())
            )
        ).scalars().all()

    if not rows:
        return None

    # Filter by brand/title if provided
    if brand:
        b_low = brand.lower().replace(" ", "")
        filtered = [
            r for r in rows
            if b_low in (r.brand or "").lower().replace(" ", "")
            or b_low in r.title.lower().replace(" ", "")
        ]
        if filtered:
            rows = filtered

    # Prefer non-expired coupons first
    valid = [r for r in rows if r.expires_on >= today] or rows

    if target_price_krw and target_price_krw > 0:
        # Score: prioritize coupons with value >= target_price (or highest value if target is high),
        # breaking ties by soonest expiry date!
        def _score(c: TrialCoupon) -> tuple[int, float, int]:
            days_left = max(0, (c.expires_on - today).days)
            covers = 0 if c.price_krw >= target_price_krw else 1
            price_gap = abs(c.price_krw - target_price_krw)
            # If expiring within 7 days, boost priority strongly
            urgent_boost = 0 if days_left <= 7 else 1
            return (urgent_boost, covers, price_gap + days_left * 50)

        valid.sort(key=_score)
        return valid[0]

    # Default: soonest expiring first!
    valid.sort(key=lambda r: r.expires_on)
    return valid[0]


async def add_natural_trial_or_coupon(text: str) -> UnifiedReply:
    today = date.today()
    prompt = (
        f"오늘 날짜: {today.isoformat()}\n"
        f"사용자의 무료체험 등록 또는 쿠폰 등록 요청을 JSON으로 파싱하세요.\n"
        f"- '30일 무료체험', '7일 무료체험' 등 상대 기간이면 오늘 날짜에 더해서 YYYY-MM-DD로 계산하세요.\n\n"
        f"입력: {text}"
    )
    item = await gemini_service.generate_structured(prompt, NaturalTrialCouponItem)
    try:
        exp = datetime.strptime(item.expires_on, "%Y-%m-%d").date()
    except ValueError:
        exp = today + timedelta(days=30)

    async with AsyncSessionLocal() as session:
        row = TrialCoupon(kind=item.kind, brand=item.brand, title=item.title, expires_on=exp)
        session.add(row)
        await session.commit()

    dday = (exp - today).days
    return UnifiedReply(
        text=f"⏳ [등록 완료] {item.title} | 만료일: {exp} (D-{dday})\n만료 전 자동으로 알림을 보내드립니다!"
    )


async def list_active_trials_coupons() -> UnifiedReply:
    today = date.today()
    async with AsyncSessionLocal() as session:
        rows = (
            await session.execute(
                select(TrialCoupon)
                .where(TrialCoupon.used.is_(False))
                .order_by(TrialCoupon.expires_on.asc())
            )
        ).scalars().all()
    if not rows:
        return UnifiedReply(text="📭 등록된 무료 체험이나 미사용 쿠폰이 없습니다.")

    lines = []
    for r in rows:
        diff = (r.expires_on - today).days
        tag = f"D-{diff}" if diff > 0 else ("오늘 만료!" if diff == 0 else f"만료됨({abs(diff)}일 경과)")
        icon = "⏳" if r.kind == "trial" else "🎟️"
        price_str = f" ({r.price_krw:,.0f}원)" if r.price_krw > 0 else ""
        lines.append(f"{icon} {r.title}{price_str} | ~{r.expires_on} (**{tag}**)")
    return UnifiedReply(text="🎟️ [무료 체험 · 쿠폰 목록]\n" + "\n".join(lines))


async def mark_trial_coupon_done(text: str, target_name: Optional[str] = None) -> UnifiedReply:
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(select(TrialCoupon).where(TrialCoupon.used.is_(False)))).scalars().all()
        if not rows:
            return UnifiedReply(text="📭 처리할 무료 체험이나 쿠폰이 없습니다.")
        query = (target_name or text).lower()
        matched = [
            r for r in rows
            if r.title.lower() in query
            or (r.brand and r.brand.lower() in query)
            or (target_name and target_name.lower() in r.title.lower())
        ]
        if not matched:
            lines = [f"• {r.title} (~{r.expires_on})" for r in rows]
            return UnifiedReply(text="어떤 항목을 완료/해지 처리할지 이름을 포함해 말씀해 주세요:\n" + "\n".join(lines))
        done_lines = []
        for r in matched:
            r.used = True
            done_lines.append(f"• {r.title} (~{r.expires_on})")
        await session.commit()
    return UnifiedReply(text="✅ [사용 완료 / 해지 처리 완료]\n" + "\n".join(done_lines))
