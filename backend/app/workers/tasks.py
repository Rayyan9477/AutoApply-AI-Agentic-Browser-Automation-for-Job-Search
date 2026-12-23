"""Arq worker tasks: the apply pipeline.

``apply_to_job`` is fed by ``services.dispatch.enqueue_apply`` onto the dedicated browser queue
(``BROWSER__QUEUE_NAME``, default ``arq:browser``) and consumed by ``BrowserWorkerSettings``;
``WorkerSettings`` is the general queue (harness review, board search, crons). With
``BROWSER__LIVE_APPLY`` off the submit is a provable placeholder (SIMULATED); with it on the
live engine runs (``runtime.apply.run_apply``) under a per-user concurrency slot and a per-host
spacing, and the engine outcome maps to APPLIED / UNCONFIRMED / FAILED.

Run with: ``arq app.workers.tasks.WorkerSettings`` and
``arq app.workers.tasks.BrowserWorkerSettings``.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import UTC, datetime
from typing import Any, ClassVar

import structlog
from arq import Retry, cron
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.websocket.bus import publish_progress
from app.config.settings import get_settings
from app.core.automation.runtime.apply import (
    ApplyPrerequisiteError,
    ApplyRunResult,
    TransientApplyError,
    is_transient_text,
    submission_marked,
)
from app.core.automation.runtime.errors import SlotWaitTimeout
from app.core.exceptions import LLMBudgetExceededError
from app.core.harness.anomaly import detect_anomalies
from app.db.arq import arq_redis_settings
from app.db.session import async_session_factory
from app.db.tenant import tenant_as
from app.models.application import Application
from app.models.enums import ApplicationStatus
from app.models.job import Job
from app.models.user import User
from app.observability.browser_env import disable_browser_use_telemetry
from app.observability.metrics import (
    applications_total,
    queue_processing_duration_seconds,
)
from app.services import dispatch, reaper
from app.services.user_prefs import get_user_settings
from app.workers.review import review_application_run
from app.workers.search import search_boards_func

# browser_use is only imported lazily (inside functions), so this precedes its first import.
disable_browser_use_telemetry()

logger = structlog.get_logger(__name__)

_ARQ_QUEUE = "arq:queue"  # Arq's default queue key (a sorted set)
MAX_TRIES = 3  # shared by WorkerSettings.max_tries and the retry-exhaustion check
# The only statuses an apply run may start from; anything else is skipped by ``_apply``.
_RUNNABLE_STATES = frozenset({ApplicationStatus.QUEUED, ApplicationStatus.APPROVED})

# Returned by ``_submit_application`` when live apply is off. ``_apply`` maps it to the
# terminal SIMULATED status so a demo run is never recorded as a real submission.
PLACEHOLDER_CONFIRMATION = "placeholder-confirmation"
SIMULATED_NOTE = (
    "Simulated run: live apply is off (BROWSER__LIVE_APPLY=false); nothing was submitted."
)

UNCONFIRMED_CANCEL_NOTE = (
    "The run was stopped after the application may have been submitted. Check your email or "
    "the employer's site, then mark the result."
)
# A job waiting on concurrency/spacing fails only after this many job timeouts of wall clock since
# it was enqueued (``PACING_MAX_DEFERS`` tries when arq gives no enqueue time). Pacing deferrals
# are not transient retries: those are counted on their own (``apply:transient:{app_id}``).
PACING_MAX_WAIT_JOB_TIMEOUTS = 3
PACING_MAX_DEFERS = 15
PACING_MAX_TRIES = 300  # arq ``max_tries`` of the browser queue: headroom for 30 s deferrals
TRANSIENT_COUNTER_PREFIX = "apply:transient:"
SLOT_WAIT_DEFER_S = 30  # an isolated-engine slot shortage re-checks on this cadence


def _is_transient(exc: Exception) -> bool:
    """True if an apply error looks like a retryable infrastructure blip."""
    return is_transient_text(str(exc))


async def _publish(
    ctx: dict[str, Any], user_id: str, application_id: str, status: str, detail: str = ""
) -> None:
    """Publish a progress event over the Redis bus (no-op if no redis in ctx)."""
    redis = ctx.get("redis")
    if redis is None:
        return
    await publish_progress(
        redis,
        user_id,
        {
            "type": "application_progress",
            "payload": {"application_id": application_id, "status": status, "detail": detail},
        },
    )


async def _submit_application(
    db: AsyncSession, app: Application, redis: Any | None = None
) -> str | ApplyRunResult:
    """Submit the application.

    Default (``BROWSER__LIVE_APPLY`` false): a provable placeholder so the end-to-end
    queue -> worker -> status loop is CI-safe and demoable. When enabled, drives the live
    engine via ``run_apply``; refused setup (no resume, boards, isolation) surfaces as a
    non-retryable error, and a retry-eligible outcome (nothing submitted, transient infra
    error) is raised as ``TransientApplyError`` so Arq's retry/backoff is used.
    """
    if not get_settings().browser.live_apply:
        logger.info("apply.placeholder_submit", application_id=app.id)
        return PLACEHOLDER_CONFIRMATION

    from app.core.automation.runtime.apply import run_apply

    try:
        result = await run_apply(db, app, redis=redis)
    except (ApplyPrerequisiteError, LLMBudgetExceededError):
        raise  # retrying won't help: missing setup, or the monthly LLM budget is spent
    except TransientApplyError:
        raise
    except Exception as exc:
        # Reclassify retryable infra failures so Arq's retry/backoff is actually used.
        if _is_transient(exc):
            raise TransientApplyError(str(exc)) from exc
        raise
    if result.decision.retry:
        raise TransientApplyError(result.outcome.error or "transient browser failure")
    return result


async def _user_ats_threshold(db: AsyncSession, user_id: str) -> float:
    """The owner's ``min_ats_score`` setting (column default when never saved)."""
    return (await get_user_settings(db, user_id)).min_ats_score


