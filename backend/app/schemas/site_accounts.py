"""Schemas for the ATS site-account endpoints (metadata only; no password except on reveal)."""

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.types import UTCDatetime


class SiteAccountResponse(BaseModel):
    """An ATS account the agent created for the user. Never carries the password."""

    model_config = ConfigDict(from_attributes=True)

    scope: str
    login_email: str
    status: str
    created_at: UTCDatetime
    last_used_at: UTCDatetime | None = None


class SiteAccountRevealRequest(BaseModel):
    """Re-authentication for revealing a vaulted password."""

    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(..., min_length=1, max_length=1024)


class SiteAccountRevealResponse(BaseModel):
    """The vaulted password (shown once to the owner; never logged)."""

    password: str
