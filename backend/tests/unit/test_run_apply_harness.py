"""run_apply harness wiring: trajectory persistence, review enqueue, crash/cancel handling.

The engine is a fake (``apply_support.Seams``); no browser and no LLM. ``TestReviewTask`` covers
the review job itself.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.core.automation.runtime import apply as apply_mod
from app.core.harness import record
from app.models.enums import ApplicationStatus, FailureClass
from app.models.harness import RunTrajectory
from app.models.user import User
from app.workers import review as review_mod
from tests.conftest import TEST_USER_ID
from tests.unit.apply_support import Seams, SessionCM, confirmed, errored, seed

_SessionCM = SessionCM  # re-exported for the worker tests that route their sessions the same way


async def _seed_app(db):
    return await seed(db)


async def _trajs(db, app):
    rows = await db.execute(select(RunTrajectory).where(RunTrajectory.application_id == app.id))
    return list(rows.scalars().all())


class TestRunApplyHarness:
    async def test_persists_trajectory_and_enqueues_review(self, db_session):
        app = await seed(db_session)
        redis = MagicMock()
        redis.enqueue_job = AsyncMock()
        with Seams(db_session):
            result = await apply_mod.run_apply(db_session, app, redis=redis)
        assert result.decision.status == ApplicationStatus.APPLIED
        (traj,) = await _trajs(db_session, app)
        assert traj.outcome == "submitted_confirmed" and traj.stop_reason == "done"
        assert traj.status == "completed" and traj.ats_family == "greenhouse"
        assert result.trajectory_id == traj.id
        call = redis.enqueue_job.await_args
        assert call.args[0] == "review_application_run" and call.args[1] == traj.id
        assert call.args[2]["outcome"] == "submitted_confirmed"

    async def test_no_redis_persists_trajectory_but_skips_review(self, db_session):
        app = await seed(db_session)
        with Seams(db_session):
            await apply_mod.run_apply(db_session, app, redis=None)
        assert len(await _trajs(db_session, app)) == 1

    async def test_engine_crash_becomes_a_failed_outcome_not_an_exception(self, db_session):
        app = await seed(db_session)
        redis = MagicMock()
        redis.enqueue_job = AsyncMock()

        async def boom(req, io):
            raise RuntimeError("CDP Connection refused")

        with Seams(db_session, engine=boom):
            result = await apply_mod.run_apply(db_session, app, redis=redis)
        assert result.decision.status == ApplicationStatus.FAILED
        assert result.decision.retry is True  # nothing submitted + transient wording
        (traj,) = await _trajs(db_session, app)
        assert traj.status == "failed" and traj.stop_reason == "crash"
        assert any(
            "Connection refused" in e for e in redis.enqueue_job.await_args.args[2]["errors"]
        )

    async def test_cancel_records_the_run_then_reraises(self, db_session):
        app = await seed(db_session)

        async def slow(req, io):
            io.spent_usd = 0.3  # streamed cost survives a cancel
            raise asyncio.CancelledError

        with Seams(db_session, engine=slow) as seams:
            with pytest.raises(asyncio.CancelledError):
                await apply_mod.run_apply(db_session, app, redis=None)
        (traj,) = await _trajs(db_session, app)
        assert traj.stop_reason == "cancelled" and traj.status == "failed"
        ledger = seams.record_usage.await_args.kwargs["ledger"]
        assert ledger.total_usd == pytest.approx(0.3)

    async def test_engine_cancelled_outcome_is_used_when_the_engine_provides_one(self, db_session):
        from app.core.automation.runtime.engine import EngineCancelled

        app = await seed(db_session)

        async def cancelled(req, io):
            raise EngineCancelled(
                errored(stop_reason="cancelled", error_type="RunCancelled", cost_usd=0.7)
            )

        with Seams(db_session, engine=cancelled) as seams:
            with pytest.raises(asyncio.CancelledError):
                await apply_mod.run_apply(db_session, app, redis=None)
        assert seams.record_usage.await_args.kwargs["ledger"].total_usd == pytest.approx(0.7)
        (traj,) = await _trajs(db_session, app)
        assert traj.stop_reason == "cancelled" and traj.cost_usd == pytest.approx(0.7)

    async def test_submit_seen_by_the_watcher_overrides_a_not_submitted_outcome(self, db_session):
        app = await seed(db_session)

        async def engine(req, io):
            await io.emit_submit_attempt(url="https://x.example/apply", method="POST", step=3)
            return errored(stop_reason="timeout", error="timed out")

        with Seams(db_session, engine=engine):
            result = await apply_mod.run_apply(db_session, app, redis=None)
        assert result.outcome.outcome == "submitted_unconfirmed"
        assert result.decision.status == ApplicationStatus.UNCONFIRMED
        assert result.decision.retry is False
        await db_session.refresh(app)
        assert app.submission_evidence["submission_attempted"] is True  # durable marker

    async def test_usage_is_billed_from_the_ledger_rows(self, db_session):
        app = await seed(db_session)
        with Seams(db_session, engine=lambda req, io: _ok()) as seams:
            await apply_mod.run_apply(db_session, app, redis=None)
        kwargs = seams.record_usage.await_args.kwargs
        assert kwargs["provider"] == "bedrock" and kwargs["trace_id"] == app.id
        assert kwargs["ledger"].total_usd == pytest.approx(0.25)

    async def test_run_dir_is_always_removed(self, db_session):
        import os

        app = await seed(db_session)
        dirs: list[str] = []

        async def engine(req, io):
            dirs.append(os.path.dirname(req.artifacts_dir))
            raise RuntimeError("x")

        with Seams(db_session, engine=engine):
            await apply_mod.run_apply(db_session, app, redis=None)
        assert dirs and not os.path.exists(dirs[0])

    async def test_failure_class_is_diagnosed(self, db_session):
        app = await seed(db_session)

        async def engine(req, io):
            return errored(stop_reason="budget", error_type="BudgetExceeded", error="cap")

        with Seams(db_session, engine=engine):
            result = await apply_mod.run_apply(db_session, app, redis=None)
        assert result.decision.failure_class == FailureClass.BUDGET_EXCEEDED
        (traj,) = await _trajs(db_session, app)
        assert traj.failure_class == FailureClass.BUDGET_EXCEEDED


async def _ok():
    return confirmed()


class TestReviewTask:
    async def test_loads_trajectory_and_runs_review(self, db_session):
        await db_session.merge(User(id=TEST_USER_ID, email="u@x.com", hashed_password="x"))
        await db_session.commit()
        traj = await record.record_trajectory(
            db_session,
            user_id=TEST_USER_ID,
            application_id="app1",
            platform="linkedin",
            status="completed",
        )

        session_cm = MagicMock()
        session_cm.__aenter__ = AsyncMock(return_value=db_session)
        session_cm.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(review_mod, "async_session_factory", return_value=session_cm),
            patch.object(
                review_mod, "build_llm_client_for_user", new=AsyncMock(return_value=MagicMock())
            ),
            patch.object(
                review_mod,
                "review_run",
                new=AsyncMock(
                    return_value={"verdict": "success", "failure_class": None, "skill_id": None}
                ),
            ) as review,
        ):
            await review_mod.review_application_run({"redis": None}, traj.id, {"final_url": "x"})

        review.assert_awaited_once()
        assert review.await_args.args[2].id == traj.id

    async def test_missing_trajectory_is_noop(self, db_session):
        session_cm = MagicMock()
        session_cm.__aenter__ = AsyncMock(return_value=db_session)
        session_cm.__aexit__ = AsyncMock(return_value=False)
        with (
            patch.object(review_mod, "async_session_factory", return_value=session_cm),
            patch.object(review_mod, "review_run", new=AsyncMock()) as review,
        ):
            await review_mod.review_application_run({"redis": None}, "nonexistent-id")
        review.assert_not_awaited()
