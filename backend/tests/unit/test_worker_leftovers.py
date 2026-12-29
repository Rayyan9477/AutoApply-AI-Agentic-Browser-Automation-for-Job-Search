"""Worker-lane leftovers: board gating, agent-usage pricing/failure, worker prod validation."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis
import pytest

from app.config.settings import Settings, get_settings
from app.core.automation.runtime import usage as usage_mod
from app.core.automation.runtime.apply import run_apply
from app.core.llm.usage_tracker import llm_usage_persist_failures_total
from app.models.enums import LLMPurpose
from app.schemas.job import JobSearchRequest
from app.services import dispatch
from app.workers import search as search_mod
from app.workers import tasks
from tests.conftest import TEST_USER_ID
from tests.unit.apply_support import Seams, seed


@pytest.fixture
def boards_off(monkeypatch):
    monkeypatch.setattr(get_settings().features, "board_search", False)


async def test_search_boards_refuses_when_board_search_disabled(
    db_session, current_user, boards_off
):
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    events: list[dict] = []

    async def _capture(_r, _uid, event):
        events.append(event)

    board = MagicMock()
    board.search = AsyncMock(return_value=[])
    reg = MagicMock()
    reg.has.return_value = True
    reg.create.return_value = board
    request = JobSearchRequest(query="python", platforms=["linkedin", "indeed"]).model_dump()
    with (
        patch("app.services.job_search.platform_registry", reg),
        patch.object(search_mod, "platform_registry", reg),
        patch.object(search_mod, "publish_progress", _capture),
    ):
        await search_mod.search_boards({"redis": fake}, TEST_USER_ID, "sid-off", request)

    board.search.assert_not_awaited()
    assert [e["type"] for e in events] == ["job_search_complete"]
    payload = events[0]["payload"]
    assert payload["total"] == 0
    assert set(payload["boards"]) == {"linkedin", "indeed"}
    for b in payload["boards"].values():
        assert b["status"] == "failed" and b["error"] == "board search disabled"
    status = await dispatch.get_search_status(fake, TEST_USER_ID, "sid-off")
    assert status["status"] == "failed"


async def test_run_apply_refuses_board_target_whatever_the_board_flags_say(db_session, boards_off):
    from app.core.automation.runtime.targets import BoardApplyDisabledError

    app = await seed(db_session, url="https://www.linkedin.com/jobs/view/1", platform="linkedin")
    with Seams(db_session) as seams:
        with pytest.raises(BoardApplyDisabledError):
            await run_apply(db_session, app, redis=None)
    assert seams.requests == []


async def test_run_apply_career_site_still_runs_when_board_search_disabled(db_session, boards_off):
    app = await seed(db_session)
    with Seams(db_session) as seams:
        result = await run_apply(db_session, app, redis=None)
    assert result.outcome.outcome == "submitted_confirmed"
    assert len(seams.requests) == 1


def test_price_tokens_uses_shared_local_table_for_unknown_model():
    # Previously 0.0 (a free, budget-bypassing run); now the conservative catch-all 3/15.
    with patch("litellm.cost_per_token", side_effect=Exception("not mapped")):
        cost = usage_mod.price_tokens("totally-unknown-xyz", 1_000_000, 1_000_000, bedrock=False)
    assert cost == pytest.approx(18.0)


def test_price_tokens_uses_shared_table_for_gemma():
    with patch("litellm.cost_per_token", side_effect=Exception("not mapped")):
        cost = usage_mod.price_tokens("google.gemma-3-27b-it", 1_000_000, 1_000_000, bedrock=True)
    assert cost == pytest.approx(1.2)  # 0.40 + 0.80 from the shared table


def _agent(prompt: int, completion: int) -> MagicMock:
    entry = MagicMock()
    entry.model = "claude-sonnet-x"
    entry.usage.prompt_tokens = prompt
    entry.usage.completion_tokens = completion
    entry.usage.prompt_cache_creation_tokens = 0
    agent = MagicMock()
    agent.token_cost_service.usage_history = [entry]
    return agent


async def test_record_agent_usage_counts_and_logs_persist_exception():
    child = llm_usage_persist_failures_total.labels(kind="agent")
    before = child._value.get()
    with (
        patch.object(
            usage_mod, "persist_usage_for_user", AsyncMock(side_effect=RuntimeError("db"))
        ),
        patch.object(usage_mod, "logger") as log,
    ):
        total = await usage_mod.record_agent_usage(
            "u1", _agent(100, 50), provider="anthropic", purpose=LLMPurpose.BROWSER_AGENT
        )
    assert total >= 0  # never raises
    assert child._value.get() == before + 1
    assert log.error.call_args.args[0] == "agent_usage_persist_failed"


async def test_record_agent_usage_counts_when_persist_returns_false():
    child = llm_usage_persist_failures_total.labels(kind="agent")
    before = child._value.get()
    with patch.object(usage_mod, "persist_usage_for_user", AsyncMock(return_value=False)):
        await usage_mod.record_agent_usage("u1", _agent(10, 5), provider="anthropic")
    assert child._value.get() == before + 1


async def test_worker_startup_refuses_unsafe_production_settings(monkeypatch):
    unsafe = Settings(environment="production", auth={"secret_key": "dev-insecure-change-me"})
    monkeypatch.setattr(tasks, "get_settings", lambda: unsafe)
    with pytest.raises(RuntimeError, match="AUTH__SECRET_KEY"):
        await tasks._on_startup({})
