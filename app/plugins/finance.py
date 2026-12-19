from __future__ import annotations

import csv
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import extract, func, select

from app.adapters.base import UnifiedMessage, UnifiedReply
from app.ai.gemini_client import gemini_service
from app.core.ledger import convert_to_krw, parse_and_record_nlp_expense
from app.database.models import Budget, LedgerEntry, Receivable, SavingsGoal, Subscription
from app.database.session import AsyncSessionLocal
from app.plugins.base import BasePlugin, PluginRegistry


class MultiCurrencyFxPlugin(BasePlugin):
    plugin_id = "f01_multi_currency_fx"
    feature_number = 1
    category = "가계부·자산·결제"
    title = "다중 통화 실시간 환율 환산"
    commands = ("/fx", "/환율")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split()
        if len(parts) < 3:
            return UnifiedReply(text="사용법: `/fx 65 THB` 또는 `/환율 100 USD`")
        amount = float(parts[1])
        currency = parts[2].upper()
        krw = await convert_to_krw(amount, currency)
        return UnifiedReply(text=f"💱 {amount:,.2f} {currency} ≈ {krw:,.0f} KRW")


class ReceiptSplitPlugin(BasePlugin):
    plugin_id = "f02_receipt_item_split"
    feature_number = 2
    category = "가계부·자산·결제"
    title = "영수증 사진 품목별 자동 분할 기록"
    commands = ("/receipt", "/영수증")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        return UnifiedReply(text="🧾 영수증이나 결제 알림 캡처 이미지를 그대로 전송하시면 품목별로 자동 분할 기록합니다.")


class SmsPaymentWebhookPlugin(BasePlugin):
    plugin_id = "f03_sms_payment_webhook"
    feature_number = 3
    category = "가계부·자산·결제"
    title = "카드사/은행 결제 SMS 웹훅 자동 연동"
    commands = ("/sms_test",)

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        sample = msg.text.replace("/sms_test", "").strip()
        if not sample:
            return UnifiedReply(text="POST `/webhook/sms-payment` (Header: `X-SMS-Secret`)로 카드 결제 문자를 전송하면 자동 기록됩니다.")
        return await parse_and_record_nlp_expense(msg.platform, sample)


class CategoryBudgetPlugin(BasePlugin):
    plugin_id = "f04_category_budget_alerts"
    feature_number = 4
    category = "가계부·자산·결제"
    title = "카테고리별 월간 예산 설정 및 80%/100% 경고"
    commands = ("/budget", "/예산")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split()
        async with AsyncSessionLocal() as session:
            if len(parts) >= 3:
                cat, limit_krw = parts[1], float(parts[2])
                row = (await session.execute(select(Budget).where(Budget.category == cat))).scalar_one_or_none()
                if row:
                    row.monthly_limit_krw = limit_krw
                else:
                    session.add(Budget(category=cat, monthly_limit_krw=limit_krw))
                await session.commit()
                return UnifiedReply(text=f"✅ [{cat}] 월 예산이 {limit_krw:,.0f}원으로 설정되었습니다.")
            rows = (await session.execute(select(Budget))).scalars().all()
            if not rows:
                return UnifiedReply(text="설정된 예산이 없습니다. 예: `/예산 식비 500000`")
            lines = [f"• {r.category}: 월 {r.monthly_limit_krw:,.0f}원" for r in rows]
            return UnifiedReply(text="📊 [카테고리별 월 예산]\n" + "\n".join(lines))


class SubscriptionAlertPlugin(BasePlugin):
    plugin_id = "f05_subscription_d3_alert"
    feature_number = 5
    category = "가계부·자산·결제"
    title = "정기 구독료 결제일 D-3 자동 알림"
    commands = ("/sub", "/구독")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split()
        async with AsyncSessionLocal() as session:
            if len(parts) >= 5 and parts[1] == "add":
                # /sub add ChatGPT 20 USD 15
                sub = Subscription(
                    name=parts[2],
                    amount=float(parts[3]),
                    currency=parts[4].upper(),
                    billing_day=int(parts[5]) if len(parts) > 5 else 1,
                )
                session.add(sub)
                await session.commit()
                return UnifiedReply(text=f"🔁 구독 등록: {sub.name} ({sub.amount} {sub.currency}, 매월 {sub.billing_day}일)")
            subs = (await session.execute(select(Subscription).where(Subscription.active.is_(True)))).scalars().all()
            if not subs:
                return UnifiedReply(text="등록된 구독이 없습니다. 예: `/sub add Cursor 20 USD 15`")
            lines = [
                f"• {s.name}: {s.amount:,.2f} {s.currency} (매월 {s.billing_day}일{' · 영업일적용' if getattr(s, 'skip_weekends', False) else ''})"
                for s in subs
            ]
            return UnifiedReply(text="🔁 [정기 구독 목록]\n" + "\n".join(lines))


