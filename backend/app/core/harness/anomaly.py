"""System-wide anomaly detection.

Beyond individual apply runs, the harness watches workflow/system health and records
``SystemIssue`` rows (surfaced on an admin/health view). Rule-based and global (not
tenant-scoped), so application counts bypass the tenant filter.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.application import Application
from app.models.base import to_naive_utc
from app.models.enums import ApplicationStatus, RunVerdictResult
from app.models.harness import RunTrajectory, RunVerdict, SystemIssue

logger = structlog.get_logger(__name__)

MIN_SAMPLE = 5
FAILED_RATE_THRESHOLD = 0.5
QUEUE_DEPTH_THRESHOLD = 100
RECENT_WINDOW_HOURS = 6  # only count applications from the recent window (not all-time)
_ARQ_QUEUE = "arq:queue"
SPIKE_SHARE = 0.5  # one failure class >= 50% of a family's recent runs (with >= MIN_SAMPLE runs)
COST_OUTLIER_USD = 2.5  # the largest per-run cap (wizards); anything above blew its budget
FALSE_APPLIED_WINDOW_HOURS = 24  # rare and serious: look back further than the volume rules
_SPIKE_PREFIX = "failure_spike:"
_STATIC_RULES = (
    "apply_failure_rate",
    "false_applied_disagreement",
    "cost_outlier",
    "prompt_injection",
)
INJECTION_WINDOW_HOURS = 24


def _issue(
    category: str, severity: str, signals: dict[str, Any], diagnosis: str, now: datetime
) -> SystemIssue:
    return SystemIssue(
        category=category,
        severity=severity,
        signals=signals,
        diagnosis=diagnosis,
        detected_at=now,
        status="open",
    )


async def _upsert_issue(
    db: AsyncSession,
    *,
    category: str,
    severity: str,
    signals: dict[str, Any],
    diagnosis: str,
    now: datetime,
) -> SystemIssue:
    """Refresh the existing OPEN issue of this category, or open a new one.

    Prevents the detector (which runs every 15 min) from re-inserting an identical row on every
    tick for a single ongoing condition — the table would otherwise grow without bound.
    """
    existing = (
        await db.execute(
            select(SystemIssue).where(
                SystemIssue.category == category, SystemIssue.status == "open"
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.severity = severity
        existing.signals = signals
        existing.diagnosis = diagnosis
        existing.detected_at = now
        return existing
    issue = _issue(category, severity, signals, diagnosis, now)
    db.add(issue)
    return issue


async def detect_anomalies(
    db: AsyncSession, *, redis: Any | None = None, now: datetime | None = None
) -> list[SystemIssue]:
    """Inspect workflow health and persist any detected ``SystemIssue`` rows."""
    now = now or datetime.now(UTC)
    # Compare against the naive-UTC column (created_at is DateTime without tz); deriving a naive
    # bound keeps the window correct on both SQLite and Postgres.
    naive_now = to_naive_utc(now)
    window_start = naive_now - timedelta(hours=RECENT_WINDOW_HOURS)
    issues: list[SystemIssue] = []

    # 1. High RECENT application-failure rate (global; bypass the tenant filter). Windowed so an
    #    acute outage fires even on a mature deploy, and old failures age out after they recover.
    total = (
        await db.execute(
            select(func.count(Application.id))
            .where(Application.created_at >= window_start)
            .execution_options(skip_tenant_filter=True)
        )
    ).scalar() or 0
    failed = (
        await db.execute(
            select(func.count(Application.id))
            .where(
                Application.status == ApplicationStatus.FAILED,
                Application.created_at >= window_start,
            )
            .execution_options(skip_tenant_filter=True)
        )
    ).scalar() or 0
    if total >= MIN_SAMPLE and failed / total >= FAILED_RATE_THRESHOLD:
        issues.append(
            await _upsert_issue(
                db,
                category="apply_failure_rate",
                severity="critical",
                signals={"total": total, "failed": failed, "window_hours": RECENT_WINDOW_HOURS},
                diagnosis=f"{failed}/{total} apps FAILED in the last {RECENT_WINDOW_HOURS}h",
                now=now,
            )
        )

    # 2. Queue backlog.
    if redis is not None:
        try:
            depth = await redis.zcard(_ARQ_QUEUE)  # Arq 0.28: arq:queue is a sorted set
        except Exception:
            depth = 0
        if depth and depth > QUEUE_DEPTH_THRESHOLD:
            issues.append(
                await _upsert_issue(
                    db,
                    category="queue_depth",
                    severity="warning",
                    signals={"depth": depth},
                    diagnosis=f"Queue backlog: {depth}",
                    now=now,
                )
            )

    # 3-5. Live-apply harness rules (global; tenant filter bypassed).
    issues.extend(await _false_applied(db, now=now, naive_now=naive_now))
    issues.extend(await _failure_spikes(db, now=now, window_start=window_start))
    issues.extend(await _cost_outliers(db, now=now, window_start=window_start))
    issues.extend(await _injection_flags(db, now=now, naive_now=naive_now))

    # Auto-resolve: an open issue whose condition no longer holds closes itself. The queue rule
    # is only judged when a Redis handle was supplied (otherwise its state is unknown).
    raised = {i.category for i in issues}
    resolvable = list(_STATIC_RULES) + (["queue_depth"] if redis is not None else [])
    resolved = await _auto_resolve(db, raised, resolvable)

    if issues or resolved:
        await db.commit()
        for issue in issues:
            await db.refresh(issue)
        logger.info("anomaly.detected", count=len(issues), resolved=resolved)
    return issues


async def _false_applied(
    db: AsyncSession, *, now: datetime, naive_now: datetime
) -> list[SystemIssue]:
    """The engine reported ``submitted_confirmed`` but the harness verdict says it was not."""
    since = naive_now - timedelta(hours=FALSE_APPLIED_WINDOW_HOURS)
    rows = (
        (
            await db.execute(
                select(RunTrajectory.id)
                .join(RunVerdict, RunVerdict.run_id == RunTrajectory.id)
                .where(
                    RunTrajectory.outcome == "submitted_confirmed",
                    RunVerdict.verdict != RunVerdictResult.SUCCESS,
                    RunVerdict.created_at >= since,
                )
                .execution_options(skip_tenant_filter=True)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return []
    return [
        await _upsert_issue(
            db,
            category="false_applied_disagreement",
            severity="critical",
            signals={
                "count": len(rows),
                "run_ids": list(rows)[:10],
                "window_hours": FALSE_APPLIED_WINDOW_HOURS,
            },
            diagnosis=f"{len(rows)} run(s) reported confirmed but the harness verdict disagrees",
            now=now,
        )
    ]


def _injection_flagged(signals: Any) -> bool:
    if not isinstance(signals, dict):
        return False
    judgement = signals.get("judgement")
    return bool(signals.get("prompt_injection")) or (
        isinstance(judgement, dict) and bool(judgement.get("prompt_injection_detected"))
    )


async def _injection_flags(
    db: AsyncSession, *, now: datetime, naive_now: datetime
) -> list[SystemIssue]:
    """A page tried to steer the agent (judge flagged prompt injection): surface it to the admin."""
    since = naive_now - timedelta(hours=INJECTION_WINDOW_HOURS)
    rows = (
        await db.execute(
            select(RunTrajectory.id, RunTrajectory.signals)
            .where(RunTrajectory.created_at >= since, RunTrajectory.signals.isnot(None))
            .order_by(RunTrajectory.created_at.desc())
            .limit(2000)
            .execution_options(skip_tenant_filter=True)
        )
    ).all()
    run_ids = [r[0] for r in rows if _injection_flagged(r[1])]
    if not run_ids:
        return []
    return [
        await _upsert_issue(
            db,
            category="prompt_injection",
            severity="critical",
            signals={
                "count": len(run_ids),
                "run_ids": run_ids[:10],
                "window_hours": INJECTION_WINDOW_HOURS,
            },
            diagnosis=f"{len(run_ids)} run(s) hit a page that tried to steer the agent",
            now=now,
        )
    ]


async def _failure_spikes(
    db: AsyncSession, *, now: datetime, window_start: datetime
) -> list[SystemIssue]:
    """One failure class dominating an ATS family's recent runs (a recipe or site regression)."""
    rows = (
        await db.execute(
            select(RunTrajectory.ats_family, RunTrajectory.failure_class, func.count())
            .where(RunTrajectory.created_at >= window_start, RunTrajectory.ats_family.isnot(None))
            .group_by(RunTrajectory.ats_family, RunTrajectory.failure_class)
            .execution_options(skip_tenant_filter=True)
        )
    ).all()
    totals: dict[str, int] = {}
    for family, _, count in rows:
        totals[family] = totals.get(family, 0) + count
    out: list[SystemIssue] = []
    for family, fclass, count in rows:
        total = totals[family]
        if fclass is None or total < MIN_SAMPLE or count / total < SPIKE_SHARE:
            continue
        name = getattr(fclass, "value", str(fclass))
        out.append(
            await _upsert_issue(
                db,
                category=f"{_SPIKE_PREFIX}{family[:20]}:{name}"[:50],
                severity="warning",
                signals={
                    "ats_family": family,
                    "failure_class": name,
                    "count": count,
                    "total": total,
                    "window_hours": RECENT_WINDOW_HOURS,
                },
                diagnosis=f"{count}/{total} recent {family} runs failed with {name}",
                now=now,
            )
        )
    return out


