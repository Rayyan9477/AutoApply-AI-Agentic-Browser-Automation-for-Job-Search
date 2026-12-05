"""Shared FastAPI dependencies for route injection."""

from collections.abc import AsyncGenerator
from typing import Annotated

import structlog
from fastapi import Depends
from fastapi.security import OAuth2PasswordBearer
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AuthError, AuthorizationError, AutoApplyError
from app.core.security import decode_token
from app.db.redis import get_redis as _get_redis
from app.db.session import async_session_factory
from app.db.session import get_db as _get_db
from app.db.tenant import current_user_id
from app.models.user import User
from app.services import session_epoch

logger = structlog.get_logger(__name__)

# auto_error=False so a missing header goes through the same uniform 401 as every other failure.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


class NotAuthenticatedError(AutoApplyError):
    """Uniform authentication failure: one body for every cause (no account/token oracle).

    The specific reason is logged server-side only; ``main`` maps this to 401 with
    ``WWW-Authenticate: Bearer``.
    """

    def __init__(self, reason: str) -> None:
        super().__init__("Not authenticated", code="NOT_AUTHENTICATED")
        self.reason = reason


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Unscoped database session dependency (no tenant filter)."""
    async for session in _get_db():
        yield session


def get_redis() -> Redis | None:
    """Redis client dependency. Returns None if Redis unavailable."""
    return _get_redis()


async def get_current_user(
    token: Annotated[str | None, Depends(oauth2_scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    """Resolve the authenticated, active, non-deleted user from a bearer token."""
    if not token:
        raise _unauthenticated("missing_token")
    try:
        payload = decode_token(token, expected_type="access")
    except AuthError as exc:
        raise _unauthenticated(exc.message) from exc
    sub = payload.get("sub")
    if not isinstance(sub, str):
        raise _unauthenticated("invalid_subject")
    if await session_epoch.is_token_stale(sub, payload.get("iat"), payload.get("iat_ms")):
        raise _unauthenticated("credentials_changed")
    user = await db.get(User, sub)
    if user is None:
        raise _unauthenticated("unknown_user")
    if not user.is_active:
        raise _unauthenticated("inactive_user")
    if user.deleted_at is not None:
        raise _unauthenticated("deleted_user")
    return user


def _unauthenticated(reason: str) -> NotAuthenticatedError:
    logger.info("auth_rejected", reason=reason)
    return NotAuthenticatedError(reason)


CurrentUser = Annotated[User, Depends(get_current_user)]


async def require_superuser(user: CurrentUser) -> User:
    """Authorize a superuser-only route (admin/health views)."""
    if not user.is_superuser:
        raise AuthorizationError("Superuser privileges required")
    return user


SuperUser = Annotated[User, Depends(require_superuser)]


async def get_tenant_db(user: CurrentUser) -> AsyncGenerator[AsyncSession, None]:
    """Yield a session whose ORM SELECTs are auto-scoped to the current user.

    Sets the ``current_user_id`` ContextVar for the request lifetime; the
    ``do_orm_execute`` filter in :mod:`app.db.tenant` does the rest.
    """
    token = current_user_id.set(user.id)
    try:
        async with async_session_factory() as session:
            yield session
    finally:
        current_user_id.reset(token)


TenantDB = Annotated[AsyncSession, Depends(get_tenant_db)]