class PeriodicReportPlugin(BasePlugin):
    plugin_id = "f06_periodic_expense_reports"
    feature_number = 6
    category = "가계부·자산·결제"
    title = "일일/주간/월간 지출 요약 리포트"
    commands = ("/report", "/리포트", "/지출")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split()
        period = parts[1] if len(parts) > 1 else "month"
        today = date.today()
        if period in ("day", "today", "오늘"):
            start = today
            label = "오늘"
        elif period in ("week", "주간"):
            start = today - timedelta(days=7)
            label = "최근 7일"
        else:
            start = today.replace(day=1)
            label = f"{today.year}-{today.month:02d}"

        async with AsyncSessionLocal() as session:
            rows = (
                await session.execute(
                    select(LedgerEntry.category, func.sum(LedgerEntry.amount_krw))
                    .where(LedgerEntry.entry_type == "expense", LedgerEntry.occurred_on >= start)
                    .group_by(LedgerEntry.category)
                )
            ).all()

        if not rows:
            return UnifiedReply(text=f"📭 {label} 지출 내역이 없습니다.")
        total = sum(r[1] for r in rows)
        lines = [f"• {cat}: {amt:,.0f}원 ({amt / total * 100:.1f}%)" for cat, amt in sorted(rows, key=lambda x: -x[1])]
        return UnifiedReply(text=f"📊 [{label} 지출 요약]\n총 지출: {total:,.0f}원\n\n" + "\n".join(lines))


class FixedVsVariableFeedbackPlugin(BasePlugin):
    plugin_id = "f07_fixed_vs_variable_feedback"
    feature_number = 7
    category = "가계부·자산·결제"
    title = "고정비 vs 변동비 분류 및 AI 절약 피드백"
    commands = ("/saving_tip", "/절약분석")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        start = date.today().replace(day=1)
        async with AsyncSessionLocal() as session:
            entries = (
                await session.execute(
                    select(LedgerEntry).where(LedgerEntry.entry_type == "expense", LedgerEntry.occurred_on >= start)
                )
            ).scalars().all()
        if not entries:
            return UnifiedReply(text="이번 달 지출 데이터가 부족합니다.")
        fixed = sum(e.amount_krw for e in entries if e.is_fixed_cost)
        variable = sum(e.amount_krw for e in entries if not e.is_fixed_cost)
        summary = f"고정비: {fixed:,.0f}원, 변동비: {variable:,.0f}원. 주요 항목: " + ", ".join(
            f"{e.merchant}({e.category}:{e.amount_krw:,.0f}원)" for e in entries[:25]
        )
        feedback = await gemini_service.generate_text(
            f"다음 이번 달 지출 데이터를 보고 고정비/변동비 비율 평가와 실천 가능한 절약 포인트 3가지를 한국어로 제시하세요.\n{summary}"
        )
        return UnifiedReply(text=f"💡 [고정비 vs 변동비 AI 분석]\n• 고정비: {fixed:,.0f}원\n• 변동비: {variable:,.0f}원\n\n{feedback}")


class DutchPayReceivablePlugin(BasePlugin):
    plugin_id = "f08_dutch_pay_receivables"
    feature_number = 8
    category = "가계부·자산·결제"
    title = "더치페이/정산 계산기 및 미수금 체크리스트"
    commands = ("/dutch", "/정산")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split()
        async with AsyncSessionLocal() as session:
            if len(parts) >= 4 and parts[1] == "add":
                # /정산 add 민수 25000 저녁식사
                rec = Receivable(
                    person_name=parts[2],
                    amount_krw=float(parts[3]),
                    description=" ".join(parts[4:]) or "정산",
                )
                session.add(rec)
                await session.commit()
                return UnifiedReply(text=f"🧾 미수금 등록: {rec.person_name} {rec.amount_krw:,.0f}원 ({rec.description})")
            if len(parts) >= 3 and parts[1] == "done":
                rec = await session.get(Receivable, int(parts[2]))
                if rec:
                    rec.settled = True
                    await session.commit()
                    return UnifiedReply(text=f"✅ 정산 완료 처리: #{rec.id} {rec.person_name}")
            if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                total, n = int(parts[1]), int(parts[2])
                return UnifiedReply(text=f"🧮 더치페이: 총 {total:,}원 ÷ {n}명 = 1인당 {total / n:,.0f}원")
            rows = (await session.execute(select(Receivable).where(Receivable.settled.is_(False)))).scalars().all()
            if not rows:
                return UnifiedReply(text="미수금이 없습니다. 계산: `/정산 120000 4` | 등록: `/정산 add 이름 금액 내용`")
            lines = [f"• #{r.id} {r.person_name}: {r.amount_krw:,.0f}원 ({r.description})" for r in rows]
            return UnifiedReply(text="🧾 [미수금 체크리스트]\n" + "\n".join(lines))


