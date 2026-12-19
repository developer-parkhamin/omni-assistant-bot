from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field


class CallKeeperExtraction(BaseModel):
    """Structured extraction from a CallKeeper / missed call screenshot."""

    is_callkeeper_screenshot: bool = Field(
        description="True if the image is a missed call, CallKeeper, or phone call notification screenshot."
    )
    caller_name: Optional[str] = Field(default=None, description="Displayed caller name or label.")
    caller_phone: Optional[str] = Field(default=None, description="Normalized phone number (e.g. 010-1234-5678).")
    call_time: Optional[str] = Field(default=None, description="Date/time text shown in screenshot.")
    carrier_or_platform: Optional[str] = Field(default=None, description="Carrier or app (e.g. SKT, KT, LGU+, WhatsApp, Kakao).")
    missed_count: int = Field(default=1, description="Number of missed calls shown.")
    is_spam_suspected: bool = Field(default=False, description="Whether the number/text looks like spam or phishing.")
    spam_reason: Optional[str] = Field(default=None, description="Reason if spam or phishing is suspected.")
    summary: str = Field(description="Brief Korean summary of the screenshot.")


class CallKeeperReplyDrafts(BaseModel):
    business: str = Field(description="정중한 비즈니스 톤 답장 초안")
    friendly: str = Field(description="친근한 지인 톤 답장 초안")
    decline_or_reschedule: str = Field(description="정중한 거절 또는 추후 재연락 안내 초안")


class LedgerItem(BaseModel):
    merchant: str = Field(description="Store or merchant name.")
    item_name: Optional[str] = Field(default=None, description="Specific item or description.")
    category: str = Field(description="Category in Korean (e.g. 식비, 카페, 교통, 구독, 쇼핑, 의료, 생활, 기타).")
    amount: float = Field(description="Numeric amount in original currency.")
    currency: str = Field(default="KRW", description="ISO 4217 currency code (KRW, THB, USD, JPY, EUR).")
    payment_method: str = Field(default="카드", description="카드, 현금, 계좌이체, 간편결제 등.")
    occurred_on: str = Field(description="ISO date YYYY-MM-DD.")
    entry_type: Literal["expense", "income"] = Field(default="expense")
    is_fixed_cost: bool = Field(default=False, description="True if rent, utilities, subscription, insurance, telecom.")


class ReceiptParseResult(BaseModel):
    is_receipt: bool = Field(description="True if the image is a receipt or payment notification.")
    items: list[LedgerItem] = Field(default_factory=list, description="Split line items or single total item.")
    summary: str = Field(description="Short Korean summary.")


class NaturalTodoItem(BaseModel):
    """Structured Todo + Google Calendar extraction from natural Korean text."""

    title: str = Field(description="Clean concise task/event title in Korean.")
    due_iso: Optional[str] = Field(
        default=None,
        description="ISO datetime YYYY-MM-DDTHH:MM in KST if date/time is mentioned (default 09:00 if only date is given), else null.",
    )
    duration_minutes: int = Field(default=60, description="Estimated event duration in minutes.")
    priority: int = Field(default=2, ge=1, le=5, description="1(urgent) to 5(low).")


class NaturalSubscriptionItem(BaseModel):
    name: str = Field(description="Subscription service name (e.g. Netflix, ChatGPT).")
    amount: float = Field(description="Billing amount.")
    currency: str = Field(default="KRW", description="ISO currency code (KRW, USD, THB, JPY).")
    billing_day: int = Field(ge=1, le=31, description="Monthly billing day 1..31.")
    skip_weekends: bool = Field(default=False, description="True if user wants to skip weekends to next business day.")


class NaturalFlightRequest(BaseModel):
    origin: str = Field(description="Origin airport IATA code (e.g. ICN, GMP, BKK).")
    destination: str = Field(description="Destination airport IATA code (e.g. BKK, NRT, HND, ICN).")
    travel_date: str = Field(description="Travel date YYYY-MM-DD (or flexible month/date text).")
    target_price_krw: float = Field(default=0.0, description="Target price in KRW if mentioned, else 0.")
    notify_hour: Optional[int] = Field(default=None, description="Daily notification hour 0..23 KST if user wants recurring daily alerts, else null.")


class CouponExtraction(BaseModel):
    """Structured extraction from a gifticon / coffee coupon / voucher image."""

    is_coupon: bool = Field(
        description="True if the image is a gifticon, mobile coupon, coffee voucher (e.g. Mega Coffee, Starbucks), or discount barcode."
    )
    brand: Optional[str] = Field(default=None, description="Brand name (e.g. 메가커피, 스타벅스, 배민).")
    title: Optional[str] = Field(default=None, description="Item or coupon name (e.g. 아이스 아메리카노).")
    price_krw: float = Field(default=0.0, description="Printed face value or estimated Korean retail price in KRW (e.g. 2000 for Mega Coffee Americano, 4500 for Starbucks).")
    expires_on: Optional[str] = Field(default=None, description="Expiry date YYYY-MM-DD.")
    code: Optional[str] = Field(default=None, description="Barcode or coupon number if visible.")


class NaturalTrialCouponItem(BaseModel):
    kind: Literal["trial", "coupon"] = Field(description="'trial' for free trial subscriptions, 'coupon' for gifticons/vouchers.")
    brand: Optional[str] = Field(default=None, description="Brand or service name.")
    title: str = Field(description="Concise title (e.g. 유튜브 프리미엄 무료체험, 메가커피 아메리카노).")
    expires_on: str = Field(description="Expiry / conversion date YYYY-MM-DD calculated from today.")


class IntentClassification(BaseModel):
    intent: Literal[
        "ledger_add",
        "ledger_report",
        "todo_add",
        "todo_list",
        "sub_add",
        "sub_cancel",
        "sub_list",
        "trial_coupon_add",
        "trial_coupon_list",
        "trial_coupon_done",
        "flight_request",
        "fx_check",
        "phone_lookup",
        "general_chat",
    ]
    confidence: float = Field(ge=0.0, le=1.0)
    country_hint: Optional[str] = Field(default=None, description="Country name if mentioned with a phone number.")
    phone_number: Optional[str] = Field(default=None, description="Phone number if present.")
    target_name: Optional[str] = Field(default=None, description="Target subscription, trial, or coupon name to cancel/use.")
