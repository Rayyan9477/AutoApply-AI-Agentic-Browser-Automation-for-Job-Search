"""Skill distiller: turn a run trajectory into durable, shareable site knowledge.

Asks the LLM "what would let us do this in 1-3 steps next time?" and returns a candidate
skill. The caller PII-gates and stores it (``skills.record_skill``). LLM injected for tests.
"""

from __future__ import annotations

import json
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from app.core.harness.redact import PiiDenylist, code_signals, redact_cells, redact_text

_DISTIL_SYSTEM = (
    "You distill durable, reusable knowledge about a website from an automation run — the "
    "stable map of the site (selectors, URL patterns, hidden waits, traps), NOT a narration "
    "of this specific task and NEVER any personal data, credentials, emails, or tokens. "
    "The input is the Python cells the agent ran, with every typed value replaced by <value>: "
    "describe selectors, data-automation-id / aria-label hooks, iframe targets, waits and traps in "
    "browser-harness terms (js, cdp, iframe_target, upload_file). Never include applicant answers. "
    "If there is nothing durable worth saving, set worth_saving=false. Set scope to 'ats' only if "
    "the knowledge holds for every site on this ATS family, else 'site'."
)


class DistilledSkill(BaseModel):
    worth_saving: bool = False
    content: str = ""
    # 'ats' = true for every site on this ATS family; 'site' = specific to this host.
    scope: Literal["ats", "site"] | None = None


def distil_block_reason(signals: dict[str, Any]) -> str | None:
    """Why this run must NOT feed the distiller (None = clean).

    Runs where the judge flagged prompt injection, or whose model-written cells touched the host
    (subprocess/open/socket/urllib/requests), may carry attacker-steered behaviour.
    """
    judgement = signals.get("judgement")
    if signals.get("prompt_injection") or (
        isinstance(judgement, dict) and judgement.get("prompt_injection_detected")
    ):
        return "prompt_injection"
    counts = signals.get("code_signals")
    if not isinstance(counts, dict):
        cells = signals.get("cells") or []
        counts = code_signals(c for c in cells if isinstance(c, str))
    if int(counts.get("total") or 0) > 0:
        return "host_code_signals"
    if _double_submit(signals):
        return "duplicate_submit"
    if _captcha_contact(signals):
        return "captcha"
    if _count(signals.get("tenant_denied")) > 0:
        # the run tried to reach ANOTHER employer on a pinned ATS host: steered by an injected or
        # confused page, whose cells and notes are not site knowledge
        return "tenant_violation"
    return None


_DUPLICATE_REASONS = frozenset({"duplicate_submission", "submit_result_ambiguous"})


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _double_submit(signals: dict[str, Any]) -> bool:
    """The model pressed submit again (even if the engine blocked it) or the first submit's result
    was unknown: its cells and gotchas ("retrying the same button succeeded") must not become site
    knowledge."""
    guard = signals.get("submit_guard")
    # ``blocked`` is every blocked repeat (idle note, polling query ...); only ``blocked_first``
    # (repeats of the approved submit) means the model pressed submit again. A guard signal from
    # before the split has no ``blocked_first``: its ``blocked`` still counts.
    guard_hit = isinstance(guard, dict) and any(
        _count(guard.get(k)) > 0
        for k in (
            "blocked_first" if "blocked_first" in guard else "blocked",
            "duplicates",
            "leaked",
        )
    )
    return bool(
        guard_hit
        or signals.get("decision_reason") in _DUPLICATE_REASONS
        or _count(signals.get("resubmits_blocked")) > 0
        or _count(signals.get("duplicate_submits")) > 0
        or signals.get("submit_ambiguous") is True
    )


def _captcha_contact(signals: dict[str, Any]) -> bool:
    """A CAPTCHA or anti-bot page was met or touched: the cells carry its frame handling."""
    return bool(
        _count(signals.get("captcha_interactions")) > 0
        or _count(signals.get("captcha_synthetic_touches")) > 0
        or _count(signals.get("captcha_answers_blocked")) > 0
        or signals.get("captcha_interstitial")
        or signals.get("captcha_wait_unresolved")
        or signals.get("captcha_waits")
        or str(signals.get("needs_human_kind") or "").lower() == "captcha"
        or str(signals.get("decision_reason") or "").startswith("captcha_")
    )


def build_distil_input(
    signals: dict[str, Any], denylist: PiiDenylist | None = None
) -> dict[str, Any]:
    """Distiller input from a 1.x run: redacted Python cells plus non-PII run facts.

    Errors and gotchas are page/LLM-derived text (1.x error strings include cell tracebacks with
    typed literals), so they pass through ``redact_text`` and the cell masker too.
    """

    def clean(value: Any) -> str:
        text = redact_text(str(value), denylist)
        return redact_cells([text], max_chars=200)[0]

    return {
        "cells": redact_cells(
            (c for c in signals.get("cells") or [] if isinstance(c, str)), denylist=denylist
        ),
        "outcome": signals.get("outcome"),
        "ats_family": signals.get("ats_family"),
        "errors_recovered": [clean(e) for e in (signals.get("errors") or [])[:5]],
        "gotchas": [clean(g) for g in ((signals.get("judgement") or {}).get("gotchas") or [])[:5]]
        if isinstance(signals.get("judgement"), dict)
        else [],
    }


class _StructuredLLM(Protocol):
    async def complete_with_structured_output(
        self, *, prompt: str, output_schema: type[BaseModel], system_prompt: str, purpose: str
    ) -> Any: ...


async def distil_skill(llm: _StructuredLLM, domain: str, summary: dict[str, Any]) -> DistilledSkill:
    """Propose a durable domain skill from a run trajectory (PII-gated by the caller)."""
    prompt = (
        f"Review this automation run on '{domain}'. What durable site knowledge would let us "
        "complete it in 1-3 steps next time? Trajectory summary:\n"
        f"{json.dumps(summary, default=str)[:4000]}\n\n"
        "Return worth_saving and the skill content (markdown). Exclude all personal data."
    )
    result = await llm.complete_with_structured_output(
        prompt=prompt,
        output_schema=DistilledSkill,
        system_prompt=_DISTIL_SYSTEM,
        purpose="skill_distill",
    )
    return result if isinstance(result, DistilledSkill) else DistilledSkill.model_validate(result)