class SavingsGoalPlugin(BasePlugin):
    plugin_id = "f09_savings_goal_progress"
    feature_number = 9
    category = "가계부·자산·결제"
    title = "목표 저축액/시드머니 달성률 프로그레스 바"
    commands = ("/goal", "/저축")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split()
        async with AsyncSessionLocal() as session:
            if len(parts) >= 4 and parts[1] == "set":
                name, target = parts[2], float(parts[3])
                current = float(parts[4]) if len(parts) > 4 else 0.0
                row = (await session.execute(select(SavingsGoal).where(SavingsGoal.name == name))).scalar_one_or_none()
                if row:
                    row.target_krw, row.current_krw = target, current
                else:
                    session.add(SavingsGoal(name=name, target_krw=target, current_krw=current))
                await session.commit()
                return UnifiedReply(text=f"🎯 저축 목표 저장: {name} ({current:,.0f} / {target:,.0f}원)")
            goals = (await session.execute(select(SavingsGoal))).scalars().all()
            if not goals:
                return UnifiedReply(text="등록된 저축 목표가 없습니다. 예: `/저축 set 시드머니 100000000 35000000`")
            lines = []
            for g in goals:
                pct = min(100.0, (g.current_krw / g.target_krw * 100) if g.target_krw else 0.0)
                filled = int(pct // 10)
                bar = "█" * filled + "░" * (10 - filled)
                lines.append(f"• {g.name}: [{bar}] {pct:.1f}% ({g.current_krw:,.0f} / {g.target_krw:,.0f}원)")
            return UnifiedReply(text="🎯 [저축 목표 달성률]\n" + "\n".join(lines))


class ExpenseExportPlugin(BasePlugin):
    plugin_id = "f10_expense_csv_excel_export"
    feature_number = 10
    category = "가계부·자산·결제"
    title = "월간 지출 내역 CSV/Excel 내보내기"
    commands = ("/export", "/내보내기")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        today = date.today()
        out_dir = Path("data/exports")
        out_dir.mkdir(parents=True, exist_ok=True)
        csv_path = out_dir / f"ledger_{today.year}_{today.month:02d}.csv"

        async with AsyncSessionLocal() as session:
            rows = (
                await session.execute(
                    select(LedgerEntry).where(
                        extract("year", LedgerEntry.occurred_on) == today.year,
                        extract("month", LedgerEntry.occurred_on) == today.month,
                    )
                )
            ).scalars().all()

        with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["날짜", "유형", "가맹점", "품목", "카테고리", "금액", "통화", "KRW환산", "결제수단", "고정비"])
            for r in rows:
                writer.writerow([
                    r.occurred_on.isoformat(), r.entry_type, r.merchant, r.item_name or "",
                    r.category, r.amount, r.currency, r.amount_krw, r.payment_method, r.is_fixed_cost,
                ])
        return UnifiedReply(
            text=f"📁 {today.year}-{today.month:02d} 가계부 내역 ({len(rows)}건)을 내보냈습니다.",
            file_path=str(csv_path),
        )


def register_finance_plugins(reg: PluginRegistry) -> None:
    for cls in (
        MultiCurrencyFxPlugin,
        ReceiptSplitPlugin,
        SmsPaymentWebhookPlugin,
        CategoryBudgetPlugin,
        SubscriptionAlertPlugin,
        PeriodicReportPlugin,
        FixedVsVariableFeedbackPlugin,
        DutchPayReceivablePlugin,
        SavingsGoalPlugin,
        ExpenseExportPlugin,
    ):
        reg.register(cls())