async def _ats_gate_ok(db: AsyncSession, app: Application) -> tuple[bool, float]:
    """Pre-apply ATS gate: block a clearly low-match resume against the owner's threshold.

    Returns ``(ok, score)``. A 0.0 score means scoring was unavailable (e.g. no spaCy / no
    resume text) — in that case we DON'T block, only on a genuine below-threshold score.
    A real score is persisted on the application before the pass/fail decision, so the
    UI shows why a row failed the gate.
    """
    if not app.resume_id:
        return True, 0.0
    from app.schemas.resume import ResumeScoreRequest
    from app.services import resume as resume_service

    try:
        resp = await resume_service.score_resume(
            db, app.resume_id, ResumeScoreRequest(job_id=app.job_id)
        )
        score = resp.overall_score
    except Exception as exc:
        logger.warning("apply.ats_score_unavailable", application_id=app.id, error=str(exc))
        return True, 0.0
    if score <= 0.0:
        return True, score
    app.ats_score = score
    await db.commit()
    return score >= await _user_ats_threshold(db, app.user_id), score


_UNSCOPED = {"skip_tenant_filter": True}
OWNER_DELETED_NOTE = "Account deleted; application withdrawn"


async def owner_is_deleted(db: AsyncSession, user_id: str) -> bool:
    """True if the owning user is soft-deleted (``deleted_at`` set). Unscoped read."""
    deleted_at = (
        await db.execute(
            select(User.deleted_at).where(User.id == user_id).execution_options(**_UNSCOPED)
        )
    ).scalar_one_or_none()
    return deleted_at is not None


