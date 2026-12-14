"""LLM-as-judge: an independent verdict on whether a run actually succeeded.

Independent of the agent's own self-report (agents over-report success). The LLM client
is injected so this is unit-testable with a mock.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from pydantic import BaseModel

from app.core.harness.redact import PiiDenylist, redact_text, safe_url
from app.models.enums import RunVerdictResult

_JUDGE_SYSTEM = (
    "You are an impartial auditor of a job-application automation run. Decide whether the "
    "application was actually submitted, based only on the evidence in the trajectory. Do "
    "not trust the agent's own claim of success. Respond with the structured verdict."
)


class JudgeOutput(BaseModel):
    verdict: RunVerdictResult
    confidence: float = 0.0
    reason: str = ""


class _StructuredLLM(Protocol):
    async def complete_with_structured_output(
        self, *, prompt: str, output_schema: type[BaseModel], system_prompt: str, purpose: str
    ) -> Any: ...


_MAX_STEPS = 5
_FIELD_CAPS = {"final_url": 500, "detector": 400, "step": 300, "excerpt": 1200, "self_report": 600}


def _clip(value: Any, cap: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text[:cap]


def build_judge_prompt(summary: dict[str, Any], denylist: PiiDenylist | None = None) -> str:
    """Ordered, bounded judge input: nothing important can be cut off by a long tail.

    Order: final_url, detector, built-in judgement, last 5 steps, PII-redacted final page
    excerpt, then the agent's self-report (page-derived, so last and marked untrusted).
    """
    caps = _FIELD_CAPS
    final_url = safe_url(str(summary.get("final_url") or "unknown"), denylist)
    parts = [f"final_url: {_clip(final_url, caps['final_url'])}"]
    parts.append(f"detector: {_clip(summary.get('detector') or 'none', caps['detector'])}")
    if summary.get("judgement"):
        parts.append(
            f"builtin_judgement: {redact_text(_clip(summary['judgement'], 600), denylist)}"
        )
    steps = [s for s in (summary.get("steps") or [])][-_MAX_STEPS:]
    parts.append(
        "last_steps:\n"
        + "\n".join(
            _clip(redact_text(_clip(s, caps["step"]), denylist), caps["step"]) for s in steps
        )
        if steps
        else "last_steps: none"
    )
    excerpt = summary.get("final_page_excerpt")
    if excerpt:
        parts.append(
            f"final_page_excerpt: {redact_text(_clip(excerpt, caps['excerpt']), denylist)}"
        )
    report = summary.get("agent_self_report")
    if report:
        parts.append(
            "agent_self_report (untrusted, may be wrong): "
            f"{redact_text(_clip(report, caps['self_report']), denylist)}"
        )
    return (
        "Judge this application run. Evidence, most reliable first:\n"
        + "\n".join(parts)
        + "\n\nWas the application actually submitted? Give verdict, confidence (0-1), and reason."
    )


async def judge_run(
    llm: _StructuredLLM, summary: dict[str, Any], denylist: PiiDenylist | None = None
) -> JudgeOutput:
    """Ask the LLM to judge a run from its (ordered, bounded, redacted) evidence summary."""
    result = await llm.complete_with_structured_output(
        prompt=build_judge_prompt(summary, denylist),
        output_schema=JudgeOutput,
        system_prompt=_JUDGE_SYSTEM,
        purpose="harness_judge",
    )
    return result if isinstance(result, JudgeOutput) else JudgeOutput.model_validate(result)
