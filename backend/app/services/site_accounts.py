"""ATS site accounts: metadata rows plus envelope-encrypted credentials.

The apply agent may CREATE an account on a company's career site (owner decision 2026-12-07)
with a password it generated. This service keeps one ``SiteAccount`` row (metadata only) and one
``CredentialStore`` blob (kind ``ats_account``: ``{login_email, password}``) per (user, scope),
and writes them in ONE transaction. The password never appears in a log line or a list response;
the only way to read it back is :func:`reveal`, which re-verifies the AutoApply password and is
rate limited.

All queries filter on the explicit ``user_id`` and bypass the ambient tenant filter, so the Arq
worker (which may run outside a request tenant context) can call them.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AutoApplyError, RecordNotFoundError
from app.core.ratelimit import RateLimiter
from app.core.secrets.credential_store import CredentialStore, ats_account_ref
from app.core.security import verify_password
from app.models.site_account import SiteAccount
from app.models.user import User

logger = structlog.get_logger(__name__)

REVEAL_LIMIT = 5
REVEAL_WINDOW_S = 3600


class SiteAccountError(AutoApplyError):
    """A site-account rule violation; ``status_code`` is honoured by the global error handler."""

    def __init__(self, message: str, code: str, status_code: int) -> None:
        super().__init__(message, code=code)
        self.status_code = status_code


_SKIP = {"skip_tenant_filter": True}
_SCOPE_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,253}[a-z0-9])?$")
_PORT_RE = re.compile(r":\d{1,5}$")
_limiter = RateLimiter()


def normalize_scope(scope: str) -> str:
    """Lower-case, strip and validate an account scope (an ATS tenant host or domain).

    A trailing ``:port`` is dropped, so ``urlsplit(url).netloc`` and ``.hostname`` both work.
    """
    value = _PORT_RE.sub("", scope.strip().lower()).rstrip(".")
    if not _SCOPE_RE.fullmatch(value):
        raise SiteAccountError("Invalid site account scope.", "INVALID_SCOPE", 400)
    return value


def _metadata(row: SiteAccount) -> dict[str, Any]:
    """Public view of an account: NEVER includes the password."""
    return {
        "scope": row.scope,
        "login_email": row.login_email,
        "status": row.status,
        "created_at": row.created_at,
        "last_used_at": row.last_used_at,
    }


async def _row(db: AsyncSession, user_id: str, scope: str) -> SiteAccount | None:
    return (
        await db.execute(
            select(SiteAccount)
            .where(SiteAccount.user_id == user_id, SiteAccount.scope == scope)
            .execution_options(**_SKIP)
        )
    ).scalar_one_or_none()


async def get_account(
    db: AsyncSession, user_id: str, scope: str, *, store: CredentialStore | None = None
) -> dict[str, str] | None:
    """The decrypted account for the runtime: ``{login_email, password, status}`` or None."""
    scope = normalize_scope(scope)
    row = await _row(db, user_id, scope)
    if row is None:
        return None
    payload = await (store or CredentialStore()).get_ats_account(db, user_id, scope)
    if payload is None:
        return None  # metadata without a blob: treat as absent (a re-sign-up will repair it)
    return {
        "login_email": str(payload["login_email"]),
        "password": str(payload["password"]),
        "status": row.status,
    }


async def create_pending(
    db: AsyncSession,
    user_id: str,
    scope: str,
    login_email: str,
    password: str,
    *,
    store: CredentialStore | None = None,
    replace: bool = False,
) -> None:
    """Vault a freshly generated account BEFORE the sign-up form is submitted (status pending).

    A pending password is NEVER discarded implicitly: the site may already hold an account made
    with it. When a pending row exists this raises 409 ``SITE_ACCOUNT_PENDING`` and the runtime
    must try sign-in / verification with ``get_account``'s pending credentials instead; only an
    explicit ``replace=True`` overwrites it. An ACTIVE account is never overwritten.
    """
    scope = normalize_scope(scope)
    row = await _row(db, user_id, scope)
    if row is not None and row.status == "active":
        raise SiteAccountError(
            "An active account already exists for this site.", "SITE_ACCOUNT_EXISTS", 409
        )
    if row is not None and not replace:
        raise SiteAccountError(
            "A pending account already exists for this site; sign in with it or verify it.",
            "SITE_ACCOUNT_PENDING",
            409,
        )
    ref = await (store or CredentialStore()).put_ats_account(
        db, user_id, scope, {"login_email": login_email, "password": password}, commit=False
    )
    if row is None:
        db.add(
            SiteAccount(
                user_id=user_id,
                scope=scope,
                login_email=login_email,
                status="pending",
                credential_kind="ats_account",
                credential_ref=ref,
            )
        )
    else:
        row.login_email = login_email
        row.credential_ref = ref
        row.status = "pending"
    await db.commit()
    logger.info("site_account_created_pending", user_id=user_id, scope=scope)


async def activate(db: AsyncSession, user_id: str, scope: str) -> None:
    """Mark a pending account active (only after the site accepted the sign-up)."""
    scope = normalize_scope(scope)
    row = await _row(db, user_id, scope)
    if row is None:
        raise RecordNotFoundError("SiteAccount", scope)
    row.status = "active"
    await db.commit()
    logger.info("site_account_activated", user_id=user_id, scope=scope)


async def touch_last_used(db: AsyncSession, user_id: str, scope: str) -> None:
    """Record a sign-in with the account (no-op when it does not exist)."""
    row = await _row(db, user_id, normalize_scope(scope))
    if row is None:
        return
    row.last_used_at = datetime.now(UTC)
    await db.commit()


async def list_accounts(db: AsyncSession, user_id: str) -> list[dict[str, Any]]:
    """Metadata of the user's accounts, newest first. NEVER includes passwords."""
    rows = (
        (
            await db.execute(
                select(SiteAccount)
                .where(SiteAccount.user_id == user_id)
                .order_by(SiteAccount.created_at.desc(), SiteAccount.scope)
                .execution_options(**_SKIP)
            )
        )
        .scalars()
        .all()
    )
    return [_metadata(r) for r in rows]


