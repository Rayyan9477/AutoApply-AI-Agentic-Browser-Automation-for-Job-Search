"""Persistence helpers for harness artifacts (trajectory, verdict, diagnosis).

Verdicts and diagnoses are UPSERTS keyed by the unique ``run_id`` (migration 0013): an Arq retry
of the review job updates the existing row instead of crashing on the constraint or duplicating.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.harness.diagnose import Diagnosis
from app.core.harness.judge import JudgeOutput
from app.core.harness.redact import PiiDenylist, sanitise_signals
from app.models.enums import FailureClass
from app.models.harness import RunDiagnosis, RunTrajectory, RunVerdict


async def record_trajectory(
    db: AsyncSession,
    *,
    user_id: str,
    application_id: str,
    platform: str,
    steps: list[Any] | None = None,
    screenshots: list[Any] | None = None,
    agent_self_report: str | None = None,
    tokens: int = 0,
    cost_usd: float = 0.0,
    duration_ms: int = 0,
    status: str = "completed",
    skills_used: list[str] | None = None,
    signals: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    outcome: str | None = None,
    ats_family: str | None = None,
    host: str | None = None,
    history_key: str | None = None,
    failure_class: FailureClass | None = None,
    stop_reason: str | None = None,
    denylist: PiiDenylist | None = None,
) -> RunTrajectory:
    """Persist a run. ``signals`` are sanitised HERE (raw cells never reach the DB), so a review
    job that never runs (deleted owner, budget, crash) cannot leave typed values behind."""
    traj = RunTrajectory(
        user_id=user_id,
        application_id=application_id,
        platform=platform,
        steps=steps or [],
        screenshots=screenshots or [],
        agent_self_report=agent_self_report,
        tokens=tokens,
        cost_usd=cost_usd,
        duration_ms=duration_ms,
        status=status,
        skills_used=skills_used or [],
        signals=sanitise_signals(signals, denylist) if signals is not None else None,
        evidence=evidence,
        outcome=outcome,
        ats_family=ats_family,
        host=host,
        history_key=history_key,
        failure_class=failure_class,
        stop_reason=stop_reason,
    )
    db.add(traj)
    await db.commit()
    await db.refresh(traj)
    return traj


async def _existing(db: AsyncSession, model: Any, user_id: str, run_id: str) -> Any | None:
    return (
        await db.execute(select(model).where(model.run_id == run_id, model.user_id == user_id))
    ).scalar_one_or_none()


async def _upsert(
    db: AsyncSession, model: Any, user_id: str, run_id: str, values: dict[str, Any]
) -> Any:
    """Insert-or-update the single row for ``run_id``; tolerant of a concurrent insert."""
    for attempt in range(2):
        row = await _existing(db, model, user_id, run_id)
        if row is not None:
            for key, value in values.items():
                setattr(row, key, value)
            await db.commit()
            await db.refresh(row)
            return row
        db.add(model(user_id=user_id, run_id=run_id, **values))
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()  # lost the race to a concurrent review: update that row instead
            if attempt == 1:
                raise
            continue
        row = await _existing(db, model, user_id, run_id)
        await db.refresh(row)
        return row
    raise RuntimeError("unreachable")  # pragma: no cover


async def record_verdict(
    db: AsyncSession,
    *,
    user_id: str,
    run_id: str,
    judge: JudgeOutput,
    model: str | None = None,
    source: str | None = "llm_judge",
) -> RunVerdict:
    row: RunVerdict = await _upsert(
        db,
        RunVerdict,
        user_id,
        run_id,
        {
            "verdict": judge.verdict,
            "confidence": judge.confidence,
            "reason": judge.reason,
            "judged_model": model,
            "source": source,
        },
    )
    return row


async def record_diagnosis(
    db: AsyncSession,
    *,
    user_id: str,
    run_id: str,
    diagnosis: Diagnosis,
    signals: dict[str, Any] | None = None,
) -> RunDiagnosis:
    diag: RunDiagnosis = await _upsert(
        db,
        RunDiagnosis,
        user_id,
        run_id,
        {
            "failure_class": diagnosis.failure_class,
            "root_cause": diagnosis.root_cause,
            "signals": signals or {},
            "suggested_action": diagnosis.suggested_action,
        },
    )
    return diag


async def clear_diagnosis(db: AsyncSession, *, user_id: str, run_id: str) -> None:
    """Drop a stale diagnosis when a re-review turns a failed run into a success."""
    row = await _existing(db, RunDiagnosis, user_id, run_id)
    if row is not None:
        await db.delete(row)
        await db.commit()
