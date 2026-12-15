"""Local USD price table for models litellm cannot price (offline / unmapped ids).

A model that prices at $0.0 silently bypasses the per-user and platform budgets, so an
unknown model is billed at the conservative catch-all rate (the Claude Sonnet family
rate) and logged at error level instead of returning 0.0.

Rates are USD per million tokens (input, output). The two fallback-model entries are
deliberately rounded UP from the public Bedrock list prices; the owner should confirm
them against the Bedrock pricing page.
"""

from __future__ import annotations

import structlog

logger = structlog.get_logger(__name__)

# Conservative catch-all: Claude Sonnet family (3 / 15 USD per MTok).
CATCH_ALL_USD_PER_MTOK: tuple[float, float] = (3.0, 15.0)

# Substring of the model id -> (input, output) USD per MTok. First match wins.
LOCAL_USD_PER_MTOK: dict[str, tuple[float, float]] = {
    "gpt-oss-120b": (0.30, 1.20),
    "gemma-3-27b": (0.40, 0.80),
    "claude-sonnet": (3.0, 15.0),
}


def local_price_tokens(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """USD cost from the local table; unknown models use the catch-all, never 0.0."""
    rates = next((r for family, r in LOCAL_USD_PER_MTOK.items() if family in model), None)
    if rates is None:
        logger.error("llm_cost_unpriced", model=model)
        rates = CATCH_ALL_USD_PER_MTOK
    in_rate, out_rate = rates
    return (max(prompt_tokens, 0) * in_rate + max(completion_tokens, 0) * out_rate) / 1_000_000
