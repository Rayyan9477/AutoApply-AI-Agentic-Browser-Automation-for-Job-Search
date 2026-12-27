"""Task 5: the reaper recovers applications a lost worker or a lost Redis job left stuck.

* ``APPLYING`` untouched for > ``APPLYING_STALE_AFTER`` (job_timeout + 15 min) becomes ``FAILED``, or
  ``UNCONFIRMED`` when the evidence shows a submit attempt (never re-run: a lost worker may already
  have submitted, so a re-run risks a double submit).
* ``APPROVED``, and autonomous ``QUEUED``, untouched for > 30 min are re-enqueued through
  ``dispatch.enqueue_apply`` (idempotent via the ``apply:{id}`` job id).
* It runs unscoped: the cron has no tenant, so every user's stuck rows are recovered.

``now`` is passed explicitly and ``updated_at`` is seeded relative to it, so nothing
depends on the wall clock.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import fakeredis.aioredis
import pytest
from arq.connections import ArqRedis
from sqlalchemy import update

from app.models.application import Application
from app.models.enums import ApplicationStatus, ApplyMode
from app.models.job import Job
from app.services import dispatch, reaper
from app.workers import tasks
from tests.conftest import TEST_USER_ID, ensure_users


@pytest.fixture(autouse=True)
def _live_apply_on(monkeypatch):
    """These tests cover the live-on dispatch path (live_apply defaults to off)."""
    from app.config.settings import get_settings

    monkeypatch.setattr(get_settings().browser, "live_apply", True)


S = ApplicationStatus
NOW = datetime(2026, 11, 23, 12, 0, 0)  # naive UTC, like the DateTime columns
OTHER_USER_ID = "otheruser000000000000000000000bb"
# APPLYING ages are relative to the threshold, which tracks the worker's job_timeout.
APPLYING_STALE_MIN = reaper.APPLYING_STALE_AFTER.total_seconds() / 60


@pytest.fixture
def enqueued(monkeypatch) -> list[str]:
    """Record ``dispatch.enqueue_apply`` calls instead of touching Redis."""
    calls: list[str] = []

    async def _record(pool, application_id, *, defer=None):
        calls.append(application_id)
        return f"apply:{application_id}"

    monkeypatch.setattr(dispatch, "enqueue_apply", _record)
    return calls


async def _seed(
    db,
    sample_job_data,
    status: ApplicationStatus,
    *,
    age_minutes: float,
    mode: ApplyMode = ApplyMode.AUTONOMOUS,
    user_id: str = TEST_USER_ID,
    suffix: str = "0",
) -> Application:
    """Persist a job + application whose ``updated_at`` is ``age_minutes`` before NOW."""
    job = Job(**{**sample_job_data, "user_id": user_id, "platform_job_id": f"job-{suffix}"})
    db.add(job)
    await db.flush()
    app = Application(
        user_id=user_id,
        job_id=job.id,
        status=status,
        apply_mode=mode,
        updated_at=NOW - timedelta(minutes=age_minutes),
    )
    db.add(app)
    await db.commit()
    await db.refresh(app)
    return app


class TestReapStaleApplying:
    async def test_reaps_stale_applying(self, db_session, sample_job_data, enqueued):
        app = await _seed(
            db_session, sample_job_data, S.APPLYING, age_minutes=APPLYING_STALE_MIN + 1
        )

        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)

        assert result == {"failed": 1, "requeued": 0}
        await db_session.refresh(app)
        assert app.status == S.FAILED
        assert app.notes == "Worker lost while applying (reaped)"
        assert enqueued == []  # a reaped APPLYING row is never re-run (double-submit risk)

    async def test_reaped_row_emits_failed_metric_and_event(
        self, db_session, sample_job_data, enqueued
    ):
        app = await _seed(
            db_session, sample_job_data, S.APPLYING, age_minutes=APPLYING_STALE_MIN + 15
        )
        failed = tasks.applications_total.labels(
            status="failed", platform=sample_job_data["platform"]
        )
        before = failed._value.get()
        pool = object()  # any non-None pool; the publish is patched

        with patch.object(reaper, "publish_progress", new=AsyncMock()) as publish:
            await reaper.reap_stuck_applications(db_session, pool, now=NOW)

        assert failed._value.get() == before + 1
        publish.assert_awaited_once()
        _, user_id, event = publish.await_args.args
        assert user_id == TEST_USER_ID
        assert event["payload"]["application_id"] == app.id
        assert event["payload"]["status"] == "failed"

    async def test_aware_now_is_accepted(self, db_session, sample_job_data, enqueued):
        app = await _seed(
            db_session, sample_job_data, S.APPLYING, age_minutes=APPLYING_STALE_MIN + 5
        )

        result = await reaper.reap_stuck_applications(db_session, None, now=NOW.replace(tzinfo=UTC))

        assert result["failed"] == 1
        await db_session.refresh(app)
        assert app.status == S.FAILED


class TestReapedWithSubmitEvidence:
    async def _stale(self, db, sample_job_data, evidence=None):
        app = await _seed(db, sample_job_data, S.APPLYING, age_minutes=APPLYING_STALE_MIN + 1)
        if evidence is not None:
            await db.execute(
                update(Application)
                .where(Application.id == app.id)
                .values(
                    submission_evidence=evidence,
                    updated_at=NOW - timedelta(minutes=APPLYING_STALE_MIN + 1),
                )
            )
            await db.commit()
            await db.refresh(app)
        return app

    async def test_submit_marker_makes_it_unconfirmed(self, db_session, sample_job_data, enqueued):
        app = await self._stale(db_session, sample_job_data, {"submission_attempted": True})

        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)

        assert result["failed"] == 1
        await db_session.refresh(app)
        assert app.status == S.UNCONFIRMED and app.applied_at is None
        assert "Check your email" in app.notes
        assert enqueued == []

    async def test_a_recorded_submitted_run_makes_it_unconfirmed(
        self, db_session, sample_job_data, enqueued
    ):
        from app.models.harness import RunTrajectory

        app = await self._stale(db_session, sample_job_data)
        db_session.add(
            RunTrajectory(
                user_id=TEST_USER_ID,
                application_id=app.id,
                platform="exa",
                outcome="submitted_unconfirmed",
            )
        )
        await db_session.commit()

        await reaper.reap_stuck_applications(db_session, None, now=NOW)

        await db_session.refresh(app)
        assert app.status == S.UNCONFIRMED

    async def test_no_evidence_stays_failed(self, db_session, sample_job_data, enqueued):
        app = await self._stale(db_session, sample_job_data, {"stop_reason": "crash"})

        await reaper.reap_stuck_applications(db_session, None, now=NOW)

        await db_session.refresh(app)
        assert app.status == S.FAILED

    async def test_unconfirmed_event_and_metric(self, db_session, sample_job_data, enqueued):
        app = await self._stale(db_session, sample_job_data, {"submission_attempted": True})
        metric = tasks.applications_total.labels(
            status="unconfirmed", platform=sample_job_data["platform"]
        )
        before = metric._value.get()
        with patch.object(reaper, "publish_progress", new=AsyncMock()) as publish:
            await reaper.reap_stuck_applications(db_session, object(), now=NOW)
        assert metric._value.get() == before + 1
        assert publish.await_args.args[2]["payload"]["status"] == "unconfirmed"
        assert publish.await_args.args[2]["payload"]["application_id"] == app.id


def test_stale_threshold_tracks_the_job_timeout():
    assert timedelta(seconds=dispatch.apply_job_timeout_s()) < reaper.APPLYING_STALE_AFTER


class TestRequeueStale:
    async def test_requeues_stale_approved(self, db_session, sample_job_data, enqueued):
        app = await _seed(
            db_session, sample_job_data, S.APPROVED, age_minutes=31, mode=ApplyMode.REVIEW
        )

        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)

        assert result == {"failed": 0, "requeued": 1}
        assert enqueued == [app.id]
        await db_session.refresh(app)
        assert app.status == S.APPROVED  # status is untouched; only the job is re-enqueued

    async def test_requeues_stale_autonomous_queued(self, db_session, sample_job_data, enqueued):
        app = await _seed(db_session, sample_job_data, S.QUEUED, age_minutes=45)

        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)

        assert result == {"failed": 0, "requeued": 1}
        assert enqueued == [app.id]

    async def test_skips_stale_non_autonomous_queued(self, db_session, sample_job_data, enqueued):
        await _seed(db_session, sample_job_data, S.QUEUED, age_minutes=45, mode=ApplyMode.REVIEW)

        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)

        assert result == {"failed": 0, "requeued": 0}
        assert enqueued == []

    async def test_requeue_clears_finished_arq_result(self, db_session, sample_job_data):
        # A lost/finished Arq run leaves ``arq:result:apply:<id>`` behind (kept 1h), which
        # would silently dedup the re-enqueue.
        app = await _seed(db_session, sample_job_data, S.APPROVED, age_minutes=40)
        pool = ArqRedis(connection_pool=fakeredis.aioredis.FakeRedis().connection_pool)
        await pool.set(f"arq:result:apply:{app.id}", b"previous-run")

        result = await reaper.reap_stuck_applications(db_session, pool, now=NOW)

        assert result["requeued"] == 1
        assert await pool.zscore("arq:browser", f"apply:{app.id}") is not None

    async def test_still_pending_job_is_not_duplicated(self, db_session, sample_job_data):
        # A long backlog: the job is still in Redis. The re-enqueue is a dedup no-op.
        app = await _seed(db_session, sample_job_data, S.QUEUED, age_minutes=40)
        pool = ArqRedis(connection_pool=fakeredis.aioredis.FakeRedis().connection_pool)
        await dispatch.enqueue_apply(pool, app.id)

        result = await reaper.reap_stuck_applications(db_session, pool, now=NOW)

        assert result["requeued"] == 0
        assert await pool.zcard("arq:browser") == 1

    async def test_no_queue_requeues_nothing(self, db_session, sample_job_data):
        app = await _seed(db_session, sample_job_data, S.APPROVED, age_minutes=40)

        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)

        assert result == {"failed": 0, "requeued": 0}
        await db_session.refresh(app)
        assert app.status == S.APPROVED


class TestLeavesOtherRows:
    async def test_leaves_fresh_rows(self, db_session, sample_job_data, enqueued):
        applying = await _seed(
            db_session, sample_job_data, S.APPLYING, age_minutes=APPLYING_STALE_MIN - 1, suffix="a"
        )
        approved = await _seed(db_session, sample_job_data, S.APPROVED, age_minutes=29, suffix="b")
        queued = await _seed(db_session, sample_job_data, S.QUEUED, age_minutes=29, suffix="c")

        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)

        assert result == {"failed": 0, "requeued": 0}
        assert enqueued == []
        for app, status in ((applying, S.APPLYING), (approved, S.APPROVED), (queued, S.QUEUED)):
            await db_session.refresh(app)
            assert app.status == status

    @pytest.mark.parametrize(
        "status",
        [S.PENDING_REVIEW, S.APPLIED, S.FAILED, S.SIMULATED, S.WITHDRAWN, S.INTERVIEW],
    )
    async def test_leaves_stale_rows_in_other_states(
        self, db_session, sample_job_data, enqueued, status
    ):
        app = await _seed(db_session, sample_job_data, status, age_minutes=600)

        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)

        assert result == {"failed": 0, "requeued": 0}
        assert enqueued == []
        await db_session.refresh(app)
        assert app.status == status


class TestUnscoped:
    async def test_reaps_every_tenant(self, db_session, sample_job_data, enqueued):
        # The test context is scoped to TEST_USER_ID; the reaper must still see other users.
        await ensure_users(db_session, OTHER_USER_ID)
        stuck = await _seed(
            db_session,
            sample_job_data,
            S.APPLYING,
            age_minutes=APPLYING_STALE_MIN + 15,
            user_id=OTHER_USER_ID,
            suffix="x",
        )
        stalled = await _seed(
            db_session,
            sample_job_data,
            S.APPROVED,
            age_minutes=60,
            user_id=OTHER_USER_ID,
            suffix="y",
        )

        result = await reaper.reap_stuck_applications(db_session, None, now=NOW)

        assert result == {"failed": 1, "requeued": 1}
        assert enqueued == [stalled.id]
        await db_session.refresh(stuck)  # a refresh is a column load: never tenant-filtered
        assert stuck.status == S.FAILED


class TestCronRegistration:
    def test_reaper_cron_registered_at_5_25_45(self):
        crons = {job.name: job for job in tasks.WorkerSettings.cron_jobs}
        job = crons["cron:reap_stuck_applications"]
        assert job.minute == {5, 25, 45}
        assert job.coroutine is tasks.reap_stuck_applications

    async def test_cron_runs_reaper_with_ctx_redis(self, monkeypatch):
        calls: list[tuple[object, datetime]] = []

        async def _fake_reap(db, pool, *, now):
            calls.append((pool, now))
            return {"failed": 0, "requeued": 0}

        monkeypatch.setattr(reaper, "reap_stuck_applications", _fake_reap)
        redis = object()

        await tasks.reap_stuck_applications({"redis": redis})

        assert len(calls) == 1
        assert calls[0][0] is redis
        assert calls[0][1].tzinfo is not None  # the cron passes an aware UTC "now"
