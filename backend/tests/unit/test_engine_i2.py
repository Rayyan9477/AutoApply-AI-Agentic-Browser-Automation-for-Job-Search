"""Lane I2: stop_event cancels the agent task; BoundIO forwards the submit_approval summary."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.core.automation.runtime.engine import BoundIO, _run_until_stop
from tests.unit._fake_engine_io import FakeEngineIO


async def _never() -> str:
    await asyncio.sleep(60)
    return "late"


def test_run_until_stop_returns_the_result_when_nothing_stops_it() -> None:
    async def quick() -> str:
        return "done"

    async def main() -> Any:
        return await _run_until_stop(quick(), asyncio.Event(), 5)

    assert asyncio.run(main()) == "done"


def test_run_until_stop_cancels_the_agent_when_stop_event_fires() -> None:
    cancelled: list[bool] = []

    async def agent() -> str:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return "late"

    async def main() -> Any:
        ev = asyncio.Event()
        asyncio.get_running_loop().call_later(0.05, ev.set)
        return await _run_until_stop(agent(), ev, 30, grace=0.05)

    assert asyncio.run(main()) is None
    assert cancelled == [True]


def test_run_until_stop_deadline_is_a_timeout_error_and_cancels() -> None:
    async def main() -> None:
        await _run_until_stop(_never(), asyncio.Event(), 0.05)

    with pytest.raises(TimeoutError):
        asyncio.run(main())


def test_run_until_stop_outer_cancel_propagates_and_cancels_the_agent() -> None:
    state: dict[str, Any] = {}

    async def agent() -> None:
        state["task"] = asyncio.current_task()
        await asyncio.sleep(60)

    async def main() -> None:
        t = asyncio.ensure_future(_run_until_stop(agent(), asyncio.Event(), 30))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        await asyncio.sleep(0)
        assert state["task"].cancelled()

    asyncio.run(main())


def test_run_until_stop_without_an_event_just_runs() -> None:
    async def quick() -> int:
        return 7

    assert asyncio.run(_run_until_stop(quick(), None, 5)) == 7


def test_bound_io_forwards_the_submit_summary() -> None:
    base = FakeEngineIO()
    bound = BoundIO(base, None, _Human(), _Watcher(), None)  # type: ignore[arg-type]
    summary = {"fields": [{"label": "Job", "value": "Eng"}], "files": [{"name": "r.pdf", "size": 3}]}

    async def main() -> None:
        await bound.request_intervention(
            kind="submit_approval", prompt="p", timeout_s=1, summary=summary
        )

    asyncio.run(main())
    assert base.requests[0]["summary"] == summary


class _Human:
    def note_intervention(self, *a: Any) -> None: ...


class _Watcher:
    def arm_approval(self) -> None: ...


def test_stop_gives_the_run_a_grace_to_return_its_own_result() -> None:
    async def agent() -> str:
        await asyncio.sleep(0.1)  # ends by itself shortly after the stop (guard refuses next call)
        return "transcript"

    async def main() -> Any:
        ev = asyncio.Event()
        asyncio.get_running_loop().call_later(0.02, ev.set)
        return await _run_until_stop(agent(), ev, 30, grace=2)

    assert asyncio.run(main()) == "transcript"


def test_outer_cancel_waits_for_the_agent_teardown() -> None:
    state: dict[str, Any] = {"torn_down": False}

    async def agent() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.1)  # browser.stop() etc.
            state["torn_down"] = True
            raise

    async def main() -> None:
        t = asyncio.ensure_future(_run_until_stop(agent(), asyncio.Event(), 30))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        assert state["torn_down"] is True

    asyncio.run(main())


def test_outer_cancel_during_post_stop_teardown_is_not_swallowed() -> None:
    async def agent() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)  # slow teardown
            raise

    async def main() -> None:
        ev = asyncio.Event()
        t = asyncio.ensure_future(_run_until_stop(agent(), ev, 30, grace=0.01))
        await asyncio.sleep(0.02)
        ev.set()
        await asyncio.sleep(0.1)  # now inside the post-grace cancel+await
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(main())


def test_outer_cancel_during_timeout_teardown_is_not_swallowed() -> None:
    async def agent() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)
            raise

    async def main() -> None:
        t = asyncio.ensure_future(_run_until_stop(agent(), asyncio.Event(), 0.05))
        await asyncio.sleep(0.15)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(main())


def test_stage_files_keeps_the_docx_extension(tmp_path: Any) -> None:
    from types import SimpleNamespace

    from app.core.automation.runtime.engine import _build_task, _stage_files

    src = tmp_path / "in"
    src.mkdir()
    (src / "Resume.docx").write_bytes(b"docx")
    (src / "Cover_Letter.docx").write_bytes(b"cl")
    req = SimpleNamespace(
        resume_path=str(src / "Resume.docx"),
        cover_letter_path=str(src / "Cover_Letter.docx"),
    )
    ws = tmp_path / "ws"
    _stage_files(req, ws)  # type: ignore[arg-type]
    # (the engine also stages ``.browser-use/agent-workspace/agent_helpers.py``: a directory)
    assert sorted(p.name for p in ws.iterdir() if p.is_file()) == [
        "Cover_Letter.docx",
        "Resume.docx",
    ]
    from app.core.automation.runtime import engine

    # the screenshot shim is installed by _stage_files itself (not only by _stage_agent_helpers)
    shim = ws / engine.AGENT_HELPERS_REL
    assert shim.read_text(encoding="utf-8") == engine.AGENT_HELPERS_SHIM
    req2 = SimpleNamespace(
        job_title="T", job_company="C", job_url="https://x.test/", answer_sheet="",
        sensitive_data={}, **req.__dict__,
    )
    task = _build_task(req2)  # type: ignore[arg-type]
    assert "Resume.docx" in task and "Resume.pdf" not in task
