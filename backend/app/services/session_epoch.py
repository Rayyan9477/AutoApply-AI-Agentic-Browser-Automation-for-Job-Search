"""Access-token invalidation after a credential change (password reset).

Access tokens are stateless JWTs, so revoking refresh tokens alone leaves an already-issued
access token valid for its remaining TTL. A reset stamps ``pwchg:{user_id}`` in Redis (TTL a
little longer than the access-token lifetime); ``get_current_user`` rejects any token whose
``iat_ms`` (millisecond claim; legacy tokens fall back to ``iat`` seconds) precedes the stamp
(stamp is epoch milliseconds). Redis unavailable -> fail open (the token still expires on its own).
"""

from __future__ import annotations

import time

import structlog

from app.config.settings import get_settings
from app.db.redis import get_redis

logger = structlog.get_logger(__name__)


def _key(user_id: str) -> str:
    return f"pwchg:{user_id}"


async def mark_credentials_changed(user_id: str) -> None:
    redis = get_redis()
    if redis is None:
        logger.warning("session_epoch_redis_unavailable")
        return
    ttl = get_settings().auth.access_token_expire_minutes * 60 + 60
    try:
        await redis.set(_key(user_id), int(time.time() * 1000), ex=ttl)
    except Exception:
        logger.warning("session_epoch_mark_failed", user_id=user_id)


async def is_token_stale(user_id: str, issued_at: object, issued_at_ms: object = None) -> bool:
    """True when the token was issued before the user's last credential change."""
    redis = get_redis()
    if isinstance(issued_at_ms, int | float) and not isinstance(issued_at_ms, bool):
        token_ms: float = issued_at_ms
    elif isinstance(issued_at, int | float) and not isinstance(issued_at, bool):
        token_ms = issued_at * 1000
    else:
        return False
    if redis is None:
        return False
    try:
        raw = await redis.get(_key(user_id))
    except Exception:
        return False
    if raw is None:
        return False
    return token_ms < int(raw)
