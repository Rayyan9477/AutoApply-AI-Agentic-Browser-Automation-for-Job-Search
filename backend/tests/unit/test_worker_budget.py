"""Task A3: budget enforcement in run_apply, BrowserAgent, the worker and the review job."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.core.automation import agent as agent_mod
from app.core.automation.runtime import apply as apply_mod
from app.core.automation.runtime import usage as usage_mod
from app.core.exceptions import BrowserError, LLMBudgetExceededError
from app.models.application import Application
from app.models.enums import ApplicationStatus, LLMPurpose
from app.models.llm_usage import LLMUsage
from app.workers import review as review_mod
from app.workers import tasks
from tests.conftest import TEST_USER_ID
from tests.unit.apply_support import Seams, SessionCM, seed

CTX = {"job_try": 1, "redis": None}


def _over_budget() -> AsyncMock:
    return AsyncMock(side_effect=LLMBudgetExceededError(spent_usd=5.5, limit_usd=5.0))


def _fake_usage_agent(*entries: tuple[str, int, int]) -> MagicMock:
    agent = MagicMock()
    agent.token_cost_service.usage_history = [
        SimpleNamespace(
            model=m,
            usage=SimpleNamespace(prompt_tokens=p, completion_tokens=c, total_tokens=p + c),
        )
        for m, p, c in entries
    ]
    return agent


class TestRunApplyBudget:
    async def test_run_apply_refuses_before_engine(self, db_session):
        app = await seed(db_session)
        with Seams(db_session) as seams:
            with patch.object(apply_mod, "assert_within_budget", new=_over_budget()):
                with pytest.raises(LLMBudgetExceededError):
                    await apply_mod.run_apply(db_session, app, redis=None)
        assert seams.requests == []

    async def test_usage_recorded_on_success_and_on_crash(self, db_session):
        app = await seed(db_session)

        async def crash(req, io):
            io.spent_usd = 0.4
            raise RuntimeError("cdp crashed")

        async def rows() -> list[LLMUsage]:
            return list((await db_session.execute(select(LLMUsage))).scalars().all())

        with patch("app.db.session.async_session_factory", lambda: SessionCM(db_session)):
            with Seams(db_session, record_usage=True):
                await apply_mod.run_apply(db_session, app, redis=None)
            first = await rows()
            assert len(first) == 1
            assert first[0].purpose == LLMPurpose.BROWSER_AGENT and first[0].trace_id == app.id
            assert first[0].prompt_tokens == 1000

            with Seams(db_session, engine=crash, record_usage=True):
                await apply_mod.run_apply(db_session, app, redis=None)
        both = await rows()
        assert len(both) == 2
        assert sum(r.cost_usd for r in both) == pytest.approx(0.25 + 0.4)


class TestRecordAgentUsage:
    def test_summarize_groups_by_model(self):
        agent = _fake_usage_agent(("m-a", 10, 5), ("m-a", 20, 5), ("m-b", 1, 1))
        got = {u.model: u for u in usage_mod.summarize_agent_usage(agent)}
        assert (got["m-a"].prompt_tokens, got["m-a"].completion_tokens, got["m-a"].calls) == (
            30,
            10,
            2,
        )
        assert got["m-b"].calls == 1

    def test_summarize_tolerates_missing_service(self):
        assert usage_mod.summarize_agent_usage(object()) == []

    async def test_record_persists_one_row_per_model(self, db_session):
        agent = _fake_usage_agent(
            ("us.anthropic.claude-sonnet-4-6", 1000, 500),
            ("us.anthropic.claude-sonnet-4-6", 1000, 500),
        )
        with patch("app.db.session.async_session_factory", lambda: SessionCM(db_session)):
            total = await usage_mod.record_agent_usage(
                TEST_USER_ID, agent, provider="bedrock", trace_id="app-1"
            )
        rows = (await db_session.execute(select(LLMUsage))).scalars().all()
        assert len(rows) == 1
        assert rows[0].purpose == LLMPurpose.BROWSER_AGENT
        assert rows[0].prompt_tokens == 2000 and rows[0].trace_id == "app-1"
        assert rows[0].cost_usd == pytest.approx(total) and total > 0


class TestBrowserAgentBudget:
    async def test_browser_agent_budget_check_before_session(self):
        agent = agent_mod.BrowserAgent(task="t", llm=MagicMock(), user_id=TEST_USER_ID)
        session_cls = MagicMock()
        with (
            patch.object(agent_mod, "assert_within_budget", new=_over_budget()),
            patch("browser_use.Browser", session_cls),
        ):
            with pytest.raises(LLMBudgetExceededError):  # not wrapped in BrowserError
                await agent.run()
        session_cls.assert_not_called()

    async def test_no_user_id_is_never_checked(self):
        agent = agent_mod.BrowserAgent(task="t", llm=MagicMock())
        check = AsyncMock()
        with (
            patch.object(agent_mod, "assert_within_budget", new=check),
            patch("browser_use.Browser", side_effect=RuntimeError("stop here")),
        ):
            with pytest.raises(BrowserError):
                await agent.run()
        check.assert_not_awaited()

    async def test_search_agent_usage_recorded(self):
        agent = agent_mod.BrowserAgent(task="t", llm=MagicMock(), user_id=TEST_USER_ID)
        inner = MagicMock()
        inner.run = AsyncMock(return_value=SimpleNamespace(final_result=lambda: "[]"))
        recorded = AsyncMock(return_value=0.0)
        with (
            patch.object(agent_mod, "record_agent_usage", new=recorded),
            patch("browser_use.Browser", MagicMock()),
            patch("browser_use.Agent", MagicMock(return_value=inner)),
        ):
            await agent.run()
        recorded.assert_awaited_once()


class TestWorkerBudget:
    async def test_worker_marks_failed_on_budget(self, db_session, sample_job_data):
        from tests.unit.test_apply_worker import _seed_app as seed_queued

        app = await seed_queued(db_session, sample_job_data)
        with (
            patch("app.core.automation.runtime.apply.run_apply", new=_over_budget()),
            patch.object(tasks, "get_settings") as gs,
        ):
            gs.return_value.browser.live_apply = True
            await tasks._apply(db_session, CTX, app.id)  # no Retry raised
        await db_session.refresh(app)
        assert app.status == ApplicationStatus.FAILED
        assert (app.notes or "").startswith("LLM budget reached")

    async def test_submit_reraises_budget_untouched(self, db_session):
        app = Application(user_id=TEST_USER_ID, job_id="j", status="applying")
        with (
            patch.object(tasks, "get_settings") as gs,
            patch("app.core.automation.runtime.apply.run_apply", new=_over_budget()),
        ):
            gs.return_value.browser.live_apply = True
            with pytest.raises(LLMBudgetExceededError):
                await tasks._submit_application(db_session, app)

    def test_budget_error_is_not_transient(self):
        assert tasks._is_transient(LLMBudgetExceededError(5.5, 5.0)) is False

    async def test_review_skipped_on_budget(self):
        traj = SimpleNamespace(id="r1", user_id=TEST_USER_ID, skills_used=[])
        db = MagicMock()
        db.get = AsyncMock(return_value=traj)
        review = AsyncMock()
        with (
            patch.object(review_mod, "async_session_factory", lambda: SessionCM(db)),
            patch.object(
                review_mod, "build_llm_client_for_user", new=AsyncMock(return_value=MagicMock())
            ),
            patch.object(review_mod, "review_run", new=review),
            patch.object(review_mod, "assert_within_budget", new=_over_budget()),
        ):
            await review_mod.review_application_run(CTX, "r1", {})  # returns quietly, no raise
        review.assert_not_awaited()
