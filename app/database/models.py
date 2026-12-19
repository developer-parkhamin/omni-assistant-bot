from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.session import Base


class Contact(Base):
    """Internal contacts DB for CallKeeper matching, whitelist/blacklist, and anniversaries."""

    __tablename__ = "contacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), index=True)
    phone: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    relationship: Mapped[str] = mapped_column(String(60), default="acquaintance")  # business/friend/family/etc
    company: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    list_status: Mapped[str] = mapped_column(String(20), default="normal")  # whitelist / blacklist / normal
    auto_reply_template: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    birthday: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_contacted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CallKeeperEvent(Base):
    """Analyzed missed-call screenshot logs, draft replies, and outbound status."""

    __tablename__ = "callkeeper_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(20))
    caller_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    caller_phone: Mapped[Optional[str]] = mapped_column(String(40), index=True, nullable=True)
    call_time_text: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    carrier_or_app: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    missed_count: Mapped[int] = mapped_column(Integer, default=1)
    is_spam_suspected: Mapped[bool] = mapped_column(Boolean, default=False)
    spam_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    matched_contact_id: Mapped[Optional[int]] = mapped_column(ForeignKey("contacts.id"), nullable=True)
    draft_business: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    draft_friendly: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    draft_decline: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    selected_reply: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="pending")  # pending / sent / ignored / auto_sent
    escalated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class LedgerEntry(Base):
    """Multi-currency personal ledger (expenses & income)."""

    __tablename__ = "ledger_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(20), default="telegram")
    entry_type: Mapped[str] = mapped_column(String(20), default="expense")  # expense / income
    merchant: Mapped[str] = mapped_column(String(150))
    item_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    category: Mapped[str] = mapped_column(String(60), index=True, default="기타")
    is_fixed_cost: Mapped[bool] = mapped_column(Boolean, default=False)
    amount: Mapped[float] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(10), default="KRW")
    amount_krw: Mapped[float] = mapped_column(Float)
    payment_method: Mapped[str] = mapped_column(String(40), default="카드")
    occurred_on: Mapped[date] = mapped_column(Date, index=True, default=date.today)
    raw_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Budget(Base):
    __tablename__ = "budgets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(60), unique=True)
    monthly_limit_krw: Mapped[float] = mapped_column(Float)


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120))
    amount: Mapped[float] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(10), default="USD")
    billing_day: Mapped[int] = mapped_column(Integer)  # 1..31
    skip_weekends: Mapped[bool] = mapped_column(Boolean, default=False)  # True: 주말 시 다음 영업일 결제
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class FlightWatch(Base):
    """Scheduled daily flight price tracker."""

    __tablename__ = "flight_watches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    route: Mapped[str] = mapped_column(String(60))  # e.g. ICN-BKK
    travel_date: Mapped[str] = mapped_column(String(40))  # e.g. 2027-01-15
    target_price_krw: Mapped[float] = mapped_column(Float, default=0.0)
    notify_hour: Mapped[int] = mapped_column(Integer, default=9)  # 0..23 in KST
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class TrialCoupon(Base):
    """Free trials (해지 알림) & Gifticons/Coupons (유효기간 알림 + 이미지/가격 저장)."""

    __tablename__ = "trials_coupons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), default="coupon")  # trial / coupon
    brand: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    title: Mapped[str] = mapped_column(String(200))
    price_krw: Mapped[float] = mapped_column(Float, default=0.0)
    expires_on: Mapped[date] = mapped_column(Date, index=True)
    code: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    image_path: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class SavingsGoal(Base):
    __tablename__ = "savings_goals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    target_krw: Mapped[float] = mapped_column(Float)
    current_krw: Mapped[float] = mapped_column(Float, default=0.0)


class Receivable(Base):
    """Feature #8: Dutch pay / split-bill receivables."""

    __tablename__ = "receivables"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    person_name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(200))
    amount_krw: Mapped[float] = mapped_column(Float)
    settled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class TodoItem(Base):
    __tablename__ = "todo_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(255))
    priority: Mapped[int] = mapped_column(Integer, default=3)  # 1(urgent) .. 5(low)
    due_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    done: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CalendarEvent(Base):
    __tablename__ = "calendar_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(200))
    start_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    end_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    external_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class Habit(Base):
    __tablename__ = "habits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    streak: Mapped[int] = mapped_column(Integer, default=0)
    last_checked_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)


class MemoBookmark(Base):
    __tablename__ = "memos_bookmarks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), default="memo")  # memo / bookmark / youtube / diet
    title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    content: Mapped[str] = mapped_column(Text)
    tags: Mapped[str] = mapped_column(String(255), default="")
    url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class DDay(Base):
    __tablename__ = "ddays"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(120), unique=True)
    target_date: Mapped[date] = mapped_column(Date)


class PriceAlert(Base):
    __tablename__ = "price_alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    asset_name: Mapped[str] = mapped_column(String(120))  # e.g. USD/KRW, THB/KRW, BKK-ICN
    target_value: Mapped[float] = mapped_column(Float)
    direction: Mapped[str] = mapped_column(String(10), default="below")  # below / above
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class ConversationLog(Base):
    """Unified conversation & contact interaction log across Telegram, LINE, and KakaoTalk."""

    __tablename__ = "conversation_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(20))
    user_id: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(20))  # user / assistant / contact
    contact_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True, index=True)
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class GeminiApiUsage(Base):
    """Feature #36: Track daily Gemini API calls and estimated token costs."""

    __tablename__ = "gemini_api_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model: Mapped[str] = mapped_column(String(80))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
