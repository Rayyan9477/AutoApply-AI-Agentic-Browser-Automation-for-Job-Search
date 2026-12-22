"""Pydantic schemas for user settings API requests and responses."""

from datetime import date
from enum import StrEnum
from typing import Annotated, Any, Literal, cast

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.core.doc_extract import strip_controls
from app.models.enums import ApplyMode


def _clean(value: object) -> object:
    """Trim and drop C0 controls (PostgreSQL rejects U+0000 in text/JSON)."""
    return strip_controls(value).strip() if isinstance(value, str) else value


_Country = Annotated[str, BeforeValidator(_clean), StringConstraints(min_length=2, max_length=100)]
_Question = Annotated[str, BeforeValidator(_clean), StringConstraints(min_length=1, max_length=300)]
_Answer = Annotated[str, BeforeValidator(_clean), StringConstraints(max_length=2000)]
_Heard = Annotated[str, BeforeValidator(_clean), StringConstraints(max_length=200)]


def _bounded(limit: int) -> StringConstraints:
    return StringConstraints(max_length=limit)


_P40 = Annotated[str, BeforeValidator(_clean), _bounded(40)]
_P100 = Annotated[str, BeforeValidator(_clean), _bounded(100)]
_P200 = Annotated[str, BeforeValidator(_clean), _bounded(200)]
_P254 = Annotated[str, BeforeValidator(_clean), _bounded(254)]
_P300 = Annotated[str, BeforeValidator(_clean), _bounded(300)]
_P500 = Annotated[str, BeforeValidator(_clean), _bounded(500)]
_P5000 = Annotated[str, BeforeValidator(_clean), _bounded(5000)]
_P20 = Annotated[str, BeforeValidator(_clean), _bounded(20)]

# Truncation limits for READ paths (keep in step with the annotations on the models below).
_PROFILE_LIMITS: dict[str, int] = {
    "full_name": 200,
    "email": 254,
    "phone": 40,
    "location": 200,
    "linkedin_url": 300,
    "github_url": 300,
    "summary": 5000,
}
_PROFILE_LISTS: dict[str, tuple[int, int]] = {  # name -> (max items, max item length)
    "skills": (200, 100),
    "certifications": (100, 200),
}
_EXPERIENCE_LIMITS = {"title": 200, "company": 200, "start_date": 40, "end_date": 40}
_EXPERIENCE_TEXT = 5000
_EXPERIENCE_RESP = (50, 500)
_EDUCATION_LIMITS = {"degree": 200, "institution": 200, "graduation_year": 40, "gpa": 20}
_MAX_EXPERIENCE = 50
_MAX_EDUCATION = 20


class WorkExperienceSchema(BaseModel):
    """A single work experience entry."""

    title: _P200 = ""
    company: _P200 = ""
    start_date: _P40 = ""
    end_date: _P40 = ""
    description: _P5000 = ""
    responsibilities: list[_P500] = Field(default_factory=list, max_length=50)


class EducationSchema(BaseModel):
    """A single education entry."""

    degree: _P200 = ""
    institution: _P200 = ""
    graduation_year: _P40 = ""
    gpa: _P20 | None = None


class CandidateProfileSchema(BaseModel):
    """Structured candidate profile for resume generation (bounded: it is user-supplied)."""

    full_name: _P200 = ""
    email: _P254 = ""
    phone: _P40 = ""
    location: _P200 = ""
    linkedin_url: _P300 = ""
    github_url: _P300 = ""
    summary: _P5000 = ""
    skills: list[_P100] = Field(default_factory=list, max_length=200)
    experience: list[WorkExperienceSchema] = Field(default_factory=list, max_length=50)
    education: list[EducationSchema] = Field(default_factory=list, max_length=20)
    certifications: list[_P200] = Field(default_factory=list, max_length=100)


def _clip(value: object, limit: int) -> object:
    return str(_clean(value))[:limit] if isinstance(value, str) else value


def _clip_list(value: object, items: int, length: int) -> object:
    if not isinstance(value, list):
        return value
    return [_clip(v, length) for v in value[:items]]


def clamp_candidate_profile(raw: dict[str, Any]) -> dict[str, Any]:
    """Truncate stored or parsed profile data to the write bounds (for READ paths: a row saved
    before the bounds existed must still load, not 500)."""
    out = dict(raw)
    for key, limit in _PROFILE_LIMITS.items():
        if key in out:
            out[key] = _clip(out[key], limit)
    for key, (items, length) in _PROFILE_LISTS.items():
        if key in out:
            out[key] = _clip_list(out[key], items, length)
    if isinstance(out.get("experience"), list):
        rows: list[Any] = []
        for row in out["experience"][:_MAX_EXPERIENCE]:
            if isinstance(row, dict):
                row = dict(row)
                for key, limit in _EXPERIENCE_LIMITS.items():
                    if key in row:
                        row[key] = _clip(row[key], limit)
                if "description" in row:
                    row["description"] = _clip(row["description"], _EXPERIENCE_TEXT)
                if "responsibilities" in row:
                    row["responsibilities"] = _clip_list(row["responsibilities"], *_EXPERIENCE_RESP)
            rows.append(row)
        out["experience"] = rows
    if isinstance(out.get("education"), list):
        rows = []
        for row in out["education"][:_MAX_EDUCATION]:
            if isinstance(row, dict):
                row = {k: _clip(v, _EDUCATION_LIMITS.get(k, 200)) for k, v in row.items()}
            rows.append(row)
        out["education"] = rows
    return out


