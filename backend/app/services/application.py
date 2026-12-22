"""Application management service.

Handles creating, listing, approving, and updating job applications.
"""

from datetime import UTC, datetime
from typing import Any

import structlog
from arq.connections import ArqRedis
from sqlalchemy import func, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError as DBIntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.core.exceptions import IntegrityError, RecordNotFoundError
from app.core.job_discovery.url_safety import safe_http_url
from app.models.application import Application
from app.models.enums import ApplicationStatus, ApplyMode
from app.models.job import Job
from app.models.resume import Resume
from app.schemas.application import (
    ApplicationBatchCreate,
    ApplicationCreate,
    ApplicationListResponse,
    ApplicationNotesUpdate,
    ApplicationResponse,
    ApplicationStatusUpdate,
)
from app.services import dispatch
from app.services.user_prefs import default_apply_mode, default_resume_id, get_user_settings

logger = structlog.get_logger(__name__)

_S = ApplicationStatus
# Before anything was submitted the user may only withdraw, or record that they applied
# by hand (APPLIED). Pipeline-owned states (QUEUED, APPLYING, ...) are never set manually.
_PRE_SUBMIT_TARGETS = frozenset({_S.WITHDRAWN, _S.APPLIED})

# Manual (API) status transitions. A same-status update (notes only) is always allowed and
# is not listed here. The worker drives its own transitions and does not consult this.
ALLOWED_TRANSITIONS: dict[ApplicationStatus, frozenset[ApplicationStatus]] = {
    _S.PENDING_REVIEW: _PRE_SUBMIT_TARGETS,
    _S.QUEUED: _PRE_SUBMIT_TARGETS,
    _S.APPROVED: _PRE_SUBMIT_TARGETS,
    _S.FAILED: _PRE_SUBMIT_TARGETS,
    _S.SIMULATED: _PRE_SUBMIT_TARGETS,
    _S.APPLIED: frozenset({_S.INTERVIEW, _S.REJECTED, _S.OFFER, _S.WITHDRAWN}),
    _S.INTERVIEW: frozenset({_S.OFFER, _S.REJECTED, _S.WITHDRAWN}),
    _S.OFFER: frozenset({_S.REJECTED, _S.WITHDRAWN}),
    # UNCONFIRMED is reachable ONLY by the worker/reaper (it is in no target set here); the
    # user resolves it once they have checked their email or the site.
    _S.UNCONFIRMED: frozenset({_S.APPLIED, _S.FAILED, _S.WITHDRAWN}),
    _S.APPLYING: frozenset(),  # the worker owns it; the reaper recovers a lost run
    _S.REJECTED: frozenset(),
    _S.WITHDRAWN: frozenset(),  # use POST /retry to bring it back
}

# States ``retry_application`` may restart from.
RETRYABLE_STATES = frozenset({_S.FAILED, _S.SIMULATED, _S.WITHDRAWN})

_ACTIVE_CLASH = "Another active application already exists for this job"


def application_to_response(app: Application) -> ApplicationResponse:
    """Serialize an Application, hydrating job_title/company from the related job.

    The denormalized display fields are only filled when the ``job`` relationship is already
    loaded (list/detail eager-load it); callers that pass an object without it loaded — e.g.
    a freshly created row — get ``None``, and never trigger a lazy load in the async context.
    """
    item = ApplicationResponse.model_validate(app)
    if "job" not in sa_inspect(app).unloaded and app.job is not None:
        item.job_title = app.job.title
        item.company = app.job.company
        item.job_url = safe_http_url(app.job.url, context="application_response")
        item.job_platform = app.job.platform
    return item


# States that DON'T block a fresh application for the same (user, job) — mirrors the
# partial-unique ``uq_app_active_job`` index.
_TERMINAL_STATES = (
    ApplicationStatus.REJECTED,
    ApplicationStatus.WITHDRAWN,
    ApplicationStatus.FAILED,
    ApplicationStatus.SIMULATED,
)

