"""Beta invite codes: generation, atomic consumption, revocation.

Plaintext codes are returned exactly once by :func:`create_invite`; only a SHA-256 digest is
stored. Consumption is a single conditional ``UPDATE ... RETURNING`` so concurrent sign-ups
can never over-spend a code.
"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.invite_code import InviteCode

INVALID_MESSAGE = "Invalid or expired invite code."


class RegistrationRefusedError(Exception):
    """Sign-up refused by the gate. ``code`` is the stable API error code (HTTP 403)."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def normalize_email(email: str) -> str:
    return email.strip().lower()


def hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode()).hexdigest()


def generate_code() -> str:
    return secrets.token_urlsafe(12)  # 16 URL-safe chars, 96 bits


async def create_invite(
    db: AsyncSession,
    *,
    label: str | None = None,
    bound_email: str | None = None,
    max_uses: int = 1,
    ttl_days: int | None = 14,
    created_by: str | None = None,
    code_hash: str | None = None,
) -> tuple[InviteCode, str]:
    """Create an invite; returns the row and the plaintext code (shown once, never stored).

    With ``code_hash`` (a precomputed SHA-256 hex digest) the plaintext is never seen by this
    process: the row is created from the hash and the returned code is the empty string.
    """
    code = "" if code_hash else generate_code()
    row = InviteCode(
        code_hash=code_hash or hash_code(code),
        max_uses=max_uses,
        used_count=0,
        expires_at=datetime.now(UTC) + timedelta(days=ttl_days) if ttl_days else None,
        created_by=created_by,
        note=label,
        bound_email=normalize_email(bound_email) if bound_email else None,
    )
    db.add(row)
    await db.flush()
    return row, code


async def consume_invite(db: AsyncSession, code: str, email: str) -> str:
    """Atomically spend one use of ``code`` for ``email``; returns the invite id.

    Every failure reason (unknown, expired, revoked, exhausted, wrong email) raises the same
    error so the response does not reveal which. The caller commits, so a later failure in
    the same transaction (e.g. duplicate email) un-consumes the invite.
    """
    now = datetime.now(UTC)
    result = await db.execute(
        update(InviteCode)
        .where(
            InviteCode.code_hash == hash_code(code),
            InviteCode.revoked_at.is_(None),
            InviteCode.used_count < InviteCode.max_uses,
            (InviteCode.expires_at.is_(None)) | (InviteCode.expires_at > now),
            (InviteCode.bound_email.is_(None)) | (InviteCode.bound_email == normalize_email(email)),
        )
        .values(used_count=InviteCode.used_count + 1)
        .returning(InviteCode.id)
        .execution_options(synchronize_session=False)
    )
    invite_id = result.scalar_one_or_none()
    if invite_id is None:
        raise RegistrationRefusedError("INVITE_INVALID", INVALID_MESSAGE)
    return invite_id


async def revoke_invite(db: AsyncSession, invite_id: str) -> bool:
    result = await db.execute(
        update(InviteCode)
        .where(InviteCode.id == invite_id, InviteCode.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    await db.flush()
    return bool(result.rowcount)


async def list_invites(db: AsyncSession) -> list[InviteCode]:
    rows = await db.execute(select(InviteCode).order_by(InviteCode.created_at.desc()))
    return list(rows.scalars())
