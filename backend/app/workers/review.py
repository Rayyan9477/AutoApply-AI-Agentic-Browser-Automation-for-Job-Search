"""Harness follow-on review job (judge, diagnose, distil) and the skill-scoring step.

Extracted from ``workers.tasks`` to keep that module under the size cap; re-exported there.
"""

from __future__ import annotations

from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import LLMBudgetExceededError, LLMRateLimitError, LLMTimeoutError
from app.core.harness.evidence_verdict import downgrade_status
from app.core.harness.redact import PiiDenylist
from app.core.harness.review import review_run
from app.core.harness.skills import score_run_skills
from app.core.llm.budget import assert_within_budget
from app.core.llm.factory import build_llm_client_for_user
from app.db.session import async_session_factory
from app.db.tenant import tenant_as
from app.models.application import Application
from app.models.enums import FailureClass, RunVerdictResult
from app.models.harness import RunTrajectory
from app.models.user import User
from app.models.user_settings import UserSettings

logger = structlog.get_logger(__name__)

_UNSCOPED = {"skip_tenant_filter": True}


async def review_application_run(
    ctx: dict[str, Any], run_id: str, signals: dict[str, Any] | None = None
) -> None:
    """Harness follow-on: judge → diagnose → distil a finished run (registered task).

    Loads the trajectory UNSCOPED (the worker has no ambient tenant), sets the tenant
    contextvar to the run's owner, builds that user's LLM client, and runs the review.
    """
    try:
        async with async_session_factory() as db:
            traj = await db.get(RunTrajectory, run_id, execution_options=_UNSCOPED)
            if traj is None:
                logger.warning("review.trajectory_not_found", run_id=run_id)
                return
            if await owner_is_deleted(db, traj.user_id):
                logger.warning("review.owner_deleted", run_id=run_id, user_id=traj.user_id)
                return
            with tenant_as(traj.user_id):
                # Over budget: still run the evidence verdict, diagnosis, downgrade and scoring
                # (none need an LLM); only the judge and the distiller are skipped.
                try:
                    await assert_within_budget(traj.user_id, db)
                    llm_allowed = True
                except LLMBudgetExceededError:
                    llm_allowed = False
                    logger.info("review.llm_skipped_budget", run_id=run_id)
                llm = await build_llm_client_for_user(db, traj.user_id) if llm_allowed else None
                denylist = await build_denylist(db, traj.user_id)
                outcome = await review_run(
                    db, llm, traj, signals or {}, denylist=denylist, llm_allowed=llm_allowed
                )
                will_retry = bool((signals or {}).get("will_retry"))
                await _score_skills_from_verdict(
                    db,
                    traj,
                    outcome.get("verdict"),
                    outcome.get("failure_class"),
                    will_retry=will_retry,
                )
                if not will_retry:
                    await downgrade_application(db, traj, outcome.get("verdict"))
            logger.info("review.complete", run_id=run_id, **outcome)
    except LLMBudgetExceededError:
        # Raised mid-review by the judge/distiller call itself: quiet, no Arq retry.
        logger.info("review.skipped_budget", run_id=run_id)
    except (LLMRateLimitError, LLMTimeoutError):
        # Transient provider error - let Arq retry the review job (max_tries) instead of
        # silently dropping this run's verdict + skill feedback.
        logger.warning("review.transient_error_retrying", run_id=run_id)
        raise
    except Exception as exc:
        logger.error("review.failed", run_id=run_id, error=str(exc))


async def owner_is_deleted(db: AsyncSession, user_id: str) -> bool:
    """True if the run's owner is soft-deleted (BE-14b); an unscoped read."""
    deleted_at = (
        await db.execute(
            select(User.deleted_at).where(User.id == user_id).execution_options(**_UNSCOPED)
        )
    ).scalar_one_or_none()
    return deleted_at is not None


async def build_denylist(db: AsyncSession, user_id: str) -> PiiDenylist:
    """Exact-match PII denylist from the user's own profile (name, email, phone, city)."""
    user = (
        await db.execute(select(User).where(User.id == user_id).execution_options(**_UNSCOPED))
    ).scalar_one_or_none()
    settings_row = await db.get(UserSettings, user_id)
    profile = settings_row.candidate_profile if settings_row else None
    profile = profile if isinstance(profile, dict) else {}

    def field(key: str) -> str | None:
        value = profile.get(key)
        return value if isinstance(value, str) else None

    location = field("location") or ""
    return PiiDenylist.from_profile(
        full_name=field("full_name") or (user.full_name if user else None),
        email=field("email") or (user.email if user else None),
        phone=field("phone"),
        city=field("city") or location.split(",")[0].strip() or None,
    )


async def downgrade_application(db: AsyncSession, traj: RunTrajectory, verdict: Any) -> bool:
    """Apply the one-way rule: a non-success verdict turns APPLIED into UNCONFIRMED, never more.

    Only an APPLIED status that came from the engine's own claim (``outcome ==
    submitted_confirmed``) is eligible. Any other outcome (``submitted_unconfirmed``,
    ``user_confirmed``, a manual FAILED to APPLIED edit keeping ``not_submitted``...) means a
    human decided; a re-review must not undo it.
    """
    if not isinstance(verdict, RunVerdictResult):
        return False
    app = await db.get(Application, traj.application_id)
    if app is None or app.outcome != "submitted_confirmed":
        return False
    new_status = downgrade_status(app.status, verdict)
    if new_status == app.status:
        return False
    app.status = new_status
    app.outcome = "submitted_unconfirmed"
    app.applied_at = None  # never counted as applied
    note = "Harness review found no confirmation evidence: check your email or the site."
    app.notes = f"{app.notes}\n{note}".strip() if app.notes else note
    await db.commit()
    logger.warning("review.application_downgraded", application_id=app.id, run_id=traj.id)
    return True


async def _score_skills_from_verdict(
    db: AsyncSession,
    traj: RunTrajectory,
    verdict: Any,
    failure_class: FailureClass | str | None = None,
    *,
    will_retry: bool = False,
) -> None:
    """Close the self-evolving loop: credit/blame the skills used, with strict credit assignment.

    +1 on success, -1 only for skill-relevant failure classes; CAPTCHA/2FA/LLM/infra/budget/
    account/closed-posting runs and non-final attempts never move a score. Idempotent per run.
    """
    await score_run_skills(db, traj, verdict, failure_class, will_retry=will_retry)
