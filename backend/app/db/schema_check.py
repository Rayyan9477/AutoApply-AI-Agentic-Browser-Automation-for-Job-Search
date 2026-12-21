"""Startup check: the database must be at the code's alembic head."""

from __future__ import annotations

from pathlib import Path

import structlog
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config.settings import Environment, get_settings

logger = structlog.get_logger(__name__)

_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def code_head() -> str | None:
    """Head revision of the migration scripts shipped in this package (no alembic.ini)."""
    cfg = Config()
    cfg.set_main_option("script_location", str(_MIGRATIONS_DIR))
    return ScriptDirectory.from_config(cfg).get_current_head()


def _is_missing_version_table(exc: DBAPIError, dialect: str) -> bool:
    """True only when the failure is a missing alembic_version table (not connectivity)."""
    if dialect == "sqlite":
        return "no such table" in str(exc.orig).lower()
    code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
    if code is None:  # asyncpg wraps the driver error; its SQLSTATE sits on __cause__
        code = getattr(getattr(exc.orig, "__cause__", None), "sqlstate", None)
    return code == "42P01"  # undefined_table


async def assert_schema_at_head(engine: AsyncEngine) -> None:
    """Fail (production) or log CRITICAL (elsewhere) when DB revision != code head.

    Skipped when ``alembic_version`` does not exist on SQLite (tests use create_all).
    """
    head = code_head()
    current: str | None
    try:
        async with engine.connect() as conn:
            current = (
                await conn.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar_one_or_none()
    except DBAPIError as exc:
        if not _is_missing_version_table(exc, engine.dialect.name):
            # Connection / auth / TLS / timeout failures are NOT "no version recorded".
            logger.critical("db_unreachable", error=str(exc)[:200])
            raise
        if engine.dialect.name == "sqlite":
            return
        current = None
    if current == head:
        return
    logger.critical("db_schema_not_at_head", db_revision=current, code_head=head)
    if get_settings().environment == Environment.PRODUCTION:
        raise RuntimeError("Database schema is not at head; run migrations")
