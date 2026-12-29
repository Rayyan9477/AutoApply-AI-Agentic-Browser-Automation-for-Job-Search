"""Task 1: a placeholder run (BROWSER__LIVE_APPLY off) is SIMULATED, never APPLIED.

With live apply off nothing may count as "applied" anywhere: status, ``applied_at``,
dashboard stats, the funnel, or the ``applications_total`` metric.
"""

from unittest.mock import AsyncMock, patch

import pytest

from app.config.settings import get_settings
from app.models.application import Application
from app.models.enums import ApplicationStatus, ApplyMode
from app.models.job import Job
from app.schemas.application import ApplicationCreate
from app.services import analytics
from app.services import application as app_service
from app.workers import tasks
from tests.conftest import TEST_USER_ID

CTX = {"job_try": 1, "redis": None}


@pytest.fixture
def live_apply_off(monkeypatch):
    """Pin live apply off regardless of a developer's local .env."""
    monkeypatch.setattr(get_settings().browser, "live_apply", False)


@pytest.fixture
def placeholder_run(monkeypatch):
    """Drive ``_apply`` as live-on whose submit returns the placeholder sentinel.

    ``_apply`` itself now skips when live apply is off (BE-18b), so the SIMULATED mapping
    is exercised by feeding it the placeholder confirmation directly.
    """
    monkeypatch.setattr(get_settings().browser, "live_apply", True)
    with patch.object(
        tasks, "_submit_application", new=AsyncMock(return_value=tasks.PLACEHOLDER_CONFIRMATION)
    ):
        yield


@pytest.fixture(autouse=True)
def _live_apply_on(monkeypatch):
    monkeypatch.setattr(get_settings().browser, "live_apply", True)


async def _seed(db, sample_job_data, status=ApplicationStatus.QUEUED) -> Application:
    job = Job(**sample_job_data)
    db.add(job)
    await db.flush()
    app = Application(
        user_id=TEST_USER_ID, job_id=job.id, status=status, apply_mode=ApplyMode.AUTONOMOUS
    )
    db.add(app)
    await db.commit()
    await db.refresh(app)
    return app


class TestPlaceholderOutcome:
    async def test_placeholder_submit_marks_simulated(
        self, db_session, sample_job_data, placeholder_run
    ):
        app = await _seed(db_session, sample_job_data)
        await tasks._apply(db_session, CTX, app.id)
        await db_session.refresh(app)
        assert app.status == ApplicationStatus.SIMULATED
        assert app.applied_at is None
        assert (app.notes or "").startswith("Simulated run")

    async def test_placeholder_returns_sentinel(self, db_session, sample_job_data, live_apply_off):
        app = await _seed(db_session, sample_job_data)
        confirmation = await tasks._submit_application(db_session, app)
        assert confirmation == tasks.PLACEHOLDER_CONFIRMATION == "placeholder-confirmation"

    async def test_simulated_notes_exact(self, db_session, sample_job_data, placeholder_run):
        app = await _seed(db_session, sample_job_data)
        await tasks._apply(db_session, CTX, app.id)
        await db_session.refresh(app)
        assert app.notes == (
            "Simulated run: live apply is off (BROWSER__LIVE_APPLY=false); nothing was submitted."
        )

    async def test_simulated_emits_simulated_metric_not_applied(
        self, db_session, sample_job_data, placeholder_run
    ):
        platform = sample_job_data["platform"]
        simulated = tasks.applications_total.labels(status="simulated", platform=platform)
        applied = tasks.applications_total.labels(status="applied", platform=platform)
        sim_before, applied_before = simulated._value.get(), applied._value.get()
        app = await _seed(db_session, sample_job_data)
        await tasks._apply(db_session, CTX, app.id)
        assert simulated._value.get() == sim_before + 1
        assert applied._value.get() == applied_before

    async def test_simulated_publishes_simulated_event(
        self, db_session, sample_job_data, placeholder_run
    ):
        app = await _seed(db_session, sample_job_data)
        with patch.object(tasks, "_publish", new=AsyncMock()) as publish:
            await tasks._apply(db_session, CTX, app.id)
        statuses = [call.args[3] for call in publish.await_args_list]
        assert statuses[-1] == "simulated"
        assert "applied" not in statuses

    async def test_simulated_is_not_resubmitted(self, db_session, sample_job_data, live_apply_off):
        # At-least-once redelivery of a finished simulated run must not run it again.
        app = await _seed(db_session, sample_job_data, status=ApplicationStatus.SIMULATED)
        with patch.object(tasks, "_submit_application", new=AsyncMock()) as submit:
            await tasks._apply(db_session, CTX, app.id)
            submit.assert_not_awaited()

    async def test_live_submit_still_marks_applied(self, db_session, sample_job_data):
        app = await _seed(db_session, sample_job_data)
        with patch.object(tasks, "_submit_application", new=AsyncMock(return_value="CONF-1")):
            await tasks._apply(db_session, CTX, app.id)
        await db_session.refresh(app)
        assert app.status == ApplicationStatus.APPLIED
        assert app.applied_at is not None


class TestSimulatedIsTerminal:
    async def test_simulated_does_not_block_new_application(self, db_session, sample_job_data):
        old = await _seed(db_session, sample_job_data, status=ApplicationStatus.SIMULATED)
        new, created = await app_service.create_application(
            db_session, ApplicationCreate(job_id=old.job_id), TEST_USER_ID
        )
        assert created is True
        assert new.id != old.id
        assert new.status == ApplicationStatus.QUEUED

    def test_simulated_in_terminal_states(self):
        assert ApplicationStatus.SIMULATED in app_service._TERMINAL_STATES


class TestAnalyticsExcludesSimulated:
    async def test_dashboard_excludes_simulated(self, db_session, sample_job_data):
        await _seed(db_session, sample_job_data, status=ApplicationStatus.SIMULATED)
        stats = await analytics.get_dashboard_stats(db_session)
        assert stats.applications_applied == 0
        assert stats.total_applications == 1

    async def test_funnel_reports_simulated_separately(self, db_session, sample_job_data):
        await _seed(db_session, sample_job_data, status=ApplicationStatus.SIMULATED)
        funnel = {row.stage: row.count for row in await analytics.get_funnel(db_session)}
        assert funnel["simulated"] == 1
        assert funnel["applied"] == 0

    def test_simulated_stage_follows_withdrawn(self):
        stages = analytics._FUNNEL_STAGES
        assert stages.index(ApplicationStatus.SIMULATED) == (
            stages.index(ApplicationStatus.WITHDRAWN) + 1
        )