# Pre-submit states a résumé may still be attached to (the worker has not loaded it yet).
_ATTACHABLE_STATES = (
    ApplicationStatus.PENDING_REVIEW,
    ApplicationStatus.QUEUED,
    ApplicationStatus.APPROVED,
)


async def _assert_owned(db: AsyncSession, model: Any, record_id: str) -> None:
    """Confirm a referenced record exists for the current tenant before linking to it.

    The ``do_orm_execute`` filter is SELECT-only, so it never validates FK targets on
    INSERT — without this a client could create an Application referencing another
    tenant's job_id/resume_id. The scoped SELECT returns None for a foreign id.
    """
    found = (await db.execute(select(model.id).where(model.id == record_id))).scalar_one_or_none()
    if found is None:
        raise RecordNotFoundError(f"{model.__name__} '{record_id}' not found")


async def _resolve_defaults(
    db: AsyncSession, user_id: str, apply_mode: ApplyMode | None, resume_id: str | None
) -> tuple[ApplyMode, str | None]:
    """Fill what the client omitted from the user's settings and newest base résumé.

    An explicit ``apply_mode``/``resume_id`` always wins; the settings row is only read
    when the mode is missing.
    """
    if apply_mode is None:
        apply_mode = default_apply_mode(await get_user_settings(db, user_id))
    if not resume_id:
        resume_id = await default_resume_id(db)
    return apply_mode, resume_id