class SettingsResponse(BaseModel):
    """Current user settings."""

    model_config = ConfigDict(from_attributes=True)

    apply_mode: str = "review"
    min_ats_score: float = 0.75
    max_parallel: int = 3
    preferred_provider: str = "openai"
    platforms_enabled: list[str] = Field(
        default_factory=lambda: ["linkedin", "indeed", "glassdoor"],
    )
    candidate_profile: CandidateProfileSchema = Field(
        default_factory=CandidateProfileSchema,
    )
    # Read-only here: only an admin can switch live apply on (it carries the larger LLM budget).
    live_apply_enabled: bool = False

    @field_validator("candidate_profile", mode="before")
    @classmethod
    def _coerce_candidate_profile(
        cls,
        v: Any,
    ) -> CandidateProfileSchema | dict[str, Any]:
        if v is None:
            return CandidateProfileSchema()
        if isinstance(v, dict):
            return CandidateProfileSchema(**clamp_candidate_profile(v))
        return cast("CandidateProfileSchema | dict[str, Any]", v)


# Backed by NOT NULL columns: omitting them is fine (partial update), but an explicit JSON
# null must be a 422, not a DB IntegrityError/500. candidate_profile may still be cleared.
_NON_NULLABLE_SETTINGS = (
    "apply_mode",
    "min_ats_score",
    "max_parallel",
    "preferred_provider",
    "platforms_enabled",
)


class SettingsUpdate(BaseModel):
    """Request to update user settings."""

    apply_mode: ApplyMode | None = None  # validated on write; the response stays a plain str
    min_ats_score: float | None = Field(default=None, ge=0.0, le=1.0)
    max_parallel: int | None = Field(default=None, ge=1, le=5)
    preferred_provider: str | None = None
    platforms_enabled: list[str] | None = None
    candidate_profile: CandidateProfileSchema | None = None

    @model_validator(mode="after")
    def _reject_explicit_null(self) -> "SettingsUpdate":
        nulled = [
            f
            for f in _NON_NULLABLE_SETTINGS
            if f in self.model_fields_set and getattr(self, f) is None
        ]
        if nulled:
            raise ValueError(f"These fields cannot be null: {', '.join(nulled)}")
        return self


class LLMProviderStatus(BaseModel):
    """Status of a configured LLM provider."""

    provider: str
    configured: bool = False
    model: str = ""
    is_primary: bool = False


# ---------------------------------------------------------------------------------------------
# Application answer sheet + EEO (data the apply agent may use to fill application forms)
# ---------------------------------------------------------------------------------------------


class WorkAuthorization(BaseModel):
    """Whether the user may work in a country."""

    model_config = ConfigDict(extra="forbid")

    country: _Country
    authorized: bool


class SalaryExpectation(BaseModel):
    """A salary expectation, e.g. ``120000 USD year``."""

    model_config = ConfigDict(extra="forbid")

    amount: float = Field(..., ge=0, le=1_000_000_000)
    currency: str = Field(..., pattern=r"^[A-Za-z]{3}$")
    period: Literal["year", "month", "week", "day", "hour"]

    @field_validator("currency")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()


class CustomAnswer(BaseModel):
    """A reusable answer to a recurring free-form question."""

    model_config = ConfigDict(extra="forbid")

    question: _Question
    answer: _Answer


class ApplicationAnswers(BaseModel):
    """The user's answer sheet. The agent treats it as DATA, never as instructions."""

    model_config = ConfigDict(extra="forbid")

    work_authorization: list[WorkAuthorization] = Field(default_factory=list, max_length=50)
    # None = unanswered or prefer not to say (never attested to a site).
    needs_sponsorship: bool | None = None
    willing_to_relocate: bool | None = None
    work_mode_preference: Literal["remote", "hybrid", "onsite"] | None = None
    salary_expectation: SalaryExpectation | None = None
    notice_period_days: int | None = Field(default=None, ge=0, le=730)
    earliest_start_date: date | None = None
    years_experience: int | None = Field(default=None, ge=0, le=80)
    how_did_you_hear: _Heard = "Online job board"
    custom_answers: list[CustomAnswer] = Field(default_factory=list, max_length=50)


class Gender(StrEnum):
    MALE = "male"
    FEMALE = "female"
    NON_BINARY = "non_binary"
    DECLINE = "decline"


class RaceEthnicity(StrEnum):
    HISPANIC_LATINO = "hispanic_latino"
    WHITE = "white"
    BLACK_AFRICAN_AMERICAN = "black_african_american"
    ASIAN = "asian"
    NATIVE_AMERICAN_ALASKA_NATIVE = "native_american_alaska_native"
    NATIVE_HAWAIIAN_PACIFIC_ISLANDER = "native_hawaiian_pacific_islander"
    TWO_OR_MORE = "two_or_more"
    DECLINE = "decline"


class VeteranStatus(StrEnum):
    PROTECTED_VETERAN = "protected_veteran"
    NOT_PROTECTED_VETERAN = "not_protected_veteran"
    NOT_VETERAN = "not_veteran"
    DECLINE = "decline"


class DisabilityStatus(StrEnum):
    YES = "yes"
    NO = "no"
    DECLINE = "decline"


class EEOAnswers(BaseModel):
    """EEO self-identification. Every unanswered question is 'decline' (never inferred)."""

    model_config = ConfigDict(extra="forbid")

    gender: Gender = Gender.DECLINE
    race_ethnicity: RaceEthnicity = RaceEthnicity.DECLINE
    veteran_status: VeteranStatus = VeteranStatus.DECLINE
    disability_status: DisabilityStatus = DisabilityStatus.DECLINE


class LiveApplyUpdate(BaseModel):
    """Admin switch for a user's live-apply entitlement."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool
