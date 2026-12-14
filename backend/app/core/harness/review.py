"""Harness review orchestrator: evidence verdict, LLM judge on disagreement, diagnose, distil.

This is the self-evolving loop's controller, run after each apply run. The LLM client is injected
(mockable). It is IDEMPOTENT: the verdict and diagnosis are upserts keyed by ``run_id``, so an
Arq retry of the review job rewrites the same rows. It persists the run's structured facts
(signals, failure class, stop reason) back onto the trajectory, and, when the distiller finds
durable, PII-free knowledge in a CLEAN success, stores it as a CANDIDATE skill.

Signals contract (all optional; see ``diagnose``/``evidence_verdict``): stop_reason, outcome,
needs_human_kind, error_types, errors, final_url, detector{confirmed}, submission_attempted,
agent_result{submitted,success}, judgement{...browser-use 1.x...}, cells[list of Python cells],
final_page_excerpt, will_retry.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.harness import record, skills
from app.core.harness.classify import classify
from app.core.harness.distil import build_distil_input, distil_block_reason, distil_skill
from app.core.harness.evidence_verdict import (
    SOURCE_EVIDENCE,
    EvidenceInputs,
    EvidenceVerdict,
    assess,
    combine_with_llm,
)
from app.core.harness.judge import JudgeOutput, judge_run
from app.core.harness.metrics import harness_verdict_disagreement_total, record_run_metrics
from app.core.harness.redact import PiiDenylist, sanitise_signals
from app.models.enums import FailureClass, RunVerdictResult, SkillStatus
from app.models.harness import RunTrajectory

logger = structlog.get_logger(__name__)


def prepare_signals(
    traj: RunTrajectory, signals: dict[str, Any] | None, denylist: PiiDenylist | None = None
) -> dict[str, Any]:
    """Merge persisted + passed signals, then sanitise (cells masked, host-code counts kept).

    Typed values never reach the DB or an LLM: cells are persisted only with literals masked.
    """
    return sanitise_signals({**(traj.signals or {}), **(signals or {})}, denylist)


def _judge_summary(traj: RunTrajectory, sig: dict[str, Any]) -> dict[str, Any]:
    return {
        "final_url": sig.get("final_url"),
        "detector": sig.get("detector"),
        "judgement": sig.get("judgement"),
        "steps": traj.steps or [],
        "final_page_excerpt": sig.get("final_page_excerpt"),
        "agent_self_report": traj.agent_self_report,
    }


async def _verdict(
    llm: Any,
    traj: RunTrajectory,
    sig: dict[str, Any],
    denylist: PiiDenylist | None,
    *,
    llm_allowed: bool = True,
) -> tuple[EvidenceVerdict, str | None]:
    inputs = EvidenceInputs.from_signals(sig, outcome=traj.outcome, evidence=traj.evidence)
    ev = assess(inputs)
    if not ev.needs_llm:
        return ev, None
    if not llm_allowed or llm is None:
        # Over budget: record the evidence verdict as is (PARTIAL: unconfirmed, never a success).
        return (
            replace(
                ev,
                verdict=RunVerdictResult.PARTIAL,
                reason=f"{ev.reason}; judge skipped: budget",
                source=SOURCE_EVIDENCE,
                needs_llm=False,
            ),
            None,
        )
    judge: JudgeOutput = await judge_run(llm, _judge_summary(traj, sig), denylist)
    model = getattr(llm, "model", None)
    return combine_with_llm(ev, judge), model if isinstance(model, str) else None


async def review_run(
    db: AsyncSession,
    llm: Any,
    traj: RunTrajectory,
    signals: dict[str, Any] | None = None,
    *,
    denylist: PiiDenylist | None = None,
    llm_allowed: bool = True,
) -> dict[str, Any]:
    """Verdict from evidence (LLM only on disagreement), diagnose any failure, distil a skill.

    ``llm_allowed=False`` (user over their LLM budget) skips the judge and distiller only.
    """
    sig = prepare_signals(traj, signals, denylist)
    ev, judged_model = await _verdict(llm, traj, sig, denylist, llm_allowed=llm_allowed)

    await record.record_verdict(
        db,
        user_id=traj.user_id,
        run_id=traj.id,
        judge=JudgeOutput(verdict=ev.verdict, confidence=ev.confidence, reason=ev.reason),
        model=judged_model,
        source=ev.source,
    )

    failure_class: FailureClass | None = None
    diagnosis = classify(
        sig,
        ev,
        outcome=traj.outcome,
        stop_reason=traj.stop_reason,
        platform=traj.platform,
    )
    if diagnosis is not None:
        await record.record_diagnosis(
            db, user_id=traj.user_id, run_id=traj.id, diagnosis=diagnosis, signals=_diag_view(sig)
        )
        failure_class = diagnosis.failure_class
    else:
        await record.clear_diagnosis(db, user_id=traj.user_id, run_id=traj.id)

    if ev.flags.get("prompt_injection"):
        sig["prompt_injection"] = True  # read by the anomaly rule and the distiller block
    traj.signals = sig
    traj.failure_class = failure_class
    if sig.get("stop_reason") and not traj.stop_reason:
        traj.stop_reason = str(sig["stop_reason"])
    await db.commit()

    skill_id = (
        await _maybe_distil(db, llm, traj, sig, ev, denylist) if llm_allowed and llm else None
    )

    if ev.disagreement:
        harness_verdict_disagreement_total.labels(source=ev.source).inc()
    record_run_metrics(
        outcome=traj.outcome or sig.get("outcome"),
        ats_family=traj.ats_family or sig.get("ats_family"),
        cost_usd=float(traj.cost_usd or 0.0),
        steps=len(traj.steps or []),
        stop_reason=traj.stop_reason,
    )
    logger.info(
        "harness.review_complete",
        run_id=traj.id,
        verdict=ev.verdict,
        source=ev.source,
        disagreement=ev.disagreement,
        failure_class=failure_class,
        skill_saved=skill_id is not None,
    )
    return {
        "verdict": ev.verdict,
        "failure_class": failure_class,
        "skill_id": skill_id,
        "source": ev.source,
        "disagreement": ev.disagreement,
        "prompt_injection": bool(ev.flags.get("prompt_injection")),
    }


def _diag_view(sig: dict[str, Any]) -> dict[str, Any]:
    """The compact, cell-free signal subset stored on a diagnosis row."""
    keep = (
        "stop_reason",
        "outcome",
        "needs_human_kind",
        "error_types",
        "errors",
        "final_url",
        "detector",
        "submission_attempted",
        "agent_result",
        "judgement",
        "code_signals",
        "loop_detected",
        "consecutive_failures",
    )
    return {k: sig[k] for k in keep if k in sig}


async def _maybe_distil(
    db: AsyncSession,
    llm: Any,
    traj: RunTrajectory,
    sig: dict[str, Any],
    ev: EvidenceVerdict,
    denylist: PiiDenylist | None,
) -> str | None:
    """Distil ONLY from clean successes: a failed or steered run is where the agent was lost, and
    the self-report is page-derived text, so it never reaches the distiller."""
    if ev.verdict != RunVerdictResult.SUCCESS or traj.status == "failed":
        return None
    blocked = distil_block_reason({**sig, "judgement": sig.get("judgement")}) or (
        "prompt_injection" if ev.flags.get("prompt_injection") else None
    )
    if blocked:
        logger.warning("harness.distil_blocked", run_id=traj.id, reason=blocked)
        return None
    ats_family = traj.ats_family or sig.get("ats_family")
    host = traj.host or sig.get("host")
    if sig.get("cells"):
        distil_summary = build_distil_input(sig, denylist)
    else:  # legacy runs without cells: the old summary minus page-derived self-report
        distil_summary = {
            k: v for k, v in sig.items() if k not in ("evaluations", "agent_self_report")
        }
    distilled = await distil_skill(llm, traj.platform, distil_summary)
    if not (distilled.worth_saving and distilled.content.strip()):
        return None
    prefer = "site" if distilled.scope == "site" else "ats"
    domain = skills.skill_domain(ats_family, host, prefer=prefer) or traj.platform
    scope = (
        "host"
        if domain.startswith("site:")
        else "ats_family"
        if domain.startswith("ats:")
        else None
    )
    skill = await skills.record_skill(
        db,
        traj.user_id,
        domain,
        distilled.content,
        created_by="distiller",
        status=SkillStatus.CANDIDATE,
        source_run_id=traj.id,
        scope=scope,
        denylist=denylist,
    )
    return skill.id if skill else None  # None => rejected by the PII gate
