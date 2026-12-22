"""Pydantic schemas for application-related API requests and responses."""

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.core.doc_extract import strip_controls
from app.models.enums import ApplicationStatus as StatusEnum
from app.models.enums import ApplyMode as ApplyModeEnum

# Re-export the canonical enums (single source of truth: app.models.enums) under the
# names this module historically exposed, so existing importers keep working.
from app.schemas.types import UTCDatetime

_Id = Annotated[str, StringConstraints(min_length=1, max_length=64)]


class ApplicationCreate(BaseModel):
    """Request to create a single job application."""

    job_id: str
    # Omitted -> the user's newest base resume with extracted text (if any).
    resume_id: str | None = None
    # Omitted -> the user's ``UserSettings.apply_mode``.
    apply_mode: ApplyModeEnum | None = None


class ApplicationBatchCreate(BaseModel):
    """Request to create multiple job applications at once."""

    job_ids: list[_Id] = Field(..., min_length=1, max_length=50)
    # Omitted fields fall back exactly as in ApplicationCreate.
    resume_id: str | None = None
    apply_mode: ApplyModeEnum | None = None


class ApplicationBulkApprove(BaseModel):
    """Request to approve and enqueue a set of staged (batch) applications."""

    application_ids: list[_Id] = Field(..., min_length=1, max_length=50)


class ApplicationStatusUpdate(BaseModel):
    """Request to update application status."""

    status: StatusEnum
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("notes", mode="before")
    @classmethod
    def _no_control_chars(cls, v: object) -> object:
        """PostgreSQL rejects U+0000 in text columns: strip C0 controls."""
        return strip_controls(v) if isinstance(v, str) else v


class ApplicationNotesUpdate(BaseModel):
    """Request to set (or clear, with null) the user's own notes on an application."""

    model_config = ConfigDict(extra="forbid")

    # Required (but nullable) so ``{}`` or a wrong key is a 422, never a silent clear.
    user_notes: str | None = Field(..., max_length=2000)

    @field_validator("user_notes", mode="before")
    @classmethod
    def _no_control_chars(cls, v: object) -> object:
        """PostgreSQL rejects U+0000 in text columns: strip C0 controls."""
        return strip_controls(v) if isinstance(v, str) else v


InterventionActionLiteral = Literal["answer", "approve", "reject", "dismiss"]


class ApplicationIntervention(BaseModel):
    """A user's response to one pending human-in-the-loop request.

    New form: ``{request_id, action, answer?}`` (``answer`` is required for ``action=answer``).
    The legacy ``{response}`` form (a bare text answer to the application's only pending request)
    is still accepted.
    """

    model_config = ConfigDict(extra="forbid")

    request_id: str | None = Field(default=None, min_length=1, max_length=64)
    action: InterventionActionLiteral | None = None
    answer: str | None = Field(default=None, max_length=2000)
    response: str | None = Field(default=None, max_length=2000)  # legacy

    @field_validator("answer", "response", mode="before")
    @classmethod
    def _no_control_chars(cls, v: object) -> object:
        return strip_controls(v) if isinstance(v, str) else v

    @model_validator(mode="after")
    def _shape(self) -> "ApplicationIntervention":
        if self.request_id is None:
            if not (self.response and self.response.strip()):
                raise ValueError("request_id and action are required")
            return self
        if self.action is None:
            raise ValueError("action is required")
        if self.action == "answer" and not (self.answer and self.answer.strip()):
            raise ValueError("answer is required for action=answer")
        return self


class InterventionSummaryField(BaseModel):
    label: str
    value: str


class InterventionSummaryFile(BaseModel):
    name: str
    size: int


class InterventionSummary(BaseModel):
    fields: list[InterventionSummaryField] = Field(default_factory=list)
    files: list[InterventionSummaryFile] = Field(default_factory=list)


class InterventionRequestResponse(BaseModel):
    """A pending request (the same shape as the ``intervention_required`` WebSocket payload)."""

    request_id: str
    application_id: str
    kind: str
    prompt: str
    host: str = ""
    screenshot_url: str | None = None
    expires_at: str
    options: list[str] | None = None
    summary: InterventionSummary | None = None


