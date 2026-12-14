"""Cost accounting for a browser-use apply run.

browser-use 1.x: the source of truth is the ``BudgetGuard`` ledger (``CostLedger``), which sees
every model request including judge and compaction and survives cancellation (a cancelled run
returns no result object). ``record_agent_usage`` persists it as per-user ``llm_usage`` rows
(one per model per run). The 0.x ``token_cost_service`` path is kept only as a duck-typed
fallback for board search. Everything persisted here is best-effort and never raises: usage
accounting must not break an apply run.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

import structlog

from app.core.automation.runtime.ledger import AgentModelUsage, CostLedger

if TYPE_CHECKING:
    from app.models.enums import LLMPurpose

logger = structlog.get_logger(__name__)

# The persistence half pulls litellm / sqlalchemy / redis / app.models, which the isolated engine
# child (it only needs ``CostLedger``) must not load: those names resolve lazily (PEP 562) on first
# use, and stay patchable as attributes of this module.
_LAZY: dict[str, tuple[str, str]] = {
    "litellm": ("litellm", ""),
    "LLMResponse": ("app.core.llm.client", "LLMResponse"),
    "local_price_tokens": ("app.core.llm.pricing", "local_price_tokens"),
    "persist_usage_for_user": ("app.core.llm.usage_tracker", "persist_usage_for_user"),
    "llm_usage_persist_failures_total": (
        "app.core.llm.usage_tracker",
        "llm_usage_persist_failures_total",
    ),
    "llm_cost_usd": ("app.observability.metrics", "llm_cost_usd"),
    "llm_tokens_total": ("app.observability.metrics", "llm_tokens_total"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module = importlib.import_module(target[0])
    return getattr(module, target[1]) if target[1] else module


def _lazy(name: str) -> Any:
    """Resolve a lazy name through the module (so ``patch.object(usage, name, ...)`` works)."""
    return getattr(sys.modules[__name__], name)


__all__ = [
    "AgentModelUsage",
    "CostLedger",
    "price_tokens",
    "record_agent_usage",
    "summarize_agent_usage",
]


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
        in_cost, out_cost = _lazy("litellm").cost_per_token(
            model=name, prompt_tokens=prompt, completion_tokens=completion
        )
        total = float(in_cost + out_cost)
        if total > 0 or (prompt <= 0 and completion <= 0):
            return total
    except Exception as exc:
        error = str(exc)
    # Shared local table; unknown models get the conservative catch-all rate, never 0.0.
    logger.warning("agent_cost_litellm_unavailable", model=name, error=error)
    return float(_lazy("local_price_tokens")(model, prompt, completion))


async def record_agent_usage(
    user_id: str,
    agent: Any,
    *,
    ledger: CostLedger | None = None,
    provider: str,
    purpose: LLMPurpose | None = None,
    trace_id: str | None = None,
) -> float:
    """Persist the agent's spend (one row per model); returns the total USD. Never raises."""
    total = 0.0
    try:
        from app.models.enums import LLMPurpose

        purpose = purpose or LLMPurpose.BROWSER_AGENT
        ledger_costs: dict[str, float] = {}
        if ledger is not None:
            for e in ledger.entries:
                ledger_costs[e.model] = ledger_costs.get(e.model, 0.0) + e.cost_usd
        usages = ledger.model_usage() if ledger is not None else summarize_agent_usage(agent)
        for usage in usages:
            cost = (
                ledger_costs[usage.model]
                if ledger is not None
                else price_tokens(
                    usage.model,
                    usage.prompt_tokens,
                    usage.completion_tokens,
                    bedrock=provider == "bedrock",
                )
            )
            total += cost
            response = _lazy("LLMResponse")(
                content="",
                model=usage.model,
                provider=provider,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                total_tokens=usage.prompt_tokens + usage.completion_tokens,
                cost_usd=round(cost, 6),
            )
            if not await _lazy("persist_usage_for_user")(user_id, response, purpose, trace_id):
                # persist_usage_for_user already logged/counted (kind="llm"); count the agent run.
                _lazy("llm_usage_persist_failures_total").labels(kind="agent").inc()
            _lazy("llm_tokens_total").labels(
                provider=provider, model=usage.model, direction="prompt"
            ).inc(usage.prompt_tokens)
            _lazy("llm_tokens_total").labels(
                provider=provider, model=usage.model, direction="completion"
            ).inc(usage.completion_tokens)
            if cost > 0:
                _lazy("llm_cost_usd").labels(provider=provider, model=usage.model).inc(cost)
    except Exception as exc:
        _lazy("llm_usage_persist_failures_total").labels(kind="agent").inc()
        logger.error("agent_usage_persist_failed", user_id=user_id, error=str(exc))
    return total
