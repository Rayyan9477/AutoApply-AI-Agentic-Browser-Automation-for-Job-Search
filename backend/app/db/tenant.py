"""Per-user tenant isolation - fail-closed, the "cannot be forgotten" filter.

A request sets :data:`current_user_id` (via the ``get_tenant_db`` dependency); a
``do_orm_execute`` event then injects ``WHERE user_id = :uid`` into every ORM SELECT
touching a :class:`~app.models.base.TenantMixin` entity - including lazy/relationship
loads. ``current_user_id is None`` means UNSET, and an unset tenant FAILS CLOSED: an ORM
SELECT, UPDATE or DELETE on a tenant entity raises :class:`TenantScopeError` unless the
statement opts out with ``execution_options(skip_tenant_filter=True)`` or runs inside
:func:`tenant_bypass`. Worker and cron paths either opt out per statement (cross-tenant
work) or enter :func:`tenant_as` once they know the owner.

Notes (each covered by a regression test):
  * SELECTs are scoped by injection. UPDATE/DELETE get only the guard, never injection:
    callers add an explicit ``.where(Model.user_id == uid)`` or opt out.
  * INSERTs are not intercepted; ``create_*`` services must set ``user_id`` explicitly.

Importing this module registers the event listener as a side effect; it must be
imported at application startup (done in ``app.main``).
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

from sqlalchemy import Table, event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, with_loader_criteria
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.util import find_tables

from app.models.base import Base, TenantMixin

current_user_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_user_id", default=None
)
_bypass: contextvars.ContextVar[bool] = contextvars.ContextVar("tenant_bypass", default=False)


class TenantScopeError(RuntimeError):
    """A tenant-entity statement ran with no tenant in context and no explicit opt-out.

    A plain ``RuntimeError`` (not a domain error): it is a programmer bug and should hit
    the generic 500 path / Sentry rather than a structured API error.
    """


@contextmanager
def tenant_bypass() -> Iterator[None]:
    """Mark a whole block as deliberately cross-tenant (no scope, no error)."""
    token = _bypass.set(True)
    try:
        yield
    finally:
        _bypass.reset(token)


@contextmanager
def tenant_as(user_id: str) -> Iterator[None]:
    """Scope the block to ``user_id``; the previous tenant is restored on exit."""
    token = current_user_id.set(user_id)
    try:
        yield
    finally:
        current_user_id.reset(token)


def _tenant_tables() -> set[Table]:
    return {
        m.local_table
        for m in Base.registry.mappers
        if issubclass(m.class_, TenantMixin) and isinstance(m.local_table, Table)
    }


def _touches_tenant(state: ORMExecuteState) -> bool:
    """True when the statement reads or writes a TenantMixin entity."""
    if any(issubclass(m.class_, TenantMixin) for m in state.all_mappers):
        return True
    stmt = state.statement
    tables = _tenant_tables()
    if state.is_select:
        # e.g. select(func.count()).select_from(Application): no mapper is reported.
        # (a CompoundSelect / UNION has no column_descriptions: the table scan below covers it)
        for desc in getattr(stmt, "column_descriptions", ()):
            entity = desc.get("entity")
            if entity is not None and isinstance(entity, type) and issubclass(entity, TenantMixin):
                return True
        # Joins, subqueries and EXISTS reach tenant tables without a top-level mapper.
        found = find_tables(
            cast("ClauseElement", stmt),
            check_columns=True,
            include_joins=True,
            include_aliases=True,
            include_crud=True,
        )
        return any(t in tables for t in found)
    table = getattr(stmt, "table", None)
    return table in tables


@event.listens_for(AsyncSession.sync_session_class, "do_orm_execute")
def _apply_tenant_filter(state: ORMExecuteState) -> None:
    """Scope ORM SELECTs on a TenantMixin entity; fail closed when no tenant is set."""
    if state.is_column_load or state.is_relationship_load:
        return
    if not (state.is_select or state.is_update or state.is_delete):
        return
    if state.execution_options.get("skip_tenant_filter", False) or _bypass.get():
        return
    uid = current_user_id.get()
    if uid is None:
        if _touches_tenant(state):
            raise TenantScopeError(
                "ORM statement on a tenant entity with no tenant context; set "
                "current_user_id (tenant_as) or opt out with "
                "execution_options(skip_tenant_filter=True)"
            )
        return
    if state.is_select:
        state.statement = state.statement.options(
            with_loader_criteria(
                TenantMixin,
                lambda cls: cls.user_id == uid,
                include_aliases=True,
            )
        )
