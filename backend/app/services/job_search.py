"""Job search and management service.

Handles job CRUD operations, search orchestration across platform
scrapers, and ATS-based job analysis.
"""

import asyncio
from dataclasses import dataclass, field

import structlog
from arq.connections import ArqRedis
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.config.settings import Environment, get_settings
from app.core.automation.gate import (
    BOARDS_MESSAGE,
    FeatureDisabledError,
    boards_enabled,
    require_boards,
)
from app.core.automation.platforms import platform_registry
from app.core.automation.platforms.base import JobListing
from app.core.exceptions import LLMBudgetExceededError, RecordNotFoundError
from app.core.job_discovery.exa_search import ExaJobSearch
from app.core.llm.budget import assert_within_budget
from app.core.llm.client import LLMResponse
from app.core.llm.usage_tracker import persist_usage_for_user
from app.models.enums import LLMPurpose
from app.models.job import Job
from app.models.resume import Resume
from app.observability.metrics import job_searches_total, jobs_found_total
from app.schemas.job import (
    JobAnalysisResponse,
    JobListingResponse,
    JobListResponse,
    JobSearchRequest,
    JobSearchResponse,
)
from app.services.dispatch import enqueue_board_search
from app.services.exa_quota import ExaQuotaError, consume_exa_quota, exa_cost_per_search
from app.services.job_persist import persist_listings

logger = structlog.get_logger(__name__)


UNAVAILABLE_COPY = "Job search is temporarily unavailable. Please try again."
BOARD_UNAVAILABLE_COPY = "This source is temporarily unavailable."
NEEDS_RESUME_COPY = "Upload a resume to see your match."


def _platform_warning(platform: str, exc: Exception) -> str:
    """User-safe ``"<platform>: <fixed copy>"``; the raw reason is logged by the caller only."""
    logger.info("job_search.warning_suppressed_detail", platform=platform, error=str(exc)[:300])
    return f"{platform}: {UNAVAILABLE_COPY}"


@dataclass
class BoardOutcome:
    """Result of one board's search: listings plus a ``done|failed|timeout`` status."""

    name: str
    listings: list[JobListing] = field(default_factory=list)
    status: str = "done"
    error: str | None = None  # the ``"<platform>: <reason>"`` warning when not ``done``


def _budget_error(exc: BaseException | None) -> LLMBudgetExceededError | None:
    """The budget error behind ``exc`` (the platform layer wraps it in a ``SearchError``)."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, LLMBudgetExceededError):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None


async def _search_board(
    name: str, request: JobSearchRequest, timeout_s: float, user_id: str | None = None
) -> BoardOutcome:
    """Run one board platform's search, capped at ``timeout_s``; a failure becomes an outcome."""
    require_boards()  # defense in depth: a direct worker call cannot slip past the kill switch
    try:
        platform = platform_registry.create(name)
        listings: list[JobListing] = await asyncio.wait_for(
            platform.search(
                query=request.query,
                location=request.location,
                filters=request.filters or None,
                user_id=user_id,
            ),
            timeout=timeout_s,
        )
    except TimeoutError:  # asyncio.TimeoutError is the builtin since 3.11
        logger.warning("job_search.platform_timeout", platform=name, timeout_s=timeout_s)
        return BoardOutcome(name, [], "timeout", f"{name}: timed out after {timeout_s}s")
    except Exception as exc:
        if _budget_error(exc) is not None:
            logger.warning("job_search.platform_budget_exceeded", platform=name)
            return BoardOutcome(name, [], "failed", f"{name}: monthly LLM budget reached")
        logger.error("job_search.platform_search_failed", platform=name, error=str(exc))
        return BoardOutcome(name, [], "failed", _platform_warning(name, exc))
    logger.info("job_search.platform_results", platform=name, count=len(listings))
    job_searches_total.labels(platform=name).inc()
    jobs_found_total.labels(platform=name).inc(len(listings))
    return BoardOutcome(name, listings)


