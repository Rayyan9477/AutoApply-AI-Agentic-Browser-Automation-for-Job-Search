"""Pydantic schemas for job-related API requests and responses."""

from typing import Annotated, Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.core.doc_extract import strip_controls
from app.core.job_discovery.url_safety import safe_http_url
from app.schemas.types import UTCDatetime

# Keys the board platforms actually read (see platforms/*._build_filter_instructions).
ALLOWED_FILTER_KEYS = frozenset(
    {"date_posted", "salary", "job_type", "experience_level", "company_rating", "remote"}
)
MAX_FILTER_VALUE_CHARS = 40


class JobSearchRequest(BaseModel):
    """Request body for multi-platform job search."""

    query: str = Field(..., min_length=1, max_length=300)
    location: str = Field(default="", max_length=200)
    # Exa is the primary source; board platforms (linkedin/indeed/glassdoor) drive a real
    # browser, so they are opt-in. An empty list searches nothing.
    platforms: list[Annotated[str, StringConstraints(max_length=32)]] = Field(
        default_factory=lambda: ["exa"], max_length=6
    )
    filters: dict[str, Any] = Field(default_factory=dict)
    limit: int = Field(default=20, ge=1, le=100)

    @field_validator("filters")
    @classmethod
    def _bounded_filters(cls, v: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(v) - ALLOWED_FILTER_KEYS)
        if unknown:
            raise ValueError(f"Unsupported filter(s): {', '.join(unknown)[:100]}")
        for key, val in v.items():
            if isinstance(val, str):
                if len(val) > MAX_FILTER_VALUE_CHARS:
                    raise ValueError(f"Filter '{key}' is too long")
            elif not isinstance(val, bool | int | float):
                raise ValueError(f"Filter '{key}' must be a string, number or boolean")
        return v


class JobListingResponse(BaseModel):
    """Single job listing in API responses."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    platform: str
    platform_job_id: str
    title: str
    company: str
    location: str
    url: str | None = None
    description: str
    salary_range: str | None = None
    job_type: str | None = None
    remote: bool = False
    posted_date: UTCDatetime | None = None
    experience_level: str | None = None
    match_score: float | None = None
    skills_required: dict[str, Any] | None = None
    status: str
    created_at: UTCDatetime
    updated_at: UTCDatetime

    @field_validator("url", mode="before")
    @classmethod
    def _http_only(cls, v: str | None) -> str | None:
        return safe_http_url(v, context="response")


class JobListResponse(BaseModel):
    """Paginated list of job listings (also the ``POST /jobs/search`` response)."""

    items: list[JobListingResponse]
    total: int
    page: int
    page_size: int
    has_next: bool
    # Search only: one "<platform>: <error>" per source that failed, so a failed board is
    # distinguishable from "no jobs found". Always empty for plain listing.
    warnings: list[str] = Field(default_factory=list)


class JobSearchResponse(JobListResponse):
    """``POST /jobs/search`` response; ``search_id``/``pending_boards`` are set when board
    searches were handed to the background worker (their results arrive over the WebSocket)."""

    search_id: str | None = None
    pending_boards: list[str] = Field(default_factory=list)


class JobAnalysisResponse(BaseModel):
    """Response for job analysis endpoint."""

    job_id: str
    match_score: float
    skill_match: float
    keyword_match: float
    missing_skills: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    needs_resume: bool = False


MANUAL_PLATFORM = "manual"
_MAX_MANUAL_URL_CHARS = 2000


class ManualJobCreate(BaseModel):
    """Body of ``POST /jobs/manual``: a job the user pasted in by hand.

    The optional URL is stored for the user's reference only and is NEVER fetched server-side.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(..., min_length=1, max_length=300)
    company: str = Field(..., min_length=1, max_length=200)
    description: str = Field(..., min_length=1, max_length=20000)
    url: str | None = Field(default=None, max_length=_MAX_MANUAL_URL_CHARS)
    location: str | None = Field(default=None, max_length=200)

    @field_validator("title", "company", "description", "location", mode="before")
    @classmethod
    def _no_control_chars(cls, v: object) -> object:
        """PostgreSQL rejects U+0000 in text columns (SQLite accepts it): strip C0 controls."""
        return strip_controls(v) if isinstance(v, str) else v

    @field_validator("url")
    @classmethod
    def _http_url_only(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        try:
            parsed = urlparse(v)
            ok = parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)
        except ValueError:
            ok = False
        if not ok or any(c.isspace() or ord(c) < 32 for c in v):
            raise ValueError("Enter a valid web address starting with http:// or https://")
        return v
