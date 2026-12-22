"""Email verification: issue single-use tokens, redeem them atomically, resend safely."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import structlog
from fastapi import BackgroundTasks
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_settings
from app.core.exceptions import AutoApplyError
from app.core.security import hash_token
from app.models.email_verification_token import EmailVerificationToken
from app.models.user import User
from app.services import mailer
from app.services.password_reset import find_user_by_email

logger = structlog.get_logger(__name__)

RESEND_PER_HOUR = 3


def verification_required() -> bool:
    return get_settings().auth.require_email_verification


async def issue_token(db: AsyncSession, user: User) -> str:
    """Invalidate prior unused tokens, store a new hashed one, return the raw token."""
    now = datetime.now(UTC)
    await db.execute(
        update(EmailVerificationToken)
        .where(EmailVerificationToken.user_id == user.id, EmailVerificationToken.used_at.is_(None))
        .values(used_at=now)
    )
    raw = secrets.token_urlsafe(32)
    ttl = get_settings().auth.verification_token_ttl_hours
    db.add(
        EmailVerificationToken(
            user_id=user.id,
            token_hash=hash_token(raw),
            expires_at=now + timedelta(hours=ttl),
        )
    )
    await db.commit()
    return raw


async def send_verification(
    db: AsyncSession, user: User, background: BackgroundTasks | None = None
) -> None:
    """Issue a token and mail the link (deferred to ``background`` when given)."""
    email = user.email
    raw = await issue_token(db, user)
    link = mailer.build_verification_link(raw)
    if background is not None:
        background.add_task(mailer.send_verification_email, email, link)
    else:
        await mailer.send_verification_email(email, link)


async def verify_token(db: AsyncSession, token: str) -> None:
    """Atomically consume ``token`` and mark the user verified.

    Raises ``VERIFICATION_TOKEN_INVALID`` for unknown/used/expired tokens.
    """
    now = datetime.now(UTC)
    h = hash_token(token)
    claim = await db.execute(
        update(EmailVerificationToken)
        .where(
            EmailVerificationToken.token_hash == h,
            EmailVerificationToken.used_at.is_(None),
            EmailVerificationToken.expires_at > now,
        )
        .values(used_at=now)
    )
    if claim.rowcount != 1:
        await db.rollback()
        raise AutoApplyError(
            "Invalid or expired verification link", code="VERIFICATION_TOKEN_INVALID"
        )
    user_id = (
        await db.execute(
            select(EmailVerificationToken.user_id).where(EmailVerificationToken.token_hash == h)
        )
    ).scalar_one()
    await db.execute(
        update(User)
        .where(User.id == user_id, User.email_verified_at.is_(None))
        .values(email_verified_at=now)
    )
    await db.commit()
    logger.info("email_verified", user_id=user_id)


async def resend(db: AsyncSession, email: str, background: BackgroundTasks | None = None) -> None:
    """Re-issue a link for an existing unverified user; silent no-op otherwise."""
    user = await find_user_by_email(db, email, active_only=True)
    if user is None or user.email_verified_at is not None:
        return
    since = datetime.now(UTC) - timedelta(hours=1)
    recent = (
        await db.execute(
            select(func.count())
            .select_from(EmailVerificationToken)
            .where(
                EmailVerificationToken.user_id == user.id,
                EmailVerificationToken.created_at > since,
            )
        )
    ).scalar_one()
    if recent >= RESEND_PER_HOUR:
        logger.info("verification_resend_capped", user_id=user.id)
        return
    await send_verification(db, user, background)
