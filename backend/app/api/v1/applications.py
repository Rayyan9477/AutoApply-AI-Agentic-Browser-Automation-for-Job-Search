"""Application tracking API routes."""

from __future__ import annotations

import contextlib
import hmac
import os
import re
import time
from pathlib import Path
from typing import Any, Literal

import structlog
from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import FileResponse, JSONResponse
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from app.api.deps import CurrentUser, get_redis, get_tenant_db
from app.config.constants import DEFAULT_PAGE_SIZE
from app.core.automation import intervention as iv
from app.core.doc_extract import MAX_TEXT_CHARS
from app.core.documents.sandbox import extract_isolated
from app.core.exceptions import IntegrityError, RecordNotFoundError
from app.core.ratelimit import rate_limit, rate_limit_user
from app.core.storage import StorageService, get_storage
from app.core.storage.keys import is_screenshot_key
from app.core.storage.local import LocalFileStorage
from app.db.arq import get_arq_pool
from app.models.enums import ApplicationStatus
from app.models.harness import RunTrajectory
from app.schemas.application import (
    ApplicationBatchCreate,
    ApplicationBulkApprove,
    ApplicationCreate,
    ApplicationIntervention,
    ApplicationListResponse,
    ApplicationNotesUpdate,
    ApplicationResponse,
    ApplicationStatusUpdate,
    CoverLetterResponse,
    CoverLetterTextResponse,
    InterventionAccepted,
    InterventionRequestResponse,
    RunEvidenceResponse,
    failure_message,
)
from app.services import application as app_service
from app.services import cover_letter as cover_letter_service
from app.services import dispatch

logger = structlog.get_logger(__name__)
router = APIRouter()
# Public (no bearer): serves HMAC-signed local-storage screenshot URLs to <img> tags. Mounted by
# ``api/v1/router.py`` WITHOUT the auth guard at ``/files``; S3 deployments use presigned URLs.
files_router = APIRouter()
SIGNED_URL_TTL_S = 900
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}

# Apply dispatch + cover-letter generation trigger LLM/browser work — cap per-client rate.
_COSTLY = Depends(rate_limit(30, 60, per_user=True))


def _live_apply_disabled(exc: dispatch.LiveApplyDisabledError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc), "code": exc.code})


@router.post(
    "/",
    response_model=ApplicationResponse,
    status_code=201,
    dependencies=[_COSTLY],
    summary="Create an application",
    responses={
        200: {
            "description": (
                "An active application already existed; returned. A missing résumé is "
                "attached only while it is still pre-submit"
            )
        }
    },
)
async def create_application(
    data: ApplicationCreate,
    user: CurrentUser,
    response: Response,
    db: AsyncSession = Depends(get_tenant_db),
    pool: ArqRedis | None = Depends(get_arq_pool),
) -> ApplicationResponse:
    """Create a single job application and dispatch it according to apply_mode.

    Returns ``201`` for a new application. If the job already has an active application,
    that row is returned with ``200``: it is not re-dispatched and its status is
    not reset (a double click must not restart an in-flight or finished apply). The only
    change is that a NULL ``resume_id`` is filled in while the row is still pre-submit
    (pending_review, queued, approved); a set or post-submit row is left untouched.
    """
    app, created = await app_service.create_application(db, data, user.id)
    if created:
        await dispatch.dispatch_for_mode(db, pool, app)
    else:
        response.status_code = 200
    await db.refresh(app, ["job"])  # dispatch refreshes the row; hydrate title/company/url
    return app_service.application_to_response(app)


@router.post(
    "/batch",
    response_model=list[ApplicationResponse],
    status_code=201,
    dependencies=[_COSTLY],
    summary="Batch create applications",
)
async def batch_create(
    data: ApplicationBatchCreate,
    user: CurrentUser,
    db: AsyncSession = Depends(get_tenant_db),
    pool: ArqRedis | None = Depends(get_arq_pool),
) -> list[ApplicationResponse]:
    """Create multiple job applications at once, each dispatched by apply_mode."""
    apps = await app_service.create_batch(db, data, user.id)
    for app in apps:
        await dispatch.dispatch_for_mode(db, pool, app)
    return [app_service.application_to_response(a) for a in apps]


@router.get("/", response_model=ApplicationListResponse, summary="List applications")
async def list_applications(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=100),
    status: str | None = Query(default=None),
    db: AsyncSession = Depends(get_tenant_db),
) -> ApplicationListResponse:
    """List the current user's applications with pagination and optional status filter."""
    return await app_service.list_applications(db, page, page_size, status)


