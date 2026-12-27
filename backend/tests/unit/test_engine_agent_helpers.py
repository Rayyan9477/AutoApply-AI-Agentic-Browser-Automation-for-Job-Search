"""The engine's ``agent_helpers.py`` shim (screenshot retry) and where it is staged.

browser-use 1.0.11 execs ``<BH_AGENT_WORKSPACE>/agent_helpers.py`` from
``browser_harness.helpers`` at import and copies its public names over the helpers' globals.
These tests exec the shim text against a fake ``browser_harness.helpers`` so the dropped-reply
(timeout) branch is deterministic; the real-Chrome twin is in tests/browser.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

from app.core.automation.runtime import engine


def _load_shim(monkeypatch: pytest.MonkeyPatch, cdp: Any) -> Any:
    fake = types.ModuleType("browser_harness.helpers")
    fake.cdp = cdp  # type: ignore[attr-defined]
    fake.SCREENSHOT_IPC_RESPONSE_TIMEOUT_SECONDS = 60.0  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "browser_harness.helpers", fake)
    ns: dict[str, Any] = {"__name__": "browser_harness_agent_helpers"}
    exec(compile(engine.AGENT_HELPERS_SHIM, "agent_helpers.py", "exec"), ns)
    return ns


def test_a_dropped_capture_is_retried_with_the_original_timeout(monkeypatch) -> None:
    calls: list[tuple[str, float | None]] = []

    def raw(method: str, session_id: Any = None, _response_timeout: Any = None, **params: Any) -> Any:
        calls.append((method, _response_timeout))
        if len(calls) == 1:
            raise TimeoutError("Page.captureScreenshot timed out")
        return {"data": "x"}

    cdp = _load_shim(monkeypatch, raw)["cdp"]
    assert cdp("Page.captureScreenshot", None, _response_timeout=60.0, format="jpeg") == {"data": "x"}
    assert calls == [
        ("Page.captureScreenshot", engine.SCREENSHOT_FIRST_TRY_S),
        ("Page.captureScreenshot", 60.0),
    ]


def test_the_default_timeout_is_the_helpers_screenshot_timeout(monkeypatch) -> None:
    seen: list[Any] = []

    def raw(method: str, session_id: Any = None, _response_timeout: Any = None, **params: Any) -> Any:
        seen.append(_response_timeout)
        if len(seen) == 1:
            raise RuntimeError("{'code': -32000, 'message': 'Unable to capture screenshot'}")
        return {}

    cdp = _load_shim(monkeypatch, raw)["cdp"]
    cdp("Page.captureScreenshot")
    assert seen == [engine.SCREENSHOT_FIRST_TRY_S, 60.0]


def test_a_second_failure_and_unrelated_errors_propagate(monkeypatch) -> None:
    def always_times_out(*a: Any, **kw: Any) -> Any:
        raise TimeoutError("again")

    with pytest.raises(TimeoutError):
        _load_shim(monkeypatch, always_times_out)["cdp"]("Page.captureScreenshot")

    def other_error(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("Target closed")

    with pytest.raises(RuntimeError, match="Target closed"):
        _load_shim(monkeypatch, other_error)["cdp"]("Page.captureScreenshot")


def test_other_methods_and_short_timeouts_pass_straight_through(monkeypatch) -> None:
    calls: list[tuple[str, Any]] = []

    def raw(method: str, session_id: Any = None, _response_timeout: Any = None, **params: Any) -> Any:
        calls.append((method, _response_timeout))
        raise TimeoutError(method)

    cdp = _load_shim(monkeypatch, raw)["cdp"]
    with pytest.raises(TimeoutError):
        cdp("Runtime.evaluate", None, _response_timeout=20.0, expression="1")
    with pytest.raises(TimeoutError):  # a dialog probe (2 s): one try only, no retry
        cdp("Page.captureScreenshot", None, _response_timeout=2.0)
    assert calls == [("Runtime.evaluate", 20.0), ("Page.captureScreenshot", 2.0)]


def test_shim_is_staged_where_browser_harness_reads_it(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    engine._stage_agent_helpers(ws)
    shim = ws / ".browser-use" / "agent-workspace" / "agent_helpers.py"
    assert shim.read_text(encoding="utf-8") == engine.AGENT_HELPERS_SHIM
    compile(shim.read_text(encoding="utf-8"), str(shim), "exec")


def test_the_hook_point_is_real_in_the_installed_browser_use() -> None:
    """The shim relies on 1.0.x internals: fail loudly when an upgrade moves them."""
    import importlib.util

    def source(name: str) -> str:  # read, never import: browser_harness.helpers loads .env files
        spec = importlib.util.find_spec(name)
        assert spec is not None and spec.origin
        return Path(spec.origin).read_text(encoding="utf-8")

    helpers = source("browser_harness.helpers")
    assert 'AGENT_WORKSPACE / "agent_helpers.py"' in helpers
    assert "SCREENSHOT_IPC_RESPONSE_TIMEOUT_SECONDS" in helpers
    assert "BH_AGENT_WORKSPACE" in source("browser_harness.paths")
    assert "BH_AGENT_WORKSPACE" in source("browser_use.repl.session")
    assert "agent-workspace" in source("browser_use.repl.session")
