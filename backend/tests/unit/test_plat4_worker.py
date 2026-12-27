"""PLAT-4: worker graceful drain (C12), deleted-owner refusal (BE-14b), live-apply-off (BE-18b)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.settings import get_settings
from app.models.application import Application
from app.models.enums import ApplicationStatus, ApplyMode
from app.models.harness import RunTrajectory
from app.models.job import Job
from app.models.user import User
from app.services import dispatch, reaper
from app.workers import review as review_mod
from app.workers import tasks
from tests.conftest import TEST_USER_ID
from tests.unit.test_run_apply_harness import _SessionCM

S = ApplicationStatus
CTX = {"job_try": 1, "redis": None}
NOW = datetime(2026, 11, 30, 12, 0, 0)


@pytest.fixture
def live_on(monkeypatch):
    monkeypatch.setattr(get_settings().browser, "live_apply", True)


@pytest.fixture
def live_off(monkeypatch):
    monkeypatch.setattr(get_settings().browser, "live_apply", False)


async def _seed(db, sample_job_data, status=S.APPROVED, age_minutes: float = 0) -> Application:
    job = Job(**sample_job_data)
    db.add(job)
    await db.flush()
    app = Application(
        user_id=TEST_USER_ID,
        job_id=job.id,
        status=status,
        apply_mode=ApplyMode.AUTONOMOUS,
        updated_at=NOW - timedelta(minutes=age_minutes),
    )
    db.add(app)
    await db.commit()
    await db.refresh(app)
    return app


async def _delete_owner(db, current_user: User) -> None:
    current_user.deleted_at = datetime.now(UTC)
    await db.commit()


def test_worker_job_completion_wait_below_ecs_stop_timeout():
    assert 0 < tasks.WorkerSettings.job_completion_wait < 120


class TestDeletedOwner:
    async def test_apply_withdraws_row_and_never_submits(
        self, db_session, sample_job_data, current_user, live_on
    ):
        app = await _seed(db_session, sample_job_data)
        await _delete_owner(db_session, current_user)
        submit = AsyncMock(return_value="conf")
        with patch.object(tasks, "_submit_application", new=submit):
            await tasks._apply(db_session, CTX, app.id)
        submit.assert_not_called()
        await db_session.refresh(app)
        assert app.status == S.WITHDRAWN

    async def test_active_owner_still_runs(
        self, db_session, sample_job_data, current_user, live_on
    ):
        app = await _seed(db_session, sample_job_data)
        with patch.object(tasks, "_submit_application", new=AsyncMock(return_value="conf")):
            await tasks._apply(db_session, CTX, app.id)
        await db_session.refresh(app)
        assert app.status == S.APPLIED

    async def test_review_job_skips_deleted_owner(self, db_session, current_user):
        traj = RunTrajectory(user_id=TEST_USER_ID, application_id="a" * 32, platform="x")
        db_session.add(traj)
        await db_session.commit()
        await _delete_owner(db_session, current_user)
        review = AsyncMock()
        build = AsyncMock(return_value=MagicMock())
        with (
            patch.object(review_mod, "async_session_factory", lambda: _SessionCM(db_session)),
            patch.object(review_mod, "build_llm_client_for_user", new=build),
            patch.object(review_mod, "review_run", new=review),
            patch.object(review_mod, "assert_within_budget", new=AsyncMock()),
        ):
            await review_mod.review_application_run(CTX, traj.id, {})
        review.assert_not_called()
        build.assert_not_called()


class TestLiveApplyOff:
    async def test_apply_skips_run(self, db_session, sample_job_data, current_user, live_off):
        app = await _seed(db_session, sample_job_data)
        submit = AsyncMock(return_value="conf")
        with patch.object(tasks, "_submit_application", new=submit):
            await tasks._apply(db_session, CTX, app.id)
        submit.assert_not_called()
        await db_session.refresh(app)
        assert app.status == S.APPROVED  # untouched: no SIMULATED, no APPLYING

    async def test_reaper_parks_instead_of_requeueing(
        self, db_session, sample_job_data, live_off, monkeypatch
    ):
        approved = await _seed(db_session, sample_job_data, S.APPROVED, age_minutes=45)
        calls: list[str] = []

        async def _record(pool, application_id, *, defer=None):
            calls.append(application_id)
            return "j"

        monkeypatch.setattr(dispatch, "enqueue_apply", _record)
        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)
        assert result == {"failed": 0, "requeued": 0}
        assert calls == []
        await db_session.refresh(approved)
        assert approved.status == S.PENDING_REVIEW

    async def test_reaper_still_requeues_when_live_on(
        self, db_session, sample_job_data, live_on, monkeypatch
    ):
        approved = await _seed(db_session, sample_job_data, S.APPROVED, age_minutes=45)
        calls: list[str] = []

        async def _record(pool, application_id, *, defer=None):
            calls.append(application_id)
            return "j"

        monkeypatch.setattr(dispatch, "enqueue_apply", _record)
        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)
        assert result["requeued"] == 1
        assert calls == [approved.id]
