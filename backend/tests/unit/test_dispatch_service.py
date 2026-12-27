"""Phase 1.1: apply-mode dispatch + the enqueue producer."""

from unittest.mock import AsyncMock

import pytest

from app.models.enums import ApplicationStatus, ApplyMode
from app.models.job import Job
from app.schemas.application import ApplicationCreate
from app.services import application as app_service
from app.services import dispatch
from tests.conftest import TEST_USER_ID


@pytest.fixture(autouse=True)
def _live_apply_on(monkeypatch):
    """These tests cover the live-on dispatch path (live_apply defaults to off)."""
    from app.config.settings import get_settings

    monkeypatch.setattr(get_settings().browser, "live_apply", True)
    # The per-user entitlement / board gate has its own tests (test_live_apply_gate.py); the
    # shared sample job is a LinkedIn URL, which the gate would (rightly) refuse.

    from app.services import dispatch

    async def _block(db, app, job):  # only the manual-job rule; boards/entitlement are mocked
        return ("LIVE_APPLY_NOT_ALLOWED", "manual") if job and job.platform == "manual" else None

    monkeypatch.setattr(dispatch, "live_apply_block", _block)


class _FakeJob:
    job_id = "job-xyz"


def _fake_pool() -> AsyncMock:
    pool = AsyncMock()
    pool.enqueue_job = AsyncMock(return_value=_FakeJob())
    return pool


async def _job(db, sample_job_data, suffix="0") -> Job:
    job = Job(**{**sample_job_data, "platform_job_id": f"job-{suffix}"})
    db.add(job)
    await db.commit()
    await db.refresh(job)
    return job


async def _make_app(db, job_id, mode):
    app, _ = await app_service.create_application(
        db, ApplicationCreate(job_id=job_id, apply_mode=mode), TEST_USER_ID
    )
    return app


class TestDispatchForMode:
    async def test_autonomous_enqueues_and_queues(self, db_session, sample_job_data):
        job = await _job(db_session, sample_job_data)
        app = await _make_app(db_session, job.id, ApplyMode.AUTONOMOUS)
        pool = _fake_pool()

        await dispatch.dispatch_for_mode(db_session, pool, app)

        assert app.status == ApplicationStatus.QUEUED
        pool.enqueue_job.assert_awaited_once()
        assert pool.enqueue_job.call_args.kwargs["_job_id"] == f"apply:{app.id}"

    async def test_review_stages_without_enqueue(self, db_session, sample_job_data):
        job = await _job(db_session, sample_job_data)
        app = await _make_app(db_session, job.id, ApplyMode.REVIEW)
        pool = _fake_pool()

        await dispatch.dispatch_for_mode(db_session, pool, app)

        assert app.status == ApplicationStatus.PENDING_REVIEW
        pool.enqueue_job.assert_not_awaited()

    async def test_batch_stages_without_enqueue(self, db_session, sample_job_data):
        job = await _job(db_session, sample_job_data)
        app = await _make_app(db_session, job.id, ApplyMode.BATCH)
        pool = _fake_pool()

        await dispatch.dispatch_for_mode(db_session, pool, app)

        assert app.status == ApplicationStatus.PENDING_REVIEW
        pool.enqueue_job.assert_not_awaited()


class TestManualJobDispatch:
    async def test_autonomous_manual_job_is_staged_not_enqueued(self, db_session, sample_job_data):
        from app.services.job_manual import MANUAL_PLATFORM

        job = await _job(db_session, {**sample_job_data, "platform": MANUAL_PLATFORM}, "manual")
        app = await _make_app(db_session, job.id, ApplyMode.AUTONOMOUS)
        pool = _fake_pool()

        await dispatch.dispatch_for_mode(db_session, pool, app)

        assert app.status == ApplicationStatus.PENDING_REVIEW
        pool.enqueue_job.assert_not_awaited()


class TestBulkApprove:
    async def test_bulk_approve_enqueues_each(self, db_session, sample_job_data):
        pool = _fake_pool()
        ids = []
        for i in range(2):
            job = await _job(db_session, sample_job_data, suffix=str(i))
            app = await _make_app(db_session, job.id, ApplyMode.BATCH)
            await dispatch.dispatch_for_mode(db_session, pool, app)
            ids.append(app.id)
        pool.enqueue_job.reset_mock()

        count = await dispatch.bulk_approve(db_session, pool, ids)

        assert count == 2
        assert pool.enqueue_job.await_count == 2


class TestEnqueueWithoutPool:
    async def test_enqueue_without_pool_is_noop(self):
        assert await dispatch.enqueue_apply(None, "app-1") is None


class TestForgetFinishedApply:
    """Task 4: clearing Arq's stored result so a retried application can be re-enqueued."""

    async def test_deletes_only_the_result_key(self):
        pool = AsyncMock()
        await dispatch.forget_finished_apply(pool, "app-1")
        pool.delete.assert_awaited_once_with("arq:result:apply:app-1")

    async def test_without_pool_is_noop(self):
        await dispatch.forget_finished_apply(None, "app-1")  # must not raise

    async def test_redis_error_is_best_effort(self):
        pool = AsyncMock()
        pool.delete = AsyncMock(side_effect=ConnectionError("redis down"))
        await dispatch.forget_finished_apply(pool, "app-1")  # logged, not raised
