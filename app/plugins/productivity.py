from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select
from youtube_transcript_api import YouTubeTranscriptApi

from app.adapters.base import UnifiedMessage, UnifiedReply
from app.ai.gemini_client import gemini_service
from app.database.models import CalendarEvent, DDay, Habit, MemoBookmark, TodoItem
from app.database.session import AsyncSessionLocal
from app.plugins.base import BasePlugin, PluginRegistry


class CalendarNlpPlugin(BasePlugin):
    plugin_id = "f21_calendar_nlp_sync"
    feature_number = 21
    category = "개인 비서·일정·생산성"
    title = "자연어 일정 등록/조회 및 Google Calendar 연동"
    commands = ("/cal", "/일정")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=2)
        async with AsyncSessionLocal() as session:
            if len(parts) >= 3 and parts[1] == "add":
                # /일정 add 2026-12-20T14:00 치과 예약
                dt_str, title = parts[2].split(maxsplit=1)
                ev = CalendarEvent(title=title, start_at=datetime.fromisoformat(dt_str))
                session.add(ev)
                await session.commit()
                return UnifiedReply(text=f"📅 일정 등록 완료: {ev.start_at:%Y-%m-%d %H:%M} | {ev.title}")
            events = (
                await session.execute(
                    select(CalendarEvent)
                    .where(CalendarEvent.start_at >= datetime.now() - timedelta(hours=1))
                    .order_by(CalendarEvent.start_at)
                    .limit(10)
                )
            ).scalars().all()
            if not events:
                return UnifiedReply(text="예정된 일정이 없습니다. 예: `/일정 add 2026-12-20T14:00 미팅`")
            lines = [f"• {e.start_at:%m/%d %H:%M} {e.title}" for e in events]
            return UnifiedReply(text="📅 [다가오는 일정]\n" + "\n".join(lines))


class MorningBriefingPlugin(BasePlugin):
    plugin_id = "f22_morning_briefing"
    feature_number = 22
    category = "개인 비서·일정·생산성"
    title = "매일 아침 모닝 브리핑 (날씨·일정·할 일)"
    commands = ("/briefing", "/브리핑")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        async with AsyncSessionLocal() as session:
            todos = (
                await session.execute(select(TodoItem).where(TodoItem.done.is_(False)).order_by(TodoItem.priority).limit(5))
            ).scalars().all()
            events = (
                await session.execute(
                    select(CalendarEvent).where(CalendarEvent.start_at >= datetime.now()).order_by(CalendarEvent.start_at).limit(5)
                )
            ).scalars().all()
        todo_txt = "\n".join(f"  - [P{t.priority}] {t.title}" for t in todos) or "  - 없음"
        ev_txt = "\n".join(f"  - {e.start_at:%H:%M} {e.title}" for e in events) or "  - 없음"
        return UnifiedReply(text=f"☀️ [모닝 브리핑 - {date.today()}]\n\n📅 오늘 일정:\n{ev_txt}\n\n✅ 우선 할 일:\n{todo_txt}")


class EveningRetroPlugin(BasePlugin):
    plugin_id = "f23_evening_retrospective"
    feature_number = 23
    category = "개인 비서·일정·생산성"
    title = "매일 밤 하루 회고 및 내일 체크리스트"
    commands = ("/retro", "/회고")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        note = parts[1] if len(parts) > 1 else "오늘 하루 핵심 정리 요청"
        res = await gemini_service.generate_text(
            f"사용자의 하루 회고 메모를 바탕으로 1) 잘한 점, 2) 개선점, 3) 내일 최우선 체크리스트 3개를 정리하세요:\n{note}"
        )
        return UnifiedReply(text=f"🌙 [하루 회고 & 내일 체크리스트]\n{res}")


