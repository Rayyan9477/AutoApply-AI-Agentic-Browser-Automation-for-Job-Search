"""Per-user preferences that drive the apply pipeline.

The single source for reading a user's ``UserSettings`` (falling back to the column
defaults when the user never saved any) and for picking the résumé an application uses
when the client does not name one.
"""

import structlog
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenant import current_user_id
from app.models.enums import ApplyMode, ResumeType
from app.models.resume import Resume
from app.models.user_settings import UserSettings
from app.schemas.settings import ApplicationAnswers

logger = structlog.get_logger(__name__)


def _with_column_defaults(settings: UserSettings) -> UserSettings:
    """Fill unset attributes from the model's column defaults.

    SQLAlchemy only applies ``default=`` at INSERT time, so an unsaved row would otherwise
    read ``None`` for ``apply_mode``/``min_ats_score``/``max_parallel``. Reading the values
    off the column metadata keeps the model the one place those defaults are declared.
    """
    for column in UserSettings.__table__.columns:
        default = column.default
        if default is None or getattr(settings, column.key) is not None:
            continue
        if default.is_scalar:
            setattr(settings, column.key, default.arg)
        elif default.is_callable:
            setattr(settings, column.key, default.arg(None))
    return settings


async def get_user_settings(db: AsyncSession, user_id: str) -> UserSettings:
    """Return the user's persisted settings, or unsaved defaults if there are none.

    The fallback is transient: it is never added to the session, so callers that only
    read preferences do not write a row as a side effect. ``UserSettings`` is PK-scoped
    (not a ``TenantMixin``), hence the explicit ``user_id`` filter.
    """
    row = (
        await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    ).scalar_one_or_none()
    if row is not None:
        return row
    return _with_column_defaults(UserSettings(user_id=user_id))


async def live_apply_enabled(db: AsyncSession, user_id: str) -> bool:
    """Whether the user is entitled to live browser applies (admin-set; default False).

    The apply runtime / dispatch MUST require this before driving a real browser.
    """
    return bool((await get_user_settings(db, user_id)).live_apply_enabled)


async def get_application_answers(db: AsyncSession, user_id: str) -> ApplicationAnswers:
    """The user's validated answer sheet; empty defaults if unset or the stored JSON is invalid."""
    raw = (await get_user_settings(db, user_id)).application_answers or {}
    try:
        return ApplicationAnswers.model_validate(raw)
    except ValidationError:
        logger.warning("user_prefs.invalid_application_answers", user_id=user_id)
        return ApplicationAnswers()


def default_apply_mode(settings: UserSettings) -> ApplyMode:
    """The user's preferred apply mode; an unrecognised stored value falls back to REVIEW.

    REVIEW is the safe fallback: it stages for approval instead of submitting.
    """
    try:
        return ApplyMode(settings.apply_mode)
    except ValueError:
        logger.warning(
            "user_prefs.invalid_apply_mode",
            user_id=settings.user_id,
            apply_mode=settings.apply_mode,
        )
        return ApplyMode.REVIEW


async def default_resume_id(db: AsyncSession) -> str | None:
    """The current user's newest BASE résumé that has extracted text, else ``None``.

    Tenant-scoped by the ``do_orm_execute`` filter. Without a tenant in context the filter
    itself now raises ``TenantScopeError``; this guard returns ``None`` first so a missing
    tenant degrades to "no default résumé" rather than an error.
    """
    if current_user_id.get() is None:
        logger.warning("user_prefs.default_resume_without_tenant")
        return None
    return (
        await db.execute(
            select(Resume.id)
            .where(
                Resume.type == ResumeType.BASE,
                Resume.content_text.isnot(None),
                func.length(func.trim(Resume.content_text)) > 0,
            )
            .order_by(Resume.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
