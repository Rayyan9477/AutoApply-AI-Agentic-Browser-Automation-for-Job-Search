"""Self-evolving harness models: run trajectories, verdicts, diagnoses, skills, issues."""

from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.models.base import (
    Base,
    TenantMixin,
    TimestampMixin,
    UTCDateTime,
    UUIDPrimaryKeyMixin,
    pg_enum,
)
from app.models.enums import FailureClass, RunVerdictResult, SkillStatus


class RunTrajectory(UUIDPrimaryKeyMixin, TimestampMixin, TenantMixin, Base):
    """One recorded apply run: the agent's steps + token/cost/timing summary."""

    __tablename__ = "run_trajectories"
    __table_args__ = (Index("ix_run_traj_user_created", "user_id", "created_at"),)

    application_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    steps: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    screenshots: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    agent_self_report: Mapped[str | None] = mapped_column(Text, nullable=True)
    tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running")
    # IDs of the domain skills injected into this run's prompt — the verdict feeds back to
    # score them (the self-evolving feedback loop).
    skills_used: Mapped[list[str] | None] = mapped_column(JSON, nullable=True, default=list)
    # Live-apply evidence for the judge/diagnosis (all optional; older runs have none).
    signals: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(40), nullable=True)
    ats_family: Mapped[str | None] = mapped_column(String(40), nullable=True)
    host: Mapped[str | None] = mapped_column(String(255), nullable=True)
    history_key: Mapped[str | None] = mapped_column(String(500), nullable=True)
    failure_class: Mapped[FailureClass | None] = mapped_column(
        pg_enum(FailureClass, "failure_class"), nullable=True
    )
    stop_reason: Mapped[str | None] = mapped_column(String(20), nullable=True)

    _CAPS: ClassVar[dict[str, int]] = {
        "stop_reason": 20,
        "ats_family": 40,
        "host": 255,
        "history_key": 500,
        "outcome": 40,
    }

    @validates("stop_reason", "ats_family", "host", "history_key", "outcome")
    def _cap_strings(self, key: str, value: str | None) -> str | None:
        """Worker-written text is truncated to the column width (PG would reject an overflow)."""
        return value[: self._CAPS[key]] if isinstance(value, str) else value


class RunVerdict(UUIDPrimaryKeyMixin, TimestampMixin, TenantMixin, Base):
    """LLM-as-judge verdict on a run (independent of the agent's self-report)."""

    __tablename__ = "run_verdicts"

    # One verdict per run (migration 0013 dedupes legacy duplicates).
    run_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("run_trajectories.id", ondelete="CASCADE"), index=True, unique=True
    )
    verdict: Mapped[RunVerdictResult] = mapped_column(
        pg_enum(RunVerdictResult, "run_verdict"), nullable=False
    )
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    judged_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Who produced it: 'llm' | 'rule' | 'human' (NULL on legacy rows).
    source: Mapped[str | None] = mapped_column(String(20), nullable=True)


class RunDiagnosis(UUIDPrimaryKeyMixin, TimestampMixin, TenantMixin, Base):
    """Classified failure + root cause + suggested remediation for a non-success run."""

    __tablename__ = "run_diagnoses"

    run_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("run_trajectories.id", ondelete="CASCADE"), index=True, unique=True
    )
    failure_class: Mapped[FailureClass] = mapped_column(
        pg_enum(FailureClass, "failure_class"), nullable=False
    )
    root_cause: Mapped[str] = mapped_column(Text, nullable=False, default="")
    signals: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    suggested_action: Mapped[str | None] = mapped_column(String(200), nullable=True)


class DomainSkill(UUIDPrimaryKeyMixin, TimestampMixin, TenantMixin, Base):
    """Distilled site knowledge, PER USER and never shared across tenants (a shared table
    was a cross-tenant prompt-injection/privacy channel). PII-gated, scored, versioned."""

    __tablename__ = "domain_skills"
    __table_args__ = (
        Index("ix_domain_skill_user_domain_status", "user_id", "domain", "status"),
        UniqueConstraint("user_id", "domain", "version", name="uq_domain_skill_user_version"),
    )

    domain: Mapped[str] = mapped_column(String(100), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[SkillStatus] = mapped_column(
        pg_enum(SkillStatus, "skill_status"), nullable=False, default=SkillStatus.ACTIVE
    )
    pii_checked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Provenance of a distilled skill: the run it came from and how widely it applies
    # ('host' | 'ats_family' | NULL on legacy rows).
    source_run_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    scope: Mapped[str | None] = mapped_column(String(20), nullable=True)


class SkillFeedback(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A scored +/- signal (with a written reason) attached to a skill."""

    __tablename__ = "skill_feedback"

    skill_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("domain_skills.id", ondelete="CASCADE"), index=True
    )
    run_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    delta: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class SystemIssue(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A workflow/system anomaly detected by the harness (may be global or per-user)."""

    __tablename__ = "system_issues"
    __table_args__ = (Index("ix_system_issue_status_detected", "status", "detected_at"),)

    user_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    category: Mapped[str] = mapped_column(String(50), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="warning")
    signals: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    diagnosis: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    detected_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
