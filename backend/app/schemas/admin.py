"""Admin/health schemas (superuser-only views)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from app.schemas.types import UTCDatetime


class SystemIssueResponse(BaseModel):
    """A harness-detected workflow/system anomaly."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str | None
    category: str
    severity: str
    signals: dict[str, Any]
    diagnosis: str
    status: str
    detected_at: UTCDatetime
    created_at: UTCDatetime


class TrajectoryAdminResponse(BaseModel):
    """A run trajectory summary for the harness review UI (no steps, cells or signals)."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    application_id: str
    platform: str
    ats_family: str | None
    host: str | None
    outcome: str | None
    failure_class: str | None
    stop_reason: str | None
    status: str
    tokens: int
    cost_usd: float
    duration_ms: int
    skills_used: list[str] | None
    created_at: UTCDatetime


class VerdictAdminResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    run_id: str
    verdict: str
    confidence: float
    reason: str
    judged_model: str | None
    source: str | None
    created_at: UTCDatetime


class DiagnosisAdminResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    run_id: str
    failure_class: str
    root_cause: str
    suggested_action: str | None
    created_at: UTCDatetime


class SkillAdminResponse(BaseModel):
    """A distilled skill with provenance, for admin review (approve/retire)."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    domain: str
    version: int
    content: str
    score: int
    status: str
    created_by: str | None
    source_run_id: str | None
    scope: str | None
    created_at: UTCDatetime