@router.post(
    "/bulk-approve",
    response_model=dict,
    summary="Approve and enqueue a set of staged (batch) applications",
)
async def bulk_approve(
    data: ApplicationBulkApprove,
    db: AsyncSession = Depends(get_tenant_db),
    pool: ArqRedis | None = Depends(get_arq_pool),
) -> dict[str, Any]:
    """Approve a set of the current user's staged applications and enqueue them together."""
    try:
        count = await dispatch.bulk_approve(db, pool, data.application_ids)
    except dispatch.LiveApplyDisabledError as exc:
        return _live_apply_disabled(exc)  # type: ignore[return-value]
    return {"approved": count}


@router.get("/{app_id}", response_model=ApplicationResponse, summary="Get a single application")
async def get_application(
    app_id: str,
    db: AsyncSession = Depends(get_tenant_db),
) -> ApplicationResponse:
    """Get one of the current user's applications by ID. Returns 404 if not found."""
    app = await app_service.get_application(db, app_id)
    return app_service.application_to_response(app)


@router.put(
    "/{app_id}/approve",
    response_model=ApplicationResponse,
    summary="Approve a pending application",
    responses={409: {"description": "Only pending_review or queued applications can be approved"}},
)
async def approve_application(
    app_id: str,
    db: AsyncSession = Depends(get_tenant_db),
    pool: ArqRedis | None = Depends(get_arq_pool),
) -> ApplicationResponse:
    """Approve a pending application and enqueue it for automated submission."""
    try:
        dispatch.require_live_apply()
        # Boards and users without the live-apply entitlement never reach the queue.
        staged = await app_service.get_application(db, app_id)
        if staged.status in (ApplicationStatus.PENDING_REVIEW, ApplicationStatus.QUEUED):
            await dispatch.assert_live_apply_allowed(db, staged)
    except dispatch.LiveApplyDisabledError as exc:
        return _live_apply_disabled(exc)  # type: ignore[return-value]
    app = await app_service.approve_application(db, app_id)
    # A stored result from an earlier run would make Arq drop this enqueue silently.
    await dispatch.forget_finished_apply(pool, app.id)
    await dispatch.enqueue_apply(pool, app.id)
    return app_service.application_to_response(app)


@router.post(
    "/{app_id}/retry",
    response_model=ApplicationResponse,
    dependencies=[_COSTLY],
    summary="Retry a failed, simulated or withdrawn application",
    responses={409: {"description": "Not retryable, or the job has another active application"}},
)
async def retry_application(
    app_id: str,
    db: AsyncSession = Depends(get_tenant_db),
    pool: ArqRedis | None = Depends(get_arq_pool),
) -> ApplicationResponse:
    """Re-queue the application and dispatch it again according to its apply_mode."""
    app = await app_service.retry_application(db, pool, app_id)
    return app_service.application_to_response(app)


@router.post(
    "/{app_id}/cover-letter",
    response_model=CoverLetterResponse,
    dependencies=[_COSTLY],
    summary="Generate a cover letter for an application",
)
async def generate_cover_letter(
    app_id: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_tenant_db),
) -> CoverLetterResponse:
    """Generate (LLM) and store a cover letter for the application's job + resume."""
    app = await cover_letter_service.generate_cover_letter(db, app_id, user.id)
    return CoverLetterResponse(application_id=app.id, cover_letter_path=app.cover_letter_path)


_COVER_LETTER_MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


@router.get(
    "/{app_id}/cover-letter/download",
    summary="Download the stored cover letter",
)
async def download_cover_letter(
    app_id: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_tenant_db),
) -> FileResponse:
    """Stream the stored cover letter; the media type comes from the stored key's suffix."""
    app = await app_service.get_application(db, app_id)
    key = app.cover_letter_path
    if not key:
        raise RecordNotFoundError("Cover letter", app_id)
    suffix = Path(key).suffix.lower()
    try:
        tmp_path = await StorageService(get_storage(), user.id).materialize_to_temp(
            key, suffix=suffix
        )
    except (FileNotFoundError, PermissionError) as exc:
        raise RecordNotFoundError("Cover letter", app_id) from exc

    company = re.sub(r"[^A-Za-z0-9]+", "-", (app.job.company if app.job else "") or "").strip("-")
    name = f"cover-letter-{company}" if company else "cover-letter"
    return FileResponse(
        path=tmp_path,
        media_type=_COVER_LETTER_MEDIA_TYPES.get(suffix, "application/octet-stream"),
        filename=f"{name}{suffix}",
        background=BackgroundTask(os.remove, tmp_path),
    )


