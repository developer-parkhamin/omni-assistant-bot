from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


class Base(DeclarativeBase):
    pass


def _ensure_sqlite_dir(url: str) -> None:
    if url.startswith("sqlite"):
        # Extract relative/absolute path after sqlite+aiosqlite:///
        raw_path = url.split("///", 1)[-1]
        if raw_path and raw_path != ":memory:":
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)


settings = get_settings()
_ensure_sqlite_dir(settings.database_url)

engine = create_async_engine(
    settings.database_url,
    echo=False,
    future=True,
    pool_pre_ping=True,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def init_db() -> None:
    # Import models so Base.metadata registers every table
    from app.database import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Lightweight SQLite migration for new columns on existing volumes
        if settings.database_url.startswith("sqlite"):
            res = await conn.execute(text("PRAGMA table_info(subscriptions)"))
            cols = {row[1] for row in res.fetchall()}
            if "skip_weekends" not in cols:
                await conn.execute(
                    text("ALTER TABLE subscriptions ADD COLUMN skip_weekends BOOLEAN DEFAULT 0")
                )
            res2 = await conn.execute(text("PRAGMA table_info(trials_coupons)"))
            cols2 = {row[1] for row in res2.fetchall()}
            if "price_krw" not in cols2:
                await conn.execute(
                    text("ALTER TABLE trials_coupons ADD COLUMN price_krw FLOAT DEFAULT 0")
                )
            if "image_path" not in cols2:
                await conn.execute(
                    text("ALTER TABLE trials_coupons ADD COLUMN image_path VARCHAR(300)")
                )


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session
