"""Pydantic schemas for authentication endpoints."""

import re
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, computed_field

from app.config.settings import get_settings

# Pragmatic syntax check (no new dependency): one "@", a dotted domain whose labels are
# alphanumeric/hyphen, and an alphabetic TLD. Rejects "foo@bar" and "not-an-email".
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$"
)


def _check_email(value: str) -> str:
    v = value.strip()
    if len(v) > 254 or ".." in v or v.startswith(".") or not _EMAIL_RE.match(v):
        raise ValueError("Enter a valid email address.")
    return v


EmailAddress = Annotated[str, Field(min_length=3, max_length=254), AfterValidator(_check_email)]


# Single password policy shared by registration, reset and change-password.
NewPassword = Annotated[str, Field(min_length=8, max_length=128)]


class RegisterRequest(BaseModel):
    """New-account registration payload."""

    email: EmailAddress
    password: NewPassword
    full_name: str | None = Field(default=None, max_length=200)
    invite_code: str | None = Field(default=None, max_length=64)
    # Clickwrap + 18+ attestation. Defaults are falsy so omission is rejected by the route
    # with the TERMS_NOT_ACCEPTED code (not a generic validation error).
    accept_terms: bool = False
    terms_version: str | None = Field(default=None, max_length=32)
    age_confirmed: bool = False
    captcha_token: str | None = Field(default=None, max_length=4096)


class AcceptTermsRequest(BaseModel):
    """Re-acceptance of the current terms version."""

    terms_version: str | None = Field(default=None, max_length=32)


class TokenResponse(BaseModel):
    """Access-token response (refresh token is set as an httpOnly cookie)."""

    access_token: str
    token_type: str = "bearer"


class UserResponse(BaseModel):
    """Public view of a user account."""

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    id: str
    email: str
    full_name: str | None = None
    is_active: bool
    is_superuser: bool = False
    accepted_terms_version: str | None = Field(default=None, validation_alias="terms_version")
    email_verification_required: bool = False

    @computed_field  # type: ignore[prop-decorator]
    @property
    def terms_current(self) -> bool:
        """True when the user has accepted the currently published terms version."""
        return self.accepted_terms_version == get_settings().legal.terms_version


class UpdateProfileRequest(BaseModel):
    """Editable profile fields (currently the display name)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    full_name: str = Field(min_length=1, max_length=200)


class ChangePasswordRequest(BaseModel):
    """Change the signed-in user's password."""

    current_password: str = Field(min_length=1, max_length=128)
    new_password: NewPassword


class WSTicketResponse(BaseModel):
    """Short-lived ticket for authenticating a WebSocket handshake."""

    ticket: str


class ForgotPasswordRequest(BaseModel):
    """Request a password-reset link for an email address."""

    email: EmailAddress
    captcha_token: str | None = Field(default=None, max_length=4096)


class ResetPasswordRequest(BaseModel):
    """Redeem a reset token and set a new password."""

    token: str = Field(min_length=16, max_length=256)
    password: NewPassword


class MessageResponse(BaseModel):
    """Generic message envelope for endpoints with no resource body."""

    message: str


class VerifyEmailRequest(BaseModel):
    """Redeem an email-verification token."""

    token: str = Field(min_length=1, max_length=4096)


class VerifyEmailResponse(BaseModel):
    verified: bool = True


class ResendVerificationRequest(BaseModel):
    """Ask for a fresh verification link (uniform response)."""

    email: EmailAddress
    captcha_token: str | None = Field(default=None, max_length=4096)


class ResendVerificationResponse(BaseModel):
    sent: bool = True


class RegisterVerificationResponse(BaseModel):
    """201 body when email verification is required (no tokens are issued)."""

    email_verification_required: bool = True
    email: str
