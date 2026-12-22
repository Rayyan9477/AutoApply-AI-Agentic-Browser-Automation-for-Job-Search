"""Persistence of scraped listings: identity derivation, dedup and commit.

Shared by the inline search path (``services.job_search``) and the Arq ``search_boards`` task.
"""

import hashlib
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.automation.platforms.base import JobListing
from app.core.job_discovery.url_safety import safe_http_url
from app.models.job import Job

logger = structlog.get_logger(__name__)


def _job_identity(job: Job) -> str:
    """Stable, non-empty ``platform_job_id`` for a scraped listing.

    Browser-scraped listings often arrive with a blank id (the agent returned no ``id`` field);
    without a stable value distinct listings collide on the ``(user, platform, platform_job_id)``
    unique constraint AND collapse during dedup. Derive one from the URL (hashed, so it fits the
    column and is stable) when the id is blank.
    """
    pid = (job.platform_job_id or "").strip()
    if pid:
        return pid
    url = (job.url or "").strip()
    if url:
        return "url:" + hashlib.sha1(url.encode()).hexdigest()[:16]
    return ""


def _listing_to_job(listing: JobListing, user_id: str) -> Job:
    """Convert a platform ``JobListing`` to a ``Job`` database model.

    Args:
        listing: Normalized job listing from a platform scraper.

    Returns:
        A new unsaved ``Job`` model instance.
    """
    salary_range: str | None = None
    if listing.salary_min is not None and listing.salary_max is not None:
        salary_range = (
            f"{listing.salary_currency} " f"{listing.salary_min:,.0f} - {listing.salary_max:,.0f}"
        )
    elif listing.salary_min is not None:
        salary_range = f"{listing.salary_currency} {listing.salary_min:,.0f}+"
    elif listing.salary_max is not None:
        salary_range = f"Up to {listing.salary_currency} {listing.salary_max:,.0f}"

    skills_dict: dict[str, Any] | None = None
    if listing.skills_required or listing.skills_preferred:
        skills_dict = {
            "required": listing.skills_required,
            "preferred": listing.skills_preferred,
        }

    return Job(
        user_id=user_id,
        platform=listing.platform,
        platform_job_id=listing.platform_job_id,
        title=listing.title,
        company=listing.company,
        location=listing.location,
        # Column is NOT NULL, so a dropped (non-http/https) URL is stored as "".
        url=safe_http_url(listing.url, context="listing") or "",
        description=listing.description,
        salary_range=salary_range,
        job_type=listing.job_type or None,
        remote=listing.remote,
        skills_required=skills_dict,
        status="new",
    )


async def persist_listings(
    db: AsyncSession, user_id: str, batches: list[tuple[str, list[JobListing]]]
) -> list[Job]:
    """Convert, dedup and commit ``(platform_name, listings)`` batches; returns the saved jobs.

    Dedup is in memory against the user's existing jobs keyed by ``(platform, id)`` (blank ids
    fall back to a URL hash), so distinct listings never collapse and duplicates fold onto the
    existing row. A commit failure is logged, rolled back and yields ``[]``.
    """
    all_jobs: list[Job] = []
    existing_by_key: dict[tuple[str, str], Job] = {
        (j.platform, j.platform_job_id): j
        for j in (await db.execute(select(Job).where(Job.user_id == user_id))).scalars().all()
    }
    seen: set[tuple[str, str]] = set()

    def _register(job: Job) -> None:
        """Add a new job or fold it onto an already-known one; never append a duplicate."""
        ident = _job_identity(job)
        if not ident:  # no id and no url: can't key it; keep as-is (degenerate data)
            db.add(job)
            all_jobs.append(job)
            return
        # Persist the derived id so distinct blank-id listings don't collide on the unique index.
        job.platform_job_id = ident
        key = (job.platform, ident)
        if key in seen:
            return
        seen.add(key)
        existing = existing_by_key.get(key)
        if existing is not None:
            all_jobs.append(existing)
        else:
            db.add(job)
            existing_by_key[key] = job
            all_jobs.append(job)

    for name, listings in batches:
        for listing in listings:
            try:
                _register(_listing_to_job(listing, user_id))
            except Exception as exc:
                logger.warning(
                    "job_search.listing_conversion_failed",
                    platform=name,
                    listing_id=listing.platform_job_id,
                    error=str(exc),
                )

    if all_jobs:
        try:
            await db.commit()
            for job in all_jobs:
                await db.refresh(job)
        except Exception as exc:
            logger.error("job_search.commit_failed", error=str(exc))
            await db.rollback()
            return []
    return all_jobs
