"""One-off DB role bootstrap: ``python -m scripts.dbbootstrap``.

Runs as the DDL-capable master user (``DB__USERNAME`` / ``DB__PASSWORD`` of the RDS-managed master
secret) and creates or updates the least-privilege runtime role ``autoapply_app`` whose password
arrives in ``APP_DB_PASSWORD``. The role gets DML only: no DDL, no CREATE on the schema. Idempotent;
safe to rerun (also resets the role's password, which is the rotation path).
"""

import asyncio
import os
import sys

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.config.connections import build_database_url
from app.config.settings import get_settings
from app.db.session import engine_kwargs

logger = structlog.get_logger(__name__)

APP_ROLE = "autoapply_app"


async def bootstrap(conn: AsyncConnection, *, app_password: str, role: str = APP_ROLE) -> None:
    """Create/refresh ``role`` and grant DML on current and future objects of the public schema."""
    if not app_password:
        raise ValueError("APP_DB_PASSWORD must be set")
    # DDL cannot bind parameters, so quoting is done server-side with format(%I / %L).
    exists = (
        await conn.execute(
            text("SELECT 1 FROM pg_roles WHERE rolname = CAST(:r AS text)"), {"r": role}
        )
    ).scalar()
    verb = "ALTER ROLE %I LOGIN PASSWORD %L" if exists else "CREATE ROLE %I LOGIN PASSWORD %L"
    stmt = (
        await conn.execute(
            text(f"SELECT format('{verb}', CAST(:r AS text), CAST(:p AS text))"),
            {"r": role, "p": app_password},
        )
    ).scalar_one()
    # exec_driver_sql, not text(): the statement embeds the password, and text() would parse a
    # ':name' inside it as a bind parameter. format(%L) already escapes quotes/backslashes.
    await conn.exec_driver_sql(stmt)

    dbname = (await conn.execute(text("SELECT current_database()"))).scalar_one()
    templates = [
        "GRANT CONNECT ON DATABASE %I TO %I",
        "GRANT USAGE ON SCHEMA public TO %I",
        "REVOKE CREATE ON SCHEMA public FROM %I",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I",
        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public"
        " GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %I",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE ON TYPES TO %I",
    ]
    for tpl in templates:
        if "DATABASE" in tpl:
            q = text(f"SELECT format('{tpl}', CAST(:d AS text), CAST(:r AS text))")
            params = {"d": dbname, "r": role}
        else:
            q = text(f"SELECT format('{tpl}', CAST(:r AS text))")
            params = {"r": role}
        await conn.exec_driver_sql((await conn.execute(q, params)).scalar_one())
    logger.info("dbbootstrap_done", role=role, database=dbname)


async def run() -> None:
    settings = get_settings()
    url = build_database_url(settings)
    engine = create_async_engine(url, **engine_kwargs(url, settings.db))
    try:
        async with engine.begin() as conn:
            await bootstrap(conn, app_password=os.environ.get("APP_DB_PASSWORD", ""))
    finally:
        await engine.dispose()


def main() -> int:
    try:
        asyncio.run(run())
    except Exception as exc:
        # Never echo the driver message: failed DDL statements embed the role password.
        logger.error("dbbootstrap_failed", error_type=type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
