"""Async SQLAlchemy engine and session factory."""

from collections.abc import AsyncGenerator
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config.settings import get_settings

_settings = get_settings()


def engine_kwargs(database_url: str) -> dict[str, Any]:
    """Extra engine kwargs per dialect.

    asyncpg sessions are pinned to UTC so ``server_default=func.now()`` writes UTC into the
    naive-UTC timestamp columns regardless of the server's configured time zone.
    """
    if database_url.startswith("postgresql+asyncpg"):
        return {"connect_args": {"server_settings": {"timezone": "UTC"}}}
    return {}


engine = create_async_engine(
    _settings.database_url,
    echo=_settings.environment.value == "development",
    pool_pre_ping=True,
    **engine_kwargs(_settings.database_url),
)

async_session_factory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield an async database session with automatic cleanup.

    Usage as a FastAPI dependency:
        async def my_route(db: AsyncSession = Depends(get_db)): ...
    """
    async with async_session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
