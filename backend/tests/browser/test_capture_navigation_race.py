"""Regression: Page.captureScreenshot racing a cross-document navigation must not hang.

Since RenderDocument, Chrome swaps the main frame's RenderFrameHost/widget on every cross-document
navigation and silently drops a capture in flight at the commit. The REPL's ``screenshot()`` then
waits its whole 60 s (``click; wait_for_load(); screenshot()`` after a submit). ``chrome.build_args``
disables the feature; this test fails loudly if a Chrome upgrade stops honouring that switch.
Real Chrome + the offline bed, $0.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path

import pytest

from app.core.automation.runtime.cdp import CdpConnection
from app.core.automation.runtime.chrome import launch_chrome
from tests.browser_bed.fixtures import start_bed
from tests.browser_bed.persona import Persona
from tests.unit.engine_support import make_req, requires_chrome

pytestmark = [pytest.mark.browser, requires_chrome]

# Delay (ms) between arming the trigger and the navigation: lands the commit inside the capture.
DELAYS = (0, 5, 10, 20, 30, 15, 0, 10)
CAPTURE_DEADLINE_S = 5.0


async def _race(tmp: Path) -> list[tuple[int, float | None]]:
    bed = start_bed(tmp / "ledger.jsonl")
    chrome = daemon = None
    try:
        persona = Persona.create(tmp / "persona")
        run_id = bed.new_run_id()
        bed.set_active_run(run_id)
        req = make_req(bed, persona, run_id, tmp, headless=True)
        chrome = await launch_chrome(req, tmp)
        daemon = CdpConnection(chrome.ws_url, lambda *_: None)
        await daemon.connect()
        targets = (await daemon.send("Target.getTargets"))["targetInfos"]
        tid = next(t["targetId"] for t in targets if t["type"] == "page")
        sid = (await daemon.send("Target.attachToTarget", {"targetId": tid, "flatten": True}))[
            "sessionId"
        ]
        for domain in ("Page", "DOM", "Runtime", "Network"):
            await daemon.send(f"{domain}.enable", session_id=sid)
        base = bed.url("apply.gh-single.test", "/jobs/42", run_id)
        out: list[tuple[int, float | None]] = []
        for n, delay in enumerate(DELAYS, start=1):
            await daemon.send("Page.navigate", {"url": base}, session_id=sid)
            for _ in range(100):
                r = await daemon.send(
                    "Runtime.evaluate",
                    {"expression": "document.readyState+'|'+location.search", "returnByValue": True},
                    session_id=sid,
                )
                v = str(r["result"].get("value", ""))
                if v.startswith("complete") and "n=" not in v:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.3)
            go = f"fetch('/jobs/42?ping=1').then(()=>location.assign('/jobs/42?n={n}&tb_run={run_id}'))"
            await daemon.send(
                "Runtime.evaluate",
                {"expression": f"setTimeout(()=>{{{go}}},{delay});0"},
                session_id=sid,
            )
            # exactly what the REPL's capture() sends for a visible tab
            await daemon.send(
                "Runtime.evaluate",
                {"expression": "document.visibilityState", "returnByValue": True},
                session_id=sid,
            )
            t0 = time.monotonic()
            try:
                await daemon.send(
                    "Page.captureScreenshot",
                    {"format": "jpeg", "quality": 70},
                    session_id=sid,
                    timeout=CAPTURE_DEADLINE_S,
                )
                out.append((delay, time.monotonic() - t0))
            except Exception:  # noqa: BLE001  (timeout == the dropped reply)
                out.append((delay, None))
        return out
    finally:
        if daemon:
            await daemon.close()
        if chrome:
            chrome.kill()
        bed.stop()


def test_capture_racing_a_cross_document_commit_is_answered() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="aa-race-"))
    results = asyncio.run(_race(tmp))
    hung = [d for d, t in results if t is None]
    assert not hung, f"captureScreenshot dropped at navigation commit, delays {hung} ms: {results}"
