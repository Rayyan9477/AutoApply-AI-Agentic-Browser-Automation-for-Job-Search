"""D7 additions to the engine's ``agent_helpers.py`` shim: ``click_at_xy`` refuses a point outside
the visible viewport (a click below the fold lands on whatever is there, not on the element) and
``wait_for_load`` ends with a bounded network-idle settle (an XHR wizard step never changes
``document.readyState``). Both bind to the library's own helpers with ``getattr``: a helper that
moved leaves the library's version in place instead of breaking the helpers import."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from app.core.automation.runtime import engine

VIEWPORT = {"cssVisualViewport": {"clientWidth": 1280.0, "clientHeight": 720.0}}


def _load(
    monkeypatch: pytest.MonkeyPatch, **helpers: Any
) -> tuple[dict[str, Any], types.ModuleType]:
    fake = types.ModuleType("browser_harness.helpers")
    fake.cdp = helpers.pop("cdp", lambda method, session_id=None, _response_timeout=None, **p: {})  # type: ignore[attr-defined]
    fake.SCREENSHOT_IPC_RESPONSE_TIMEOUT_SECONDS = 60.0  # type: ignore[attr-defined]
    for name, value in helpers.items():
        setattr(fake, name, value)
    monkeypatch.setitem(sys.modules, "browser_harness.helpers", fake)
    ns: dict[str, Any] = {"__name__": "browser_harness_agent_helpers"}
    exec(compile(engine.AGENT_HELPERS_SHIM, "agent_helpers.py", "exec"), ns)
    return ns, fake


def _metrics(calls: list[Any], metrics: Any = VIEWPORT) -> Any:
    def raw(
        method: str, session_id: Any = None, _response_timeout: Any = None, **params: Any
    ) -> Any:
        calls.append(("cdp", method))
        if isinstance(metrics, Exception):
            raise metrics
        return metrics if method == "Page.getLayoutMetrics" else {}

    return raw


# ---- click_at_xy ------------------------------------------------------------------------------
def test_a_click_inside_the_viewport_goes_straight_to_the_library(monkeypatch) -> None:
    calls: list[Any] = []
    ns, _ = _load(
        monkeypatch,
        cdp=_metrics(calls),
        click_at_xy=lambda x, y, button="left", clicks=1: calls.append(
            ("click", x, y, button, clicks)
        ),
    )
    ns["click_at_xy"](100, 200)
    ns["click_at_xy"](1279.5, 719.5, button="right", clicks=2)
    assert [c for c in calls if c[0] == "click"] == [
        ("click", 100, 200, "left", 1),
        ("click", 1279.5, 719.5, "right", 2),
    ]


@pytest.mark.parametrize("xy", [(100, 900), (100, 720), (1300, 100), (-1, 50), (50, -0.5)])
def test_a_click_outside_the_viewport_is_refused_before_anything_is_clicked(
    monkeypatch, xy
) -> None:
    calls: list[Any] = []
    ns, _ = _load(
        monkeypatch, cdp=_metrics(calls), click_at_xy=lambda *a, **k: calls.append(("click", *a))
    )
    with pytest.raises(ValueError, match=r"outside the visible viewport \(1280x720\).*scroll"):
        ns["click_at_xy"](*xy)
    assert not [c for c in calls if c[0] == "click"]


def test_the_viewport_comes_from_cdp_not_from_page_script_values(monkeypatch) -> None:
    calls: list[Any] = []
    ns, _ = _load(monkeypatch, cdp=_metrics(calls), click_at_xy=lambda *a, **k: None)
    ns["click_at_xy"](1, 1)
    assert ("cdp", "Page.getLayoutMetrics") in calls  # never js('[innerWidth, innerHeight]')


def test_a_layout_viewport_is_used_when_there_is_no_visual_one(monkeypatch) -> None:
    metrics = {"cssLayoutViewport": {"clientWidth": 800, "clientHeight": 600}}
    ns, _ = _load(monkeypatch, cdp=_metrics([], metrics), click_at_xy=lambda *a, **k: None)
    ns["click_at_xy"](799, 599)
    with pytest.raises(ValueError, match="800x600"):
        ns["click_at_xy"](801, 10)


@pytest.mark.parametrize(
    "metrics",
    [RuntimeError("no session"), {}, {"cssVisualViewport": {}}, {"cssVisualViewport": "x"}],
)
def test_a_metrics_failure_never_blocks_a_click(monkeypatch, metrics) -> None:
    calls: list[Any] = []
    ns, _ = _load(
        monkeypatch, cdp=_metrics([], metrics), click_at_xy=lambda *a, **k: calls.append(a)
    )
    ns["click_at_xy"](5000, 5000)
    assert calls == [(5000, 5000)]


def test_no_library_click_helper_means_no_wrapper(monkeypatch) -> None:
    ns, _ = _load(monkeypatch)
    assert "click_at_xy" not in ns  # nothing to wrap: the library's own name stays untouched


# ---- wait_for_load ----------------------------------------------------------------------------
def test_wait_for_load_settles_the_network_after_the_ready_state(monkeypatch) -> None:
    calls: list[Any] = []
    ns, fake = _load(
        monkeypatch, wait_for_load=lambda timeout=15.0: calls.append(("ready", timeout)) or True
    )
    fake.wait_for_network_idle = (
        lambda timeout=10.0, idle_ms=500: calls.append(("idle", timeout, idle_ms)) or True
    )  # type: ignore[attr-defined]
    assert ns["wait_for_load"]() is True
    assert calls == [("ready", 15.0), ("idle", engine.SETTLE_S, 500)]
    assert engine.SETTLE_S == 5.0


def test_the_settle_never_exceeds_the_callers_timeout(monkeypatch) -> None:
    calls: list[Any] = []
    ns, fake = _load(monkeypatch, wait_for_load=lambda timeout=15.0: True)
    fake.wait_for_network_idle = lambda timeout=10.0, idle_ms=500: calls.append(timeout) or True  # type: ignore[attr-defined]
    ns["wait_for_load"](2.0)
    assert calls == [2.0]


def test_a_failing_settle_still_returns_the_ready_state_result(monkeypatch) -> None:
    ns, fake = _load(monkeypatch, wait_for_load=lambda timeout=15.0: True)

    def boom(timeout: float = 10.0, idle_ms: int = 500) -> Any:
        raise RuntimeError("idle probe failed")

    fake.wait_for_network_idle = boom  # type: ignore[attr-defined]
    assert ns["wait_for_load"]() is True


def test_wait_for_load_without_an_idle_helper_is_the_plain_ready_wait(monkeypatch) -> None:
    ns, _ = _load(monkeypatch, wait_for_load=lambda timeout=15.0: "ready")
    assert ns["wait_for_load"]() == "ready"


def test_no_library_wait_for_load_means_no_wrapper(monkeypatch) -> None:
    ns, _ = _load(monkeypatch)
    assert "wait_for_load" not in ns


def test_the_hooks_d7_relies_on_exist_in_the_installed_browser_use() -> None:
    import importlib.util
    from pathlib import Path

    def source(name: str) -> str:  # read, never import: browser_harness.helpers loads .env files
        spec = importlib.util.find_spec(name)
        assert spec is not None and spec.origin
        return Path(spec.origin).read_text(encoding="utf-8")

    helpers = source("browser_harness.helpers")
    assert "def click_at_xy(" in helpers and "def wait_for_load(" in helpers
    assert "def wait_for_network_idle(" in helpers
    assert "helpers.wait_for_network_idle = wait_for_network_idle" in source(
        "browser_use.repl.worker"
    )
