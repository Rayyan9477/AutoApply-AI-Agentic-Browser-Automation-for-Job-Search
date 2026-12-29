"""WorkerIO: throttled progress, durable submit marker, the intervention rendezvous."""

import asyncio
import base64
import json
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest

from app.core.automation import intervention as iv
from app.core.automation.runtime.contract import CostEntry
from app.core.automation.runtime.worker_io import WorkerIO
from tests.conftest import TEST_USER_ID

APP = "app-1"


@pytest.fixture
def events(monkeypatch) -> list[dict]:
    seen: list[dict] = []

    async def capture(_redis, _uid, event):
        seen.append(event)

    monkeypatch.setattr("app.api.websocket.bus.publish_progress", capture)
    return seen


@pytest.fixture
def redis():
    return fakeredis.aioredis.FakeRedis()


def _io(redis, **kw) -> WorkerIO:
    return WorkerIO(redis=redis, user_id=TEST_USER_ID, application_id=APP, platform="exa", **kw)


def _types(events):
    return [e["type"] for e in events]


class TestProgress:
    async def test_steps_are_throttled_but_tracked(self, redis, events):
        io = _io(redis)
        for n in range(1, 6):
            await io.emit_step(n, f"click {n}")
        assert io.step == 5
        assert _types(events) == ["application_progress"]  # one inside the 1 s window
        assert events[0]["payload"]["detail"] == "step 1: click 1"

    async def test_cost_updates_the_running_total(self, redis, events):
        io = _io(redis)
        await io.emit_cost(CostEntry("m", 1, 1, 0, 0, 0.1), 0.1)
        await io.emit_cost(CostEntry("m", 1, 1, 0, 0, 0.1), 0.2)
        assert io.spent_usd == pytest.approx(0.2)
        assert events[0]["payload"]["cost_usd"] == pytest.approx(0.1)

    async def test_no_redis_is_a_noop(self, events):
        io = _io(None)
        await io.emit_step(1, "x")
        assert events == []


class TestSubmitMarker:
    async def test_marker_is_set_and_sink_called_before_returning(self):
        sink = AsyncMock()
        io = _io(None, on_submit_attempt=sink)
        await io.emit_submit_attempt(url="https://a.example/x", method="POST", step=4)
        assert io.submission_attempted is True
        sink.assert_awaited_once_with("https://a.example/x", "POST", 4)

    async def test_failing_sink_still_leaves_the_flag_set(self):
        io = _io(None, on_submit_attempt=AsyncMock(side_effect=OSError("db down")))
        with pytest.raises(OSError):
            await io.emit_submit_attempt(url="https://a.example/x", method="POST", step=1)
        assert io.submission_attempted is True


class TestEngineCdpIsNotTheParentsJob:
    async def test_cdp_methods_are_left_to_the_engine(self, redis):
        io = _io(redis)
        with pytest.raises(NotImplementedError):
            await io.freeze()
        with pytest.raises(NotImplementedError):
            await io.arm_submit_guard()  # the parent cannot arm the engine's lock: fails closed
        with pytest.raises(NotImplementedError):
            await io.screenshot_png()
        with pytest.raises(NotImplementedError):
            io.current_host()
        with pytest.raises(NotImplementedError):
            await io.password_fields_match("h")


async def _answer_when_pending(redis, action, answer=None):
    for _ in range(100):
        pending = await iv.list_pending(redis, TEST_USER_ID)
        if pending:
            ok = await iv.post_answer(redis, TEST_USER_ID, pending[0]["request_id"], action, answer)
            return pending[0], ok
        await asyncio.sleep(0.02)
    raise AssertionError("no pending request appeared")


