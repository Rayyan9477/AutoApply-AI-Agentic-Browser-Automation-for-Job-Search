"""Lane C: review is an idempotent pipeline (evidence verdict, upserts, distil gating)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.harness import record, review
from app.core.harness.distil import DistilledSkill
from app.core.harness.judge import JudgeOutput
from app.core.harness.redact import PiiDenylist
from app.models.enums import FailureClass as FailClass
from app.models.enums import RunVerdictResult as Verdict
from app.models.enums import SkillStatus
from app.models.harness import DomainSkill, RunDiagnosis, RunTrajectory, RunVerdict
from tests.conftest import TEST_USER_ID, ensure_users


async def _traj(db, **kw):
    await ensure_users(db, TEST_USER_ID)
    base = {"application_id": "app-1", "platform": "workday", "status": "completed"}
    base.update(kw)
    return await record.record_trajectory(db, user_id=TEST_USER_ID, **base)


def _llm(*outputs):
    llm = AsyncMock()
    llm.complete_with_structured_output = AsyncMock(side_effect=list(outputs))
    return llm


async def _count(db, model):
    return len((await db.execute(select(model))).scalars().all())


class TestRecordUpserts:
    async def test_record_verdict_twice_updates_one_row(self, db_session):
        t = await _traj(db_session)
        await record.record_verdict(
            db_session,
            user_id=TEST_USER_ID,
            run_id=t.id,
            judge=JudgeOutput(verdict=Verdict.FAILED, confidence=0.2, reason="a"),
            source="llm_judge",
        )
        row = await record.record_verdict(
            db_session,
            user_id=TEST_USER_ID,
            run_id=t.id,
            judge=JudgeOutput(verdict=Verdict.SUCCESS, confidence=0.9, reason="b"),
            source="evidence",
        )
        assert await _count(db_session, RunVerdict) == 1
        assert (row.verdict, row.source, row.reason) == (Verdict.SUCCESS, "evidence", "b")

    async def test_record_diagnosis_twice_updates_one_row(self, db_session):
        from app.core.harness.diagnose import Diagnosis

        t = await _traj(db_session)
        for fc in (FailClass.LOOP, FailClass.DOM_DRIFT):
            await record.record_diagnosis(
                db_session, user_id=TEST_USER_ID, run_id=t.id, diagnosis=Diagnosis(fc, "c", "s")
            )
        rows = (await db_session.execute(select(RunDiagnosis))).scalars().all()
        assert len(rows) == 1 and rows[0].failure_class == FailClass.DOM_DRIFT

    async def test_trajectory_new_columns_persist(self, db_session):
        t = await _traj(
            db_session,
            signals={"a": 1},
            evidence={"b": 2},
            outcome="submitted_confirmed",
            ats_family="workday",
            host="acme.wd5.myworkdayjobs.com",
            history_key=f"users/{TEST_USER_ID}/runs/x/history.json.gz",
            failure_class=FailClass.LOOP,
            stop_reason="done",
        )
        got = await db_session.get(RunTrajectory, t.id)
        assert (got.ats_family, got.stop_reason, got.failure_class) == (
            "workday",
            "done",
            FailClass.LOOP,
        )
        assert got.signals == {"a": 1} and got.evidence == {"b": 2}


class TestReviewIdempotent:
    async def test_review_twice_leaves_one_verdict_and_one_diagnosis(self, db_session):
        t = await _traj(db_session, agent_self_report="I submitted")
        sig = {
            "agent_result": {"submitted": True},
            "detector": {"confirmed": False},
            "submission_attempted": True,
            "errors": ["Required question has no answer: sponsorship"],
        }
        llm = _llm()
        for _ in range(2):
            out = await review.review_run(db_session, llm, t, dict(sig))
        assert out["verdict"] == Verdict.PARTIAL and out["source"] == "evidence"
        assert llm.complete_with_structured_output.await_count == 0  # no LLM without disagreement
        assert await _count(db_session, RunVerdict) == 1
        assert await _count(db_session, RunDiagnosis) == 1
        got = await db_session.get(RunTrajectory, t.id)
        assert (
            got.failure_class == FailClass.QUESTION_UNANSWERED
            and got.signals["submission_attempted"]
        )

    async def test_disagreement_calls_llm_once_and_records_source(self, db_session):
        t = await _traj(db_session)
        sig = {
            "agent_result": {"submitted": True},
            "detector": {"confirmed": True},
            "judgement": {"success": False, "failure_reason": "form error"},
            "submission_attempted": True,
        }
        llm = _llm(JudgeOutput(verdict=Verdict.FAILED, confidence=0.7, reason="error banner"))
        out = await review.review_run(db_session, llm, t, sig)
        assert out["verdict"] == Verdict.FAILED and out["disagreement"] is True
        row = (await db_session.execute(select(RunVerdict))).scalar_one()
        assert row.source == "llm_judge"

    async def test_rereview_success_clears_stale_diagnosis(self, db_session):
        t = await _traj(db_session)
        await review.review_run(db_session, _llm(), t, {"agent_result": {"submitted": False}})
        assert await _count(db_session, RunDiagnosis) == 1
        await review.review_run(
            db_session,
            _llm(DistilledSkill(worth_saving=False)),
            t,
            {"detector": {"confirmed": True}, "agent_result": {"submitted": True}},
        )
        assert await _count(db_session, RunDiagnosis) == 0

    async def test_cells_are_redacted_before_persisting(self, db_session):
        t = await _traj(db_session)
        sig = {
            "agent_result": {"submitted": False},
            "cells": ["cdp('Input.insertText', text='Priya Raghunathan')\nx = '[name=\"email\"]'"],
        }
        await review.review_run(db_session, _llm(), t, sig)
        stored = (await db_session.get(RunTrajectory, t.id)).signals
        assert "Priya" not in str(stored) and '[name="email"]' in str(stored)
        assert "evaluations" not in stored


class TestDistilGating:
    def _clean_success(self, **extra):
        sig = {
            "detector": {"confirmed": True},
            "agent_result": {"submitted": True},
            "submission_attempted": True,
            "cells": ["js(\"document.querySelector('[data-automation-id=next]').click()\")"],
        }
        sig.update(extra)
        return sig

    async def test_success_distils_a_candidate_skill_with_provenance(self, db_session):
        t = await _traj(db_session, ats_family="workday", host="acme.wd5.myworkdayjobs.com")
        llm = _llm(
            DistilledSkill(
                worth_saving=True, content="Click [data-automation-id=next] to advance", scope="ats"
            )
        )
        out = await review.review_run(db_session, llm, t, self._clean_success())
        skill = await db_session.get(DomainSkill, out["skill_id"])
        assert skill.domain == "ats:workday" and skill.status == SkillStatus.CANDIDATE
        assert skill.source_run_id == t.id and skill.scope == "ats_family"
        # the distiller saw redacted cells, never raw values
        prompt = llm.complete_with_structured_output.call_args.kwargs["prompt"]
        assert "data-automation-id" in prompt

    @pytest.mark.parametrize(
        "extra",
        [
            {"judgement": {"success": True, "prompt_injection_detected": True}},
            {"cells": ["import subprocess\nsubprocess.run(['whoami'])"]},
            {"cells": ["open('/etc/passwd').read()"]},
            {"cells": ["import socket"]},
        ],
    )
    async def test_flagged_runs_never_distil(self, db_session, extra):
        t = await _traj(db_session, ats_family="workday")
        llm = _llm()  # any LLM call would raise StopAsyncIteration
        out = await review.review_run(db_session, llm, t, self._clean_success(**extra))
        assert out["skill_id"] is None and llm.complete_with_structured_output.await_count == 0

    async def test_denylisted_skill_content_is_rejected(self, db_session):
        t = await _traj(db_session, ats_family="workday")
        deny = PiiDenylist.from_profile(full_name="Priya Raghunathan")
        llm = _llm(
            DistilledSkill(
                worth_saving=True, content="Select Raghunathan from the list", scope="ats"
            )
        )
        out = await review.review_run(db_session, llm, t, self._clean_success(), denylist=deny)
        assert out["skill_id"] is None

    async def test_failed_run_not_distilled(self, db_session):
        t = await _traj(db_session)
        out = await review.review_run(db_session, _llm(), t, {"agent_result": {"submitted": False}})
        assert out["skill_id"] is None