class InterventionAccepted(BaseModel):
    accepted: bool = True
    resolved: bool = True  # legacy field of the old response body


class RunEvidenceResponse(BaseModel):
    """What the latest live run showed (``GET /applications/{id}/run``)."""

    outcome: str
    stop_reason: str | None = None
    confirmation_id: str | None = None
    confirmation_text: str | None = None
    failure_class: str | None = None
    failure_message: str | None = None
    final_url: str | None = None
    screenshots: list[str] = Field(default_factory=list)
    cost_usd: float | None = None
    duration_s: float | None = None
    steps: int | None = None
    started_at: str | None = None
    finished_at: str | None = None


_GENERIC_FAILURE = "The application could not be completed automatically. Apply on the site."
FAILURE_MESSAGES: dict[str, str] = {
    "login_failed": "We could not sign in to the site. Check the account and try again.",
    "session_expired": "The saved session expired. Re-import it and try again.",
    "captcha_wall": "The site showed a CAPTCHA that needed you. Apply manually or try again.",
    "twofa_required": "The site needed a verification code that was not provided in time.",
    "antibot_block": "The site blocked the automated browser. Apply on the site yourself.",
    "dom_drift": "The form did not look as expected. Apply on the site yourself.",
    "field_missing": "A required field could not be filled from your saved answers.",
    "agent_offtrack": "The assistant lost track of the form. Apply on the site yourself.",
    "loop": "The assistant got stuck repeating steps. Apply on the site yourself.",
    "llm_error": "The AI service failed during the run. Try again later.",
    "timeout": "The run took too long and was stopped before submitting.",
    "rate_limited": "The site asked us to slow down. Try again later.",
    "max_steps": "The application had too many steps and was stopped before submitting.",
    "domain_blocked": "The application page is not on an allowed site, so it was not opened.",
    "posting_closed": "This posting appears to be closed.",
    "account_required": "The site needs an account that has not been set up yet.",
    "upload_failed": "The resume could not be uploaded to the form.",
    "question_unanswered": "The form asked a question that could not be answered from your data.",
    "budget_exceeded": "The run reached its cost limit and was stopped before submitting.",
    "submit_unconfirmed": (
        "The application was sent but the site showed no confirmation. "
        "Check your email or the site, then mark the result."
    ),
    "submit_rejected": "The application was not submitted (stopped before the final submit).",
    "infra_error": "A technical problem stopped the run. Try again later.",
    "unknown": _GENERIC_FAILURE,
}


def failure_message(failure_class: object) -> str:
    """The user-facing explanation of a failure class (enum or string)."""
    key = str(getattr(failure_class, "value", failure_class) or "unknown")
    return FAILURE_MESSAGES.get(key, _GENERIC_FAILURE)


class ApplicationResponse(BaseModel):
    """Single application in API responses."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    job_id: str
    # Populated from the related job for display (avoids the frontend showing opaque IDs).
    job_title: str | None = None
    company: str | None = None
    job_url: str | None = None
    job_platform: str | None = None
    resume_id: str | None = None
    status: str
    apply_mode: str
    ats_score: float | None = None
    cover_letter_path: str | None = None
    applied_at: UTCDatetime | None = None
    response_date: UTCDatetime | None = None
    notes: str | None = None  # system note (failure/simulated/...); read-only for the user
    user_notes: str | None = None
    # What the site showed after submit (worker-set; null until a live run finished).
    confirmation_id: str | None = None
    outcome: str | None = None
    created_at: UTCDatetime
    updated_at: UTCDatetime


class CoverLetterResponse(BaseModel):
    """Result of generating a cover letter for an application."""

    application_id: str
    cover_letter_path: str | None = None


class CoverLetterTextResponse(BaseModel):
    """Plain text extracted from the stored cover-letter file."""

    text: str
    format: Literal["pdf", "docx"]


class ApplicationListResponse(BaseModel):
    """Paginated list of applications."""

    items: list[ApplicationResponse]
    total: int
    page: int
    page_size: int
    has_next: bool