async def _search_exa(
    request: JobSearchRequest, user_id: str, redis: Redis | None = None
) -> tuple[list[JobListing], str | None]:
    """Exa semantic search (the primary source); a failure or missing setup becomes a warning."""
    try:
        api_key = get_settings().exa_api_key.get_secret_value()
        exa = ExaJobSearch(api_key=api_key)
        if not exa.available:  # a dead default source must not look like "no jobs found"
            reason = "exa-py package not installed" if api_key else "exa api key not configured"
            logger.warning("job_search.exa_unavailable", reason=reason)
            return [], f"exa: {UNAVAILABLE_COPY}"
        await assert_within_budget(user_id)  # 402/503 before any paid Exa call
        await consume_exa_quota(redis, user_id)  # over the daily cap raises (429)
        listings = await exa.search_jobs(
            query=request.query,
            location=request.location,
            num_results=min(request.limit, 10),
        )
    except (ExaQuotaError, LLMBudgetExceededError):
        raise
    except Exception as exc:
        logger.warning("job_search.exa_failed", error=str(exc))
        return [], _platform_warning("exa", exc)
    await persist_usage_for_user(
        user_id,
        LLMResponse(content="", model="exa-search", provider="exa", cost_usd=exa_cost_per_search),
        purpose=LLMPurpose.JOB_SEARCH,
    )
    logger.info("job_search.exa_results", count=len(listings))
    job_searches_total.labels(platform="exa").inc()
    jobs_found_total.labels(platform="exa").inc(len(listings))
    return listings, None


async def _exa_outcome(
    request: JobSearchRequest, user_id: str, redis: Redis | None
) -> BoardOutcome:
    listings, warning = await _search_exa(request, user_id, redis)
    return BoardOutcome("exa", listings, "failed" if warning else "done", warning)


async def search_jobs(
    db: AsyncSession,
    request: JobSearchRequest,
    user_id: str,
    pool: ArqRedis | None = None,
) -> JobSearchResponse:
    """Search the selected sources and persist the results.

    Only the platforms in ``request.platforms`` run: ``"exa"`` is Exa semantic search (the
    primary source, listed first in the results) and any other name is a registered board
    platform. Boards drive a real browser: with an Arq ``pool`` (and a live worker) they are
    handed to the ``search_boards`` task and the response returns at once with a ``search_id``
    and ``pending_boards`` (their results arrive over the WebSocket and the status endpoint,
    not in ``warnings``). Without a pool, a worker, or when the enqueue fails, they run inline
    exactly as before, concurrently, each capped at ``settings.browser.search_timeout_s``.
    A failing, timed-out or unknown source is skipped and reported in ``warnings``
    (``"<platform>: <reason>"``). An empty selection searches nothing.
    """
    logger.info(
        "job_search_requested",
        query=request.query,
        location=request.location,
        platforms=request.platforms,
        limit=request.limit,
    )

    selected = list(dict.fromkeys(request.platforms))  # de-duplicated, order kept
    if not selected:
        logger.warning("job_search.no_platforms_selected")
        return JobSearchResponse(
            items=[],
            total=0,
            page=1,
            page_size=request.limit,
            has_next=False,
            warnings=["No platforms selected"],
        )

    if any(name != "exa" for name in selected) and not boards_enabled():
        raise FeatureDisabledError(BOARDS_MESSAGE)  # reject, never silently strip

    warnings: list[str] = []
    boards: list[str] = []
    for name in selected:
        if name == "exa":
            continue
        if platform_registry.has(name):
            boards.append(name)
        else:
            logger.warning("job_search.platform_not_registered", platform=name)
            warnings.append(f"{name}: unknown platform")

    search_id: str | None = None
    if boards and pool is not None:
        try:
            queued = await enqueue_board_search(pool, user_id, request, boards)
        except Exception as exc:
            logger.warning("job_search.enqueue_failed", error=str(exc))
            warnings.append("boards: queue unavailable, searched inline")
            queued = None
        if queued is not None:
            search_id = queued[0]

    pending = boards if search_id else []
    inline_boards = [] if search_id else boards
    if inline_boards and get_settings().environment == Environment.PRODUCTION:
        # The API image has no browser: never launch one inside the API process in production.
        logger.warning("job_search.inline_boards_blocked_in_production", boards=inline_boards)
        warnings.extend(f"{b}: {BOARD_UNAVAILABLE_COPY}" for b in inline_boards)
        inline_boards = []
    timeout_s = get_settings().browser.search_timeout_s
    sources = (["exa"] if "exa" in selected else []) + inline_boards
    outcomes = await asyncio.gather(
        *(
            _exa_outcome(request, user_id, pool)
            if name == "exa"
            else _search_board(name, request, timeout_s, user_id)
            for name in sources
        )
    )

    batches: list[tuple[str, list[JobListing]]] = []
    for outcome in outcomes:
        if outcome.error:
            warnings.append(outcome.error)
        batches.append((outcome.name, outcome.listings))
    all_jobs = await persist_listings(db, user_id, batches)

    limited = all_jobs[: request.limit]
    return JobSearchResponse(
        items=[JobListingResponse.model_validate(j) for j in limited],
        total=len(all_jobs),
        page=1,
        page_size=request.limit,
        has_next=len(all_jobs) > request.limit,
        warnings=warnings,
        search_id=search_id,
        pending_boards=pending,
    )


