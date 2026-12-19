from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select
from youtube_transcript_api import YouTubeTranscriptApi

from app.adapters.base import UnifiedReply
from app.ai.gemini_client import gemini_service
from app.ai.schemas import LedgerItem
from app.config import get_settings
from app.core.calendar_sync import sync_event_to_google_calendar
from app.core.coupons import find_best_coupon, render_barcode_png
from app.core.ledger import convert_to_krw, save_ledger_items
from app.database.models import (
    CalendarEvent,
    FlightWatch,
    LedgerEntry,
    Subscription,
    TodoItem,
    TrialCoupon,
)
from app.database.session import AsyncSessionLocal

logger = logging.getLogger(__name__)

TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "record_expense",
        "description": "가계부에 지출 또는 수입을 기록하고 구글 시트에 자동 저장합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "merchant": {"type": "string", "description": "가맹점 또는 지출처 (예: 스타벅스, 세븐일레븐)"},
                "amount": {"type": "number", "description": "금액 숫자"},
                "currency": {"type": "string", "description": "통화 코드 (KRW, THB, USD, JPY). 기본 KRW"},
                "category": {"type": "string", "description": "카테고리 (식비, 카페, 교통, 구독, 쇼핑, 생활, 기타)"},
                "payment_method": {"type": "string", "description": "결제수단 (카드, 현금, 계좌이체 등). 기본 카드"},
                "occurred_on": {"type": "string", "description": "발생 날짜 YYYY-MM-DD"},
                "item_name": {"type": "string", "description": "세부 품목명 (선택)"},
                "entry_type": {"type": "string", "enum": ["expense", "income"], "description": "지출(expense) 또는 수입(income)"},
            },
            "required": ["merchant", "amount"],
        },
    },
    {
        "type": "function",
        "name": "get_expense_report",
        "description": "오늘, 최근 7일, 또는 이번 달의 지출 내역과 합계를 조회합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "period": {"type": "string", "enum": ["today", "week", "month"], "description": "조회 기간 (기본 month)"},
            },
        },
    },
    {
        "type": "function",
        "name": "add_todo",
        "description": "할 일 또는 일정을 등록하고 구글 캘린더에도 자동 추가합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "할 일 또는 일정 제목"},
                "due_iso": {"type": "string", "description": "일시 YYYY-MM-DDTHH:MM (날짜/시간이 있을 때)"},
                "duration_minutes": {"type": "integer", "description": "소요 시간(분), 기본 60"},
            },
            "required": ["title"],
        },
    },
    {
        "type": "function",
        "name": "list_todos",
        "description": "남아 있는 모든 할 일/일정 목록을 ID와 함께 조회합니다.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "delete_or_complete_todo",
        "description": "특정 할 일을 삭제하거나 완료 처리합니다. ID 숫자 또는 제목 키워드로 찾을 수 있습니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "삭제/완료할 할 일의 ID 또는 제목 키워드 (예: '치과', '3', '전체')"},
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "add_subscription",
        "description": "정기 구독을 등록합니다. 주말일 때 다음 영업일로 건너뛰기 옵션도 지원합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "구독 서비스명 (예: 넷플릭스, ChatGPT)"},
                "amount": {"type": "number", "description": "월 결제 금액"},
                "currency": {"type": "string", "description": "통화 코드 (KRW, USD, THB, JPY). 기본 KRW"},
                "billing_day": {"type": "integer", "description": "매월 결제일 (1~31)"},
                "skip_weekends": {"type": "boolean", "description": "주말일 경우 다음 영업일로 알림 이동 여부"},
            },
            "required": ["name", "amount", "billing_day"],
        },
    },
    {
        "type": "function",
        "name": "list_subscriptions",
        "description": "현재 활성화된 정기 구독 목록을 모두 조회합니다.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "cancel_subscription",
        "description": "등록된 정기 구독을 취소/해지/삭제합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "취소할 구독 서비스명 (예: 넷플릭스)"},
            },
            "required": ["name"],
        },
    },
    {
        "type": "function",
        "name": "search_and_watch_flight",
        "description": "항공편 가격을 조회하고 Google Flights 직링크를 제공하며, 알림 시각(notify_hour)이 주어지면 매일 자동 알림도 등록합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "출발 공항 IATA 코드 (인천=ICN, 김포=GMP, 방콕=BKK)"},
                "destination": {"type": "string", "description": "도착 공항 IATA 코드 (방콕=BKK, 도쿄=NRT, 오사카=KIX, 인천=ICN)"},
                "travel_date": {"type": "string", "description": "출발 날짜 YYYY-MM-DD"},
                "target_price_krw": {"type": "number", "description": "목표가(원), 없으면 0"},
                "notify_hour": {"type": "integer", "description": "매일 알림 받을 시각(0~23 KST). 알림 등록 원할 때만 입력"},
            },
            "required": ["origin", "destination", "travel_date"],
        },
    },
    {
        "type": "function",
        "name": "list_flight_watches",
        "description": "현재 등록된 항공편 가격 알림 목록을 모두 조회합니다.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "delete_flight_watch",
        "description": "등록된 항공편 가격 알림을 삭제/취소합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "삭제할 항공편 ID 또는 노선 키워드 (예: 'BKK', '1', '전체')"},
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "add_trial_or_coupon",
        "description": "무료 체험(결제 전환 방지 알림) 또는 기프티콘/쿠폰(유효기간 알림)을 등록합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["trial", "coupon"], "description": "무료체험(trial) 또는 쿠폰(coupon)"},
                "title": {"type": "string", "description": "서비스명 또는 쿠폰명"},
                "expires_on": {"type": "string", "description": "만료/결제전환일 YYYY-MM-DD"},
                "brand": {"type": "string", "description": "브랜드명 (선택)"},
            },
            "required": ["kind", "title", "expires_on"],
        },
    },
    {
        "type": "function",
        "name": "list_trials_coupons",
        "description": "등록된 무료 체험 및 미사용 기프티콘/쿠폰 목록을 조회합니다.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "complete_trial_or_coupon",
        "description": "무료 체험 해지 완료 또는 쿠폰 사용 완료 처리합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "완료/해지할 항목 이름"},
            },
            "required": ["name"],
        },
    },
    {
        "type": "function",
        "name": "get_best_coupon",
        "description": "사용자가 '메가커피 쿠폰 줘', '5000원짜리 살 건데 쿠폰 줘'처럼 쓸 쿠폰을 달라고 할 때 유효기간이 가장 짧고 가격 조건에 가장 최적인 미사용 기프티콘을 찾아 실제 사진과 함께 전송합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "brand": {"type": "string", "description": "브랜드 또는 메뉴명 (예: 메가커피, 스타벅스). 생략 가능"},
                "target_price_krw": {"type": "number", "description": "구매할 메뉴 가격(원). 비싼 메뉴면 그에 맞는 고가 기프티콘을 우선 매칭"},
            },
        },
    },
    {
        "type": "function",
        "name": "create_barcode_image",
        "description": "쿠폰 번호나 숫자로 매장 POS에서 바로 스캔 가능한 깔끔한 Code128 바코드 PNG 이미지를 생성해 전송합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "바코드로 만들 쿠폰 번호 또는 숫자"},
                "label": {"type": "string", "description": "바코드 설명(선택)"},
            },
            "required": ["code"],
        },
    },
    {
        "type": "function",
        "name": "get_exchange_rates",
        "description": "실시간 주요 환율(USD, THB, JPY -> KRW)을 조회하거나 특정 외화 금액을 원화로 환산합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "amount": {"type": "number", "description": "환산할 금액 (생략 시 주요 환율 요약)"},
                "currency": {"type": "string", "description": "통화 코드 (USD, THB, JPY, EUR)"},
            },
        },
    },
    {
        "type": "function",
        "name": "web_search",
        "description": "구글 실시간 웹 검색을 수행해 최신 뉴스, 날씨, 가격, 항공권, 맛집, 주식, 정보 등을 직접 찾아옵니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "검색할 질문 또는 키워드"},
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "generate_image",
        "description": "Gemini 이미지 생성(Nano Banana)으로 사용자가 요청한 그림/일러스트/로고/사진을 생성해 전송합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "생성할 이미지에 대한 상세 설명 (영어 또는 한국어)"},
                "aspect_ratio": {"type": "string", "description": "비율 (1:1, 16:9, 9:16, 4:3). 기본 1:1"},
            },
            "required": ["prompt"],
        },
    },
    {
        "type": "function",
        "name": "generate_voice_tts",
        "description": "Gemini TTS로 텍스트를 자연스러운 음성(오디오 파일)으로 읽어 전송합니다. (한국어/영어/태국어 등)",
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "음성으로 읽어줄 문장"},
            },
            "required": ["text"],
        },
    },
    {
        "type": "function",
        "name": "summarize_webpage",
        "description": "웹페이지 URL의 본문을 직접 읽어 핵심 내용을 요약합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "요약할 웹페이지 URL"},
            },
            "required": ["url"],
        },
    },
    {
        "type": "function",
        "name": "summarize_youtube",
        "description": "YouTube 영상 링크의 자막을 추출해 핵심 내용을 요약합니다.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "YouTube 영상 URL"},
            },
            "required": ["url"],
        },
    },
]