@router.get(
    "/{app_id}/cover-letter/text",
    response_model=CoverLetterTextResponse,
    summary="Extracted text of the stored cover letter",
    # Each call spawns a sandboxed parser process that shares the (size-1) parse semaphore
    # with resume uploads, so it must be throttled per user.
    dependencies=[Depends(rate_limit_user(20, 60))],
)
async def get_cover_letter_text(
    app_id: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_tenant_db),
) -> CoverLetterTextResponse:
    """Return the stored cover letter as plain text (safe extraction, size-capped)."""
    app = await app_service.get_application(db, app_id)
    key = app.cover_letter_path
    if not key:
        raise RecordNotFoundError("Cover letter", app_id)
    suffix = Path(key).suffix.lower()
    if suffix not in (".pdf", ".docx"):
        raise RecordNotFoundError("Cover letter", app_id)
    try:
        tmp_path = await StorageService(get_storage(), user.id).materialize_to_temp(
            key, suffix=suffix
        )
    except (FileNotFoundError, PermissionError) as exc:
        raise RecordNotFoundError("Cover letter", app_id) from exc
    try:
        text = await extract_isolated(tmp_path, suffix)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)
    fmt: Literal["pdf", "docx"] = "pdf" if suffix == ".pdf" else "docx"
    return CoverLetterTextResponse(text=text[:MAX_TEXT_CHARS], format=fmt)


async def _sign_key(user_id: str, key: object) -> str | None:
    """A short-lived signed URL for one of the user's screenshots (None for anything else)."""
    if not isinstance(key, str) or not is_screenshot_key(user_id, key):
        return None
    try:
        return await StorageService(get_storage(), user_id).url_for(
            key, expires_in=SIGNED_URL_TTL_S
        )
    except Exception as exc:
        logger.warning("screenshot_sign_failed", error=type(exc).__name__)
        return None


async def _intervention_response(
    user_id: str, entry: dict[str, Any]
) -> InterventionRequestResponse:
    summary = entry.get("summary")
    return InterventionRequestResponse.model_validate(
        {
            **{k: entry.get(k) for k in ("request_id", "application_id", "kind", "prompt")},
            "host": entry.get("host") or "",
            "expires_at": entry.get("expires_at") or "",
            "options": entry.get("options"),
            "summary": summary if isinstance(summary, dict) else None,
            "screenshot_url": await _sign_key(user_id, entry.get("screenshot_key")),
        }
    )


@router.get(
    "/interventions/pending",
    response_model=list[InterventionRequestResponse],
    summary="Requests waiting for the current user (reload / reconnect recovery)",
)
async def list_pending_interventions(
    user: CurrentUser,
    redis: Redis | None = Depends(get_redis),
) -> list[InterventionRequestResponse]:
    """Open human-in-the-loop requests of the caller, oldest first (empty when none)."""
    if redis is None:
        return []
    out: list[InterventionRequestResponse] = []
    for entry in await iv.list_pending(redis, user.id):
        with contextlib.suppress(ValueError):
            out.append(await _intervention_response(user.id, entry))
    return out


@router.post(
    "/{app_id}/intervention",
    response_model=InterventionAccepted,
    status_code=202,
    summary="Answer, approve, reject or dismiss a pending request",
    responses={
        404: {"description": "Unknown or expired request"},
        409: {"description": "The application is not applying"},
    },
)
async def resolve_application_intervention(
    app_id: str,
    data: ApplicationIntervention,
    user: CurrentUser,
    db: AsyncSession = Depends(get_tenant_db),
    redis: Redis | None = Depends(get_redis),
) -> InterventionAccepted:
    """Deliver the user's decision to the run blocked on ``request_id``.

    The request must be in the CALLER's pending set (ownership), the application must still be
    ``applying``, and exactly one answer is accepted per request.
    """
    app = await app_service.get_application(db, app_id)  # 404 + tenant-ownership check
    if redis is None:
        raise HTTPException(status_code=503, detail="intervention channel unavailable")
    request_id, action, answer = data.request_id, data.action, data.answer
    if request_id is None:  # legacy ``{response}``: the application's single pending request
        mine = [
            e for e in await iv.list_pending(redis, user.id) if e.get("application_id") == app_id
        ]
        if len(mine) != 1:
            raise RecordNotFoundError("Intervention request", app_id)
        request_id, action, answer = mine[0]["request_id"], "answer", data.response
    entry = await iv.get_pending(redis, user.id, request_id)
    if entry is None or entry.get("application_id") != app_id:
        raise RecordNotFoundError("Intervention request", request_id)
    if app.status != ApplicationStatus.APPLYING:
        raise IntegrityError("The application is no longer applying")
    decision_kind = entry.get("kind") in iv.DECISION_KINDS
    if action in ("approve", "reject") and not decision_kind:
        raise HTTPException(status_code=422, detail="approve/reject only applies to approvals")
    if action == "answer" and decision_kind:
        raise HTTPException(status_code=422, detail="this request is approved or rejected")
    if not await iv.post_answer(redis, user.id, request_id, str(action), answer):
        raise RecordNotFoundError("Intervention request", request_id)  # lost the race
    return InterventionAccepted()


