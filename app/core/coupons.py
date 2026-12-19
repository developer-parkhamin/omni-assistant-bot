from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import select

from app.adapters.base import UnifiedReply
from app.ai.gemini_client import gemini_service
from app.ai.schemas import CouponExtraction, NaturalTrialCouponItem
from app.database.models import TrialCoupon
from app.database.session import AsyncSessionLocal


COUPON_VISION_PROMPT = """이 이미지가 기프티콘, 모바일 쿠폰, 커피 교환권(메가커피·스타벅스·투썸 등), 할인권인지 판별하고 JSON으로 추출하세요.
- 오늘 날짜 기준일: {today_iso}
- 유효기간(expires_on)은 반드시 YYYY-MM-DD 형식으로 추출하세요 (예: 2027.02.15 -> 2027-02-15).
- 바코드 번호나 쿠폰 번호가 보이면 code에 넣으세요.
- 영수증(이미 결제된 내역)이거나 일반 사진이면 is_coupon=false로 반환하세요.
"""


async def analyze_coupon_image(image_bytes: bytes, mime_type: str) -> Optional[UnifiedReply]:
    """Detect & save gifticon/coupon screenshot with automatic expiry reminders."""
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
            expires_on=exp,
            code=extracted.code,
        )
        session.add(row)
        await session.commit()

    dday = (exp - today).days
    code_line = f"\n• 쿠폰번호: `{extracted.code}`" if extracted.code else ""
    return UnifiedReply(
        text=(
            f"🎟️ [기프티콘/쿠폰 자동 등록 완료]\n"
            f"• 품목: {display}\n"
            f"• 유효기간: {exp} (D-{dday}){code_line}\n\n"
            f"만료 7일 전 · 3일 전 · 1일 전 · 당일 오전 9시에 자동으로 알려드립니다!\n"
            f"(사용하시면 '{display} 쿠폰 썼어'라고 말씀해 주세요)"
        )
    )


async def add_natural_trial_or_coupon(text: str) -> UnifiedReply:
    today = date.today()
    prompt = (
        f"오늘 날짜: {today.isoformat()}\n"
        f"사용자의 무료체험 등록 또는 쿠폰 등록 요청을 JSON으로 파싱하세요.\n"
        f"- '30일 무료체험', '7일 무료체험', '한달 무료' 등 상대 기간이면 오늘 날짜에 더해서 YYYY-MM-DD로 계산하세요.\n"
        f"- '1월 15일까지'처럼 날짜가 주어지면 가장 가까운 미래 날짜 YYYY-MM-DD로 계산하세요.\n\n"
        f"입력: {text}"
    )
    item = await gemini_service.generate_structured(prompt, NaturalTrialCouponItem)
    try:
        exp = datetime.strptime(item.expires_on, "%Y-%m-%d").date()
    except ValueError:
        exp = today + timedelta(days=30)

    async with AsyncSessionLocal() as session:
        row = TrialCoupon(
            kind=item.kind,
            brand=item.brand,
            title=item.title,
            expires_on=exp,
        )
        session.add(row)
        await session.commit()

    dday = (exp - today).days
    if item.kind == "trial":
        return UnifiedReply(
            text=(
                f"⏳ [무료 체험 등록 완료]\n"
                f"• 서비스: {item.title}\n"
                f"• 종료/결제전환일: {exp} (D-{dday})\n\n"
                f"까먹고 결제되지 않도록 D-3 · D-1 · 당일 오전 9시에 경고 알림을 보내드립니다!"
            )
        )
    return UnifiedReply(
        text=(
            f"🎟️ [쿠폰 등록 완료]\n"
            f"• 품목: {item.title}\n"
            f"• 유효기간: {exp} (D-{dday})\n\n"
            f"만료 D-7 · D-3 · D-1 · 당일 오전 9시에 자동으로 알려드립니다!"
        )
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
        lines.append(f"{icon} {r.title} | ~{r.expires_on} (**{tag}**)")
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
            return UnifiedReply(
                text="어떤 항목을 완료/해지 처리할지 이름을 포함해 말씀해 주세요:\n" + "\n".join(lines)
            )
        done_lines = []
        for r in matched:
            r.used = True
            done_lines.append(f"• {r.title} (~{r.expires_on})")
        await session.commit()
    return UnifiedReply(text="✅ [사용 완료 / 해지 처리 완료]\n" + "\n".join(done_lines) + "\n더 이상 만료 알림이 오지 않습니다.")