async def _execute_tool(name: str, args: dict[str, Any], platform: str, side_effects: dict[str, Any]) -> str:
    today = date.today()
    tz = ZoneInfo(get_settings().default_timezone)
    now = datetime.now(tz)

    if name == "record_expense":
        item = LedgerItem(
            merchant=str(args.get("merchant", "기타")),
            item_name=args.get("item_name"),
            category=str(args.get("category", "기타")),
            amount=float(args.get("amount", 0)),
            currency=str(args.get("currency", "KRW")).upper(),
            payment_method=str(args.get("payment_method", "카드")),
            occurred_on=str(args.get("occurred_on") or today.isoformat()),
            entry_type=args.get("entry_type", "expense"),
            is_fixed_cost=bool(args.get("is_fixed_cost", False)),
        )
        rep = await save_ledger_items(platform, [item])
        return rep.text

    if name == "get_expense_report":
        period = args.get("period", "month")
        start = today if period == "today" else (today - timedelta(days=7) if period == "week" else today.replace(day=1))
        async with AsyncSessionLocal() as session:
            rows = (
                await session.execute(
                    select(LedgerEntry.category, func.sum(LedgerEntry.amount_krw))
                    .where(LedgerEntry.entry_type == "expense", LedgerEntry.occurred_on >= start)
                    .group_by(LedgerEntry.category)
                )
            ).all()
        if not rows:
            return json.dumps({"period": period, "total_krw": 0, "categories": []}, ensure_ascii=False)
        total = sum(r[1] for r in rows)
        return json.dumps(
            {
                "period": period,
                "total_krw": round(total),
                "categories": [{"category": c, "amount_krw": round(a)} for c, a in sorted(rows, key=lambda x: -x[1])],
            },
            ensure_ascii=False,
        )

    if name == "add_todo":
        title = str(args["title"])
        due_iso = args.get("due_iso")
        duration = int(args.get("duration_minutes") or 60)
        due_dt = None
        if due_iso:
            try:
                due_dt = datetime.fromisoformat(str(due_iso))
            except ValueError:
                due_dt = None
        async with AsyncSessionLocal() as session:
            todo = TodoItem(title=title, priority=2, due_at=due_dt)
            session.add(todo)
            if due_dt:
                session.add(CalendarEvent(title=title, start_at=due_dt))
            await session.commit()
            await session.refresh(todo)
        cal_dt = due_dt or (now.replace(tzinfo=None, minute=0, second=0, microsecond=0) + timedelta(hours=1))
        cal_ok = await sync_event_to_google_calendar(title=title, start_at=cal_dt, duration_minutes=duration)
        return json.dumps(
            {"id": todo.id, "title": title, "due": due_dt.isoformat() if due_dt else None, "google_calendar_synced": cal_ok},
            ensure_ascii=False,
        )

    if name == "list_todos":
        async with AsyncSessionLocal() as session:
            todos = (
                await session.execute(
                    select(TodoItem)
                    .where(TodoItem.done.is_(False))
                    .order_by(TodoItem.due_at.asc().nulls_last(), TodoItem.id.asc())
                )
            ).scalars().all()
        return json.dumps(
            [{"id": t.id, "title": t.title, "due": t.due_at.strftime("%Y-%m-%d %H:%M") if t.due_at else None} for t in todos],
            ensure_ascii=False,
        )

    if name == "delete_or_complete_todo":
        q = str(args.get("query", "")).strip()
        async with AsyncSessionLocal() as session:
            todos = (await session.execute(select(TodoItem).where(TodoItem.done.is_(False)))).scalars().all()
            if q in ("전체", "모두", "all"):
                matched = todos
            elif q.isdigit():
                matched = [t for t in todos if t.id == int(q)]
            else:
                matched = [t for t in todos if q.lower() in t.title.lower() or t.title.lower() in q.lower()]
            for t in matched:
                t.done = True
            await session.commit()
        return json.dumps({"deleted_count": len(matched), "deleted": [t.title for t in matched]}, ensure_ascii=False)

    if name == "add_subscription":
        async with AsyncSessionLocal() as session:
            sub = Subscription(
                name=str(args["name"]),
                amount=float(args["amount"]),
                currency=str(args.get("currency", "KRW")).upper(),
                billing_day=max(1, min(31, int(args["billing_day"]))),
                skip_weekends=bool(args.get("skip_weekends", False)),
            )
            session.add(sub)
            await session.commit()
        return json.dumps(
            {"status": "saved", "name": sub.name, "amount": sub.amount, "currency": sub.currency, "billing_day": sub.billing_day, "skip_weekends": sub.skip_weekends},
            ensure_ascii=False,
        )

    if name == "list_subscriptions":
        async with AsyncSessionLocal() as session:
            subs = (await session.execute(select(Subscription).where(Subscription.active.is_(True)))).scalars().all()
        return json.dumps(
            [{"id": s.id, "name": s.name, "amount": s.amount, "currency": s.currency, "billing_day": s.billing_day, "skip_weekends": s.skip_weekends} for s in subs],
            ensure_ascii=False,
        )

    if name == "cancel_subscription":
        q = str(args.get("name", "")).lower()
        async with AsyncSessionLocal() as session:
            subs = (await session.execute(select(Subscription).where(Subscription.active.is_(True)))).scalars().all()
            matched = [s for s in subs if q in s.name.lower() or s.name.lower() in q]
            for s in matched:
                s.active = False
            await session.commit()
        return json.dumps({"cancelled": [s.name for s in matched]}, ensure_ascii=False)

    if name == "search_and_watch_flight":
        origin = str(args["origin"]).upper()
        dest = str(args["destination"]).upper()
        travel_date = str(args["travel_date"])
        target = float(args.get("target_price_krw") or 0)
        notify_hour = args.get("notify_hour")
        route = f"{origin}-{dest}"
        saved = False
        if notify_hour is not None:
            async with AsyncSessionLocal() as session:
                session.add(
                    FlightWatch(
                        route=route,
                        travel_date=travel_date,
                        target_price_krw=target,
                        notify_hour=max(0, min(23, int(notify_hour))),
                    )
                )
                await session.commit()
                saved = True
        # Actively search real-time flight prices using Google Search grounding so the user never has to search manually
        live_flight_report = await gemini_service.generate_with_search(
            f"노선: {origin} -> {dest}, 날짜: {travel_date}, 목표가: {target:,.0f}원.\n"
            f"현재 검색되는 실제 항공편 최저가 가격대(원화 KRW 기준), 주요 직항/경유 항공사별 대략적 가격, 출발/소요시간을 구체적으로 조사해서 한국어로 정리하세요.\n"
            f"절대 '직접 구글 플라이트에서 검색하세요'라고 말하지 말고, 검색된 최신 가격 수치와 항공사 정보를 직접 알려주세요."
        )
        q_url = f"https://www.google.com/travel/flights?q={quote_plus(f'Flights from {origin} to {dest} on {travel_date}')}"
        return json.dumps(
            {
                "route": route,
                "travel_date": travel_date,
                "target_price_krw": target,
                "daily_alert_saved": saved,
                "notify_hour_kst": notify_hour,
                "live_flight_prices": live_flight_report,
                "booking_link": q_url,
            },
            ensure_ascii=False,
        )

    if name == "list_flight_watches":
        async with AsyncSessionLocal() as session:
            watches = (await session.execute(select(FlightWatch).where(FlightWatch.active.is_(True)))).scalars().all()
        return json.dumps(
            [
                {
                    "id": w.id,
                    "route": w.route,
                    "travel_date": w.travel_date,
                    "target_price_krw": w.target_price_krw,
                    "notify_hour_kst": w.notify_hour,
                    "google_flights_url": f"https://www.google.com/travel/flights?q={quote_plus(f'Flights {w.route} {w.travel_date}')}",
                }
                for w in watches
            ],
            ensure_ascii=False,
        )

    if name == "delete_flight_watch":
        q = str(args.get("query", "")).strip()
        async with AsyncSessionLocal() as session:
            watches = (await session.execute(select(FlightWatch).where(FlightWatch.active.is_(True)))).scalars().all()
            if q in ("전체", "모두", "all"):
                matched = watches
            elif q.isdigit():
                matched = [w for w in watches if w.id == int(q)]
            else:
                matched = [w for w in watches if q.lower() in w.route.lower() or q.lower() in w.travel_date.lower()]
            for w in matched:
                w.active = False
            await session.commit()
        return json.dumps({"deleted": [f"{w.route} ({w.travel_date})" for w in matched]}, ensure_ascii=False)

    if name == "add_trial_or_coupon":
        exp = datetime.strptime(str(args["expires_on"]), "%Y-%m-%d").date()
        async with AsyncSessionLocal() as session:
            row = TrialCoupon(
                kind=str(args.get("kind", "trial")),
                brand=args.get("brand"),
                title=str(args["title"]),
                expires_on=exp,
            )
            session.add(row)
            await session.commit()
        return json.dumps({"status": "saved", "kind": row.kind, "title": row.title, "expires_on": row.expires_on.isoformat(), "dday": (exp - today).days}, ensure_ascii=False)

    if name == "list_trials_coupons":
        async with AsyncSessionLocal() as session:
            rows = (
                await session.execute(select(TrialCoupon).where(TrialCoupon.used.is_(False)).order_by(TrialCoupon.expires_on.asc()))
            ).scalars().all()
        return json.dumps(
            [{"id": r.id, "kind": r.kind, "title": r.title, "expires_on": r.expires_on.isoformat(), "dday": (r.expires_on - today).days} for r in rows],
            ensure_ascii=False,
        )

    if name == "complete_trial_or_coupon":
        q = str(args.get("name", "")).lower()
        async with AsyncSessionLocal() as session:
            rows = (await session.execute(select(TrialCoupon).where(TrialCoupon.used.is_(False)))).scalars().all()
            matched = [r for r in rows if q in r.title.lower() or (r.brand and q in r.brand.lower())]
            for r in matched:
                r.used = True
            await session.commit()
        return json.dumps({"completed": [r.title for r in matched]}, ensure_ascii=False)

    if name == "get_best_coupon":
        brand = args.get("brand")
        target_price = float(args.get("target_price_krw") or 0)
        coupon = await find_best_coupon(brand=brand, target_price_krw=target_price)
        if not coupon:
            return json.dumps({"found": False, "message": "조건에 맞는 미사용 쿠폰이 없습니다."}, ensure_ascii=False)
        photo_to_send = coupon.image_path if (coupon.image_path and Path(coupon.image_path).exists()) else None
        if not photo_to_send and coupon.code:
            photo_to_send = render_barcode_png(coupon.code, f"barcode_{coupon.id}")
        side_effects["photo_path"] = photo_to_send
        side_effects["coupon_timer_id"] = coupon.id
        side_effects["coupon_timer_title"] = coupon.title
        dday = (coupon.expires_on - today).days
        return json.dumps(
            {
                "found": True,
                "id": coupon.id,
                "title": coupon.title,
                "brand": coupon.brand,
                "price_krw": coupon.price_krw,
                "expires_on": coupon.expires_on.isoformat(),
                "dday": dday,
                "code": coupon.code,
                "photo_attached": bool(photo_to_send),
            },
            ensure_ascii=False,
        )

    if name == "create_barcode_image":
        code = str(args.get("code", ""))
        path = render_barcode_png(code, f"barcode_custom_{int(time.time())}")
        if not path:
            return json.dumps({"error": "바코드를 생성할 유효한 번호가 아닙니다."}, ensure_ascii=False)
        side_effects["photo_path"] = path
        return json.dumps({"status": "generated", "code": code, "label": args.get("label", "")}, ensure_ascii=False)

    if name == "get_exchange_rates":
        if args.get("amount") and args.get("currency"):
            amt = float(args["amount"])
            cur = str(args["currency"]).upper()
            krw = await convert_to_krw(amt, cur)
            return json.dumps({"amount": amt, "currency": cur, "krw": krw}, ensure_ascii=False)
        usd = await convert_to_krw(1.0, "USD")
        thb = await convert_to_krw(1.0, "THB")
        jpy = await convert_to_krw(100.0, "JPY")
        return json.dumps({"USD_to_KRW": usd, "THB_to_KRW": thb, "100JPY_to_KRW": jpy}, ensure_ascii=False)

    if name == "web_search":
        q = str(args.get("query", ""))
        result = await gemini_service.generate_with_search(
            f"다음 질문에 대해 실시간 웹 검색을 통해 최신 정보를 정확하고 간결하게 한국어로 답하세요 (마크다운 ** 기호 금지):\n{q}"
        )
        return result

    if name == "generate_image":
        prompt = str(args.get("prompt", ""))
        ratio = str(args.get("aspect_ratio", "1:1"))
        img_bytes = await gemini_service.generate_image_bytes(prompt, aspect_ratio=ratio)
        out_dir = Path("/app/data/generated") if Path("/app/data").exists() else Path("data/generated")
        out_dir.mkdir(parents=True, exist_ok=True)
        img_path = out_dir / f"gen_{int(time.time())}.png"
        img_path.write_bytes(img_bytes)
        side_effects["photo_path"] = str(img_path)
        return json.dumps({"status": "generated", "prompt": prompt}, ensure_ascii=False)

    if name == "generate_voice_tts":
        text_to_speak = str(args.get("text", ""))
        wav_bytes = await gemini_service.generate_tts_bytes(text_to_speak)
        out_dir = Path("/app/data/generated") if Path("/app/data").exists() else Path("data/generated")
        out_dir.mkdir(parents=True, exist_ok=True)
        audio_path = out_dir / f"tts_{int(time.time())}.wav"
        audio_path.write_bytes(wav_bytes)
        side_effects["audio_path"] = str(audio_path)
        return json.dumps({"status": "generated_audio", "text": text_to_speak}, ensure_ascii=False)

    if name == "summarize_webpage":
        url = str(args.get("url", ""))
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        title = (soup.title.string.strip() if soup.title and soup.title.string else url)[:200]
        body = " ".join(p.get_text(" ", strip=True) for p in soup.find_all(["p", "h1", "h2", "li"]))[:5000]
        return json.dumps({"title": title, "content": body}, ensure_ascii=False)

    if name == "summarize_youtube":
        url = str(args.get("url", ""))
        m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", url)
        if not m:
            return json.dumps({"error": "유효한 YouTube URL이 아닙니다."}, ensure_ascii=False)
        transcript = await asyncio.to_thread(
            lambda: YouTubeTranscriptApi.get_transcript(m.group(1), languages=["ko", "en", "th"])
        )
        full_text = " ".join(c["text"] for c in transcript)[:6000]
        return json.dumps({"video_id": m.group(1), "transcript": full_text}, ensure_ascii=False)

    return json.dumps({"error": f"Unknown tool: {name}"}, ensure_ascii=False)


