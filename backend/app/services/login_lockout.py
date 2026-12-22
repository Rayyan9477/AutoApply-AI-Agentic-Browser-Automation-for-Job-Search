"""Login lockout: per-normalized-email failure counter in Redis.

Keys are derived from the email whether or not the account exists (no enumeration).
Redis down mirrors ``RateLimiter``: fail open outside production, closed in production.
"""

from __future__ import annotations

import hashlib
from typing import Any

import structlog

from app.config.settings import Environment, get_settings
from app.core.exceptions import AutoApplyError
from app.db.redis import get_redis

logger = structlog.get_logger(__name__)


def _hash(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


def _fail_key(email: str) -> str:
    return f"lockout:fail:{_hash(email)}"


def _lock_key(email: str) -> str:
    return f"lockout:lock:{_hash(email)}"


def _redis_or_none() -> Any:
    """Return the client; None when disabled or unavailable outside prod; raise in prod."""
    if not get_settings().lockout.enabled:
        return None
    redis = get_redis()
    if redis is None:
        if get_settings().environment == Environment.PRODUCTION:
            raise AutoApplyError("Login protection unavailable", code="LOCKOUT_UNAVAILABLE")
        logger.warning("lockout_redis_unavailable_fail_open")
    return redis


async def is_locked(email: str) -> bool:
    redis = _redis_or_none()
    if redis is None:
        return False
    return bool(await redis.exists(_lock_key(email)))


async def record_failure(email: str) -> None:
    redis = _redis_or_none()
    if redis is None:
        return
    cfg = get_settings().lockout
    fkey = _fail_key(email)
    count = await redis.incr(fkey)
    if count == 1:
        await redis.expire(fkey, cfg.window_s)
    if count >= cfg.max_failures:
        await redis.set(_lock_key(email), "1", ex=cfg.lock_s)
        await redis.delete(fkey)
        logger.warning("login_locked", email_hash=_hash(email)[:8])


async def reset(email: str) -> None:
    """Drop both the failure counter and any active lock (e.g. after a password reset)."""
    redis = _redis_or_none()
    if redis is None:
        return
    await redis.delete(_fail_key(email), _lock_key(email))


async def clear_failures(email: str) -> None:
    redis = _redis_or_none()
    if redis is None:
        return
    await redis.delete(_fail_key(email))
