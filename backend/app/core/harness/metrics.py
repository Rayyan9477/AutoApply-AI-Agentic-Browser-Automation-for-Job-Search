"""Prometheus metrics for the live-apply harness (names per the live-automation plan, section 4).

Defined here, once, with get-or-create semantics so another lane importing or re-declaring the
same name cannot crash registration. Prometheus names carry the project's ``autoapply_`` prefix.
Other lanes should import from this module rather than redeclare:
  * ``apply_outcome_total{outcome,ats_family}``, ``apply_run_cost_usd``, ``apply_run_steps``:
    emitted by the review job (``record_run_metrics``);
  * ``apply_intervention_total{kind,result}``, ``browser_crash_total``: emitted by the
    engine/worker lanes;
  * ``harness_verdict_disagreement_total``, ``skill_injected_total{scope}``: emitted here.
"""

from __future__ import annotations

from typing import Any

from prometheus_client import REGISTRY, Counter, Histogram


def _get_or_create(factory: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    existing = REGISTRY._names_to_collectors.get(name)
    if existing is not None:
        return existing
    return factory(name, *args, **kwargs)


apply_outcome_total = _get_or_create(
    Counter,
    "autoapply_apply_outcome_total",
    "Apply runs by final outcome and ATS family",
    ["outcome", "ats_family"],
)
apply_run_cost_usd = _get_or_create(
    Histogram,
    "autoapply_apply_run_cost_usd",
    "LLM cost of one apply run (USD)",
    buckets=[0.05, 0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.5, 5.0],
)
apply_run_steps = _get_or_create(
    Histogram,
    "autoapply_apply_run_steps",
    "Agent steps taken by one apply run",
    buckets=[2, 5, 10, 15, 20, 30, 40, 60, 100],
)
apply_intervention_total = _get_or_create(
    Counter,
    "autoapply_apply_intervention_total",
    "Human interventions requested during apply runs",
    ["kind", "result"],
)
harness_verdict_disagreement_total = _get_or_create(
    Counter,
    "autoapply_harness_verdict_disagreement_total",
    "Runs whose outcome evidence disagreed (resolved by the LLM judge)",
    ["source"],
)
skill_injected_total = _get_or_create(
    Counter,
    "autoapply_skill_injected_total",
    "Skills injected into apply prompts by scope",
    ["scope"],
)
browser_crash_total = _get_or_create(
    Counter,
    "autoapply_browser_crash_total",
    "Browser/engine crashes during apply runs",
)


def record_run_metrics(
    *,
    outcome: str | None,
    ats_family: str | None,
    cost_usd: float,
    steps: int,
    stop_reason: str | None,
) -> None:
    """Best-effort per-run metrics (never raises)."""
    try:
        apply_outcome_total.labels(
            outcome=outcome or "unknown", ats_family=ats_family or "unknown"
        ).inc()
        apply_run_cost_usd.observe(max(cost_usd, 0.0))
        apply_run_steps.observe(max(steps, 0))
        if stop_reason == "crash":
            browser_crash_total.inc()
    except Exception:  # metrics must never break the review
        return
