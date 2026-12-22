"""Async SQLAlchemy engine and session factory."""

import ssl
from collections.abc import AsyncGenerator
from typing import Any

from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config.connections import build_database_url
from app.config.settings import DatabaseSettings, get_settings

_settings = get_settings()


def _ssl_context(db: DatabaseSettings) -> ssl.SSLContext | None:
    """asyncpg TLS context: verify-full checks chain + hostname, require only encrypts."""
    if db.ssl_mode == "verify-full":
        ctx = ssl.create_default_context(cafile=db.ssl_ca_file or None)
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        return ctx
    if db.ssl_mode == "require":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return None


def engine_kwargs(database_url: str | URL, db: DatabaseSettings | None = None) -> dict[str, Any]:
    """Extra engine kwargs per dialect.

    asyncpg sessions are pinned to UTC so ``server_default=func.now()`` writes UTC into the
    naive-UTC timestamp columns regardless of the server's configured time zone. When ``db``
    is given, TLS (``ssl_mode``) and pool sizing are applied for asyncpg URLs.
    """
    if not make_url(database_url).drivername.startswith("postgresql+asyncpg"):
        return {}
    connect_args: dict[str, Any] = {"server_settings": {"timezone": "UTC"}}
    kwargs: dict[str, Any] = {"connect_args": connect_args}
    if db is not None:
        ctx = _ssl_context(db)
        if ctx is not None:
            connect_args["ssl"] = ctx
        kwargs.update(
            pool_size=db.pool_size,
            max_overflow=db.max_overflow,
            pool_recycle=db.pool_recycle_s,
        )
    return kwargs


_db_url = build_database_url(_settings)
engine = create_async_engine(
    _db_url,
    # Never echo SQL: bound parameters carry password hashes, token hashes, emails and resume text.
    echo=False,
    pool_pre_ping=True,
    **engine_kwargs(_db_url, _settings.db),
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
