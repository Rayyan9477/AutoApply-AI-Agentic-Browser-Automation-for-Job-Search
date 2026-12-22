"""Manually entered jobs (``platform="manual"``): the user pastes a posting in by hand."""

import uuid

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AutoApplyError
from app.models.job import Job
from app.schemas.job import MANUAL_PLATFORM as MANUAL_PLATFORM  # re-exported: the shared constant
from app.schemas.job import ManualJobCreate

logger = structlog.get_logger(__name__)

MAX_MANUAL_JOBS_PER_USER = 500


class ManualJobLimitError(AutoApplyError):
    """The user already stores the maximum number of manual jobs (HTTP 409)."""

    status_code = 409

    def __init__(self) -> None:
        super().__init__(
            f"You can store at most {MAX_MANUAL_JOBS_PER_USER} manually added jobs. "
            "Delete some before adding more.",
            code="MANUAL_JOB_LIMIT",
        )


async def create_manual_job(db: AsyncSession, user_id: str, data: ManualJobCreate) -> Job:
    """Insert a tenant-scoped manual job.

    The URL is stored verbatim (already validated http/https) and never fetched. The ``url``
    column is NOT NULL, so a missing URL is stored as ``""``.
    """
    count = await db.scalar(
        select(func.count()).select_from(Job).where(Job.platform == MANUAL_PLATFORM)
    )
    if (count or 0) >= MAX_MANUAL_JOBS_PER_USER:
        raise ManualJobLimitError
    job = Job(
        user_id=user_id,
        platform=MANUAL_PLATFORM,
        platform_job_id=uuid.uuid4().hex,
        title=data.title,
        company=data.company,
        location=data.location or "",
        url=data.url or "",
        description=data.description,
        status="new",
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    logger.info("job_manual_created", job_id=job.id, has_url=bool(data.url))
    return job