async def _transition_if(
    db: AsyncSession,
    app: Application,
    expected: frozenset[ApplicationStatus],
    **values: Any,
) -> bool:
    """Compare-and-set: write ``values`` only while the row is still in ``expected``.

    The worker's ``app`` is read once, before the (slow) ATS gate; a user can withdraw it
    or record a manual apply from another request meanwhile. A conditional UPDATE closes
    that check-then-act gap. ``app`` is refreshed either way, so it shows the row's real
    status. Returns False when the row had already moved on (nothing is written).
    """
    result = await db.execute(
        update(Application)
        .where(
            Application.id == app.id,
            Application.user_id == app.user_id,
            Application.status.in_(expected),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    await db.refresh(app)
    return bool(result.rowcount)


async def _mark_failed(
    db: AsyncSession,
    ctx: dict[str, Any],
    app: Application,
    platform: str,
    note: str,
    *,
    expected: frozenset[ApplicationStatus] | None = None,
) -> None:
    """Transition an application to terminal FAILED + emit the metric and progress event.

    With ``expected``, the write is conditional on the row still being in one of those
    statuses; a row that moved on (e.g. WITHDRAWN mid-gate) is left alone and skipped.
    """
    if expected is None:
        app.status = ApplicationStatus.FAILED
        app.notes = note
        await db.commit()
    elif not await _transition_if(db, app, expected, status=ApplicationStatus.FAILED, notes=note):
        logger.info("apply.skipped_status", application_id=app.id, status=app.status)
        return
    applications_total.labels(status="failed", platform=platform).inc()
    await _publish(ctx, app.user_id, app.id, ApplicationStatus.FAILED.value, note)
    logger.error("apply.permanent_failure", application_id=app.id, note=note)


async def _mark_simulated(
    db: AsyncSession, ctx: dict[str, Any], app: Application, platform: str
) -> None:
    """Record a placeholder run as terminal SIMULATED: no ``applied_at``, never "applied"."""
    app.status = ApplicationStatus.SIMULATED
    app.applied_at = None
    app.notes = SIMULATED_NOTE
    await db.commit()
    applications_total.labels(status="simulated", platform=platform).inc()
    await _publish(ctx, app.user_id, app.id, ApplicationStatus.SIMULATED.value, SIMULATED_NOTE)
    logger.info("apply.simulated", application_id=app.id)


async def _apply(db: AsyncSession, ctx: dict[str, Any], application_id: str) -> None:
    """Core apply logic against a provided session (extracted for testability).

    The application is loaded UNSCOPED (the worker has no ambient tenant); the rest of
    the job runs inside ``tenant_as(owner)``, restored on exit so concurrent jobs never
    inherit each other's scope.
    """
    job_try: int = ctx.get("job_try", 1)
    app = await db.get(Application, application_id, execution_options=_UNSCOPED)
    if app is None:
        logger.warning("apply.app_not_found", application_id=application_id)
        return
    # BE-14b: never run for an account that is soft-deleted (pending purge).
    if await owner_is_deleted(db, app.user_id):
        logger.warning("apply.owner_deleted", application_id=app.id, user_id=app.user_id)
        with tenant_as(app.user_id):
            await _transition_if(
                db,
                app,
                _RUNNABLE_STATES,
                status=ApplicationStatus.WITHDRAWN,
                notes=OWNER_DELETED_NOTE,
            )
        return
    with tenant_as(app.user_id):
        await _apply_scoped(db, ctx, app, job_try)


async def _apply_scoped(
    db: AsyncSession, ctx: dict[str, Any], app: Application, job_try: int
) -> None:
    """The tenant-scoped body of :func:`_apply` (runs inside ``tenant_as(owner)``)."""
    application_id = app.id
    # Status guard: only QUEUED/APPROVED rows run. This covers a withdraw while the job
    # still sat in Redis, at-least-once redelivery of a finished run, and a row left in
    # APPLYING by a lost worker (the reaper fails it rather than risking a double submit).
    if app.status not in _RUNNABLE_STATES:
        logger.info("apply.skipped_status", application_id=application_id, status=app.status)
        return
    runnable_status = app.status
    # BE-18b: live apply is off (the demo/review posture): nothing is submitted. The
    # reaper parks any row left runnable as pending_review.
    if not get_settings().browser.live_apply:
        logger.info("apply.live_apply_off", application_id=application_id)
        return

    job = await db.get(Job, app.job_id)
    platform = job.platform if job else "unknown"

    # Pre-apply ATS gate: don't burn a submission on a clearly low-match resume.
    gate_ok, score = await _ats_gate_ok(db, app)
    if not gate_ok:
        threshold = await _user_ats_threshold(db, app.user_id)
        await _mark_failed(
            db,
            ctx,
            app,
            platform,
            f"ATS score {score:.2f} below threshold {threshold}",
            expected=_RUNNABLE_STATES,
        )
        return

    # Pacing (live runs only): one browser run per user at a time and a minimum gap per host.
    # Checked BEFORE the claim so a deferred job leaves the row untouched.
    redis = ctx.get("redis")
    slot_held = False
    pacing_host: str | None = None
    if redis is not None:
        wait, pacing_host = await _claim_pacing(redis, app, job)
        slot_held = wait == 0
        if wait:
            if _pacing_expired(ctx, job_try):
                await _mark_failed(
                    db,
                    ctx,
                    app,
                    platform,
                    "Could not start: the browser was busy. Try again later.",
                    expected=_RUNNABLE_STATES,
                )
                return
            logger.info("apply.deferred_pacing", application_id=application_id, wait_s=wait)
            raise Retry(defer=wait)
    try:
        await _claim_and_run(
            db, ctx, app, platform, runnable_status, job_try, pacing_host=pacing_host
        )
    finally:
        if slot_held:
            await dispatch.release_user_slot(redis, app.user_id, application_id)


def _pacing_expired(ctx: dict[str, Any], job_try: int) -> bool:
    """True once a job has waited for the browser long enough to give up (wall clock, not tries)."""
    enqueued = ctx.get("enqueue_time")
    if isinstance(enqueued, datetime):
        if enqueued.tzinfo is None:
            enqueued = enqueued.replace(tzinfo=UTC)
        waited = (datetime.now(UTC) - enqueued).total_seconds()
        return waited > PACING_MAX_WAIT_JOB_TIMEOUTS * dispatch.apply_job_timeout_s()
    return job_try >= PACING_MAX_DEFERS


async def _claim_pacing(redis: Any, app: Application, job: Job | None) -> tuple[int, str | None]:
    """``(0, host)`` when this run may start (user slot held, host claimed when spaced); else
    ``(seconds to wait, None)`` with nothing held."""
    from urllib.parse import urlsplit

    from app.core.automation.runtime.targets import is_test_bed_host, registrable_domain

    ttl = dispatch.apply_job_timeout_s()
    if not await dispatch.acquire_user_slot(redis, app.user_id, app.id, ttl_s=ttl):
        return await dispatch.user_slot_wait(redis, app.user_id), None
    host = (urlsplit(job.url or "").hostname or "").lower() if job else ""
    claimed: str | None = None
    if host and not is_test_bed_host(host):
        claimed = registrable_domain(host) or host
        wait = await dispatch.claim_host_slot(redis, claimed, user_id=app.user_id)
        if wait:
            await dispatch.release_user_slot(redis, app.user_id, app.id)
            return wait, None
    return 0, claimed


async def _transient_attempts(ctx: dict[str, Any], application_id: str, job_try: int) -> int:
    """How many transient failures this application has had (counted apart from pacing tries)."""
    redis = ctx.get("redis")
    if redis is None:
        return job_try
    key = f"{TRANSIENT_COUNTER_PREFIX}{application_id}"
    try:
        count = int(await redis.incr(key))
        await redis.expire(key, 86400)
    except Exception:
        return job_try
    return count


async def _finish_run(
    db: AsyncSession, ctx: dict[str, Any], app: Application, platform: str, result: ApplyRunResult
) -> None:
    """Write a finished run's evidence and status, conditionally on the row still APPLYING."""
    values = result.row_values()
    status: ApplicationStatus = values["status"]
    if not await _transition_if(db, app, frozenset({ApplicationStatus.APPLYING}), **values):
        logger.info("apply.skipped_status", application_id=app.id, status=app.status)
        return
    applications_total.labels(status=status.value, platform=platform).inc()
    await _publish(ctx, app.user_id, app.id, status.value, values.get("notes") or "")
    logger.info("apply.finished", application_id=app.id, status=status.value)


async def _mark_unconfirmed(
    db: AsyncSession, ctx: dict[str, Any], app: Application, platform: str
) -> None:
    """A submit may have left the browser: UNCONFIRMED (never FAILED, which is user-retryable)."""
    values: dict[str, Any] = {
        "status": ApplicationStatus.UNCONFIRMED,
        "notes": UNCONFIRMED_CANCEL_NOTE,
        "outcome": "submitted_unconfirmed",
    }
    if await _transition_if(db, app, frozenset({ApplicationStatus.APPLYING}), **values):
        applications_total.labels(status="unconfirmed", platform=platform).inc()
        await _publish(ctx, app.user_id, app.id, "unconfirmed", UNCONFIRMED_CANCEL_NOTE)


async def _unconfirmed_if_submitted(
    db: AsyncSession, ctx: dict[str, Any], app: Application, platform: str
) -> bool:
    """True (row written) when the marker or a recorded trajectory shows a possible submission."""
    if not await submission_marked(db, app.id):
        return False
    await _mark_unconfirmed(db, ctx, app, platform)
    return True


async def _record_cancelled(
    db: AsyncSession, ctx: dict[str, Any], app: Application, platform: str
) -> None:
    """After a job_timeout cancel: UNCONFIRMED if a submit may have been sent, else FAILED."""
    if await _unconfirmed_if_submitted(db, ctx, app, platform):
        return
    await _mark_failed(db, ctx, app, platform, "Apply cancelled (timeout)")


async def _hand_back(
    db: AsyncSession,
    ctx: dict[str, Any],
    app: Application,
    runnable_status: ApplicationStatus,
    pacing_host: str | None,
    note: str,
) -> None:
    """Return the row to its pre-flight status before an Arq Retry, so the retry passes the
    status guard, a withdraw during the backoff is honoured, and the host spacing is given back
    (the retry must not wait on itself)."""
    app.status = runnable_status
    await db.commit()
    if pacing_host and ctx.get("redis") is not None:
        await dispatch.release_host_slot(ctx["redis"], pacing_host, user_id=app.user_id)
    await _publish(ctx, app.user_id, app.id, runnable_status.value, note)


async def _claim_and_run(
    db: AsyncSession,
    ctx: dict[str, Any],
    app: Application,
    platform: str,
    runnable_status: ApplicationStatus,
    job_try: int,
    *,
    pacing_host: str | None = None,
) -> None:
    """Claim the row, run the submit and record the outcome."""
    application_id = app.id
    # Claim the row atomically: the in-flight marker is committed before the
    # (non-transactional) submit, and only if nobody withdrew or hand-applied it while
    # the gate ran. Losing the claim means another writer owns the row: never submit.
    if not await _transition_if(db, app, _RUNNABLE_STATES, status=ApplicationStatus.APPLYING):
        logger.info("apply.skipped_status", application_id=application_id, status=app.status)
        return
    await _publish(ctx, app.user_id, application_id, ApplicationStatus.APPLYING.value)

    try:
        confirmation = await _submit_application(db, app, ctx.get("redis"))
    except SlotWaitTimeout as exc:
        # Capacity, not failure: raised before any child ran, so it waits on the pacing
        # wall-clock budget and never spends the transient-retry counter (MAX_TRIES).
        if await _unconfirmed_if_submitted(db, ctx, app, platform):
            return
        if _pacing_expired(ctx, job_try):
            await _mark_failed(
                db,
                ctx,
                app,
                platform,
                "Could not start: no isolated browser slot became free. Try again later.",
            )
            return
        await _hand_back(db, ctx, app, runnable_status, pacing_host, "Waiting for a browser slot")
        logger.info("apply.deferred_slot_wait", application_id=application_id)
        raise Retry(defer=SLOT_WAIT_DEFER_S) from exc
    except TransientApplyError as exc:
        if await _unconfirmed_if_submitted(db, ctx, app, platform):
            return  # a submit may have left the browser: never re-run
        attempts = await _transient_attempts(ctx, application_id, job_try)
        if attempts >= MAX_TRIES:
            # Retries exhausted: transition to terminal FAILED rather than leaving
            # the row stuck in APPLYING forever (Arq won't re-invoke after this).
            await _mark_failed(
                db, ctx, app, platform, f"Apply failed after {attempts} attempts: {exc}"
            )
            return
        await _hand_back(db, ctx, app, runnable_status, pacing_host, "Retrying shortly")
        logger.warning(
            "apply.transient_failure",
            application_id=application_id,
            attempts=attempts,
            error=str(exc),
        )
        raise Retry(defer=attempts * 30) from exc
    except asyncio.CancelledError:
        # job_timeout cancels the coroutine (CancelledError is not an Exception): record the
        # outcome best-effort (shielded: the run itself is already cancelled), then propagate.
        with contextlib.suppress(Exception):
            await asyncio.shield(_record_cancelled(db, ctx, app, platform))
        raise
    except LLMBudgetExceededError as exc:
        # Terminal: the user can re-queue after the month rolls or the limit is raised.
        await _mark_failed(db, ctx, app, platform, f"LLM budget reached: {exc.message}")
        return
    except Exception as exc:  # any non-transient failure is terminal
        if await _unconfirmed_if_submitted(db, ctx, app, platform):
            return
        await _mark_failed(db, ctx, app, platform, f"Apply failed: {exc}")
        return

    if isinstance(confirmation, ApplyRunResult):
        await _finish_run(db, ctx, app, platform, confirmation)
        return
    if confirmation == PLACEHOLDER_CONFIRMATION:
        await _mark_simulated(db, ctx, app, platform)
        return

    app.status = ApplicationStatus.APPLIED
    app.applied_at = datetime.now(UTC)
    await db.commit()
    applications_total.labels(status="applied", platform=platform).inc()
    await _publish(ctx, app.user_id, application_id, ApplicationStatus.APPLIED.value)
    logger.info("apply.applied", application_id=application_id, confirmation=confirmation)


async def run_apply_pipeline(ctx: dict[str, Any], application_id: str) -> None:
    """Open a session and run the apply pipeline, timing it for the queue histogram."""
    start = time.perf_counter()
    try:
        async with async_session_factory() as db:
            await _apply(db, ctx, application_id)
    finally:
        queue_processing_duration_seconds.labels(queue_name=_ARQ_QUEUE).observe(
            time.perf_counter() - start
        )


async def apply_to_job(ctx: dict[str, Any], application_id: str) -> None:
    """Arq task entry point (registered name ``apply_to_job``)."""
    await run_apply_pipeline(ctx, application_id)


async def monitor_system_health(ctx: dict[str, Any]) -> None:
    """Scheduled harness self-monitoring (Arq cron): persist any detected SystemIssue rows."""
    async with async_session_factory() as db:
        issues = await detect_anomalies(db, redis=ctx.get("redis"))
    logger.info("monitor.system_health", issue_count=len(issues))


async def purge_deleted_accounts(ctx: dict[str, Any]) -> None:
    """Scheduled (Arq cron): hard-purge accounts soft-deleted past the grace period (D9)."""
    from datetime import timedelta

    from sqlalchemy import select

    from app.models.user import User
    from app.services.account import PURGE_GRACE_DAYS, delete_user_data

    cutoff = datetime.now(UTC) - timedelta(days=PURGE_GRACE_DAYS)
    async with async_session_factory() as db:
        user_ids = (
            (
                await db.execute(
                    select(User.id).where(User.deleted_at.isnot(None), User.deleted_at < cutoff)
                )
            )
            .scalars()
            .all()
        )
        purged = 0
        for user_id in user_ids:
            result = await delete_user_data(db, user_id)
            purged += result.get("purged", 0)
    # `purged` counts accounts actually removed; the rest aborted on storage failure → retried.
    logger.info("purge.run_complete", purged=purged, candidates=len(user_ids))


async def purge_retention(ctx: dict[str, Any]) -> None:
    """Scheduled (Arq cron): enforce data-retention windows (trajectories, screenshots, tokens)."""
    from app.services import retention

    await retention.purge_expired()


async def reap_stuck_applications(ctx: dict[str, Any]) -> None:
    """Scheduled (Arq cron): fail rows a lost worker left APPLYING, re-enqueue lost jobs.

    Unscoped like ``purge_deleted_accounts``: the cron has no tenant, so every user's
    stuck rows are recovered. ``ctx["redis"]`` is the worker's own Arq pool.
    """
    async with async_session_factory() as db:
        result = await reaper.reap_stuck_applications(db, ctx.get("redis"), now=datetime.now(UTC))
    logger.info("reaper.run_complete", **result)


async def _on_startup(ctx: dict[str, Any]) -> None:
    import logging

    from app.db.schema_check import assert_schema_at_head
    from app.db.session import engine
    from app.observability.logging import configure_logging
    from app.observability.sentry import init_sentry

    settings = get_settings()
    # Same fail-fast production config gate as the API (bad config must not run LLM jobs).
    from app.config.production import ensure_secrets_provider, validate_production_settings

    validate_production_settings(settings)
    ensure_secrets_provider(settings)
    await assert_schema_at_head(engine)
    # The worker must not import app.main (it would init Sentry as component=api), so it
    # configures logging itself (same as the API).
    configure_logging(settings.log_level, settings.environment.value)
    # arq's CLI gives its logger its own handler; keep it from also reaching the new root handler.
    logging.getLogger("arq").propagate = False
    init_sentry("worker")  # no-op unless SENTRY_DSN is set
    logger.info("worker.startup")


async def _on_shutdown(ctx: dict[str, Any]) -> None:
    logger.info("worker.shutdown")


#: Browser worker SIGTERM drain: below the general worker's 100 s so the isolated child's own
#: cancel grace + exit wait (isolation.EXIT_WAIT_S/MARKER_WAIT_S) still fit in the 120 s stop.
BROWSER_JOB_COMPLETION_WAIT_S = 80
#: A run dir untouched this long past the job timeout is a SIGKILLed parent's leftover.
_JANITOR_PAD_S = 600


async def _browser_on_startup(ctx: dict[str, Any]) -> None:
    """Browser worker startup: the general gates, then the isolation preflight + stale-dir janitor.

    Only ``isolation == "process"`` consults the preflight (the in-process engine never does).
    With live apply on, an unavailable isolation raises and the worker refuses to start; with it
    off the engine never runs (SIMULATED), so the failure is only logged.
    """
    await _on_startup(ctx)
    settings = get_settings()
    if settings.browser.isolation != "process":
        return
    from app.core.automation.runtime.errors import IsolationUnavailable
    from app.core.automation.runtime.isolation import isolation_preflight, janitor

    try:
        cfg = isolation_preflight(settings)
    except IsolationUnavailable:
        if settings.browser.live_apply:
            raise  # fail closed
        logger.warning("browser_worker.isolation_unavailable", live_apply=False)
        return
    removed = await asyncio.to_thread(
        janitor, cfg, older_than_s=float(dispatch.apply_job_timeout_s() + _JANITOR_PAD_S)
    )
    logger.info("browser_worker.isolation_ready", level=cfg.level, stale_dirs_removed=removed)


class WorkerSettings:
    """Arq worker configuration."""

    redis_settings = arq_redis_settings()
    # Graceful SIGTERM drain (arq 0.28 ``job_completion_wait``): on SIGTERM the worker stops
    # taking jobs and waits this many seconds for in-flight ones before cancelling them.
    # MUST stay below the ECS task ``stopTimeout`` of 120 s (the Fargate maximum), or ECS
    # SIGKILLs the container mid-drain. A job still running after 100 s is cancelled and
    # retried (max_tries), bounded by the per-user LLM budget guard.
    job_completion_wait = 100
    functions: ClassVar = [apply_to_job, review_application_run, search_boards_func()]
    cron_jobs: ClassVar = [
        cron(monitor_system_health, minute={0, 15, 30, 45}),
        cron(purge_deleted_accounts, hour={3}, minute={30}),  # daily 03:30
        cron(purge_retention, hour={4}, minute={10}),  # daily 04:10
        # Offset from the :00/:15/:30/:45 health check; 20-min cadence vs 45/30-min staleness.
        cron(reap_stuck_applications, minute={5, 25, 45}),
    ]
    max_jobs = get_settings().browser.max_parallel
    # run_timeout_s + the human-wait allowance + 5 min (the engine bounds the run itself).
    # reaper.APPLYING_STALE_AFTER is derived from the same value (test_worker_timeout_budget).
    job_timeout = dispatch.apply_job_timeout_s()
    # The heartbeat key (arq:queue:health-check) lets the API tell a live worker from none.
    health_check_interval = 60
    max_tries = MAX_TRIES
    on_startup = _on_startup
    on_shutdown = _on_shutdown


class BrowserWorkerSettings:
    """The dedicated browser queue: only ``apply_to_job``, at ``BROWSER__MAX_PARALLEL`` jobs.

    Run it as its own process (``arq app.workers.tasks.BrowserWorkerSettings``): a browser run is
    heavy (one Chromium plus the engine) and must never starve the general queue.
    """

    redis_settings = arq_redis_settings()
    queue_name = get_settings().browser.queue_name
    job_completion_wait = BROWSER_JOB_COMPLETION_WAIT_S
    functions: ClassVar = [apply_to_job]
    max_jobs = get_settings().browser.max_parallel
    job_timeout = dispatch.apply_job_timeout_s()
    health_check_interval = 60
    health_check_key = f"{get_settings().browser.queue_name}:health-check"
    # Transient failures are capped at MAX_TRIES by their own counter; arq's tries are mostly
    # pacing deferrals (30-300 s each) bounded by a wall-clock limit.
    max_tries = PACING_MAX_TRIES
    on_startup = _browser_on_startup
    on_shutdown = _on_shutdown
