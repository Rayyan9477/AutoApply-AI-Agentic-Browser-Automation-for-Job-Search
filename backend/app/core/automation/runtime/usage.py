"""Record a browser-use agent run's token spend as per-user ``llm_usage`` rows.

Usage is read from ``agent.token_cost_service.usage_history`` (populated for every LLM call),
NOT from ``AgentHistoryList.usage``, because the latter is absent when ``Agent.run`` raised.
One row per model per run keeps the table small. Everything here is best-effort and never
raises: usage accounting must not break an apply run.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import litellm
import structlog

from app.core.llm.client import LLMResponse
from app.core.llm.pricing import local_price_tokens
from app.core.llm.usage_tracker import llm_usage_persist_failures_total, persist_usage_for_user
from app.models.enums import LLMPurpose
from app.observability.metrics import llm_cost_usd, llm_tokens_total

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class AgentModelUsage:
    """Aggregated token usage of one model within a run."""

    model: str
    prompt_tokens: int
    completion_tokens: int
    calls: int


def _int_or_zero(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def summarize_agent_usage(agent: Any) -> list[AgentModelUsage]:
    """Group ``agent.token_cost_service.usage_history`` by model ([] if unavailable)."""
    try:
        entries = list(agent.token_cost_service.usage_history)
    except Exception:
        return []
    grouped: dict[str, list[int]] = {}
    for entry in entries:
        try:
            usage = entry.usage
            # browser-use's Anthropic prompt_tokens already INCLUDES cache reads; cache-creation
            # tokens (billed at a premium) are reported separately, so they are added here.
            prompt = int(usage.prompt_tokens or 0) + _int_or_zero(
                getattr(usage, "prompt_cache_creation_tokens", None)
            )
            completion = int(usage.completion_tokens or 0)
            row = grouped.setdefault(str(entry.model), [0, 0, 0])
        except Exception:
            continue
        row[0] += prompt
        row[1] += completion
        row[2] += 1
    return [AgentModelUsage(m, p, c, n) for m, (p, c, n) in grouped.items()]


def price_tokens(model: str, prompt: int, completion: int, *, bedrock: bool) -> float:
    """USD cost: litellm first, then the shared local price table (never 0.0 for real tokens)."""
    name = f"bedrock/{model}" if bedrock else model
    error = "litellm returned 0.0 for a non-zero token count"
    try:
        in_cost, out_cost = litellm.cost_per_token(
            model=name, prompt_tokens=prompt, completion_tokens=completion
        )
        total = float(in_cost + out_cost)
        if total > 0 or (prompt <= 0 and completion <= 0):
            return total
    except Exception as exc:
        error = str(exc)
    # Shared local table; unknown models get the conservative catch-all rate, never 0.0.
    logger.warning("agent_cost_litellm_unavailable", model=name, error=error)
    return local_price_tokens(model, prompt, completion)


async def record_agent_usage(
    user_id: str,
    agent: Any,
    *,
    provider: str,
    purpose: LLMPurpose = LLMPurpose.BROWSER_AGENT,
    trace_id: str | None = None,
) -> float:
    """Persist the agent's spend (one row per model); returns the total USD. Never raises."""
    total = 0.0
    try:
        for usage in summarize_agent_usage(agent):
            cost = price_tokens(
                usage.model,
                usage.prompt_tokens,
                usage.completion_tokens,
                bedrock=provider == "bedrock",
            )
            total += cost
            response = LLMResponse(
                content="",
                model=usage.model,
                provider=provider,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                total_tokens=usage.prompt_tokens + usage.completion_tokens,
                cost_usd=round(cost, 6),
            )
            if not await persist_usage_for_user(user_id, response, purpose, trace_id):
                # persist_usage_for_user already logged/counted (kind="llm"); count the agent run.
                llm_usage_persist_failures_total.labels(kind="agent").inc()
            llm_tokens_total.labels(provider=provider, model=usage.model, direction="prompt").inc(
                usage.prompt_tokens
            )
            llm_tokens_total.labels(
                provider=provider, model=usage.model, direction="completion"
            ).inc(usage.completion_tokens)
            if cost > 0:
                llm_cost_usd.labels(provider=provider, model=usage.model).inc(cost)
    except Exception as exc:
        llm_usage_persist_failures_total.labels(kind="agent").inc()
        logger.error("agent_usage_persist_failed", user_id=user_id, error=str(exc))
    return total
