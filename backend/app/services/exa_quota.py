"""Per-user daily Exa search quota (Redis INCR, expiring at the end of the UTC day)."""

from datetime import UTC, datetime, timedelta

import structlog
from redis.asyncio import Redis

from app.config.settings import Environment, get_settings
from app.core.exceptions import AutoApplyError

logger = structlog.get_logger(__name__)

EXA_DAILY_LIMIT = "EXA_DAILY_LIMIT"
EXA_QUOTA_UNAVAILABLE = "EXA_QUOTA_UNAVAILABLE"
# Estimated Exa cost of one search request (USD); recorded as job_search spend.
exa_cost_per_search = 0.007

_UNAVAILABLE = "Job search is temporarily unavailable."


class ExaQuotaError(AutoApplyError):
    """The user's daily Exa search allowance is used up (maps to 429 EXA_DAILY_LIMIT)."""

    def __init__(
        self, message: str = "Daily job search limit reached. It resets at 00:00 UTC."
    ) -> None:
        super().__init__(message, code=EXA_DAILY_LIMIT)


class ExaQuotaUnavailableError(ExaQuotaError):
    """The quota counter (Redis) is down in production, so searches fail closed (maps to 503).

    Subclasses ``ExaQuotaError`` so existing ``except ExaQuotaError`` re-raise paths still
    propagate it; the API layer must check this class first and answer 503, not 429.
    """

    def __init__(self, message: str = _UNAVAILABLE) -> None:
        super().__init__(message)
        self.code = EXA_QUOTA_UNAVAILABLE


def quota_key(user_id: str, now: datetime | None = None) -> str:
    day = (now or datetime.now(UTC)).strftime("%Y%m%d")
    return f"exa:quota:{user_id}:{day}"


def _end_of_utc_day(now: datetime) -> datetime:
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


async def consume_exa_quota(redis: Redis | None, user_id: str) -> None:
    """Count one Exa search for ``user_id``; raise ``ExaQuotaError`` once over the daily cap.

    No Redis (or a Redis error): fail open with a warning outside production, closed in it.
    """
    production = get_settings().environment == Environment.PRODUCTION
    if redis is None:
        if production:
            raise ExaQuotaUnavailableError()
        logger.warning("exa_quota.redis_unavailable_fail_open", user_id=user_id)
        return
    now = datetime.now(UTC)
    key = quota_key(user_id, now)
    try:
        count = await redis.incr(key)
        await redis.expireat(key, int(_end_of_utc_day(now).timestamp()))
    except Exception as exc:
        if production:
            raise ExaQuotaUnavailableError() from exc
        logger.warning("exa_quota.redis_error_fail_open", user_id=user_id, error=str(exc))
        return
    if count > get_settings().exa.daily_searches_per_user:
        logger.warning("exa_quota.exceeded", user_id=user_id, count=count)
        raise ExaQuotaError()
