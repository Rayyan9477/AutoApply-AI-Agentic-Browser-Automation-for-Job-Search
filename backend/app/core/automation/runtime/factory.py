"""browser-use 1.x factory: the Bedrock LLM and the guarded ``Agent`` / ``Browser`` builders.

Security invariants (docs plan 2026-12-08, 2.5):

* **Never** ``Agent(llm=None)``: the library default is the paid ``bu-4.0`` gateway.
* **Never** ``Browser()`` with no arguments: the default is a Browser Use *cloud* browser.
* The engine launches and owns Chromium and attaches with ``Browser(cdp_url=...)``.
* Every model request goes through ``BudgetGuard`` (USD cap + ledger).

``browser_use`` is imported lazily (after ``prepare_browser_use_env``) so importing this module
is cheap and never loads a ``.env``. The 0.x ``build_apply_*`` / ``build_browser_profile``
names remain only so ``runtime/apply.py`` (pipeline lane) still imports; they raise when called.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.core.automation.runtime.contract import ApplyRequest
from app.core.automation.runtime.ledger import CostLedger
from app.core.automation.runtime.result import ApplicationResult

if TYPE_CHECKING:  # budget_guard imports pydantic_ai: keep it off the API/worker import path
    from app.core.automation.runtime.budget_guard import BudgetGuard, OnRequest, Pricer

DEFAULT_MAX_TOKENS = 8192
BEDROCK_READ_TIMEOUT_S = 300
BEDROCK_CONNECT_TIMEOUT_S = 60


class UnsafeAgentConfig(RuntimeError):  # noqa: N818
    """Refused to build an ``Agent``/``Browser`` that could spend money or leave the sandbox."""


class LegacyApiRemoved(RuntimeError):  # noqa: N818
    """A browser-use 0.x factory function was called; the pipeline lane must move to 1.x."""


@dataclass(frozen=True)
class BedrockCredentials:
    """Short-lived STS credentials delivered to the child over stdin (never via env)."""

    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)
    session_token: str | None = field(default=None, repr=False)
    expires_at: float | None = None  # epoch seconds (STS Expiration); None = not expiring


def build_bedrock_model(
    model_id: str,
    *,
    region: str,
    credentials: BedrockCredentials | None = None,
    profile_name: str | None = None,
    reasoning_off: bool = False,
) -> Any:
    """``BedrockConverseModel`` on a ``BedrockProvider`` (no network call at construction)."""
    from pydantic_ai.models.bedrock import BedrockConverseModel
    from pydantic_ai.providers.bedrock import BedrockProvider

    provider = BedrockProvider(
        region_name=region,
        aws_access_key_id=credentials.access_key_id if credentials else None,
        aws_secret_access_key=credentials.secret_access_key if credentials else None,
        aws_session_token=credentials.session_token if credentials else None,
        # dev only: with explicit STS creds the profile must not be consulted
        profile_name=None if credentials else profile_name,
        aws_read_timeout=BEDROCK_READ_TIMEOUT_S,
        aws_connect_timeout=BEDROCK_CONNECT_TIMEOUT_S,
    )
    settings: dict[str, Any] = {"max_tokens": DEFAULT_MAX_TOKENS}
    if reasoning_off:
        settings["thinking"] = False
    return BedrockConverseModel(model_id, provider=provider, settings=settings)  # type: ignore[arg-type]


def assert_priceable(model_id: str, pricer: Pricer | None = None) -> None:
    """Hard-fail at build time when the model has no price: an unpriceable run is uncapped."""
    from pydantic_ai.usage import RequestUsage

    from app.core.automation.runtime.budget_guard import (
        PRICING_PROVIDER,
        PriceUnavailable,
        bedrock_price,
    )

    pricer = pricer or bedrock_price
    probe = RequestUsage(input_tokens=1_000_000, output_tokens=1_000_000)
    price = pricer(probe, model_id)
    if not price > 0:
        raise PriceUnavailable(f"price for {model_id!r} on {PRICING_PROVIDER} is not positive")


def build_guarded_bedrock(
    model_id: str,
    *,
    region: str,
    cap_usd: float,
    reserve_usd: float,
    reasoning_off: bool = False,
    credentials: BedrockCredentials | None = None,
    profile_name: str | None = None,
    on_request: OnRequest | None = None,
    pricer: Pricer | None = None,
    ledger: CostLedger | None = None,
    inner: Any | None = None,
) -> BudgetGuard:
    """``BudgetGuard(BedrockConverseModel)``; hard-fails when the model cannot be priced.

    ``inner`` substitutes the wrapped model (tests: pydantic-ai ``FunctionModel``). With a custom
    ``pricer`` the live price probe is skipped by passing ``inner`` (the caller owns pricing).
    """
    from app.core.automation.runtime.budget_guard import BudgetGuard, bedrock_price

    pricer = pricer or bedrock_price
    if inner is None:
        assert_priceable(model_id, pricer)
        inner = build_bedrock_model(
            model_id,
            region=region,
            credentials=credentials,
            profile_name=profile_name,
            reasoning_off=reasoning_off,
        )
    return BudgetGuard(
        inner,
        cap_usd=cap_usd,
        reserve_usd=reserve_usd,
        pricer=pricer,
        on_request=on_request,
        ledger=ledger,
    )


def build_llm(
    req: ApplyRequest,
    *,
    credentials: BedrockCredentials | None = None,
    profile_name: str | None = None,
    on_request: OnRequest | None = None,
    pricer: Pricer | None = None,
    ledger: CostLedger | None = None,
    inner: Any | None = None,
) -> BudgetGuard:
    """The run's only LLM: a ``BudgetGuard``-wrapped ``BedrockConverseModel``."""
    return build_guarded_bedrock(
        req.model,
        region=req.region,
        cap_usd=req.budget_usd,
        reserve_usd=req.budget_reserve_usd,
        reasoning_off=req.reasoning == "off",
        credentials=credentials,
        profile_name=profile_name,
        on_request=on_request,
        pricer=pricer,
        ledger=ledger,
        inner=inner,
    )