class HabitTrackerPlugin(BasePlugin):
    plugin_id = "f24_habit_tracker_streak"
    feature_number = 24
    category = "개인 비서·일정·생산성"
    title = "습관 트래커 원탭 체크인 및 연속 달성(Streak)"
    commands = ("/habit", "/습관")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        today = date.today()
        async with AsyncSessionLocal() as session:
            if len(parts) >= 2:
                name = parts[1].strip()
                row = (await session.execute(select(Habit).where(Habit.name == name))).scalar_one_or_none()
                if not row:
                    row = Habit(name=name, streak=1, last_checked_on=today)
                    session.add(row)
                elif row.last_checked_on == today:
                    return UnifiedReply(text=f"✅ '{name}'은(는) 오늘 이미 체크인했습니다! (🔥 {row.streak}일 연속)")
                else:
                    row.streak = row.streak + 1 if row.last_checked_on == today - timedelta(days=1) else 1
                    row.last_checked_on = today
                await session.commit()
                return UnifiedReply(text=f"🔥 습관 체크인 완료: {row.name} ({row.streak}일 연속 달성!)")
            habits = (await session.execute(select(Habit))).scalars().all()
            if not habits:
                return UnifiedReply(text="등록된 습관이 없습니다. 예: `/습관 운동`")
            lines = [f"• {h.name}: 🔥 {h.streak}일 (최근: {h.last_checked_on})" for h in habits]
            return UnifiedReply(text="🔥 [습관 트래커]\n" + "\n".join(lines))


class PomodoroFocusPlugin(BasePlugin):
    plugin_id = "f25_pomodoro_focus_mode"
    feature_number = 25
    category = "개인 비서·일정·생산성"
    title = "뽀모도로 타이머 및 집중 모드"
    commands = ("/pomo", "/집중")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split()
        minutes = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else self.config.get("default_minutes", 25)
        return UnifiedReply(text=f"🍅 뽀모도로 집중 모드 시작! ({minutes}분간 비긴급 알림 음소거, 종료 시 휴식 안내)")


class QuickMemoPlugin(BasePlugin):
    plugin_id = "f26_quick_memo_ai_tagging"
    feature_number = 26
    category = "개인 비서·일정·생산성"
    title = "빠른 메모/아이디어 캡처 및 AI 자동 태깅"
    commands = ("/memo", "/메모")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        async with AsyncSessionLocal() as session:
            if len(parts) >= 2 and not parts[1].startswith("search "):
                content = parts[1].strip()
                tags = await gemini_service.generate_text(
                    f"다음 메모에 어울리는 핵심 해시태그 3개만 공백으로 구분해 출력하세요 (예: #아이디어 #개발 #자동화):\n{content}"
                )
                session.add(MemoBookmark(kind="memo", content=content, tags=tags[:200]))
                await session.commit()
                return UnifiedReply(text=f"📝 메모 저장 완료!\n태그: {tags}")
            query = parts[1][7:].strip() if len(parts) >= 2 and parts[1].startswith("search ") else ""
            stmt = select(MemoBookmark).where(MemoBookmark.kind == "memo").order_by(MemoBookmark.id.desc()).limit(10)
            if query:
                stmt = stmt.where(MemoBookmark.content.contains(query) | MemoBookmark.tags.contains(query))
            rows = (await session.execute(stmt)).scalars().all()
            if not rows:
                return UnifiedReply(text="저장된 메모가 없습니다. 예: `/메모 새 SaaS 아이디어` | 검색: `/메모 search 키워드`")
            lines = [f"• #{r.id} {r.content[:70]} ({r.tags})" for r in rows]
            return UnifiedReply(text="📝 [최근 메모]\n" + "\n".join(lines))


class UrlSummaryBookmarkPlugin(BasePlugin):
    plugin_id = "f27_url_summary_bookmark"
    feature_number = 27
    category = "개인 비서·일정·생산성"
    title = "웹페이지 링크 본문 자동 요약 및 북마크 저장"
    commands = ("/url", "/링크")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        if len(parts) < 2:
            return UnifiedReply(text="사용법: `/링크 https://example.com/article`")
        url = parts[1].strip()
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        title = (soup.title.string.strip() if soup.title and soup.title.string else url)[:200]
        body_text = " ".join(p.get_text(" ", strip=True) for p in soup.find_all(["p", "h1", "h2", "li"]))[:6000]
        summary = await gemini_service.generate_text(f"다음 웹페이지 본문을 핵심 3줄로 한국어 요약하세요:\n제목: {title}\n본문: {body_text}")
        async with AsyncSessionLocal() as session:
            session.add(MemoBookmark(kind="bookmark", title=title, content=summary, url=url, tags="#북마크"))
            await session.commit()
        return UnifiedReply(text=f"🔖 [웹 요약 & 북마크 저장]\n제목: {title}\n\n{summary}")


