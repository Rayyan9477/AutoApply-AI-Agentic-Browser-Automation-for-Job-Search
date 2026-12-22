"""Account lifecycle: soft-delete + hard purge (GDPR / D9).

``delete_user_data`` removes ALL of a user's data — every owned DB row, their stored files
(storage ``users/{uid}/`` prefix), and their encrypted credentials. Deletes are explicit and
child-first so they're deterministic on SQLite (no FK-pragma dependency) and Postgres alike.
Per-user DomainSkill rows (and their feedback) are removed too.
"""

from __future__ import annotations

import structlog
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.storage import get_storage, keys
from app.core.storage.service import StorageService
from app.models.application import Application
from app.models.email_verification_token import EmailVerificationToken
from app.models.enums import ApplicationStatus
from app.models.harness import (
    DomainSkill,
    RunDiagnosis,
    RunTrajectory,
    RunVerdict,
    SkillFeedback,
)
from app.models.invite_code import InviteCode
from app.models.job import Job
from app.models.llm_usage import LLMUsage
from app.models.password_reset_token import PasswordResetToken
from app.models.platform_session import PlatformSession
from app.models.refresh_token import RefreshToken
from app.models.resume import Resume
from app.models.site_account import SiteAccount
from app.models.user import User
from app.models.user_credential import UserCredential
from app.models.user_llm_config import UserLLMConfig
from app.models.user_settings import UserSettings

logger = structlog.get_logger(__name__)

PURGE_GRACE_DAYS = 30  # soft-deleted accounts are hard-purged after this many days

# Child-before-parent so the deletes never violate a FK regardless of dialect / FK pragma.
_OWNED_MODELS_IN_DELETE_ORDER = (
    RunVerdict,
    RunDiagnosis,
    RunTrajectory,
    DomainSkill,
    Application,
    Resume,
    Job,
    LLMUsage,
    UserCredential,
    SiteAccount,
    UserLLMConfig,
    UserSettings,
    PlatformSession,
    RefreshToken,
)


_WITHDRAWN_FROM = (
    ApplicationStatus.QUEUED,
    ApplicationStatus.PENDING_REVIEW,
    ApplicationStatus.APPROVED,
)


async def revoke_user_access(db: AsyncSession, user_id: str) -> None:
    """Soft-delete side effects, applied IMMEDIATELY and WITHOUT committing (the caller's
    transaction commits them together with ``deleted_at``): drop stored credentials/LLM keys and
    platform sessions, and withdraw not-yet-running applications so nothing is submitted later."""
    skip = {"skip_tenant_filter": True}
    for model in (UserCredential, UserLLMConfig, PlatformSession):
        await db.execute(delete(model).where(model.user_id == user_id).execution_options(**skip))
    await db.execute(
        update(Application)
        .where(Application.user_id == user_id, Application.status.in_(_WITHDRAWN_FROM))
        .values(status=ApplicationStatus.WITHDRAWN)
        .execution_options(synchronize_session=False, **skip)
    )


async def delete_user_data(db: AsyncSession, user_id: str) -> dict[str, int]:
    """Hard-delete every artifact belonging to ``user_id`` (files + DB rows + credentials)."""
    # 1. Stored files FIRST. The trailing "/" confines deletion to this user's tree — a bare
    #    "users/u1" prefix would also match "users/u10/..." (S3 prefix is substring-based). If
    #    storage deletion fails we ABORT (don't touch the DB) so the daily purge retries the
    #    still-soft-deleted account rather than orphaning files behind a deleted user row.
    try:
        files_removed = await StorageService(get_storage(), user_id).delete_prefix(
            keys.user_prefix(user_id) + "/"
        )
    except Exception as exc:
        logger.warning("purge.storage_failed_will_retry", user_id=user_id, error=str(exc))
        return {"rows_deleted": 0, "files_removed": 0, "purged": 0}

    # 2. DB rows — explicit, child-first, tenant filter bypassed (admin op).
    rows_deleted = 0
    # SkillFeedback has no user_id: reach it through the user's skills, before the skills.
    result = await db.execute(
        delete(SkillFeedback)
        .where(
            SkillFeedback.skill_id.in_(select(DomainSkill.id).where(DomainSkill.user_id == user_id))
        )
        .execution_options(skip_tenant_filter=True, synchronize_session=False)
    )
    rows_deleted += result.rowcount or 0
    for model in _OWNED_MODELS_IN_DELETE_ORDER:
        result = await db.execute(
            delete(model).where(model.user_id == user_id).execution_options(skip_tenant_filter=True)
        )
        rows_deleted += result.rowcount or 0
    # Non-tenant tables holding PII or user-scoped tokens (no FK-cascade reliance on SQLite).
    for token_model in (EmailVerificationToken, PasswordResetToken):
        result = await db.execute(delete(token_model).where(token_model.user_id == user_id))
        rows_deleted += result.rowcount or 0
    # Invite codes are global rows that may be bound to this user's email: clear that PII
    # (the code itself stays for audit/accounting).
    user_row = (
        await db.execute(
            select(User.email, User.invited_by_code_id)
            .where(User.id == user_id)
            .execution_options(skip_tenant_filter=True)
        )
    ).first()
    if user_row is not None:
        email = (user_row.email or "").strip().lower()
        # Match by email (case-insensitive) AND by the invite this user actually redeemed, so a
        # normalisation mismatch (SQL lower() only folds ASCII) can never leave the PII behind.
        # ``note`` is admin free text that typically names the invitee; it is only cleared on
        # invites bound to one email (a shared multi-use invite's note is not this user's PII).
        conditions = []
        if email:
            conditions.append(func.lower(InviteCode.bound_email) == email)
        if user_row.invited_by_code_id:
            conditions.append(
                and_(
                    InviteCode.id == user_row.invited_by_code_id,
                    InviteCode.bound_email.is_not(None),
                )
            )
        if conditions:
            await db.execute(
                update(InviteCode)
                .where(or_(*conditions))
                .values(bound_email=None, note=None)
                .execution_options(synchronize_session=False)
            )
    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()

    logger.info("purge.user_data_deleted", user_id=user_id, rows=rows_deleted, files=files_removed)
    return {"rows_deleted": rows_deleted, "files_removed": files_removed, "purged": 1}
