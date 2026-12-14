"""The per-run cost ledger (light: no litellm/sqlalchemy/redis, safe to import in the child).

``usage.py`` re-exports these names; it also holds the persistence half (heavy imports).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.core.automation.runtime.contract import CostEntry


@dataclass(frozen=True)
class AgentModelUsage:
    """Aggregated token usage of one model within a run."""

    model: str
    prompt_tokens: int
    completion_tokens: int
    calls: int


class CostLedger:
    """Append-only list of priced model requests for one run."""

    def __init__(self) -> None:
        self._entries: list[CostEntry] = []

    @property
    def entries(self) -> tuple[CostEntry, ...]:
        return tuple(self._entries)

    @property
    def total_usd(self) -> float:
        return float(sum(e.cost_usd for e in self._entries))

    @property
    def requests(self) -> int:
        return len(self._entries)

    def add(self, entry: CostEntry) -> None:
        self._entries.append(entry)

    def rows(self) -> list[dict[str, Any]]:
        """JSON-safe rows for ``ApplyOutcome.usage`` / ``cost.json``."""
        return [
            {
                "model": e.model,
                "input_tokens": e.input_tokens,
                "output_tokens": e.output_tokens,
                "cache_read_tokens": e.cache_read_tokens,
                "cache_write_tokens": e.cache_write_tokens,
                "cost_usd": e.cost_usd,
                "price_known": e.price_known,
            }
            for e in self._entries
        ]

    def matches(self, result_cost_usd: float | None, *, tol: float = 1e-6) -> bool:
        """True when the library's own ``result.cost_usd`` agrees with this ledger."""
        return result_cost_usd is not None and abs(self.total_usd - result_cost_usd) <= tol

    def model_usage(self) -> list[AgentModelUsage]:
        """Aggregate per model (prompt tokens include cache reads)."""
        grouped: dict[str, list[int]] = {}
        for e in self._entries:
            row = grouped.setdefault(e.model, [0, 0, 0])
            row[0] += e.input_tokens
            row[1] += e.output_tokens
            row[2] += 1
        return [AgentModelUsage(m, p, c, n) for m, (p, c, n) in grouped.items()]
