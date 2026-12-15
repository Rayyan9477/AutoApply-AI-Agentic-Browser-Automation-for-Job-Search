"""Persist LLM usage records to the database for per-user cost tracking.

``record_usage`` writes one ``LLMUsage`` row (the DB session is injected, so it is unit
testable). ``persist_usage_for_user`` is the production side-effect the ``LLMClient`` fires
after every call: it opens its OWN short-lived session (decoupled from the request
transaction) and never raises — usage accounting must never break an LLM call.
"""

from __future__ import annotations

import structlog
from prometheus_client import Counter
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.llm.client import LLMResponse
from app.models.enums import LLMPurpose
from app.models.llm_usage import LLMUsage

logger = structlog.get_logger(__name__)

# A failed usage write means the user is billed $0 for a call that already happened, so it
# is counted and logged at error level (alarm on the ``llm_usage_persist_failed`` log line
# or this counter).
llm_usage_persist_failures_total = Counter(
    "llm_usage_persist_failures_total",
    "LLM/agent usage rows that failed to persist (spend went unrecorded)",
    ["kind"],
)


def _coerce_purpose(purpose: str | LLMPurpose) -> LLMPurpose:
    """Map a free-form purpose label onto the LLMPurpose enum (GENERAL catch-all)."""
    if isinstance(purpose, LLMPurpose):
        return purpose
    try:
        return LLMPurpose(purpose)
    except ValueError:
        return LLMPurpose.GENERAL


async def record_usage(
    db: AsyncSession,
    response: LLMResponse,
    *,
    user_id: str,
    purpose: str | LLMPurpose = "general",
    trace_id: str | None = None,
    status: str = "success",
    error: str | None = None,
) -> LLMUsage:
    """Save one LLM call record (caller supplies the session and the owning user_id)."""
    record = LLMUsage(
        user_id=user_id,
        provider=response.provider,
        model=response.model,
        prompt_tokens=response.prompt_tokens,
        completion_tokens=response.completion_tokens,
        total_tokens=response.total_tokens,
        cost_usd=response.cost_usd,
        latency_ms=int(response.latency_ms),
        purpose=_coerce_purpose(purpose),
        trace_id=trace_id,
        status=status,
        error=error[:500] if error else None,
    )
    db.add(record)
    await db.commit()
    logger.debug(
        "llm_usage_recorded",
        user_id=user_id,
        provider=response.provider,
        model=response.model,
        tokens=response.total_tokens,
        cost=round(response.cost_usd, 6),
        purpose=str(record.purpose),
    )
    return record


async def persist_usage_for_user(
    user_id: str,
    response: LLMResponse,
    purpose: str | LLMPurpose = "general",
    trace_id: str | None = None,
) -> bool:
    """Persist a usage row in a dedicated session. Never raises.

    Returns True when persisted. On failure the spend is unrecorded (the user is billed
    $0), so this logs ``llm_usage_persist_failed`` at error level and increments
    ``llm_usage_persist_failures_total{kind="llm"}``, then returns False.
    """
    try:
        from app.db.session import async_session_factory

        async with async_session_factory() as db:
            await record_usage(db, response, user_id=user_id, purpose=purpose, trace_id=trace_id)
        return True
    except Exception as exc:
        # Usage accounting must never break the LLM call, but it must never be silent.
        llm_usage_persist_failures_total.labels(kind="llm").inc()
        logger.error(
            "llm_usage_persist_failed",
            user_id=user_id,
            model=response.model,
            cost_usd=response.cost_usd,
            error=str(exc),
        )
        return False
