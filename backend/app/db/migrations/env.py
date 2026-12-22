"""Alembic migration environment for async SQLAlchemy."""

import asyncio
from logging.config import fileConfig
from typing import Any, Literal

import alembic_postgresql_enum  # noqa: F401  # registers enum autogenerate/sync hooks
from alembic import context
from alembic.autogenerate.api import AutogenContext
from sqlalchemy import pool
from sqlalchemy.engine import URL, Connection
from sqlalchemy.ext.asyncio import create_async_engine

from app.config.connections import build_database_url
from app.config.settings import get_settings
from app.db.session import engine_kwargs
from app.models import Base
from app.models.base import UTCDateTime

# Alembic Config object
config = context.config

# Build the URL from DB__* parts (or DATABASE_URL) so migrations target the same DB the app
# uses. The URL object is handed to the engine directly: it never round-trips through the
# ini section, where ConfigParser interpolation chokes on '%' in passwords.
_settings = get_settings()
db_url = build_database_url(_settings)

# Interpret the config file for Python logging
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Target metadata for autogenerate
target_metadata = Base.metadata


def render_item(type_: str, obj: Any, autogen_context: AutogenContext) -> str | Literal[False]:
    """Render ``UTCDateTime`` as plain ``sa.DateTime()`` so autogenerate never emits
    ``app.models.base.UTCDateTime()`` (the physical type is a naive DateTime)."""
    if type_ == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime()"
    return False


def migration_engine_kwargs(url: URL | str) -> dict[str, Any]:
    """TLS/connect args only: NullPool rejects the pool sizing kwargs."""
    kwargs = engine_kwargs(url, _settings.db)
    for key in ("pool_size", "max_overflow", "pool_recycle"):
        kwargs.pop(key, None)
    return kwargs


def offline_url(url: URL | str) -> str:
    """Offline-mode URL string handed straight to ``context.configure`` (no ini round-trip)."""
    return url.render_as_string(hide_password=False) if isinstance(url, URL) else url


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    Generates SQL scripts without connecting to the database.
    """
    url = offline_url(db_url)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        render_as_batch=True,
        render_item=render_item,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Execute migrations with the given connection."""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        render_as_batch=True,
        render_item=render_item,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode with async engine."""
    connectable = create_async_engine(
        db_url,
        poolclass=pool.NullPool,
        **migration_engine_kwargs(db_url),
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