async def reveal(
    db: AsyncSession,
    user: User,
    scope: str,
    current_password: str,
    *,
    store: CredentialStore | None = None,
) -> str:
    """Return the vaulted password after re-verifying the user's AutoApply password.

    Every attempt (right or wrong) counts against ``REVEAL_LIMIT`` per ``REVEAL_WINDOW_S`` per
    user, so a stolen session cannot brute-force the account password through this endpoint. The
    audit line carries user and scope only.
    """
    await _limiter.check(
        f"site_account_reveal:{user.id}", limit=REVEAL_LIMIT, window=REVEAL_WINDOW_S
    )
    # Timing-safe: Argon2 runs even when the hash is missing.
    if not verify_password(current_password, user.hashed_password):
        logger.warning("site_account_reveal_denied", user_id=user.id)
        raise AutoApplyError("Your current password is incorrect.", code="CURRENT_PASSWORD_INVALID")
    scope = normalize_scope(scope)
    account = await get_account(db, user.id, scope, store=store)
    if account is None:
        raise RecordNotFoundError("SiteAccount", scope)
    logger.info("site_account_revealed", user_id=user.id, scope=scope)
    return account["password"]


async def forget(db: AsyncSession, user_id: str, scope: str) -> bool:
    """Delete the account row and its encrypted blob. Returns True if a row existed."""
    scope = normalize_scope(scope)
    result = await db.execute(
        delete(SiteAccount)
        .where(SiteAccount.user_id == user_id, SiteAccount.scope == scope)
        .execution_options(synchronize_session=False, **_SKIP)
    )
    await CredentialStore().delete_ats_account(db, user_id, scope, commit=False)
    await db.commit()
    existed = (result.rowcount or 0) > 0
    if existed:
        logger.info("site_account_forgotten", user_id=user_id, scope=scope)
    return existed


__all__ = [
    "REVEAL_LIMIT",
    "REVEAL_WINDOW_S",
    "activate",
    "ats_account_ref",
    "create_pending",
    "forget",
    "get_account",
    "list_accounts",
    "normalize_scope",
    "reveal",
    "touch_last_used",
]