async def _cost_outliers(
    db: AsyncSession, *, now: datetime, window_start: datetime
) -> list[SystemIssue]:
    rows = (
        await db.execute(
            select(RunTrajectory.id, RunTrajectory.cost_usd)
            .where(
                RunTrajectory.created_at >= window_start, RunTrajectory.cost_usd > COST_OUTLIER_USD
            )
            .order_by(RunTrajectory.cost_usd.desc())
            .limit(50)
            .execution_options(skip_tenant_filter=True)
        )
    ).all()
    if not rows:
        return []
    return [
        await _upsert_issue(
            db,
            category="cost_outlier",
            severity="warning",
            signals={
                "count": len(rows),
                "run_ids": [r[0] for r in rows[:10]],
                "max_usd": float(rows[0][1]),
                "threshold_usd": COST_OUTLIER_USD,
            },
            diagnosis=f"{len(rows)} run(s) cost more than ${COST_OUTLIER_USD:.2f}",
            now=now,
        )
    ]


async def _auto_resolve(db: AsyncSession, raised: set[str], static_rules: list[str]) -> int:
    """Close open issues of evaluated rules that did not fire this tick."""
    open_issues = (
        (await db.execute(select(SystemIssue).where(SystemIssue.status == "open"))).scalars().all()
    )
    resolved = 0
    for issue in open_issues:
        evaluated = issue.category in static_rules or issue.category.startswith(_SPIKE_PREFIX)
        if evaluated and issue.category not in raised:
            issue.status = "resolved"
            resolved += 1
    return resolved
