"""Apply-pipeline dispatch — the enqueue producer and ``apply_mode`` branching.

This closes the cut wire from the Phase-0 audit: previously nothing ever enqueued an
apply task, so the worker pipeline was unreachable. The route layer calls these after
creating/approving applications.

apply_mode semantics (decision D8):
  * ``autonomous`` — enqueue immediately (status ``queued``).
  * ``review``     — stage for single human approval (status ``pending_review``).
  * ``batch``      — stage for bulk approval (status ``pending_review``); ``bulk_approve``
                     then approves and enqueues a set together.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import time
import uuid
from typing import Any

import structlog
from arq.connections import ArqRedis
from arq.constants import result_key_prefix
from arq.jobs import Job as ArqJob
from arq.jobs import JobStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_settings
from app.models.application import Application
from app.models.enums import ApplicationStatus, ApplyMode
from app.models.job import Job
from app.observability.metrics import queue_depth
from app.schemas.job import JobSearchRequest
from app.services.job_manual import MANUAL_PLATFORM
from app.services.user_prefs import live_apply_enabled

logger = structlog.get_logger(__name__)

APPLY_TASK = "apply_to_job"
APPLY_JOB_PREFIX = "apply:"  # Arq job id = APPLY_JOB_PREFIX + application id (dedup key)
_ARQ_QUEUE = "arq:queue"
REVIEW_TASK = "review_application_run"  # harness follow-on job, enqueued after each run
_JOB_TIMEOUT_PAD_S = 300  # Arq job_timeout = run + human-wait allowance + this pad


def apply_job_timeout_s() -> int:
    """Arq ``job_timeout`` of one apply run: run budget + human-wait allowance + a 5 min pad."""
    browser = get_settings().browser
    return browser.run_timeout_s + browser.intervention_allowance_s + _JOB_TIMEOUT_PAD_S


async def enqueue_apply(
    pool: ArqRedis | None, application_id: str, *, defer: int | None = None
) -> str | None:
    """Enqueue the apply task for one application.

    Idempotent: the job id is derived from ``application_id`` so a duplicate enqueue
    (e.g. a double click or retry) is a no-op while a job is still pending. Returns the
    job id, ``None`` on a dedup hit, or ``None`` (logged) if the queue is unavailable.
    """
    if pool is None:
        logger.warning("enqueue_apply.queue_unavailable", application_id=application_id)
        return None
    queue = get_settings().browser.queue_name  # live runs go to the dedicated browser queue
    job = await pool.enqueue_job(
        APPLY_TASK,
        application_id,
        _job_id=f"{APPLY_JOB_PREFIX}{application_id}",
        _defer_by=defer,
        _queue_name=queue,
    )
    job_id = job.job_id if job else None
    logger.info("apply_enqueued", application_id=application_id, job_id=job_id)
    with contextlib.suppress(Exception):  # reflect the new backlog (best-effort)
        # Arq 0.28 stores arq:queue as a sorted set; llen would raise WRONGTYPE.
        depth = await pool.zcard(queue)
        queue_depth.labels(queue_name=queue).set(depth)
    return job_id


async def forget_finished_apply(pool: ArqRedis | None, application_id: str) -> None:
    """Drop the stored Arq result of a finished apply run so it can be enqueued again.

    Arq refuses an ``_job_id`` while ``arq:result:<id>`` exists (kept ``keep_result``,
    default 1h), so without this a retry would be a silent no-op. Only the result key is
    removed: a job that is still pending keeps deduplicating, so it is reused, not doubled.
    Best-effort; a Redis error is logged and the enqueue proceeds.
    """
    if pool is None:
        return
    try:
        await pool.delete(f"{result_key_prefix}{APPLY_JOB_PREFIX}{application_id}")
    except Exception as exc:
        logger.warning(
            "forget_finished_apply.failed", application_id=application_id, error=str(exc)
        )


class LiveApplyDisabledError(Exception):
    """Raised when an enqueueing action is attempted while ``browser.live_apply`` is off."""

    code = "LIVE_APPLY_DISABLED"

    def __init__(self) -> None:
        super().__init__("Automated applying is disabled; apply manually and mark it applied")


class LiveApplyNotAllowedError(LiveApplyDisabledError):
    """Live apply is on globally but not allowed for THIS user or job."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__()
        self.code = code
        self.args = (message,)


def require_live_apply() -> None:
    """Raise ``LiveApplyDisabledError`` unless automated applying is switched on."""
    if not get_settings().browser.live_apply:
        raise LiveApplyDisabledError


