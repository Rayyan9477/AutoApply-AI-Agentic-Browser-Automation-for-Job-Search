"""Runs after tests/browser/test_golden_paths.py (alphabetical): Playwright must be fully stopped.

sync_playwright().start() marks the thread's asyncio loop as running until pw.stop(); a leaked
(session-scoped) instance made every later async test error with "Runner.run() cannot be called
from a running event loop".
"""

from __future__ import annotations

import asyncio


def test_no_event_loop_is_left_marked_running_after_the_browser_module():
    assert asyncio._get_running_loop() is None
    assert asyncio.run(asyncio.sleep(0, "ok")) == "ok"
