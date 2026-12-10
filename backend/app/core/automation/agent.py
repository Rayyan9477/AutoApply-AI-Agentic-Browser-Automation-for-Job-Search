"""Browser automation agent wrapping browser-use 1.x (board search / detail scraping / login).

Board search is OFF in v1 (``FEATURES__BOARD_SEARCH``); this is a minimal port so the module
imports and runs on browser-use 1.x when the flag is on. It launches its own local Chromium
(``Browser("chromium", ...)``), reasons with a ``BudgetGuard``-wrapped Bedrock Converse model
(never the library default gateway) and records spend from the guard's ledger. The live apply
path does NOT use this class: it goes through the engine contract in ``runtime/``.
"""

from __future__ import annotations

import shutil
import tempfile
from typing import Any

import structlog
from pydantic import BaseModel

from app.config.settings import Environment, get_settings
from app.core.automation.runtime.factory import build_guarded_bedrock
from app.core.automation.runtime.usage import record_agent_usage
from app.core.exceptions import BrowserError, LLMBudgetExceededError
from app.core.llm.budget import assert_within_budget
from app.observability.browser_env import prepare_browser_use_env

logger = structlog.get_logger(__name__)


def _default_llm() -> Any:
    """``BudgetGuard(BedrockConverseModel)`` for ``settings.llm.default_model``.

    browser-use 1.x reasons through pydantic-ai, so only ``bedrock/<model-id>`` defaults are
    supported; anything else fails here, before a browser is launched.
    """
    cfg = get_settings()
    model = cfg.llm.default_model
    if not model.startswith("bedrock/"):
        raise BrowserError(
            f"Board search needs a bedrock/ default model on browser-use 1.x (got '{model}')."
        )
    return build_guarded_bedrock(
        model.split("/", 1)[1],
        region=cfg.llm.bedrock_region,
        cap_usd=cfg.browser.run_budget_usd,
        reserve_usd=cfg.browser.budget_reserve_usd,
        reasoning_off=cfg.browser.reasoning == "off",
    )


def _last_error(history: Any) -> str | None:
    """The error that ended a browser-use run (1.x ``errors()`` is ``[error]`` or ``[]``)."""
    errors = getattr(history, "errors", None)
    if not callable(errors):
        return None
    for error in reversed(errors() or []):
        if error:
            return str(error)
    return None


class BrowserAgent:
    """Wraps the browser-use 1.x ``Agent`` for AI-driven browser navigation.

    Args:
        task: Natural language description of what the agent should do.
        llm: pydantic-ai model for the agent (normally a ``BudgetGuard``). Defaults to the
            Bedrock model of ``settings.llm.default_model``.
        sensitive_data: Credentials dict passed to browser-use
            (e.g. ``{"x_username": "...", "x_password": "..."}``).
        output_model: Pydantic model the agent's final answer must conform to.
        user_id: Owner of the run. When set, the monthly LLM budget is checked before a browser
            is launched and the run's spend is recorded against it.
        allowed_domains: browser-use domain allowlist for the session. Required in production
            (fail closed): without it the agent could be steered to arbitrary hosts.
    """

    def __init__(
        self,
        task: str,
        llm: Any | None = None,
        sensitive_data: dict[str, str] | None = None,
        output_model: type[BaseModel] | None = None,
        user_id: str | None = None,
        allowed_domains: list[str] | None = None,
    ) -> None:
        app_settings = get_settings()
        if app_settings.environment == Environment.PRODUCTION and not allowed_domains:
            raise BrowserError("allowed_domains required")
        self._settings = app_settings.browser
        self._allowed_domains = list(allowed_domains) if allowed_domains else None
        self._task = task
        self._llm = llm
        self._sensitive_data = sensitive_data or {}
        self._output_model = output_model
        self._user_id = user_id
        self._agent: Any | None = None
        self._browser: Any | None = None

    async def run(self) -> str | None:
        """Execute the browser task and return the agent's final result text.

        Returns:
            ``result.final_result()``: the agent's final answer (JSON text when the task asks
            for JSON, or the serialized ``output_model``), or ``None`` if it produced none.

        Raises:
            BrowserError: browser-use is unavailable, the run raised (browser/CDP, network,
                LLM auth), or the agent stopped with an error and no result.
        """
        try:
            prepare_browser_use_env()  # telemetry off + no .env loading, before the first import
            from browser_use import Agent, Browser
        except ImportError as exc:
            raise BrowserError(f"browser-use is unavailable: {exc}") from exc

        if self._user_id:
            await assert_within_budget(self._user_id)  # before any browser is launched

        llm: Any = None
        # 1.x keeps its default (temp) workspace after the run; give it a private one we delete.
        workspace = tempfile.mkdtemp(prefix="aa-board-")
        try:
            llm = self._llm or _default_llm()
            self._browser = Browser(
                "chromium",
                headless=self._settings.headless,
                allowed_domains=self._allowed_domains,
                block_ip_addresses=True,
            )
            options = agent_options_for_search(self._settings)
            options["workspace"] = workspace
            if self._output_model is not None:
                options["output_model_schema"] = self._output_model
            else:
                options.pop("output_model_schema", None)
            if self._sensitive_data:
                options["sensitive_data"] = self._sensitive_data
            self._agent = Agent(self._task, llm, browser=self._browser, **options)
            try:
                history = await self._agent.run(
                    max_steps=self._settings.max_steps, timeout=self._settings.run_timeout_s
                )
            finally:
                if self._user_id:
                    await record_agent_usage(
                        self._user_id,
                        self._agent,
                        provider="bedrock",
                        ledger=getattr(llm, "ledger", None),
                    )
                # Agent.run stops the browser it started on every exit path.
                self._browser = None
        except Exception as exc:
            logger.error("browser_agent.failed", task=self._task[:80], error=str(exc))
            if isinstance(exc, BrowserError | LLMBudgetExceededError):
                raise
            raise BrowserError(str(exc) or type(exc).__name__) from exc
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

        result = history.final_result()
        if result is None:
            error = _last_error(history)
            if error:
                logger.warning("browser_agent.no_result", task=self._task[:80], error=error)
                raise BrowserError(error)
        logger.info("browser_agent.completed", task=self._task[:80], has_result=result is not None)
        return result

    async def close(self) -> None:
        """Release a browser that was built but never run (a completed run already stopped it)."""
        browser, self._browser, self._agent = self._browser, None, None
        if browser is None:
            return
        try:
            await browser.stop()
        except Exception as exc:
            logger.warning("browser_agent.close_error", error=str(exc))

    async def __aenter__(self) -> BrowserAgent:
        """Support async context manager usage."""
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        """Close browser on context exit."""
        await self.close()


def agent_options_for_search(browser_settings: Any) -> dict[str, Any]:
    """``Agent(...)`` kwargs for board search: no judge, low reasoning, compacted context."""
    reasoning = browser_settings.reasoning
    return {
        "reasoning": None if reasoning == "off" else reasoning,
        "mode": "default",
        "max_context_chars": browser_settings.max_context_chars,
        "highlight_actions": False,
        "judge": False,
    }