async def live_apply_block(
    db: AsyncSession, app: Application, job: Job | None
) -> tuple[str, str] | None:
    """``(code, message)`` when ``app`` may not be applied automatically, else ``None``.

    Needs the per-user entitlement (admin-set) and a career-site job: boards are refused for
    live apply whatever the flags say, and manual jobs never reach the browser.
    """
    from app.core.automation.runtime.targets import resolve_apply_target

    if not await live_apply_enabled(db, app.user_id):
        return "LIVE_APPLY_NOT_ENABLED", "Live apply is not enabled for this account"
    if job is None or job.platform == MANUAL_PLATFORM:
        return "LIVE_APPLY_NOT_ALLOWED", "This job cannot be applied automatically"
    target = resolve_apply_target(job)
    if target.requires_session:
        return (
            "BOARD_APPLY_DISABLED",
            "Job-board applications are not supported; use the career site",
        )
    # a path-tenant ATS whose employer pages are not verified yet, or a shared form host
    # (docs.google.com, tally.so, ...) where nothing pins the employer's form
    if target.tenant_unverified:
        return (
            "ATS_TENANT_UNVERIFIED",
            "Automatic apply is not enabled for this ATS yet; apply on the employer's site",
        )
    return None


async def assert_live_apply_allowed(db: AsyncSession, app: Application) -> None:
    """Raise ``LiveApplyNotAllowedError`` unless ``app`` may be applied automatically."""
    block = await live_apply_block(db, app, await db.get(Job, app.job_id))
    if block is not None:
        raise LiveApplyNotAllowedError(*block)


async def dispatch_for_mode(db: AsyncSession, pool: ArqRedis | None, app: Application) -> None:
    """Set status by ``apply_mode`` and enqueue when autonomous. The single chokepoint
    where ``apply_mode`` stops being cosmetic. With ``live_apply`` off nothing is ever
    enqueued: every mode stages the application as ``pending_review`` (manual apply)."""
    job = await db.get(Job, app.job_id)
    # Manual jobs, boards and users without the live-apply entitlement stay in the manual flow.
    if (
        app.apply_mode == ApplyMode.AUTONOMOUS
        and get_settings().browser.live_apply
        and await live_apply_block(db, app, job) is None
    ):
        app.status = ApplicationStatus.QUEUED
        await db.commit()
        await db.refresh(app)
        await enqueue_apply(pool, app.id)
    else:  # REVIEW or BATCH — stage for approval; do not enqueue yet.
        app.status = ApplicationStatus.PENDING_REVIEW
        await db.commit()
        await db.refresh(app)


async def bulk_approve(db: AsyncSession, pool: ArqRedis | None, application_ids: list[str]) -> int:
    """Approve a set of staged applications and enqueue them together (batch flow).

    The SELECT is tenant-scoped by the ``do_orm_execute`` filter, so a caller can only
    approve their own applications. Raises ``LiveApplyDisabledError`` when live apply is off.
    """
    require_live_apply()
    # Only staged applications may be approved (mirrors approve_application's guard) —
    # otherwise a stale/mixed id list would re-drive terminal or in-flight applications.
    result = await db.execute(
        select(Application).where(
            Application.id.in_(application_ids),
            Application.status.in_((ApplicationStatus.PENDING_REVIEW, ApplicationStatus.QUEUED)),
        )
    )
    apps = []
    for app in result.scalars().all():
        # Boards / un-entitled users stay staged: approving them could never run.
        if await live_apply_block(db, app, await db.get(Job, app.job_id)) is None:
            apps.append(app)
    for app in apps:
        app.status = ApplicationStatus.APPROVED
    await db.commit()
    for app in apps:
        await forget_finished_apply(pool, app.id)  # else Arq dedups against an old result
        await enqueue_apply(pool, app.id)
    logger.info("applications_bulk_approved", count=len(apps))
    return len(apps)


# --- Async board search --------------------------------------------------------------------

SEARCH_TASK = "search_boards"
SEARCH_JOB_PREFIX = "search:"  # Arq job id = prefix + a FRESH search id (never dedups on a result)
SEARCH_INFLIGHT_PREFIX = "search:inflight:"
SEARCH_STATUS_PREFIX = "search:status:"
SEARCH_STATUS_TTL_S = 3600
_ARQ_HEALTH_KEY = "arq:queue:health-check"  # set by a live worker (health_check_interval)


