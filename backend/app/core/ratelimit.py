"""Redis fixed-window rate limiter + a FastAPI dependency factory."""

from __future__ import annotations

import ipaddress
import time
from collections.abc import Awaitable, Callable

from fastapi import Request

from app.config.settings import Environment, get_settings
from app.core.exceptions import AuthError, RateLimitError
from app.core.security import decode_token
from app.db.redis import get_redis


class RateLimiter:
    """Fixed-window counter in Redis. Fail-open in dev, fail-closed in production."""

    async def check(self, key: str, *, limit: int, window: int) -> None:
        redis = get_redis()
        if redis is None:
            if get_settings().environment == Environment.PRODUCTION:
                raise RateLimitError("Rate limiter unavailable")
            return
        bucket = f"ratelimit:{key}:{int(time.time() // window)}"
        count = await redis.incr(bucket)
        if count == 1:
            await redis.expire(bucket, window)
        if count > limit:
            raise RateLimitError("Too many requests")


_limiter = RateLimiter()


def _user_id(request: Request) -> str | None:
    """Verified access-token subject, if the request carries a valid bearer token."""
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        sub = decode_token(token.strip(), expected_type="access").get("sub")
    except AuthError:
        return None
    return str(sub) if sub else None


def _bucket_ip(ip: str) -> str:
    """Mask IPv6 to its /64 so rotating within an allocation shares one bucket."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return ip


def _route_template(request: Request) -> str:
    """Full route template incl. router prefixes, e.g. ``/api/v1/auth/login``.

    FastAPI >= 0.137 keeps included routers as a tree: ``scope["route"]`` is the un-prefixed
    original route, so keying on it would merge same-named routes across routers. The prefixed
    template is in FastAPI's internal ``scope["fastapi"]["effective_route_context"]`` (Sentry reads
    the same key); tests/unit/test_ratelimit_key.py pins this against a real router tree.
    """
    fastapi_scope = request.scope.get("fastapi")
    ctx = fastapi_scope.get("effective_route_context") if isinstance(fastapi_scope, dict) else None
    for candidate in (ctx, request.scope.get("route")):
        path = getattr(candidate, "path_format", None)
        if isinstance(path, str) and path:
            return path
    return request.url.path


def rate_limit(
    limit: int, window: int, *, per_user: bool = False
) -> Callable[[Request], Awaitable[None]]:
    """Build a dependency that throttles by resolved client IP + full route template.

    ``per_user`` adds the verified bearer subject to the key. Leave it off for anonymous
    routes (auth endpoints): otherwise an attacker attaches tokens from several own accounts
    to get a separate bucket per account from one IP.
    """

    async def _dependency(request: Request) -> None:
        client = _bucket_ip(request.client.host) if request.client else "unknown"
        user = _user_id(request) if per_user else None
        who = f"{client}:{user}" if user else client
        path = _route_template(request)
        await _limiter.check(f"{who}:{path}", limit=limit, window=window)

    return _dependency


def rate_limit_user(limit: int, window: int) -> Callable[..., Awaitable[None]]:
    """Build a dependency that throttles per authenticated USER + route template.

    Unlike :func:`rate_limit` it is not keyed by IP, so rotating addresses (or sharing one)
    does not change the budget. It depends on ``get_current_user`` (cached per request), so it
    also enforces authentication.
    """
    # Local import keeps app.api.deps out of this core module's import-time graph.
    from fastapi import Depends

    from app.api.deps import get_current_user
    from app.models.user import User

    async def _dependency(request: Request, user: User = Depends(get_current_user)) -> None:
        path = _route_template(request)
        await _limiter.check(f"user:{user.id}:{path}", limit=limit, window=window)

    return _dependency