@router.get(
    "/{app_id}/run",
    response_model=RunEvidenceResponse,
    summary="What the latest live run showed",
    responses={404: {"description": "The application has no live run"}},
)
async def get_application_run(
    app_id: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_tenant_db),
) -> RunEvidenceResponse:
    """Outcome, stop reason, confirmation, failure class and message, screenshots and cost."""
    app = await app_service.get_application(db, app_id)
    traj = (
        await db.execute(
            select(RunTrajectory)
            .where(RunTrajectory.application_id == app_id)
            .order_by(RunTrajectory.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if app.outcome is None and traj is None:
        raise RecordNotFoundError("Run", app_id)
    ev: dict[str, Any] = (
        app.submission_evidence if isinstance(app.submission_evidence, dict) else {}
    )
    fclass = ev.get("failure_class") or (
        traj.failure_class.value if traj and traj.failure_class else None
    )
    if app.status == ApplicationStatus.APPLIED:
        fclass = None
    shots = [u for k in (app.browser_screenshots or []) if (u := await _sign_key(user.id, k))]
    outcome = app.outcome or (traj.outcome if traj else None) or "error"
    return RunEvidenceResponse(
        outcome=outcome,
        stop_reason=ev.get("stop_reason") or (traj.stop_reason if traj else None),
        confirmation_id=app.confirmation_id,
        confirmation_text=ev.get("confirmation_text"),
        failure_class=fclass,
        failure_message=failure_message(fclass) if fclass else None,
        final_url=ev.get("final_url"),
        screenshots=shots,
        cost_usd=ev.get("cost_usd", traj.cost_usd if traj else None),
        duration_s=ev.get("duration_s", traj.duration_ms / 1000 if traj else None),
        steps=ev.get("steps", len(traj.steps) if traj else None),
        started_at=ev.get("started_at"),
        finished_at=ev.get("finished_at"),
    )


@files_router.get("/{key:path}", include_in_schema=False)
async def serve_signed_file(key: str, expires: int, sig: str) -> Response:
    """Serve one local-storage screenshot for a valid, unexpired HMAC signature.

    Only ``users/<id>/screenshots/`` images are served; every failure is the same bare 404 so
    the route is no oracle for keys or signatures.
    """
    not_found = Response(status_code=404)
    storage = get_storage()
    if not isinstance(storage, LocalFileStorage) or expires < int(time.time()):
        return not_found
    parts = key.split("/")
    if len(parts) < 4 or parts[0] != "users" or parts[2] != "screenshots" or ".." in parts:
        return not_found
    if not hmac.compare_digest(storage._sign(key, expires), sig):
        return not_found
    media = _IMAGE_TYPES.get(Path(key).suffix.lower())
    if media is None:
        return not_found
    try:
        data = await storage.get(key)
    except (FileNotFoundError, ValueError, OSError):
        return not_found
    return Response(
        data,
        media_type=media,
        headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


@router.put(
    "/{app_id}/status",
    response_model=ApplicationResponse,
    summary="Update application status",
    responses={409: {"description": "Transition not allowed from the current status"}},
)
async def update_status(
    app_id: str,
    update: ApplicationStatusUpdate,
    db: AsyncSession = Depends(get_tenant_db),
) -> ApplicationResponse:
    """Update an application's status and optional notes (manual state machine)."""
    app = await app_service.update_status(db, app_id, update)
    return app_service.application_to_response(app)


@router.patch(
    "/{app_id}/notes",
    response_model=ApplicationResponse,
    summary="Set the user's notes on an application",
)
async def update_notes(
    app_id: str,
    update: ApplicationNotesUpdate,
    db: AsyncSession = Depends(get_tenant_db),
) -> ApplicationResponse:
    """Set or clear the user's own notes; never changes status or the system note."""
    app = await app_service.update_user_notes(db, app_id, update)
    return app_service.application_to_response(app)


@router.delete(
    "/{app_id}",
    status_code=204,
    summary="Delete an application",
)
async def delete_application(
    app_id: str,
    db: AsyncSession = Depends(get_tenant_db),
) -> None:
    """Delete an application record."""
    await app_service.delete_application(db, app_id)
