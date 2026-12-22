"""Application tracking database model."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, Float, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.models.base import (
    Base,
    TenantMixin,
    TimestampMixin,
    UTCDateTime,
    UUIDPrimaryKeyMixin,
    pg_enum,
)
from app.models.enums import ApplicationStatus, ApplyMode

if TYPE_CHECKING:
    from app.models.job import Job
    from app.models.resume import Resume


class Application(UUIDPrimaryKeyMixin, TimestampMixin, TenantMixin, Base):
    """A job application submitted or queued for submission."""

    __tablename__ = "applications"
    __table_args__ = (
        Index("ix_application_status", "status"),
        Index("ix_application_job_id", "job_id"),
        # At most one ACTIVE application per (user, job): prevents duplicate auto-applies.
        # Terminal states (rejected/withdrawn/failed/simulated) are excluded so a user may
        # re-apply. Keep in sync with migration 0007 and services.application._TERMINAL_STATES.
        Index(
            "uq_app_active_job",
            "user_id",
            "job_id",
            unique=True,
            sqlite_where=text("status NOT IN ('rejected', 'withdrawn', 'failed', 'simulated')"),
            postgresql_where=text("status NOT IN ('rejected', 'withdrawn', 'failed', 'simulated')"),
        ),
    )

    # Foreign keys
    job_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    resume_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("resumes.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Application state
    status: Mapped[ApplicationStatus] = mapped_column(
        pg_enum(ApplicationStatus, "application_status"),
        nullable=False,
        default=ApplicationStatus.QUEUED,
    )
    apply_mode: Mapped[ApplyMode] = mapped_column(
        pg_enum(ApplyMode, "apply_mode"), nullable=False, default=ApplyMode.REVIEW
    )

    # Scoring
    ats_score: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Documents
    cover_letter_path: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # Timestamps
    applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    response_date: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    # Metadata
    # ``notes`` is system-only (worker/reaper failure, simulated, owner-deleted); the user's own
    # notes live in ``user_notes`` so a system write can never overwrite what they typed.
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    browser_screenshots: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)

    # Live-apply evidence (set by the worker only): what the site showed after submit.
    confirmation_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(40), nullable=True)
    submission_evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    # Relationships
    job: Mapped["Job"] = relationship(back_populates="applications")
    resume: Mapped["Resume | None"] = relationship(back_populates="applications")

    @validates("confirmation_id", "outcome")
    def _cap_evidence_strings(self, key: str, value: str | None) -> str | None:
        """Page-derived text must not overflow its VARCHAR on PostgreSQL (SQLite ignores widths)."""
        limit = {"confirmation_id": 200, "outcome": 40}[key]
        return value[:limit] if isinstance(value, str) else value

    def __repr__(self) -> str:
        return f"<Application(id={self.id}, job_id={self.job_id}, status='{self.status}')>"
