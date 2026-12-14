"""The one place a finished run's failure is classified (shared by the live review and replay).

Pure logic. Both ``review_run`` and ``scripts/harness_replay`` call :func:`classify`, so a change
to the taxonomy is checked offline against exactly what production will do.
"""

from __future__ import annotations

from typing import Any

from app.core.harness.diagnose import Diagnosis, diagnose
from app.core.harness.evidence_verdict import EvidenceVerdict
from app.models.enums import FailureClass, RunVerdictResult


def classify(
    sig: dict[str, Any],
    ev: EvidenceVerdict,
    *,
    outcome: str | None = None,
    stop_reason: str | None = None,
    platform: str | None = None,
) -> Diagnosis | None:
    """Diagnosis for a non-success verdict (None when the run succeeded).

    A PARTIAL verdict that no structured evidence explains is a submit that went unconfirmed.
    """
    if ev.verdict == RunVerdictResult.SUCCESS and not ev.needs_llm:
        return None
    diag_signals = {
        **sig,
        "outcome": outcome or sig.get("outcome"),
        "stop_reason": sig.get("stop_reason") or stop_reason,
        "platform": platform or sig.get("platform"),
    }
    diagnosis = diagnose(diag_signals)
    if diagnosis.failure_class == FailureClass.UNKNOWN and ev.verdict == RunVerdictResult.PARTIAL:
        diagnosis = diagnose({**diag_signals, "outcome": "submitted_unconfirmed"})
    return diagnosis