async def create_application(
    db: AsyncSession,
    data: ApplicationCreate,
    user_id: str,
) -> tuple[Application, bool]:
    """Create a single job application, or return the active one for the same job.

    Args:
        db: Async database session.
        data: Application creation data. An omitted ``apply_mode`` comes from the user's
            settings; an omitted ``resume_id`` becomes their newest base résumé.

    Returns:
        ``(application, created)``. ``created`` is ``False`` when an active application
        for this (user, job) already existed; that row is returned (a NULL ``resume_id`` is
        filled in, never replaced) and the caller must not dispatch it again.
    """
    await _assert_owned(db, Job, data.job_id)
    if data.resume_id:
        await _assert_owned(db, Resume, data.resume_id)
    apply_mode, resume_id = await _resolve_defaults(db, user_id, data.apply_mode, data.resume_id)
    match_score = (
        await db.execute(select(Job.match_score).where(Job.id == data.job_id))
    ).scalar_one_or_none()

    application = Application(
        user_id=user_id,
        job_id=data.job_id,
        resume_id=resume_id,
        apply_mode=apply_mode,
        status=ApplicationStatus.QUEUED,
        # Carry the job's analysed match score (0 is the "not yet scored" placeholder).
        ats_score=match_score if match_score else None,
    )
    # Attempt the insert inside a SAVEPOINT so a unique-constraint violation rolls back
    # ONLY this insert (not the whole session) — the caller then continues to commit.
    try:
        async with db.begin_nested():
            db.add(application)
            await db.flush()
    except DBIntegrityError:
        # An active application for this (user, job) already exists — return it (idempotent
        # create), so a double-submit/retry can't create a duplicate auto-apply.
        existing = (
            await db.execute(
                select(Application).where(
                    Application.job_id == data.job_id,
                    Application.status.notin_(_TERMINAL_STATES),
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            logger.info("application_create_idempotent", app_id=existing.id, job_id=data.job_id)
            if (
                existing.resume_id is None
                and resume_id is not None
                and existing.status in _ATTACHABLE_STATES
            ):
                # Attach a resume (already tenant-verified above or a user-owned default)
                # to a pre-submit row saved before one existed. Never replace a set one, and
                # never touch a row the worker has started or finished (the record must
                # reflect what was actually submitted).
                existing.resume_id = resume_id
                await db.commit()
            await db.refresh(existing, ["job"])
            return existing, False
        raise
    await db.commit()
    await db.refresh(application)
    await db.refresh(application, ["job"])  # so the 201 body carries title/company/url
    logger.info("application_created", app_id=application.id, job_id=data.job_id)
    return application, True


async def create_batch(
    db: AsyncSession,
    data: ApplicationBatchCreate,
    user_id: str,
) -> list[Application]:
    """Create multiple applications at once.

    Args:
        db: Async database session.
        data: Batch creation data containing multiple job IDs. Omitted ``apply_mode`` and
            ``resume_id`` fall back exactly as in :func:`create_application`.

    Returns:
        List of newly created Applications.
    """
    if data.resume_id:
        await _assert_owned(db, Resume, data.resume_id)
    apply_mode, resume_id = await _resolve_defaults(db, user_id, data.apply_mode, data.resume_id)
    requested = set(data.job_ids)
    owned = set((await db.execute(select(Job.id).where(Job.id.in_(requested)))).scalars().all())
    missing = requested - owned
    if missing:
        raise RecordNotFoundError(f"Jobs not found: {sorted(missing)}")

    # Skip jobs that already have an active application (dedup, mirrors uq_app_active_job).
    existing_active = set(
        (
            await db.execute(
                select(Application.job_id).where(
                    Application.job_id.in_(requested),
                    Application.status.notin_(_TERMINAL_STATES),
                )
            )
        )
        .scalars()
        .all()
    )

    applications: list[Application] = []
    for job_id in data.job_ids:
        if job_id in existing_active:
            continue
        app = Application(
            user_id=user_id,
            job_id=job_id,
            resume_id=resume_id,
            apply_mode=apply_mode,
            status=ApplicationStatus.QUEUED,
        )
        db.add(app)
        applications.append(app)

    await db.commit()
    for app in applications:
        await db.refresh(app)

    logger.info("batch_applications_created", count=len(applications))
    return applications


async def list_applications(
    db: AsyncSession,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    status: str | None = None,
) -> ApplicationListResponse:
    """List applications with pagination and optional status filter.

    Args:
        db: Async database session.
        page: Page number (1-indexed).
        page_size: Items per page.
        status: Optional status filter.

    Returns:
        Paginated application list response.
    """
    page_size = min(page_size, MAX_PAGE_SIZE)
    offset = (page - 1) * page_size

    query = select(Application).options(selectinload(Application.job))
    count_query = select(func.count(Application.id))

    if status:
        query = query.where(Application.status == status)
        count_query = count_query.where(Application.status == status)

    query = query.order_by(Application.created_at.desc()).offset(offset).limit(page_size)

    result = await db.execute(query)
    apps = list(result.scalars().all())

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    items = [application_to_response(app) for app in apps]

    return ApplicationListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        has_next=(page * page_size) < total,
    )


async def get_application(db: AsyncSession, app_id: str) -> Application:
    """Get a single application by ID.

    Args:
        db: Async database session.
        app_id: UUID of the application.

    Returns:
        The Application model instance.

    Raises:
        RecordNotFoundError: If application does not exist.
    """
    result = await db.execute(
        select(Application).where(Application.id == app_id).options(selectinload(Application.job)),
    )
    app = result.scalar_one_or_none()
    if app is None:
        raise RecordNotFoundError("Application", app_id)
    return app


async def approve_application(db: AsyncSession, app_id: str) -> Application:
    """Approve a pending application for submission.

    Args:
        db: Async database session.
        app_id: UUID of the application to approve.

    Returns:
        The updated Application.

    Raises:
        RecordNotFoundError: If application does not exist.
        IntegrityError: (409) The application is not pending_review or queued.
    """
    app = await get_application(db, app_id)
    if app.status not in (ApplicationStatus.PENDING_REVIEW, ApplicationStatus.QUEUED):
        raise IntegrityError(
            f"Cannot approve application in '{app.status}' state. "
            "Only pending_review or queued applications can be approved."
        )
    app.status = ApplicationStatus.APPROVED
    await db.commit()
    await db.refresh(app)
    logger.info("application_approved", app_id=app_id)
    return app


async def update_status(
    db: AsyncSession,
    app_id: str,
    update: ApplicationStatusUpdate,
) -> Application:
    """Apply a manual status change (and optional notes) under ``ALLOWED_TRANSITIONS``.

    A same-status update only changes the notes; ``applied_at`` is stamped only when the
    row moves into APPLIED, so re-saving notes keeps the original date.

    Raises:
        RecordNotFoundError: If application does not exist.
        IntegrityError: (409) The transition is not allowed, or it would re-activate a row
            for a job that already has another active application.
    """
    app = await get_application(db, app_id)
    current = ApplicationStatus(app.status)
    if update.status != current and update.status not in ALLOWED_TRANSITIONS[current]:
        raise IntegrityError(
            f"Cannot change an application from '{current.value}' to '{update.status.value}'"
        )
    if update.status != current:
        app.status = update.status
        if update.status == ApplicationStatus.APPLIED:
            app.applied_at = datetime.now(UTC)
            if current == ApplicationStatus.UNCONFIRMED:
                app.outcome = "user_confirmed"  # the user verified what the worker could not
    if update.notes is not None:
        app.user_notes = update.notes  # user-originated; ``notes`` is system-only
    await _flush_or_conflict(db)
    await db.commit()
    await db.refresh(app)
    await db.refresh(app, ["job"])
    logger.info(
        "application_status_updated", app_id=app_id, from_status=current, status=update.status
    )
    return app


async def update_user_notes(
    db: AsyncSession, app_id: str, update: ApplicationNotesUpdate
) -> Application:
    """Set or clear the user's own notes; never touches status or the system ``notes``.

    Raises:
        RecordNotFoundError: If the application does not exist for the current tenant.
    """
    app = await get_application(db, app_id)
    app.user_notes = update.user_notes
    await db.commit()
    await db.refresh(app)
    await db.refresh(app, ["job"])  # keep job_title/company/url hydrated like GET
    logger.info("application_user_notes_updated", app_id=app_id)
    return app


async def retry_application(db: AsyncSession, pool: ArqRedis | None, app_id: str) -> Application:
    """Restart a FAILED, SIMULATED or WITHDRAWN application through ``dispatch_for_mode``.

    The notes and any stale ``applied_at`` are cleared (the new attempt has not applied
    anything), the row goes back to QUEUED, and the apply-mode dispatch then enqueues it
    (autonomous) or stages it for approval (review/batch).

    Raises:
        RecordNotFoundError: If application does not exist.
        IntegrityError: (409) The status is not retryable, or the job already has another
            active application.
    """
    app = await get_application(db, app_id)
    if app.status not in RETRYABLE_STATES:
        raise IntegrityError(
            f"Cannot retry an application in '{app.status}' state; only failed, "
            "simulated or withdrawn applications can be retried"
        )
    app.status = ApplicationStatus.QUEUED
    app.notes = None
    app.applied_at = None
    # Evidence from the previous attempt must not leak onto the new one.
    app.confirmation_id = None
    app.outcome = None
    app.submission_evidence = None
    # Flush (not commit) to surface an index clash; dispatch_for_mode makes the single
    # commit with the final status, so a still-pending Arq job never sees a transient
    # QUEUED on a review-mode row.
    await _flush_or_conflict(db)
    # A finished run leaves Arq's result key behind, which would silently dedup the
    # re-enqueue under the same ``apply:{id}`` job id.
    await dispatch.forget_finished_apply(pool, app.id)
    await dispatch.dispatch_for_mode(db, pool, app)
    logger.info("application_retried", app_id=app_id, status=app.status)
    return app


async def _flush_or_conflict(db: AsyncSession) -> None:
    """Flush pending changes, mapping a ``uq_app_active_job`` clash to a domain 409.

    Moving a terminal row (outside the partial unique index) back to an active status can
    collide with a newer active application for the same job.
    """
    try:
        await db.flush()
    except DBIntegrityError as exc:
        await db.rollback()
        raise IntegrityError(_ACTIVE_CLASH) from exc


async def delete_application(db: AsyncSession, app_id: str) -> None:
    """Delete an application by ID.

    Args:
        db: Async database session.
        app_id: UUID of the application to delete.

    Raises:
        RecordNotFoundError: If application does not exist.
    """
    app = await get_application(db, app_id)
    await db.delete(app)
    await db.commit()
    logger.info("application_deleted", app_id=app_id)