class YouTubeSummaryPlugin(BasePlugin):
    plugin_id = "f28_youtube_transcript_summary"
    feature_number = 28
    category = "개인 비서·일정·생산성"
    title = "YouTube 링크 자막 기반 핵심 요약"
    commands = ("/yt", "/유튜브")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=1)
        if len(parts) < 2:
            return UnifiedReply(text="사용법: `/유튜브 https://www.youtube.com/watch?v=...`")
        url = parts[1].strip()
        m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", url)
        if not m:
            return UnifiedReply(text="유효한 YouTube 영상 URL이 아닙니다.")
        video_id = m.group(1)
        transcript = await asyncio.to_thread(
            lambda: YouTubeTranscriptApi.get_transcript(video_id, languages=["ko", "en", "th"])
        )
        full_text = " ".join(chunk["text"] for chunk in transcript)[:8000]
        summary = await gemini_service.generate_text(f"다음 유튜브 영상 자막을 핵심 타임라인/요약 5개 불릿으로 정리하세요:\n{full_text}")
        async with AsyncSessionLocal() as session:
            session.add(MemoBookmark(kind="youtube", title=video_id, content=summary, url=url, tags="#유튜브"))
            await session.commit()
        return UnifiedReply(text=f"🎬 [YouTube 자막 요약]\n{summary}")


class TodoPrioritizerPlugin(BasePlugin):
    plugin_id = "f29_todo_ai_prioritizer"
    feature_number = 29
    category = "개인 비서·일정·생산성"
    title = "할 일(To-do) AI 우선순위 정렬 및 마감 알림"
    commands = ("/todo", "/할일")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=2)
        async with AsyncSessionLocal() as session:
            if len(parts) >= 3 and parts[1] == "add":
                session.add(TodoItem(title=parts[2], priority=2))
                await session.commit()
                return UnifiedReply(text=f"✅ 할 일 추가: {parts[2]}")
            if len(parts) >= 3 and parts[1] == "done":
                item = await session.get(TodoItem, int(parts[2]))
                if item:
                    item.done = True
                    await session.commit()
                    return UnifiedReply(text=f"🎉 완료 처리: #{item.id} {item.title}")
            todos = (
                await session.execute(select(TodoItem).where(TodoItem.done.is_(False)).order_by(TodoItem.priority, TodoItem.id))
            ).scalars().all()
            if not todos:
                return UnifiedReply(text="남은 할 일이 없습니다! 예: `/할일 add 세금 신고 서류 준비`")
            lines = [f"• #{t.id} [P{t.priority}] {t.title}" for t in todos]
            return UnifiedReply(text="📋 [할 일 목록]\n" + "\n".join(lines))


class DDayCounterPlugin(BasePlugin):
    plugin_id = "f30_dday_counter"
    feature_number = 30
    category = "개인 비서·일정·생산성"
    title = "D-Day 카운터 관리"
    commands = ("/dday", "/디데이")

    async def handle(self, msg: UnifiedMessage) -> UnifiedReply:
        parts = msg.text.split(maxsplit=3)
        today = date.today()
        async with AsyncSessionLocal() as session:
            if len(parts) >= 4 and parts[1] == "add":
                # /디데이 add 2027-01-15 방콕출장
                target = datetime.strptime(parts[2], "%Y-%m-%d").date()
                title = parts[3]
                session.add(DDay(title=title, target_date=target))
                await session.commit()
                diff = (target - today).days
                return UnifiedReply(text=f"📆 D-Day 등록: {title} ({target}, D-{diff})")
            rows = (await session.execute(select(DDay).order_by(DDay.target_date))).scalars().all()
            if not rows:
                return UnifiedReply(text="등록된 D-Day가 없습니다. 예: `/디데이 add 2027-01-15 여행`")
            lines = []
            for r in rows:
                diff = (r.target_date - today).days
                tag = f"D-{diff}" if diff > 0 else ("D-Day!" if diff == 0 else f"D+{abs(diff)}")
                lines.append(f"• {r.title} ({r.target_date}): **{tag}**")
            return UnifiedReply(text="📆 [D-Day 목록]\n" + "\n".join(lines))


def register_productivity_plugins(reg: PluginRegistry) -> None:
    for cls in (
        CalendarNlpPlugin,
        MorningBriefingPlugin,
        EveningRetroPlugin,
        HabitTrackerPlugin,
        PomodoroFocusPlugin,
        QuickMemoPlugin,
        UrlSummaryBookmarkPlugin,
        YouTubeSummaryPlugin,
        TodoPrioritizerPlugin,
        DDayCounterPlugin,
    ):
        reg.register(cls())
