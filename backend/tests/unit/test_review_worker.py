"""Lane C: the review job (idempotent on retry; downgrade-only application status; denylist)."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from app.core.harness import record
from app.models.application import Application
from app.models.enums import ApplicationStatus as AppStatus
from app.models.enums import ApplyMode, RunVerdictResult
from app.models.harness import RunDiagnosis, RunVerdict
from app.models.job import Job
from app.models.user import User
from app.models.user_settings import UserSettings
from app.workers import review as review_mod
from tests.conftest import TEST_USER_ID, ensure_users


class _SessionCM:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *exc):
        return False


async def _app(db, status=AppStatus.APPLIED, outcome="submitted_confirmed"):
    await ensure_users(db, TEST_USER_ID)
    job = Job(
        user_id=TEST_USER_ID,
        platform="workday",
        platform_job_id=f"j-{status.value}-{outcome}",
        title="t",
        company="c",
        url="https://x",
    )
    db.add(job)
    await db.flush()
    app = Application(
        user_id=TEST_USER_ID,
        job_id=job.id,
        status=status,
        apply_mode=ApplyMode.AUTONOMOUS,
        applied_at=datetime(2026, 12, 8),
        outcome=outcome,
    )
    db.add(app)
    await db.commit()
    return app


class TestDowngrade:
    async def _traj(self, db, app):
        return await record.record_trajectory(
            db, user_id=TEST_USER_ID, application_id=app.id, platform="workday"
        )

    async def test_non_success_verdict_downgrades_applied(self, db_session):
        app = await _app(db_session)
        traj = await self._traj(db_session, app)
        assert await review_mod.downgrade_application(db_session, traj, RunVerdictResult.FAILED)
        await db_session.refresh(app)
        assert app.status == AppStatus.UNCONFIRMED and app.applied_at is None
        assert app.outcome == "submitted_unconfirmed" and "confirmation" in app.notes
        # a second (retried) review changes nothing
        assert not await review_mod.downgrade_application(db_session, traj, RunVerdictResult.FAILED)

    async def test_success_verdict_never_changes_status(self, db_session):
        app = await _app(db_session)
        traj = await self._traj(db_session, app)
        assert not await review_mod.downgrade_application(
            db_session, traj, RunVerdictResult.SUCCESS
        )
        await db_session.refresh(app)
        assert app.status == AppStatus.APPLIED

    async def test_never_upgrades_unconfirmed_or_failed(self, db_session):
        for status in (AppStatus.UNCONFIRMED, AppStatus.FAILED):
            app = await _app(db_session, status=status, outcome="x")
            traj = await self._traj(db_session, app)
            assert not await review_mod.downgrade_application(
                db_session, traj, RunVerdictResult.SUCCESS
            )
            await db_session.refresh(app)
            assert app.status == status

    async def test_user_resolved_applied_is_not_undone(self, db_session):
        app = await _app(db_session, outcome="submitted_unconfirmed")  # user moved it to APPLIED
        traj = await self._traj(db_session, app)
        assert not await review_mod.downgrade_application(
            db_session, traj, RunVerdictResult.PARTIAL
        )
        await db_session.refresh(app)
        assert app.status == AppStatus.APPLIED

    async def test_user_confirmed_applied_is_not_undone(self, db_session):
        app = await _app(db_session, outcome="user_confirmed")  # UNCONFIRMED -> APPLIED by hand
        traj = await self._traj(db_session, app)
        assert not await review_mod.downgrade_application(db_session, traj, RunVerdictResult.FAILED)
        await db_session.refresh(app)
        assert app.status == AppStatus.APPLIED and app.outcome == "user_confirmed"

    async def test_manual_failed_to_applied_is_not_undone(self, db_session):
        app = await _app(db_session, outcome="not_submitted")  # FAILED -> APPLIED by hand
        traj = await self._traj(db_session, app)
        assert not await review_mod.downgrade_application(
            db_session, traj, RunVerdictResult.PARTIAL
        )
        await db_session.refresh(app)
        assert app.status == AppStatus.APPLIED and app.outcome == "not_submitted"


class TestReviewJobRetry:
    async def test_job_twice_leaves_one_verdict_one_diagnosis_and_scores_once(self, db_session):
        app = await _app(db_session)
        from app.core.harness.skills import record_skill

        skill = await record_skill(
            db_session, TEST_USER_ID, "ats:workday", "Workday uses data-automation-id"
        )
        traj = await record.record_trajectory(
            db_session,
            user_id=TEST_USER_ID,
            application_id=app.id,
            platform="workday",
            ats_family="workday",
            skills_used=[skill.id],
        )
        signals = {
            "agent_result": {"submitted": True},
            "detector": {"confirmed": False},
            "submission_attempted": True,
            "errors": ["selector '#x' not found"],
        }
        with (
            patch.object(review_mod, "async_session_factory", lambda: _SessionCM(db_session)),
            patch.object(
                review_mod, "build_llm_client_for_user", AsyncMock(return_value=AsyncMock())
            ),
            patch.object(review_mod, "assert_within_budget", AsyncMock()),
        ):
            await review_mod.review_application_run({}, traj.id, dict(signals))
            await review_mod.review_application_run({}, traj.id, dict(signals))
        assert len((await db_session.execute(select(RunVerdict))).scalars().all()) == 1
        assert len((await db_session.execute(select(RunDiagnosis))).scalars().all()) == 1
        await db_session.refresh(app)
        assert (
            app.status == AppStatus.UNCONFIRMED
        )  # APPLIED downgraded: PARTIAL verdict, no confirmation


class TestDenylist:
    async def test_built_from_user_and_candidate_profile(self, db_session):
        await db_session.merge(
            User(
                id=TEST_USER_ID,
                email="priya.raghu@mail.test",
                hashed_password="x",
                full_name="Priya Raghunathan",
            )
        )
        db_session.add(
            UserSettings(
                user_id=TEST_USER_ID,
                candidate_profile={"phone": "+1 415 555 0134", "location": "Springfield, IL"},
            )
        )
        await db_session.commit()
        deny = await review_mod.build_denylist(db_session, TEST_USER_ID)
        assert {"priya", "raghunathan", "priya.raghu", "springfield"} <= deny.tokens
        assert "4155550134" in deny.digits


class TestOverBudgetStillReviews:
    async def test_over_budget_user_still_gets_evidence_verdict_diagnosis_and_downgrade(
        self, db_session
    ):
        from app.core.exceptions import LLMBudgetExceededError

        app = await _app(db_session)
        traj = await record.record_trajectory(
            db_session, user_id=TEST_USER_ID, application_id=app.id, platform="workday"
        )
        signals = {"stop_reason": "budget", "agent_result": {"submitted": False}}
        build = AsyncMock()
        with (
            patch.object(review_mod, "async_session_factory", lambda: _SessionCM(db_session)),
            patch.object(review_mod, "build_llm_client_for_user", build),
            patch.object(
                review_mod,
                "assert_within_budget",
                AsyncMock(side_effect=LLMBudgetExceededError(21.0, 20.0)),
            ),
        ):
            await review_mod.review_application_run({}, traj.id, dict(signals))
        build.assert_not_called()
        verdict = (await db_session.execute(select(RunVerdict))).scalars().one()
        diag = (await db_session.execute(select(RunDiagnosis))).scalars().one()
        assert verdict.source == "evidence" and diag.failure_class.value == "budget_exceeded"
        await db_session.refresh(app)
        assert app.status == AppStatus.UNCONFIRMED

    async def test_needs_llm_over_budget_maps_to_partial_with_reason(self, db_session):
        from app.core.exceptions import LLMBudgetExceededError

        app = await _app(db_session)
        traj = await record.record_trajectory(
            db_session, user_id=TEST_USER_ID, application_id=app.id, platform="workday"
        )
        with (
            patch.object(review_mod, "async_session_factory", lambda: _SessionCM(db_session)),
            patch.object(review_mod, "build_llm_client_for_user", AsyncMock()),
            patch.object(
                review_mod,
                "assert_within_budget",
                AsyncMock(side_effect=LLMBudgetExceededError(21.0, 20.0)),
            ),
        ):
            await review_mod.review_application_run({}, traj.id, {"judgement": {"success": True}})
        verdict = (await db_session.execute(select(RunVerdict))).scalars().one()
        assert (
            verdict.verdict == RunVerdictResult.PARTIAL
            and "judge skipped: budget" in verdict.reason
        )
