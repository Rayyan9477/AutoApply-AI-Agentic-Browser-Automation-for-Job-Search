"""Signed-in account self-service: display name and password change."""

from datetime import UTC, datetime

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AutoApplyError
from app.core.security import hash_password, verify_password
from app.models.password_reset_token import PasswordResetToken
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services import login_lockout, session_epoch

logger = structlog.get_logger(__name__)


async def update_full_name(db: AsyncSession, user: User, full_name: str) -> User:
    user.full_name = full_name
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def change_password(
    db: AsyncSession, user: User, current_password: str, new_password: str
) -> None:
    """Verify the current password, store the new hash and revoke every session.

    Callers issue a fresh session afterwards so the current device keeps working. Raises
    ``CURRENT_PASSWORD_INVALID`` / ``PASSWORD_UNCHANGED`` (both 400).
    """
    # A locked account is refused even with the right password (same as /login).
    if await login_lockout.is_locked(user.email):
        raise AutoApplyError(
            "Too many failed attempts. Please try again later.",
            code="ACCOUNT_TEMPORARILY_LOCKED",
        )
    # Timing-safe verify (Argon2 runs even if the hash is somehow missing).
    if not verify_password(current_password, user.hashed_password):
        await login_lockout.record_failure(user.email)
        raise AutoApplyError("Your current password is incorrect.", code="CURRENT_PASSWORD_INVALID")
    if current_password == new_password:
        raise AutoApplyError(
            "Choose a new password that differs from your current one.",
            code="PASSWORD_UNCHANGED",
        )
    # Serialize with /refresh per user (row lock on PostgreSQL; no-op on SQLite) so a
    # concurrently inserted refresh row cannot slip past the bulk revoke below.
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    user.hashed_password = hash_password(new_password)
    # Outstanding reset links must not outlive a password change.
    await db.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None))
        .values(used_at=datetime.now(UTC))
    )
    await db.execute(
        update(RefreshToken).where(RefreshToken.user_id == user.id).values(revoked=True)
    )
    await db.commit()
    await session_epoch.mark_credentials_changed(user.id)
    try:
        await login_lockout.reset(user.email)
    except Exception:  # fail open: lockout state must not break a completed change
        logger.warning("lockout_reset_failed", user_id=user.id)
    logger.info("password_changed", user_id=user.id)