async def run_gemini_agent(user_text: str, platform: str) -> UnifiedReply:
    """Universal Gemini Function-Calling agent loop supporting any natural-language request."""
    tz = ZoneInfo(get_settings().default_timezone)
    now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M (%A)")
    system_prompt = (
        f"당신은 '박하민 AI 비서'입니다. 현재 시각(KST): {now_str}.\n"
        f"- 사용자가 가계부, 할 일(등록/조회/삭제), 구독(등록/조회/취소), 항공편(실시간 가격조회/알림등록/목록/삭제), "
        f"무료체험·쿠폰(등록/조회/최적쿠폰 추천/완료), 환율, 실시간 웹 검색, 이미지 생성, 음성 읽기(TTS), 웹/유튜브 요약 등 "
        f"어떤 요청을 하든 제공된 도구를 적극 호출해 직접 해결하세요.\n"
        f"- 항공편 조회 시 '구글 플라이트에서 직접 확인하세요' 같은 말은 절대 하지 말고, 도구가 찾아온 실시간 가격대와 항공사 정보를 직접 정리해 알려주세요.\n"
        f"- 답변에 ** (별표 마크다운) 기호를 절대 쓰지 마세요. 깔끔한 일반 텍스트와 이모지·줄바꿈만 사용하세요."
    )

    model = get_settings().gemini_model_fast
    interaction = await asyncio.to_thread(
        gemini_service._create_interaction_sync,
        model=model,
        input=user_text,
        system_instruction=system_prompt,
        tools=TOOL_DECLARATIONS,
        store=True,
    )
    await gemini_service._log_usage(model, interaction)

    # Multi-step tool execution loop (up to 4 tool rounds)
    side_effects: dict[str, Any] = {}
    for _ in range(4):
        fn_calls = [s for s in (getattr(interaction, "steps", None) or []) if getattr(s, "type", None) == "function_call"]
        if not fn_calls:
            break

        tool_results = []
        for fc in fn_calls:
            fn_name = fc.name
            fn_args = fc.arguments or {}
            logger.info("Agent tool call: %s(%s)", fn_name, fn_args)
            try:
                res_str = await _execute_tool(fn_name, fn_args, platform, side_effects)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Tool %s failed: %s", fn_name, exc)
                res_str = json.dumps({"error": str(exc)}, ensure_ascii=False)
            tool_results.append(
                {
                    "type": "function_result",
                    "call_id": fc.id,
                    "name": fn_name,
                    "result": res_str,
                }
            )

        interaction = await asyncio.to_thread(
            gemini_service._create_interaction_sync,
            model=model,
            previous_interaction_id=interaction.id,
            input=tool_results,
            system_instruction=system_prompt,
            tools=TOOL_DECLARATIONS,
            store=True,
        )
        await gemini_service._log_usage(model, interaction)

    reply_text = (interaction.output_text or "").strip() or "요청을 처리했습니다!"
    return UnifiedReply(
        text=reply_text,
        photo_path=side_effects.get("photo_path"),
        audio_path=side_effects.get("audio_path"),
        coupon_timer_id=side_effects.get("coupon_timer_id"),
        coupon_timer_title=side_effects.get("coupon_timer_title"),
    )
