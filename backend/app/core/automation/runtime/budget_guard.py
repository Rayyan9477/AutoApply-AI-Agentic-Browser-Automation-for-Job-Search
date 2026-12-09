"""``BudgetGuard``: the per-USD cap on a browser-use 1.x run (a pydantic-ai ``WrapperModel``).

browser-use 1.x removed every per-run cost hook (``register_should_stop_callback`` raises), so
spend is enforced by wrapping the model. Judge and compaction requests flow through the same
wrapper and are counted. A request is refused BEFORE it is sent once
``spent + reserve >= cap`` (or the run was cancelled), so a run overshoots by at most one request.

Pricing is genai-prices ``calc_price``; an unpriceable model is a hard failure
(``PriceUnavailable``)
because a free-looking request would defeat the cap. The pricer is injectable for tests.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage

from app.core.automation.runtime.contract import CostEntry
from app.core.automation.runtime.ledger import CostLedger

PRICING_PROVIDER = "bedrock"
# Deliberately pessimistic rates (USD per 1M tokens) for a request that was already billed but
# cannot be priced: undercounting the user's monthly budget is worse than over-counting.
FALLBACK_INPUT_USD_PER_MTOK = 30.0
FALLBACK_OUTPUT_USD_PER_MTOK = 150.0
FALLBACK_MIN_USD = 0.01

Pricer = Callable[[RequestUsage, str], float]
OnRequest = Callable[[CostEntry, float], Awaitable[None]]
BeforeRequest = Callable[[], Awaitable[None]]


class BudgetExceeded(RuntimeError):  # noqa: N818 - name is part of the contract (error_type mapping)
    """The next request would cross the run's USD cap."""


class RunCancelled(RuntimeError):  # noqa: N818 - name is part of the contract (error_type mapping)
    """The run was stopped on purpose (submit rejected, dry-run freeze, user cancel).

    Distinct from ``BudgetExceeded`` so a deliberate stop is never recorded as an overrun.
    """


class PriceUnavailable(RuntimeError):  # noqa: N818
    """The model/usage cannot be priced: refusing to treat the request as free."""


def bedrock_price(usage: RequestUsage, model: str) -> float:
    """USD for one request, priced as Bedrock via genai-prices; raises ``PriceUnavailable``."""
    from genai_prices import calc_price

    try:
        return float(calc_price(usage, model, provider_id=PRICING_PROVIDER).total_price)
    except Exception as exc:  # LookupError for unknown models, or a malformed usage
        raise PriceUnavailable(f"no price for {model!r} on {PRICING_PROVIDER}: {exc}") from exc


class BudgetGuard(WrapperModel):
    """Wrap a pydantic-ai model: enforce the USD cap, keep the cost ledger, report each request."""

    def __init__(
        self,
        wrapped: Any,
        *,
        cap_usd: float,
        reserve_usd: float = 0.0,
        pricer: Pricer = bedrock_price,
        on_request: OnRequest | None = None,
        ledger: CostLedger | None = None,
        before_request: BeforeRequest | None = None,
    ) -> None:
        if cap_usd <= 0:
            raise ValueError("cap_usd must be > 0")
        if not 0 <= reserve_usd < cap_usd:
            raise ValueError("reserve_usd must be in [0, cap_usd)")
        super().__init__(wrapped)
        self.cap_usd = cap_usd
        self.reserve_usd = reserve_usd
        self.pricer = pricer
        self.on_request = on_request
        # awaited before every request: the engine uses it to make a detected submission durable
        self.before_request = before_request
        self.ledger = ledger if ledger is not None else CostLedger()
        self.cancelled = False
        # why the guard stopped the run: "budget" | "cancelled" | "unpriced" (None = it did not)
        self.stopped_by: str | None = None

    @property
    def spent_usd(self) -> float:
        return self.ledger.total_usd

    def cancel(self) -> None:
        """Refuse every further request (set when the run is cancelled / frozen)."""
        self.cancelled = True

    async def _check(self) -> None:
        if self.before_request is not None:
            await self.before_request()
        if self.cancelled:
            self.stopped_by = self.stopped_by or "cancelled"
            raise RunCancelled("run cancelled: no further model requests")
        if self.spent_usd + self.reserve_usd >= self.cap_usd:
            self.stopped_by = "budget"
            raise BudgetExceeded(
                f"budget exhausted: spent ${self.spent_usd:.4f} + reserve "
                f"${self.reserve_usd:.2f} >= cap ${self.cap_usd:.2f}"
            )

    async def _account(self, response: ModelResponse) -> None:
        usage = response.usage
        tokens = (
            int(usage.input_tokens or 0),
            int(usage.output_tokens or 0),
            int(usage.cache_read_tokens or 0),
            int(usage.cache_write_tokens or 0),
        )
        unpriced: PriceUnavailable | None = None
        try:
            cost, known = self.pricer(usage, self.model_name), True
        except PriceUnavailable as exc:
            # Bedrock already billed this request: record it at a high fallback rate, then stop.
            unpriced, known = exc, False
            cost = max(
                FALLBACK_MIN_USD,
                (tokens[0] * FALLBACK_INPUT_USD_PER_MTOK + tokens[1] * FALLBACK_OUTPUT_USD_PER_MTOK)
                / 1_000_000,
            )
        entry = CostEntry(
            model=self.model_name,
            input_tokens=tokens[0],
            output_tokens=tokens[1],
            cache_read_tokens=tokens[2],
            cache_write_tokens=tokens[3],
            cost_usd=cost,
            price_known=known,
        )
        self.ledger.add(entry)
        if self.on_request is not None:
            await self.on_request(entry, self.spent_usd)
        if unpriced is not None:
            self.cancel()  # spend is no longer measurable: refuse every further request
            self.stopped_by = "unpriced"
            raise unpriced

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        await self._check()
        response = await super().request(messages, model_settings, model_request_parameters)
        await self._account(response)
        return response

    async def compact_messages(
        self, request_context: ModelRequestContext, *, instructions: str | None = None
    ) -> ModelResponse:
        await self._check()
        response = await super().compact_messages(request_context, instructions=instructions)
        await self._account(response)
        return response

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: Any = None,
    ) -> AsyncGenerator[StreamedResponse]:
        # The Bedrock Converse path does not stream; an unpriced stream would bypass the cap.
        raise NotImplementedError("BudgetGuard does not support streaming requests")
        yield  # pragma: no cover - makes this an async generator for @asynccontextmanager
