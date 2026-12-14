"""Evidence-first verdict for an apply run (the LLM judge is only a tiebreaker).

Inputs are what the engine observed, not what the model said:
  * ``detector``: the final-state ConfirmationDetector (``{"confirmed": bool}``);
  * ``submission_attempted``: the SubmissionWatcher saw a submit-like POST;
  * ``judgement``: the browser-use 1.x judge dict ``{success, failure_reason, description,
    prompt_injection_detected, bot_block_or_captcha_detected, gotchas}``;
  * ``agent_result``: ``{"submitted": bool, "success": bool | None}`` (the agent's own claim);
  * the engine's ``outcome`` (submitted_confirmed / submitted_unconfirmed / not_submitted / ...).

``assess`` returns a verdict with ``source`` evidence | bu_judge, or ``needs_llm=True`` when the
sources conflict (or there is no evidence at all). ``combine_with_llm`` folds the harness LLM
judge in (source ``llm_judge``) but never lets it upgrade past missing proof. ``downgrade_status``
implements the one-way rule: a verdict may turn APPLIED into UNCONFIRMED, never the reverse.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.core.harness.judge import JudgeOutput
from app.models.enums import ApplicationStatus, RunVerdictResult

SOURCE_EVIDENCE = "evidence"
SOURCE_BU_JUDGE = "bu_judge"
SOURCE_LLM_JUDGE = "llm_judge"


_NOT_SUBMITTED_OUTCOMES = ("not_submitted", "needs_human", "ready_to_submit", "error")


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


@dataclass(frozen=True)
class EvidenceInputs:
    detector_confirmed: bool | None = None
    submission_attempted: bool | None = None
    agent_submitted: bool | None = None
    judge_success: bool | None = None
    judgement: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_signals(
        cls,
        signals: dict[str, Any] | None,
        *,
        outcome: str | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> EvidenceInputs:
        sig = {**(evidence or {}), **(signals or {})}
        detector = sig.get("detector")
        confirmed = (
            _flag(detector.get("confirmed")) if isinstance(detector, dict) else _flag(detector)
        )
        raw_agent = sig.get("agent_result")
        agent: dict[str, Any] = raw_agent if isinstance(raw_agent, dict) else {}
        attempted = _flag(sig.get("submission_attempted"))
        submitted = _flag(agent.get("submitted"))
        outcome = outcome or sig.get("outcome")
        if outcome == "submitted_confirmed" and confirmed is None:
            confirmed = True
        if outcome in ("submitted_confirmed", "submitted_unconfirmed"):
            submitted = True if submitted is None else submitted
            attempted = True if attempted is None else attempted
        elif outcome in _NOT_SUBMITTED_OUTCOMES:
            # The engine itself says nothing was submitted: that is evidence, not an unknown.
            submitted = False if submitted is None else submitted
            attempted = False if attempted is None else attempted
        raw_judgement = sig.get("judgement")
        judgement: dict[str, Any] = raw_judgement if isinstance(raw_judgement, dict) else {}
        return cls(
            detector_confirmed=confirmed,
            submission_attempted=attempted,
            agent_submitted=submitted,
            judge_success=_flag(judgement.get("success")),
            judgement=dict(judgement),
        )

    @property
    def empty(self) -> bool:
        return (
            self.detector_confirmed is None
            and self.submission_attempted is None
            and self.agent_submitted is None
            and self.judge_success is None
        )


@dataclass(frozen=True)
class EvidenceVerdict:
    verdict: RunVerdictResult
    confidence: float
    reason: str
    source: str
    needs_llm: bool = False
    disagreement: bool = False
    flags: dict[str, bool] = field(default_factory=dict)
    inputs: EvidenceInputs = field(default_factory=EvidenceInputs)


def _flags(judgement: dict[str, Any]) -> dict[str, bool]:
    out: dict[str, bool] = {}
    if judgement.get("prompt_injection_detected"):
        out["prompt_injection"] = True
    if judgement.get("bot_block_or_captcha_detected"):
        out["bot_block"] = True
    return out


def assess(inp: EvidenceInputs) -> EvidenceVerdict:
    """Verdict from outcome evidence alone; ``needs_llm`` marks a disagreement or no evidence."""
    flags = _flags(inp.judgement)

    def make(v: RunVerdictResult, conf: float, why: str, src: str) -> EvidenceVerdict:
        return EvidenceVerdict(v, conf, why, src, flags=flags, inputs=inp)

    def ask(why: str, *, disagreement: bool) -> EvidenceVerdict:
        return EvidenceVerdict(
            RunVerdictResult.PARTIAL,
            0.0,
            why,
            SOURCE_LLM_JUDGE,
            needs_llm=True,
            disagreement=disagreement,
            flags=flags,
            inputs=inp,
        )

    if inp.empty:
        return ask("no outcome evidence recorded", disagreement=False)

    d, j, a, p = (
        inp.detector_confirmed,
        inp.judge_success,
        inp.agent_submitted,
        inp.submission_attempted,
    )

    if d is True:
        if j is False:
            return ask(
                "confirmation page seen but the built-in judge says failure", disagreement=True
            )
        conf = 0.95 if a else 0.85
        return make(
            RunVerdictResult.SUCCESS,
            conf,
            "confirmation detected on the final page",
            SOURCE_EVIDENCE,
        )

    # No positive confirmation from the page (detector negative or unknown).
    if j is True:
        if p is True:
            return make(
                RunVerdictResult.SUCCESS,
                0.7,
                "built-in judge success and a submit POST was seen",
                SOURCE_BU_JUDGE,
            )
        return ask(
            "built-in judge claims success but no submit POST was observed", disagreement=True
        )
    if a is True or p is True:
        return make(
            RunVerdictResult.PARTIAL,
            0.6,
            "submit attempted but no confirmation observed",
            SOURCE_EVIDENCE,
        )
    if j is False and a is None and p is None:
        return make(RunVerdictResult.FAILED, 0.7, "built-in judge reports failure", SOURCE_BU_JUDGE)
    return make(
        RunVerdictResult.FAILED, 0.85, "not submitted and no submit POST observed", SOURCE_EVIDENCE
    )


def combine_with_llm(ev: EvidenceVerdict, judge: JudgeOutput) -> EvidenceVerdict:
    """Adopt the harness LLM verdict, but never claim success without proof of a submission."""
    verdict = judge.verdict
    reason = judge.reason
    inp = ev.inputs
    if (
        verdict == RunVerdictResult.SUCCESS
        and not inp.empty  # with no evidence at all the LLM is the only witness
        and inp.detector_confirmed is not True
        and inp.submission_attempted is not True
    ):
        verdict = RunVerdictResult.PARTIAL
        reason = f"{reason} (capped: no submit POST observed)".strip()
    return EvidenceVerdict(
        verdict,
        judge.confidence,
        reason,
        SOURCE_LLM_JUDGE,
        needs_llm=False,
        disagreement=ev.disagreement,
        flags=ev.flags,
        inputs=inp,
    )


def downgrade_status(current: ApplicationStatus, verdict: RunVerdictResult) -> ApplicationStatus:
    """APPLIED may become UNCONFIRMED on a non-success verdict; nothing is ever upgraded."""
    if current == ApplicationStatus.APPLIED and verdict != RunVerdictResult.SUCCESS:
        return ApplicationStatus.UNCONFIRMED
    return current