def agent_options(req: ApplyRequest) -> dict[str, Any]:
    """The request-derived ``Agent(...)`` kwargs (everything except task/llm/browser/tools/data)."""
    return {
        "reasoning": None if req.reasoning == "off" else req.reasoning,
        "mode": "default",  # ultrafast auto-accepts dialogs and skips cross-process frames
        "max_context_chars": req.max_context_chars,
        "highlight_actions": False,
        "judge": req.use_judge,
        "output_model_schema": ApplicationResult,
    }


def build_browser(*, cdp_url: str, allowed_domains: list[str]) -> Any:
    """``Browser`` attached to the engine-owned Chromium; never launches or opens a cloud one."""
    if not cdp_url or not cdp_url.strip():
        raise UnsafeAgentConfig("a cdp_url is required: the engine owns the browser")
    if not allowed_domains:
        raise UnsafeAgentConfig("allowed_domains must not be empty")
    from app.observability.browser_env import prepare_browser_use_env

    prepare_browser_use_env()
    from browser_use import Browser

    return Browser(cdp_url=cdp_url, allowed_domains=list(allowed_domains), block_ip_addresses=True)


def assert_safe_agent_args(llm: Any, browser: Any) -> None:
    """Refuse library defaults: ``llm=None`` (paid gateway) and a missing/cloud ``Browser``."""
    from app.core.automation.runtime.budget_guard import BudgetGuard

    if llm is None:
        raise UnsafeAgentConfig("llm=None would use the paid bu-4.0 gateway")
    if not isinstance(llm, BudgetGuard):
        raise UnsafeAgentConfig("llm must be a BudgetGuard-wrapped model (budget + ledger)")
    if browser is None:
        raise UnsafeAgentConfig("browser=None would default to a cloud browser")
    if getattr(browser, "kind", None) != "cdp" or not getattr(browser, "cdp_url", None):
        raise UnsafeAgentConfig("browser must be Browser(cdp_url=...) of the engine-owned Chromium")
    domains = getattr(browser, "domains", None)
    if not getattr(domains, "allowed", ()) or not getattr(domains, "block_ips", False):
        raise UnsafeAgentConfig("browser needs allowed_domains and block_ip_addresses=True")


def build_agent(task: str, *, llm: Any, browser: Any, **kwargs: Any) -> Any:
    """Construct ``browser_use.Agent`` only after ``assert_safe_agent_args`` passes."""
    assert_safe_agent_args(llm, browser)
    from app.observability.browser_env import prepare_browser_use_env

    prepare_browser_use_env()
    from browser_use import Agent

    return Agent(task, llm, browser=browser, **kwargs)


# --- 0.x names kept ONLY so runtime/apply.py (pipeline lane) still imports --------------------


def _legacy(name: str) -> LegacyApiRemoved:
    return LegacyApiRemoved(
        f"{name} was removed with browser-use 0.x; build the run with build_llm / build_browser / "
        "build_agent (runtime/factory.py) behind the engine contract (runtime/contract.py)."
    )


def build_browser_profile(**_: Any) -> Any:
    raise _legacy("build_browser_profile")


def build_apply_llm(*_: Any, **__: Any) -> Any:
    raise _legacy("build_apply_llm")


def build_apply_agent(*_: Any, **__: Any) -> Any:
    raise _legacy("build_apply_agent")
