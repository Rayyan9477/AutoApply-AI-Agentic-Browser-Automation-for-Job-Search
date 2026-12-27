"""Review-finding regressions for the apply pipeline (lane B2): review queue, submit evidence,
account persistence, run budget, timeout classification and approval-summary length."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis
import pytest

from app.config.settings import get_settings
from app.core.automation.runtime import apply as apply_mod
from app.core.automation.runtime.worker_io import WorkerIO
from app.models.enums import ApplicationStatus
from app.services import site_accounts
from tests.conftest import TEST_USER_ID
from tests.unit.apply_support import Seams, confirmed, errored, seed

WORKDAY = "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/1"


class TestReviewQueue:
    async def test_review_job_goes_to_the_general_queue(self, db_session):
        app = await seed(db_session)
        redis = MagicMock()
        redis.enqueue_job = AsyncMock()
        with Seams(db_session):
            await apply_mod.run_apply(db_session, app, redis=redis)
        assert redis.enqueue_job.await_args.kwargs["_queue_name"] == "arq:queue"


class TestSubmitEvidenceNeverFails:
    def test_error_with_submission_attempted_is_unconfirmed(self):
        out = apply_mod._reconcile(errored(submission_attempted=True), False)
        assert out.outcome == "submitted_unconfirmed" and out.submission_attempted
        assert apply_mod.decide(out).status == ApplicationStatus.UNCONFIRMED

    def test_needs_human_after_a_submit_is_unconfirmed(self):
        out = apply_mod._reconcile(
            errored(
                outcome="needs_human",
                stop_reason="done",
                needs_human_kind="captcha",
                submission_attempted=True,
            ),
            False,
        )
        assert out.outcome == "submitted_unconfirmed"

    def test_confirmed_is_untouched(self):
        out = confirmed()
        assert apply_mod._reconcile(out, True) is out

    async def test_engine_that_submits_then_raises_is_unconfirmed(self, db_session):
        app = await seed(db_session)

        async def engine(req, io):
            await io.emit_submit_attempt(url="https://x.example/apply", method="POST", step=1)
            raise RuntimeError("CDP Connection refused")

        with Seams(db_session, engine=engine):
            result = await apply_mod.run_apply(db_session, app, redis=None)
        assert result.decision.status == ApplicationStatus.UNCONFIRMED
        assert result.decision.retry is False

    async def test_own_timeout_after_a_submit_is_unconfirmed(self, db_session):
        app = await seed(db_session)

        async def engine(req, io):
            await io.emit_submit_attempt(url="https://x.example/apply", method="POST", step=1)
            await asyncio.sleep(30)
            return confirmed()

        with (
            Seams(db_session, engine=engine),
            patch.object(apply_mod, "_ENGINE_GRACE_S", -10_000_000),
        ):
            result = await apply_mod.run_apply(db_session, app, redis=None)
        assert result.decision.status == ApplicationStatus.UNCONFIRMED


class TestEngineTimeoutIsNotCancel:
    async def test_engine_cancelled_by_own_timeout_returns_the_captured_outcome(self, db_session):
        from app.core.automation.runtime.engine import EngineCancelled

        app = await seed(db_session)

        async def engine(req, io):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                raise EngineCancelled(
                    errored(stop_reason="timeout", error_type="TimeoutError", cost_usd=0.4)
                ) from None
            return confirmed()

        with (
            Seams(db_session, engine=engine),
            patch.object(apply_mod, "_ENGINE_GRACE_S", -10_000_000),
        ):
            result = await apply_mod.run_apply(db_session, app, redis=None)  # must NOT raise
        assert result.outcome.stop_reason == "timeout"
        assert result.decision.status == ApplicationStatus.FAILED

    async def test_external_cancel_still_reraises(self, db_session):
        app = await seed(db_session)

        async def engine(req, io):
            raise asyncio.CancelledError

        with Seams(db_session, engine=engine), pytest.raises(asyncio.CancelledError):
            await apply_mod.run_apply(db_session, app, redis=None)


class TestCancelledSubmitIsMarked:
    async def test_cancel_with_unwatched_submit_writes_the_marker(self, db_session):
        from app.core.automation.runtime.engine import EngineCancelled

        app = await seed(db_session)

        async def engine(req, io):
            raise EngineCancelled(
                errored(
                    outcome="submitted_unconfirmed",
                    stop_reason="cancelled",
                    submission_attempted=True,
                )
            )

        with Seams(db_session, engine=engine), pytest.raises(asyncio.CancelledError):
            await apply_mod.run_apply(db_session, app, redis=None)
        assert await apply_mod.submission_marked(db_session, app.id)

    async def test_trajectory_evidence_counts_as_marked(self, db_session):
        app = await seed(db_session)
        from app.core.harness import record

        await record.record_trajectory(
            db_session,
            user_id=TEST_USER_ID,
            application_id=app.id,
            platform="exa",
            status="failed",
            outcome="submitted_unconfirmed",
        )
        await db_session.refresh(app)
        assert app.submission_evidence is None
        assert await apply_mod.submission_marked(db_session, app.id)


class TestAccountPersistence:
    async def test_confirmed_signup_activates_so_the_next_run_signs_in(self, db_session):
        app = await seed(db_session, url=WORKDAY)

        async def engine(req, io):
            assert req.account_mode == "signup"
            return confirmed(signals={"account_confirmed": True})

        with Seams(db_session, engine=engine) as seams:
            await apply_mod.run_apply(db_session, app, redis=None)
        scope = seams.requests[0].account_scope
        acct = await site_accounts.get_account(db_session, TEST_USER_ID, scope)
        assert acct is not None and acct["status"] == "active"
        with Seams(db_session) as seams2:
            await apply_mod.run_apply(db_session, app, redis=None)
        assert seams2.requests[0].account_mode == "signin"

    async def test_unconfirmed_signup_stays_pending(self, db_session):
        app = await seed(db_session, url=WORKDAY)
        with Seams(db_session, engine=lambda req, io: _err()) as seams:
            await apply_mod.run_apply(db_session, app, redis=None)
        acct = await site_accounts.get_account(
            db_session, TEST_USER_ID, seams.requests[0].account_scope
        )
        assert acct is not None and acct["status"] == "pending"

    async def test_signin_run_marks_the_account_used(self, db_session):
        app = await seed(db_session, url=WORKDAY)
        with Seams(db_session, engine=lambda req, io: _ok(account=True)) as seams:
            await apply_mod.run_apply(db_session, app, redis=None)
        with Seams(db_session) as seams2:
            await apply_mod.run_apply(db_session, app, redis=None)
        rows = await site_accounts.list_accounts(db_session, TEST_USER_ID)
        assert rows and rows[0].get("last_used_at")
        assert seams.requests and seams2.requests


async def _err():
    return errored()


async def _ok(account: bool = False):
    return confirmed(signals={"account_confirmed": True} if account else {})


class TestRunBudget:
    async def test_run_budget_is_capped_by_the_remaining_month(self, db_session):
        from app.core.llm.budget import BudgetStatus

        app = await seed(db_session)
        status = BudgetStatus(20.0, 19.8, 0.2, None)  # type: ignore[arg-type]
        with (
            Seams(db_session) as seams,
            patch.object(apply_mod, "budget_status", AsyncMock(return_value=status)),
        ):
            await apply_mod.run_apply(db_session, app, redis=None)
        req = seams.requests[0]
        assert req.budget_usd == pytest.approx(0.2)
        assert req.budget_reserve_usd < req.budget_usd

    async def test_remaining_below_the_reserve_refuses_the_run(self, db_session):
        from app.core.exceptions import LLMBudgetExceededError
        from app.core.llm.budget import BudgetStatus

        app = await seed(db_session)
        status = BudgetStatus(20.0, 19.99, 0.01, None)  # type: ignore[arg-type]
        with (
            Seams(db_session) as seams,
            patch.object(apply_mod, "budget_status", AsyncMock(return_value=status)),
            pytest.raises(LLMBudgetExceededError),
        ):
            await apply_mod.run_apply(db_session, app, redis=None)
        assert not seams.requests

    async def test_no_cap_keeps_the_family_budget(self, db_session):
        from app.core.llm.budget import BudgetStatus

        app = await seed(db_session)
        status = BudgetStatus(0.0, 0.0, None, None)  # type: ignore[arg-type]
        with (
            Seams(db_session) as seams,
            patch.object(apply_mod, "budget_status", AsyncMock(return_value=status)),
        ):
            await apply_mod.run_apply(db_session, app, redis=None)
        assert seams.requests[0].budget_usd == get_settings().browser.run_budget_for("greenhouse")


class TestApprovalSummaryLength:
    async def test_submit_approval_prompt_keeps_2000_chars(self):
        redis = fakeredis.aioredis.FakeRedis()
        io = WorkerIO(redis=redis, user_id=TEST_USER_ID, application_id="a", platform="exa")
        seen: list[dict] = []

        async def capture(_r, _u, event):
            seen.append(event)

        text = "x" * 1800
        with patch("app.api.websocket.bus.publish_progress", capture):
            task = asyncio.create_task(
                io.request_intervention(kind="submit_approval", prompt=text, timeout_s=1)
            )
            await task
        required = next(e for e in seen if e["type"] == "intervention_required")
        assert len(required["payload"]["prompt"]) == 1800

    async def test_other_kinds_stay_capped(self):
        redis = fakeredis.aioredis.FakeRedis()
        io = WorkerIO(redis=redis, user_id=TEST_USER_ID, application_id="a", platform="exa")
        seen: list[dict] = []

        async def capture(_r, _u, event):
            seen.append(event)

        with patch("app.api.websocket.bus.publish_progress", capture):
            await io.request_intervention(kind="captcha", prompt="y" * 1800, timeout_s=1)
        required = next(e for e in seen if e["type"] == "intervention_required")
        assert len(required["payload"]["prompt"]) <= 500

    async def test_question_prompt_keeps_2000_chars(self):
        redis = fakeredis.aioredis.FakeRedis()
        io = WorkerIO(redis=redis, user_id=TEST_USER_ID, application_id="a", platform="exa")
        seen: list[dict] = []

        async def capture(_r, _u, event):
            seen.append(event)

        with patch("app.api.websocket.bus.publish_progress", capture):
            await io.request_intervention(kind="question", prompt="y" * 1800, timeout_s=1)
        required = next(e for e in seen if e["type"] == "intervention_required")
        assert len(required["payload"]["prompt"]) == 1800
