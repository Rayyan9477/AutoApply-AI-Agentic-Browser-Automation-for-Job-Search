"""Admin/health routes (superuser-only): harness-detected system issues and run review.

Harness views are cross-tenant by design (``skip_tenant_filter``); they return summaries only
(no steps, cells, signals or screenshots) and are mounted behind ``require_superuser``.
"""

from typing import Any

import structlog
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SuperUser, get_db
from app.core.exceptions import RecordNotFoundError
from app.core.harness.skills import _enforce_cap
from app.db.tenant import tenant_bypass
from app.models.enums import FailureClass, RunVerdictResult, SkillStatus
from app.models.harness import (
    DomainSkill,
    RunDiagnosis,
    RunTrajectory,
    RunVerdict,
    SystemIssue,
)
from app.schemas.admin import (
    DiagnosisAdminResponse,
    SkillAdminResponse,
    SystemIssueResponse,
    TrajectoryAdminResponse,
    VerdictAdminResponse,
)

logger = structlog.get_logger(__name__)
router = APIRouter()

_UNSCOPED = {"skip_tenant_filter": True}
_MAX_LIMIT = 500

Limit = Query(100, ge=1)
Offset = Query(0, ge=0)


def _page(query: Any, order: Any, limit: int, offset: int) -> Any:
    return query.order_by(order).limit(min(limit, _MAX_LIMIT)).offset(offset)


@router.get(
    "/system-issues",
    response_model=list[SystemIssueResponse],
    summary="List harness-detected system issues",
)
async def list_system_issues(
    status: str | None = None,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
) -> list[SystemIssue]:
    """Return recent SystemIssue rows (global; SystemIssue is not tenant-scoped)."""
    query = select(SystemIssue)
    if status:
        query = query.where(SystemIssue.status == status)
    query = query.order_by(SystemIssue.detected_at.desc()).limit(min(limit, 500))
    return list((await db.execute(query)).scalars().all())


@router.post(
    "/system-issues/{issue_id}/resolve",
    response_model=SystemIssueResponse,
    summary="Mark a system issue resolved",
)
async def resolve_system_issue(
    issue_id: str, admin: SuperUser, db: AsyncSession = Depends(get_db)
) -> SystemIssue:
    issue = await db.get(SystemIssue, issue_id)
    if issue is None:
        raise RecordNotFoundError("SystemIssue", issue_id)
    issue.status = "resolved"
    await db.commit()
    await db.refresh(issue)
    logger.info("admin.issue_resolved", issue_id=issue_id, admin_id=admin.id)
    return issue


@router.get(
    "/harness/trajectories",
    response_model=list[TrajectoryAdminResponse],
    summary="List run trajectories (summaries)",
)
async def list_trajectories(
    ats_family: str | None = None,
    failure_class: FailureClass | None = None,
    outcome: str | None = None,
    user_id: str | None = None,
    limit: int = Limit,
    offset: int = Offset,
    db: AsyncSession = Depends(get_db),
) -> list[RunTrajectory]:
    query = select(RunTrajectory).execution_options(**_UNSCOPED)
    if ats_family:
        query = query.where(RunTrajectory.ats_family == ats_family)
    if failure_class:
        query = query.where(RunTrajectory.failure_class == failure_class)
    if outcome:
        query = query.where(RunTrajectory.outcome == outcome)
    if user_id:
        query = query.where(RunTrajectory.user_id == user_id)
    query = _page(query, RunTrajectory.created_at.desc(), limit, offset)
    return list((await db.execute(query)).scalars().all())


@router.get(
    "/harness/verdicts",
    response_model=list[VerdictAdminResponse],
    summary="List harness verdicts",
)
async def list_verdicts(
    verdict: RunVerdictResult | None = None,
    source: str | None = None,
    limit: int = Limit,
    offset: int = Offset,
    db: AsyncSession = Depends(get_db),
) -> list[RunVerdict]:
    query = select(RunVerdict).execution_options(**_UNSCOPED)
    if verdict:
        query = query.where(RunVerdict.verdict == verdict)
    if source:
        query = query.where(RunVerdict.source == source)
    query = _page(query, RunVerdict.created_at.desc(), limit, offset)
    return list((await db.execute(query)).scalars().all())


@router.get(
    "/harness/diagnoses",
    response_model=list[DiagnosisAdminResponse],
    summary="List failure diagnoses",
)
async def list_diagnoses(
    failure_class: FailureClass | None = None,
    limit: int = Limit,
    offset: int = Offset,
    db: AsyncSession = Depends(get_db),
) -> list[RunDiagnosis]:
    query = select(RunDiagnosis).execution_options(**_UNSCOPED)
    if failure_class:
        query = query.where(RunDiagnosis.failure_class == failure_class)
    query = _page(query, RunDiagnosis.created_at.desc(), limit, offset)
    return list((await db.execute(query)).scalars().all())


@router.get(
    "/harness/skills",
    response_model=list[SkillAdminResponse],
    summary="List distilled skills (all users)",
)
async def list_skills(
    status: SkillStatus | None = None,
    domain: str | None = None,
    user_id: str | None = None,
    limit: int = Limit,
    offset: int = Offset,
    db: AsyncSession = Depends(get_db),
) -> list[DomainSkill]:
    query = select(DomainSkill).execution_options(**_UNSCOPED)
    if status:
        query = query.where(DomainSkill.status == status)
    if domain:
        query = query.where(DomainSkill.domain == domain)
    if user_id:
        query = query.where(DomainSkill.user_id == user_id)
    query = _page(query, DomainSkill.created_at.desc(), limit, offset)
    return list((await db.execute(query)).scalars().all())


async def _set_skill_status(
    db: AsyncSession, skill_id: str, status: SkillStatus, admin_id: str
) -> DomainSkill:
    with tenant_bypass():
        skill = (
            await db.execute(
                select(DomainSkill).where(DomainSkill.id == skill_id).execution_options(**_UNSCOPED)
            )
        ).scalar_one_or_none()
        if skill is None:
            raise RecordNotFoundError("DomainSkill", skill_id)
        skill.status = status
        await db.commit()
        await db.refresh(skill)
        if status == SkillStatus.ACTIVE:
            await _enforce_cap(db, skill.user_id, skill.domain)
            await db.refresh(skill)
    logger.info("admin.skill_status", skill_id=skill_id, status=str(status), admin_id=admin_id)
    return skill


@router.post(
    "/harness/skills/{skill_id}/approve",
    response_model=SkillAdminResponse,
    summary="Approve a candidate (or retired) skill so it is injected into runs",
)
async def approve_skill(
    skill_id: str, admin: SuperUser, db: AsyncSession = Depends(get_db)
) -> DomainSkill:
    return await _set_skill_status(db, skill_id, SkillStatus.ACTIVE, admin.id)


@router.post(
    "/harness/skills/{skill_id}/retire",
    response_model=SkillAdminResponse,
    summary="Retire a skill so it is no longer injected",
)
async def retire_skill(
    skill_id: str, admin: SuperUser, db: AsyncSession = Depends(get_db)
) -> DomainSkill:
    return await _set_skill_status(db, skill_id, SkillStatus.RETIRED, admin.id)