def search_budget_s(n_boards: int) -> int:
    """Hard upper bound for one ``search_boards`` job: boards run ``max_parallel`` at a time,
    each capped at ``search_timeout_s``, plus a minute for persistence and publishing."""
    browser = get_settings().browser
    waves = math.ceil(max(n_boards, 1) / max(browser.max_parallel, 1))
    return waves * browser.search_timeout_s + 60


def search_fingerprint(request: JobSearchRequest, boards: list[str]) -> str:
    """Stable id of a search's meaning, so a double click reuses the running search."""
    blob = json.dumps(
        {
            "q": request.query.strip().lower(),
            "l": request.location.strip().lower(),
            "b": sorted(boards),
            "f": request.filters,
            "n": request.limit,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha1(blob.encode()).hexdigest()


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def write_search_status(
    redis: Any,
    search_id: str,
    user_id: str,
    status: str,
    boards: dict[str, dict[str, Any]],
    total: int = 0,
    warnings: list[str] | None = None,
) -> None:
    """(Re)write the Redis-only status hash of a search (1h TTL)."""
    key = f"{SEARCH_STATUS_PREFIX}{search_id}"
    await redis.hset(
        key,
        mapping={
            "user_id": user_id,
            "status": status,
            "boards": json.dumps(boards),
            "total": str(total),
            "warnings": json.dumps(warnings or []),
        },
    )
    await redis.expire(key, SEARCH_STATUS_TTL_S)


async def get_search_status(redis: Any, user_id: str, search_id: str) -> dict[str, Any] | None:
    """The status of ``search_id`` for its owner; ``None`` if unknown, expired or not theirs."""
    raw = await redis.hgetall(f"{SEARCH_STATUS_PREFIX}{search_id}")
    data = {_text(k): _text(v) for k, v in raw.items()}
    if not data or data.get("user_id") != user_id:
        return None
    result: dict[str, Any] = {
        "search_id": search_id,
        "status": data.get("status", "running"),
        "boards": json.loads(data.get("boards", "{}")),
        "total": int(data.get("total", "0")),
        "warnings": json.loads(data.get("warnings", "[]")),
    }
    if result["status"] == "running" and await _search_job_is_dead(redis, search_id):
        # The Arq job expired unrun (saturated worker) or died: nothing will ever finish it.
        for board in result["boards"].values():
            if board.get("status") == "pending":
                board["status"] = "failed"
                board["error"] = "search job never ran"
        result["status"] = "failed"
        result["warnings"] = [*result["warnings"], "The search did not run; please retry."]
    return result


async def _search_job_is_dead(redis: Any, search_id: str) -> bool:
    """True when Arq reports the search job as gone/finished while its status is still running."""
    try:
        status = await ArqJob(f"{SEARCH_JOB_PREFIX}{search_id}", redis).status()
    except Exception:
        return False  # cannot tell: keep reporting what the hash says
    return status in (JobStatus.not_found, JobStatus.complete)


async def release_search_inflight(
    redis: Any, user_id: str, fingerprint: str, search_id: str
) -> None:
    """Drop the in-flight guard of a search, only while it still points at ``search_id``."""
    key = f"{SEARCH_INFLIGHT_PREFIX}{user_id}:{fingerprint}"
    current = await redis.get(key)
    if current is not None and _text(current) == search_id:
        await redis.delete(key)


async def enqueue_board_search(
    pool: ArqRedis | None, user_id: str, request: JobSearchRequest, boards: list[str]
) -> tuple[str, bool] | None:
    """Hand the board searches to the ``search_boards`` worker task.

    Returns ``(search_id, newly_enqueued)``; an identical search already in flight is reused
    (``newly_enqueued=False``). ``None`` means "run inline": no pool, no live worker heartbeat
    (a queued job would sit unconsumed), or Arq deduplicated the job. A Redis error is
    re-raised (after the in-flight guard is released) so the caller can warn.
    """
    if pool is None:
        return None
    if not await pool.exists(_ARQ_HEALTH_KEY):
        logger.warning("enqueue_board_search.no_worker_heartbeat", user_id=user_id)
        return None
    fingerprint = search_fingerprint(request, boards)
    inflight_key = f"{SEARCH_INFLIGHT_PREFIX}{user_id}:{fingerprint}"
    existing = await pool.get(inflight_key)
    if existing is not None:
        return _text(existing), False
    # Arq keeps a RUNNING job in the queue zset (score <= now), so count ready+running jobs
    # (deferred retries have a future score and are excluded). Only when they fill every
    # worker slot would a queued search wait/expire unrun, so then run inline.
    ready = await pool.zcount(_ARQ_QUEUE, "-inf", int(time.time() * 1000))
    if ready >= get_settings().browser.max_parallel:
        logger.warning("enqueue_board_search.queue_backlog", user_id=user_id, ready=ready)
        return None
    search_id = uuid.uuid4().hex
    budget = search_budget_s(len(boards))
    # The guard must outlive the job: it may wait in the queue (_expires) and then run.
    guard_ttl = budget + 60 + budget
    if not await pool.set(inflight_key, search_id, nx=True, ex=guard_ttl):
        existing = await pool.get(inflight_key)
        if existing is not None:
            return _text(existing), False
        return None  # the key expired between SET and GET; fall back inline
    try:
        await write_search_status(
            pool, search_id, user_id, "running", {b: {"status": "pending"} for b in boards}
        )
        job = await pool.enqueue_job(
            SEARCH_TASK,
            user_id,
            search_id,
            request.model_dump(),
            _job_id=f"{SEARCH_JOB_PREFIX}{search_id}",
            _expires=budget + 60,
        )
    except Exception:
        await release_search_inflight(pool, user_id, fingerprint, search_id)
        raise
    if job is None:
        await release_search_inflight(pool, user_id, fingerprint, search_id)
        return None
    logger.info("board_search_enqueued", search_id=search_id, boards=boards)
    return search_id, True


# --- Pacing: per-user concurrency and per-host spacing ------------------------------------

USER_SLOT_PREFIX = "apply:slots:"  # zset per user: member = application id, score = expiry
HOST_SPACING_PREFIX = "apply:host:"  # string per host, TTL = per_host_min_interval_s


async def acquire_user_slot(redis: Any, user_id: str, application_id: str, *, ttl_s: int) -> bool:
    """Take one of the user's ``per_user_concurrency`` browser slots (False when all are busy).

    Add-then-check: a slot is added first and removed again when it pushed the count over the
    limit, so two racing workers can at worst both back off (never both run).
    """
    limit = get_settings().browser.per_user_concurrency
    key = f"{USER_SLOT_PREFIX}{user_id}"
    now = time.time()
    await redis.zremrangebyscore(key, "-inf", now)
    await redis.zadd(key, {application_id: now + ttl_s})
    await redis.expire(key, ttl_s + 60)
    rank = await redis.zrank(key, application_id)
    if rank is not None and int(rank) < limit:
        return True
    await redis.zrem(key, application_id)
    return False


async def release_user_slot(redis: Any, user_id: str, application_id: str) -> None:
    """Give the slot back (best-effort; it also expires on its own)."""
    with contextlib.suppress(Exception):
        await redis.zrem(f"{USER_SLOT_PREFIX}{user_id}", application_id)


def _host_key(host: str, user_id: str) -> str:
    # Per user: one tenant's applications must not delay another's (the key is the user + host).
    return f"{HOST_SPACING_PREFIX}{user_id}:{host}" if user_id else f"{HOST_SPACING_PREFIX}{host}"


async def claim_host_slot(redis: Any, host: str, user_id: str = "") -> int:
    """Reserve ``host`` for this user for ``per_host_min_interval_s``: 0 when claimed, else the
    seconds to wait."""
    interval = get_settings().browser.per_host_min_interval_s
    if interval <= 0 or not host:
        return 0
    key = _host_key(host, user_id)
    if await redis.set(key, "1", nx=True, ex=interval):
        return 0
    ttl = await redis.ttl(key)
    return max(int(ttl), 1) if ttl is not None and int(ttl) > 0 else 1


async def release_host_slot(redis: Any, host: str, user_id: str = "") -> None:
    """Give the spacing claim back (a run that never started must not delay its own retry)."""
    with contextlib.suppress(Exception):
        await redis.delete(_host_key(host, user_id))


SLOT_WAIT_MIN_S = 30
SLOT_WAIT_MAX_S = 300  # re-poll at least this often: the holder releases its slot when it ends


async def user_slot_wait(redis: Any, user_id: str) -> int:
    """Seconds until the user's earliest-expiring slot frees (clamped to 30-300 s)."""
    try:
        rows = await redis.zrange(f"{USER_SLOT_PREFIX}{user_id}", 0, 0, withscores=True)
    except Exception:
        return SLOT_WAIT_MIN_S
    if not rows:
        return SLOT_WAIT_MIN_S
    left = int(float(rows[0][1]) - time.time())
    return max(SLOT_WAIT_MIN_S, min(left, SLOT_WAIT_MAX_S))