async def list_jobs(
    db: AsyncSession,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    status: str | None = None,
) -> JobListResponse:
    """List jobs with pagination and optional status filter.

    Args:
        db: Async database session.
        page: Page number (1-indexed).
        page_size: Items per page.
        status: Optional status filter.

    Returns:
        Paginated job list response.
    """
    page_size = min(page_size, MAX_PAGE_SIZE)
    offset = (page - 1) * page_size

    query = select(Job)
    count_query = select(func.count(Job.id))

    if status:
        query = query.where(Job.status == status)
        count_query = count_query.where(Job.status == status)

    query = query.order_by(Job.created_at.desc()).offset(offset).limit(page_size)

    result = await db.execute(query)
    jobs = list(result.scalars().all())

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    items = [JobListingResponse.model_validate(j) for j in jobs]

    return JobListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        has_next=(page * page_size) < total,
    )


async def get_job(db: AsyncSession, job_id: str) -> Job:
    """Get a single job by ID.

    Args:
        db: Async database session.
        job_id: UUID of the job.

    Returns:
        The Job model instance.

    Raises:
        RecordNotFoundError: If job does not exist.
    """
    result = await db.execute(select(Job).where(Job.id == job_id))
    job = result.scalar_one_or_none()
    if job is None:
        raise RecordNotFoundError("Job", job_id)
    return job


async def delete_job(db: AsyncSession, job_id: str) -> None:
    """Delete a job by ID.

    Args:
        db: Async database session.
        job_id: UUID of the job to delete.

    Raises:
        RecordNotFoundError: If job does not exist.
    """
    job = await get_job(db, job_id)
    await db.delete(job)
    await db.commit()
    logger.info("job_deleted", job_id=job_id)


async def analyze_job(
    db: AsyncSession,
    job_id: str,
    resume_id: str | None = None,
) -> JobAnalysisResponse:
    """Analyze job-candidate match using ATS scoring.

    If a resume_id is provided, loads the resume, runs the shared ATS engine
    (skills, keywords, experience, education) and persists the overall score
    as ``job.match_score``. Falls back to placeholder scores when spaCy is not
    available or no resume is given.

    Args:
        db: Async database session.
        job_id: UUID of the job to analyze.
        resume_id: Optional UUID of the resume to score against.

    Returns:
        Job analysis with match scores and suggestions.

    Raises:
        RecordNotFoundError: If job does not exist.
    """
    job = await get_job(db, job_id)
    logger.info("job_analysis_requested", job_id=job_id, title=job.title)

    # If no resume provided, return placeholder scores
    if not resume_id:
        return JobAnalysisResponse(
            job_id=job.id,
            match_score=0.0,
            skill_match=0.0,
            keyword_match=0.0,
            missing_skills=[],
            needs_resume=True,
            suggestions=[NEEDS_RESUME_COPY],
        )

    # Load resume
    resume_result = await db.execute(
        select(Resume).where(Resume.id == resume_id),
    )
    resume = resume_result.scalar_one_or_none()
    if resume is None:
        raise RecordNotFoundError("Resume", resume_id)

    resume_text = resume.content_text or ""
    if not resume_text:
        return JobAnalysisResponse(
            job_id=job.id,
            match_score=0.0,
            skill_match=0.0,
            keyword_match=0.0,
            missing_skills=[],
            suggestions=[
                "We could not read text from this resume. Please upload it again.",
            ],
        )

    # Shared ATS engine: cached spaCy pipeline + extracted candidate profile. CPU-bound, so it
    # runs in a worker thread instead of blocking the event loop. Imported lazily so spaCy is
    # not loaded at app start-up and a missing install degrades to the placeholder below.
    try:
        from app.core.ats.engine import score_resume_against_job

        details = await asyncio.to_thread(score_resume_against_job, resume_text, job)
        job.match_score = details.overall_score
        await db.commit()
        logger.info("job_analysis.scored", job_id=job.id, match_score=details.overall_score)

        return JobAnalysisResponse(
            job_id=job.id,
            match_score=details.overall_score,
            skill_match=details.skill_score,
            keyword_match=details.keyword_score,
            missing_skills=details.missing_required_skills,
            suggestions=details.improvement_suggestions,
        )

    except (ImportError, OSError) as exc:
        logger.warning(
            "job_analysis.spacy_unavailable",
            error=str(exc),
        )
        return JobAnalysisResponse(
            job_id=job.id,
            match_score=0.0,
            skill_match=0.0,
            keyword_match=0.0,
            missing_skills=[],
            suggestions=["Match scoring is temporarily unavailable. Please try again later."],
        )