class TestIntervention:
    async def test_answer_round_trip(self, redis, events):
        io = _io(redis)
        task = asyncio.create_task(
            io.request_intervention(
                kind="2fa", prompt="Enter the code\x00", timeout_s=10, host="Jobs.Acme.com"
            )
        )
        entry, ok = await _answer_when_pending(redis, "answer", " 123456 ")
        answer = await task
        assert ok and answer.status == "answered" and answer.text == "123456"
        assert entry["kind"] == "2fa" and entry["host"] == "jobs.acme.com"
        assert "\x00" not in entry["prompt"]
        assert _types(events) == ["intervention_required", "intervention_resolved"]
        assert events[1]["payload"]["result"] == "answered"
        assert await iv.list_pending(redis, TEST_USER_ID) == []  # settled

    async def test_approve_and_reject_map_to_decisions(self, redis, events):
        for action, approved, result in (
            ("approve", True, "approved"),
            ("reject", False, "rejected"),
        ):
            events.clear()
            io = _io(redis)
            task = asyncio.create_task(
                io.request_intervention(kind="submit_approval", prompt="Submit?", timeout_s=10)
            )
            await _answer_when_pending(redis, action)
            answer = await task
            assert answer.status == "answered" and answer.approved is approved
            assert events[-1]["payload"]["result"] == result

    async def test_dismiss(self, redis, events):
        io = _io(redis)
        task = asyncio.create_task(
            io.request_intervention(kind="captcha", prompt="p", timeout_s=10)
        )
        await _answer_when_pending(redis, "dismiss")
        assert (await task).status == "dismissed"

    async def test_timeout_expires_and_cleans_up(self, redis, events):
        io = _io(redis)
        answer = await io.request_intervention(kind="question", prompt="q", timeout_s=1)
        assert answer.status == "timed_out"
        assert events[-1]["payload"]["result"] == "expired"
        assert await iv.list_pending(redis, TEST_USER_ID) == []

    async def test_cancel_still_settles(self, redis, events):
        io = _io(redis)
        task = asyncio.create_task(
            io.request_intervention(kind="captcha", prompt="p", timeout_s=30)
        )
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await iv.list_pending(redis, TEST_USER_ID) == []
        assert events[-1]["type"] == "intervention_resolved"

    async def test_second_answer_loses_the_claim(self, redis, events):
        io = _io(redis)
        task = asyncio.create_task(
            io.request_intervention(kind="question", prompt="q", timeout_s=10)
        )
        entry, first = await _answer_when_pending(redis, "answer", "a")
        second = await iv.post_answer(redis, TEST_USER_ID, entry["request_id"], "answer", "b")
        assert first is True and second is False
        assert (await task).text == "a"

    async def test_screenshot_is_stored_signed_and_deleted_after(self, redis, events):
        storage = MagicMock()
        storage.put = AsyncMock()
        storage.delete = AsyncMock()
        storage.url_for = AsyncMock(return_value="/signed/shot")
        io = _io(redis, storage=storage)
        png = base64.b64encode(b"\x89PNG....").decode()
        task = asyncio.create_task(
            io.request_intervention(kind="captcha", prompt="p", timeout_s=10, screenshot_b64=png)
        )
        entry, _ = await _answer_when_pending(redis, "dismiss")
        await task
        key = entry["screenshot_key"]
        assert key.startswith(f"users/{TEST_USER_ID}/screenshots/{APP}/")
        assert events[0]["payload"]["screenshot_url"] == "/signed/shot"
        assert "screenshot_key" not in events[0]["payload"]  # storage keys never go to the client
        storage.delete.assert_awaited_once_with(key)

    async def test_bad_screenshot_is_ignored(self, redis, events):
        io = _io(redis, storage=MagicMock(put=AsyncMock()))
        task = asyncio.create_task(
            io.request_intervention(kind="captcha", prompt="p", timeout_s=10, screenshot_b64="!!")
        )
        entry, _ = await _answer_when_pending(redis, "dismiss")
        await task
        assert entry["screenshot_key"] is None

    async def test_no_redis_times_out_immediately(self):
        answer = await _io(None).request_intervention(kind="captcha", prompt="p", timeout_s=5)
        assert answer.status == "timed_out"

    async def test_site_account_kind_is_shown_as_account_verification(self, redis, events):
        io = _io(redis)
        task = asyncio.create_task(
            io.request_intervention(kind="site_account", prompt="p", timeout_s=5)
        )
        entry, _ = await _answer_when_pending(redis, "approve")
        await task
        assert entry["kind"] == "account_verification"
        assert json.loads(json.dumps(entry))["application_id"] == APP
