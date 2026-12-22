"""Reaper: recover applications that a lost worker or a lost Redis job left stuck.

Two failure modes leave a row with no process that will ever move it again:

* **Lost worker** (crash, OOM, deploy mid-run): the row stays ``APPLYING``. It is NEVER re-run
  (a re-run risks a double submit). When the evidence shows a submission was attempted (the
  durable marker the worker writes before the next step, or a recorded submitted run) it becomes
  ``UNCONFIRMED`` (the outcome is unknown; the user checks the site); otherwise ``FAILED``.
  ``APPLYING_STALE_AFTER`` is ``job_timeout`` plus a margin, so a live run is never reaped.
* **Lost job** (Redis down at enqueue time, Redis restarted without persistence): the row
  stays ``APPROVED`` or autonomous ``QUEUED``. It is re-enqueued under the same
  ``apply:{id}`` job id, so a job that is merely waiting in a long backlog is deduplicated,
  not doubled.

Runs from the worker cron with no tenant set, so it sees every user's rows; its SELECTs
also opt out of the tenant filter explicitly so an ambient scope can never hide a row.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta

import structlog
from arq.connections import ArqRedis
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.websocket.bus import publish_progress
from app.config.settings import get_settings
from app.models.application import Application
from app.models.base import to_naive_utc
from app.models.enums import ApplicationStatus, ApplyMode
from app.models.harness import RunTrajectory
from app.models.job import Job
from app.observability.metrics import applications_total
from app.services import dispatch

logger = structlog.get_logger(__name__)

# > the worker's job_timeout (run + human-wait allowance + 5 min) by a 15 min margin.
APPLYING_STALE_AFTER = timedelta(seconds=dispatch.apply_job_timeout_s()) + timedelta(minutes=15)
REQUEUE_STALE_AFTER = timedelta(minutes=30)
REAPED_NOTE = "Worker lost while applying (reaped)"
REAPED_UNCONFIRMED_NOTE = (
    "The worker was lost after the application may have been submitted. Check your email or "
    "the employer's site, then mark the result."
)

_S = ApplicationStatus
_UNSCOPED = {"skip_tenant_filter": True}


async def reap_stuck_applications(
    db: AsyncSession, pool: ArqRedis | None, *, now: datetime
) -> dict[str, int]:
    """Fail stale ``APPLYING`` rows and re-enqueue stale runnable ones.

    Returns ``{"failed": n, "requeued": m}``. ``requeued`` counts only jobs actually put
    back on the queue: a dedup hit (the job is still pending) or a missing queue is not
    counted.
    """
    naive_now = to_naive_utc(now)
    failed = await _fail_stale_applying(db, pool, naive_now - APPLYING_STALE_AFTER)
    requeued = await _requeue_stale_runnable(db, pool, naive_now - REQUEUE_STALE_AFTER)
    if failed or requeued:
        logger.info("reaper.reaped", failed=failed, requeued=requeued)
    return {"failed": failed, "requeued": requeued}


async def _submission_attempted(db: AsyncSession, app_id: str, evidence: object) -> bool:
    """True when the row or a recorded run shows a submit request may have left the browser."""
    if isinstance(evidence, dict) and evidence.get("submission_attempted"):
        return True
    outcomes = (
        (
            await db.execute(
                select(RunTrajectory.outcome)
                .where(RunTrajectory.application_id == app_id)
                .execution_options(**_UNSCOPED)
            )
        )
        .scalars()
        .all()
    )
    return any(o in ("submitted_confirmed", "submitted_unconfirmed") for o in outcomes)


async def _fail_stale_applying(db: AsyncSession, pool: ArqRedis | None, cutoff: datetime) -> int:
    """Move every ``APPLYING`` row untouched since ``cutoff`` to ``UNCONFIRMED`` (a submission
    was attempted) or ``FAILED``. Never re-runs anything."""
    rows = (
        await db.execute(
            select(
                Application.id, Application.user_id, Job.platform, Application.submission_evidence
            )
            .outerjoin(Job, Job.id == Application.job_id)
            .where(Application.status == _S.APPLYING, Application.updated_at < cutoff)
            .execution_options(**_UNSCOPED)
        )
    ).all()
    reaped: list[tuple[str, str, str, _S]] = []
    for app_id, user_id, platform, evidence in rows:
        attempted = await _submission_attempted(db, app_id, evidence)
        status = _S.UNCONFIRMED if attempted else _S.FAILED
        note = REAPED_UNCONFIRMED_NOTE if attempted else REAPED_NOTE
        # Conditional on the stale APPLYING state, so a run that finished since the SELECT
        # (APPLIED/FAILED/SIMULATED) is never overwritten.
        result = await db.execute(
            update(Application)
            .where(
                Application.id == app_id,
                Application.status == _S.APPLYING,
                Application.updated_at < cutoff,
            )
            .values(status=status, notes=note)
            .execution_options(**_UNSCOPED)
        )
        if result.rowcount:
            reaped.append((app_id, user_id, platform or "unknown", status))
    await db.commit()

    for app_id, user_id, platform, status in reaped:
        applications_total.labels(status=status.value, platform=platform).inc()
        await _publish_status(pool, user_id, app_id, status)
        logger.warning(
            "reaper.applying_reaped", application_id=app_id, user_id=user_id, status=status.value
        )
    return len(reaped)


async def _requeue_stale_runnable(db: AsyncSession, pool: ArqRedis | None, cutoff: datetime) -> int:
    """Re-enqueue ``APPROVED`` and autonomous ``QUEUED`` rows untouched since ``cutoff``."""
    app_ids = (
        (
            await db.execute(
                select(Application.id)
                .where(
                    Application.updated_at < cutoff,
                    or_(
                        Application.status == _S.APPROVED,
                        and_(
                            Application.status == _S.QUEUED,
                            Application.apply_mode == ApplyMode.AUTONOMOUS,
                        ),
                    ),
                )
                .execution_options(**_UNSCOPED)
            )
        )
        .scalars()
        .all()
    )
    if not get_settings().browser.live_apply:
        # BE-18b: with live apply off nothing may be (re-)enqueued; park rows for review.
        for app_id in app_ids:
            await db.execute(
                update(Application)
                .where(
                    Application.id == app_id,
                    Application.status.in_((_S.APPROVED, _S.QUEUED)),
                )
                .values(status=_S.PENDING_REVIEW)
                .execution_options(**_UNSCOPED)
            )
        await db.commit()
        if app_ids:
            logger.info("reaper.parked_live_apply_off", count=len(app_ids))
        return 0
    requeued = 0
    for app_id in app_ids:
        # A finished (e.g. crashed-out) Arq run leaves its result key behind, which would
        # dedup the re-enqueue for up to an hour. A still-pending job keeps its job key, so
        # it is still deduplicated rather than doubled.
        await dispatch.forget_finished_apply(pool, app_id)
        if await dispatch.enqueue_apply(pool, app_id):
            requeued += 1
            logger.info("reaper.requeued", application_id=app_id)
    return requeued


async def _publish_status(
    pool: ArqRedis | None, user_id: str, app_id: str, status: ApplicationStatus
) -> None:
    """Best-effort live update so an open dashboard drops the stuck "applying" badge."""
    if pool is None:
        return
    with contextlib.suppress(Exception):
        await publish_progress(
            pool,
            user_id,
            {
                "type": "application_progress",
                "payload": {
                    "application_id": app_id,
                    "status": status.value,
                    "detail": REAPED_UNCONFIRMED_NOTE if status == _S.UNCONFIRMED else REAPED_NOTE,
                },
            },
        )
