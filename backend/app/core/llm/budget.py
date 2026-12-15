"""Per-user monthly LLM budget: month-to-date spend, enforcement and status.

The window is the UTC calendar month. The cap is SOFT: it is checked before a call or run
starts, so one in-flight call (or run) may overshoot it. The check fails OPEN on infrastructure
errors: a database blip must not take down every LLM feature, and the next call re-checks.
``LLM__USER_MONTHLY_BUDGET_USD <= 0`` disables enforcement. Users an admin enabled for live apply
(``user_settings.live_apply_enabled``) are capped by ``LLM__LIVE_APPLY_USER_MONTHLY_BUDGET_USD``
instead (same ``<= 0`` rule).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import Environment, get_settings
from app.core.exceptions import LLMBudgetExceededError
from app.models.llm_usage import LLMUsage
from app.models.user_settings import UserSettings

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class BudgetStatus:
    """A user's budget standing. ``remaining_usd`` is None when enforcement is disabled."""

    limit_usd: float
    spent_usd: float
    remaining_usd: float | None
    resets_at: datetime  # naive UTC, first of next month


def month_start_utc(now: datetime | None = None) -> datetime:
    """First instant of the UTC calendar month, as a NAIVE datetime (the DB convention)."""
    now = now or datetime.now(UTC)
    if now.tzinfo is not None:
        now = now.astimezone(UTC)
    return datetime(now.year, now.month, 1)


def next_month_start_utc(now: datetime | None = None) -> datetime:
    """First instant of the NEXT UTC calendar month (naive): when the budget resets."""
    start = month_start_utc(now)
    return datetime(start.year + (start.month == 12), start.month % 12 + 1, 1)


async def user_budget_limit(db: AsyncSession, user_id: str) -> float:
    """The user's monthly cap: the live-apply cap when an admin enabled it, else the default.

    Reads ``user_settings`` by explicit ``user_id`` (a PK-scoped table, no tenant filter).
    """
    llm = get_settings().llm
    live = (
        await db.execute(
            select(UserSettings.live_apply_enabled).where(UserSettings.user_id == user_id)
        )
    ).scalar()
    return llm.live_apply_user_monthly_budget_usd if live else llm.user_monthly_budget_usd


async def month_to_date_spend(db: AsyncSession, user_id: str) -> float:
    """SUM(cost_usd) of ``user_id`` LLM usage this UTC month (explicit user, no tenant)."""
    total = (
        await db.execute(
            select(func.coalesce(func.sum(LLMUsage.cost_usd), 0.0))
            .where(LLMUsage.user_id == user_id, LLMUsage.created_at >= month_start_utc())
            .execution_options(skip_tenant_filter=True)
        )
    ).scalar()
    return float(total or 0.0)


async def assert_within_budget(
    user_id: str, db: AsyncSession | None = None, *, include_platform: bool = True
) -> None:
    """Raise :class:`LLMBudgetExceededError` when the user's month-to-date spend hit the cap.

    Also enforces the platform-wide ceiling (``include_platform``) so every spend path that
    gates on the per-user budget (browser agent, apply run, harness review) honours it too.
    ``LLMClient`` passes ``include_platform=False`` because it re-checks the ceiling before each
    provider attempt itself. Opens its own short session when ``db`` is None. The per-user check
    fails open on infrastructure errors.
    """
    await _assert_user_within_budget(user_id, db)
    if include_platform:
        await assert_platform_within_budget(db)


async def _resolve_limit(db: AsyncSession, user_id: str) -> float:
    """The user's cap; a failed ``user_settings`` lookup falls back to the standard cap.

    Runs in its own SAVEPOINT so a failed SELECT cannot abort the caller's transaction.
    """
    try:
        async with db.begin_nested():
            return await user_budget_limit(db, user_id)
    except Exception as exc:
        logger.warning("llm_budget_limit_lookup_failed", user_id=user_id, error=str(exc))
        return get_settings().llm.user_monthly_budget_usd


async def _assert_user_within_budget(user_id: str, db: AsyncSession | None) -> None:
    llm = get_settings().llm
    if llm.user_monthly_budget_usd <= 0 and llm.live_apply_user_monthly_budget_usd <= 0:
        return  # enforcement off for every tier: skip the lookups
    try:
        if db is not None:
            limit = await _resolve_limit(db, user_id)
            if limit <= 0:
                return
            # SAVEPOINT: a failed SELECT must not leave the caller's transaction aborted
            # (PostgreSQL rejects every later statement until rollback).
            async with db.begin_nested():
                spent = await month_to_date_spend(db, user_id)
        else:
            from app.db.session import async_session_factory

            async with async_session_factory() as session:
                limit = await _resolve_limit(session, user_id)
                if limit <= 0:
                    return
                spent = await month_to_date_spend(session, user_id)
    except Exception as exc:
        logger.warning("llm_budget_check_failed", user_id=user_id, error=str(exc))
        return
    if spent >= limit:
        raise LLMBudgetExceededError(spent_usd=spent, limit_usd=limit)


async def platform_month_to_date_spend(db: AsyncSession) -> float:
    """SUM(cost_usd) of ALL users' LLM usage this UTC month (explicit tenant-filter bypass)."""
    total = (
        await db.execute(
            select(func.coalesce(func.sum(LLMUsage.cost_usd), 0.0))
            .where(LLMUsage.created_at >= month_start_utc())
            .execution_options(skip_tenant_filter=True)
        )
    ).scalar()
    return float(total or 0.0)


async def assert_platform_within_budget(db: AsyncSession | None = None) -> None:
    """Raise when the platform-wide month-to-date LLM spend hit ``llm.platform_monthly_budget_usd``.

    SOFT cap: the check runs before a provider call, so concurrent in-flight calls (each of
    which saw spend below the cap) can overshoot it by one call each. ``<= 0`` disables it.

    Infrastructure errors: in production this FAILS CLOSED (``BUDGET_CHECK_UNAVAILABLE``, 503)
    unless ``llm.platform_budget_fail_open`` is set; elsewhere it fails open with a warning.
    """
    settings = get_settings()
    limit = settings.llm.platform_monthly_budget_usd
    if limit <= 0:
        return
    try:
        if db is not None:
            async with db.begin_nested():  # SAVEPOINT, as in assert_within_budget
                spent = await platform_month_to_date_spend(db)
        else:
            from app.db.session import async_session_factory

            async with async_session_factory() as session:
                spent = await platform_month_to_date_spend(session)
    except Exception as exc:
        fail_closed = (
            settings.environment == Environment.PRODUCTION
            and not settings.llm.platform_budget_fail_open
        )
        logger.warning("llm_platform_budget_check_failed", error=str(exc), fail_closed=fail_closed)
        if fail_closed:
            err = LLMBudgetExceededError(
                message="The service is temporarily unavailable. Please try again later."
            )
            err.code = "BUDGET_CHECK_UNAVAILABLE"
            raise err from exc
        return
    if spent >= limit:
        err = LLMBudgetExceededError(
            spent_usd=spent,
            limit_usd=limit,
            message="The service is at capacity right now. Please try again later.",
        )
        err.code = "PLATFORM_BUDGET_EXCEEDED"
        raise err


async def budget_status(db: AsyncSession, user_id: str) -> BudgetStatus:
    """The user's month-to-date spend against the configured cap."""
    limit = await user_budget_limit(db, user_id)
    spent = await month_to_date_spend(db, user_id)
    return BudgetStatus(
        limit_usd=limit,
        spent_usd=spent,
        remaining_usd=max(0.0, limit - spent) if limit > 0 else None,
        resets_at=next_month_start_utc(),
    )
