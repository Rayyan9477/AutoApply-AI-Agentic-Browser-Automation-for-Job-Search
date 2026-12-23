"""Arq task that runs board (browser) job searches off the HTTP request.

``POST /jobs/search`` enqueues ``search_boards`` (see ``services.dispatch.enqueue_board_search``).
Boards run concurrently under a ``max_parallel`` semaphore; each board's jobs are persisted in
one short session as soon as it finishes, and progress is published over the per-user bus:

* ``job_search_progress`` ``{search_id, platform, status: done|failed|timeout, count, error}``
* ``job_search_complete`` ``{search_id, total, warnings, boards}`` (full per-board summary, so a
  lost progress frame is recoverable).

The task never raises: a crash still publishes ``job_search_complete`` (as failed).
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import structlog
from arq import func

from app.api.websocket.bus import publish_progress
from app.api.websocket.events import EVENT_JOB_SEARCH_COMPLETE, EVENT_JOB_SEARCH_PROGRESS
from app.config.settings import get_settings
from app.core.automation.platforms import platform_registry
from app.db.session import async_session_factory
from app.db.tenant import tenant_as
from app.schemas.job import JobSearchRequest
from app.services.dispatch import (
    SEARCH_TASK,
    release_search_inflight,
    search_budget_s,
    search_fingerprint,
    write_search_status,
)
from app.services.job_persist import persist_listings
from app.services.job_search import BoardOutcome, _search_board

logger = structlog.get_logger(__name__)

# Upper bound used for the static Arq function timeout (a job may carry every registered board).
_MAX_BOARDS = 3
_BOARD_SEARCH_DISABLED = "board search disabled"


async def _publish_event(
    ctx: dict[str, Any], user_id: str, type_: str, payload: dict[str, Any]
) -> None:
    """Publish one event on the user's bus channel (no-op without redis; never raises)."""
    redis = ctx.get("redis")
    if redis is None:
        return
    try:
        await publish_progress(redis, user_id, {"type": type_, "payload": payload})
    except Exception as exc:  # jobs are already persisted; the list refresh still shows them
        logger.warning("search.publish_failed", type=type_, error=str(exc))


async def _safe_status(
    ctx: dict[str, Any],
    search_id: str,
    user_id: str,
    status: str,
    boards: dict[str, dict[str, Any]],
    total: int,
    warnings: list[str],
) -> None:
    redis = ctx.get("redis")
    if redis is None:
        return
    try:
        await write_search_status(redis, search_id, user_id, status, boards, total, warnings)
    except Exception as exc:
        logger.warning("search.status_write_failed", search_id=search_id, error=str(exc))


async def search_boards(
    ctx: dict[str, Any], user_id: str, search_id: str, request_dict: dict[str, Any]
) -> None:
    """Search the requested boards for ``user_id`` and publish progress. Never raises."""
    summary: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    total = 0
    status = "failed"
    fingerprint: str | None = None
    try:
        request = JobSearchRequest.model_validate(request_dict)
        names = [p for p in dict.fromkeys(request.platforms) if p != "exa"]
        names = [n for n in names if platform_registry.has(n)]
        fingerprint = search_fingerprint(request, names)
        summary = {n: {"status": "pending", "count": 0, "error": None} for n in names}
        if not get_settings().features.board_search:
            # Server-side kill switch: never drive a browser, report every board as failed.
            for n in names:
                summary[n] = {"status": "failed", "count": 0, "error": _BOARD_SEARCH_DISABLED}
                warnings.append(_BOARD_SEARCH_DISABLED)
            return
        settings = get_settings().browser
        sem = asyncio.Semaphore(max(settings.max_parallel, 1))
        persist_lock = asyncio.Lock()

        async def _run(name: str) -> BoardOutcome:
            async with sem:
                return await _search_board(name, request, settings.search_timeout_s, user_id)

        with tenant_as(user_id):
            tasks = [asyncio.create_task(_run(n)) for n in names]
            try:
                for fut in asyncio.as_completed(tasks):
                    outcome = await fut
                    count, outcome = await _persist_board(user_id, persist_lock, outcome)
                    total += count
                    summary[outcome.name] = {
                        "status": outcome.status,
                        "count": count,
                        "error": outcome.error,
                    }
                    if outcome.error:
                        warnings.append(outcome.error)
                    await _safe_status(ctx, search_id, user_id, "running", summary, total, warnings)
                    await _publish_event(
                        ctx,
                        user_id,
                        EVENT_JOB_SEARCH_PROGRESS,
                        {
                            "search_id": search_id,
                            "platform": outcome.name,
                            "status": outcome.status,
                            "count": count,
                            "error": outcome.error,
                        },
                    )
            finally:
                for t in tasks:
                    t.cancel()
        status = "done"
    except Exception as exc:
        logger.error("search.crashed", search_id=search_id, error=str(exc))
        warnings.append(f"search: failed unexpectedly ({type(exc).__name__})")
    finally:
        # Also runs when Arq cancels the job on its hard timeout: report what never answered.
        for name, board in summary.items():
            if board["status"] == "pending":
                board.update(status="failed", error=f"{name}: no response")
                warnings.append(board["error"])
        with contextlib.suppress(Exception):
            await _safe_status(ctx, search_id, user_id, status, summary, total, warnings)
            await _publish_event(
                ctx,
                user_id,
                EVENT_JOB_SEARCH_COMPLETE,
                {
                    "search_id": search_id,
                    "total": total,
                    "warnings": warnings,
                    "boards": summary,
                },
            )
            redis = ctx.get("redis")
            if redis is not None and fingerprint is not None:
                await release_search_inflight(redis, user_id, fingerprint, search_id)


async def _persist_board(
    user_id: str, lock: asyncio.Lock, outcome: BoardOutcome
) -> tuple[int, BoardOutcome]:
    """Persist one board's listings in its own short session; returns (saved count, outcome)."""
    if not outcome.listings:
        return 0, outcome
    try:
        async with lock, async_session_factory() as db:
            jobs = await persist_listings(db, user_id, [(outcome.name, outcome.listings)])
    except Exception as exc:
        logger.error("search.persist_failed", platform=outcome.name, error=str(exc))
        jobs = []
    if not jobs:
        outcome = BoardOutcome(
            outcome.name, [], "failed", f"{outcome.name}: results could not be saved"
        )
    return len(jobs), outcome


def search_boards_func() -> Any:
    """The Arq registration of ``search_boards`` (name, hard timeout, no retries).

    ``max_tries=1``: persisting is idempotent, but a retry would re-drive the browsers.
    """
    return func(search_boards, name=SEARCH_TASK, timeout=search_budget_s(_MAX_BOARDS), max_tries=1)
