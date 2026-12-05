"""Authentication routes: register, login, refresh, logout, current user, WS ticket."""

from datetime import UTC, datetime, timedelta
from typing import Annotated

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError as DBIntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_db
from app.config.settings import Environment, RegistrationMode, get_settings
from app.core.captcha import verify_captcha
from app.core.exceptions import AutoApplyError
from app.core.ratelimit import rate_limit
from app.core.security import (
    create_access_token,
    create_ws_ticket,
    generate_refresh_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.models.base import generate_uuid
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.schemas.auth import (
    AcceptTermsRequest,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    MessageResponse,
    RegisterRequest,
    RegisterVerificationResponse,
    ResendVerificationRequest,
    ResendVerificationResponse,
    ResetPasswordRequest,
    TokenResponse,
    UpdateProfileRequest,
    UserResponse,
    VerifyEmailRequest,
    VerifyEmailResponse,
    WSTicketResponse,
)
from app.services import account as account_service
from app.services import account_profile as profile_service
from app.services import email_verification as verification_service
from app.services import invites as invite_service
from app.services import login_lockout, mailer
from app.services import password_reset as password_reset_service

logger = structlog.get_logger(__name__)
router = APIRouter()

_REFRESH_COOKIE = "refresh_token"
_REFRESH_PATH = "/api/v1/auth"
_AUTH_RATE = Depends(rate_limit(5, 60))  # 5 attempts / minute on auth endpoints


def _client_ip(request: Request) -> str | None:
    """Client IP as resolved by ``ClientIPMiddleware`` (trusted-proxy aware)."""
    return request.client.host if request.client else None


def _email_not_verified() -> AutoApplyError:
    return AutoApplyError("Please verify your email address to sign in.", code="EMAIL_NOT_VERIFIED")


def _set_refresh_cookie(response: Response, raw_refresh: str) -> None:
    auth = get_settings().auth
    response.set_cookie(
        _REFRESH_COOKIE,
        raw_refresh,
        httponly=True,
        # Secure everywhere except local DEVELOPMENT so STAGING (often HTTP-fronted) does
        # not transmit the long-lived refresh cookie in cleartext.
        secure=get_settings().environment != Environment.DEVELOPMENT,
        samesite="strict",
        path=_REFRESH_PATH,
        max_age=auth.refresh_token_expire_days * 86400,
    )


def _refusal(code: str, message: str) -> JSONResponse:
    """403 body in the shared ``{detail, code}`` error shape."""
    return JSONResponse(status_code=403, content={"detail": message, "code": code})


def _auth_failure(code: str, message: str) -> JSONResponse:
    """401 body in the shared ``{detail, code}`` shape; one message per failure class so the
    response never reveals which check failed (account existence, token state, reuse)."""
    return JSONResponse(status_code=401, content={"detail": message, "code": code})


_BAD_CREDENTIALS = ("INVALID_CREDENTIALS", "Incorrect email or password.")
_SESSION_EXPIRED = ("SESSION_EXPIRED", "Your session has expired. Please sign in again.")


def _registration_failed() -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={
            "detail": "We couldn't create an account with those details. "
            "Try signing in or resetting your password.",
            "code": "REGISTRATION_FAILED",
        },
    )


def _terms_refusal() -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "detail": "You must accept the current Terms and confirm you are 18 or older.",
            "code": "TERMS_NOT_ACCEPTED",
        },
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(_REFRESH_COOKIE, path=_REFRESH_PATH)


async def _issue_session(
    db: AsyncSession, user: User, response: Response, *, family_id: str | None = None
) -> str:
    """Mint an access token and a rotating refresh token (set as an httpOnly cookie).

    A new ``family_id`` starts a fresh token family; passing an existing one continues
    the family across a rotation (so reuse of a retired token can revoke the whole line).
    """
    auth = get_settings().auth
    raw_refresh = generate_refresh_token()
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_token(raw_refresh),
            family_id=family_id or generate_uuid(),
            expires_at=datetime.now(UTC) + timedelta(days=auth.refresh_token_expire_days),
        )
    )
    await db.commit()
    _set_refresh_cookie(response, raw_refresh)
    return create_access_token(user.id)


@router.post(
    "/register",
    response_model=UserResponse | RegisterVerificationResponse,
    status_code=201,
    dependencies=[_AUTH_RATE],
)
async def register(
    data: RegisterRequest,
    request: Request,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse | RegisterVerificationResponse | JSONResponse:
    """Create a new user account, subject to ``registration_mode`` (open | invite | closed)."""
    mode = get_settings().registration_mode
    if mode == RegistrationMode.CLOSED:
        return _refusal("REGISTRATION_CLOSED", "Registration is closed.")
    if mode == RegistrationMode.INVITE and not (data.invite_code or "").strip():
        return _refusal("INVITE_REQUIRED", "Registration is by invitation only.")

    if not (
        data.accept_terms
        and data.age_confirmed
        and data.terms_version == get_settings().legal.terms_version
    ):
        return _terms_refusal()

    await verify_captcha(data.captcha_token, _client_ip(request))  # before any DB work

    email = invite_service.normalize_email(data.email)
    invite_id: str | None = None
    if mode == RegistrationMode.INVITE:
        # Validated BEFORE the duplicate-email lookup so an invalid code answers identically
        # whether or not the email has an account (no enumeration without a valid invite).
        # Consumed in the same transaction as the user insert; any later failure rolls it back.
        try:
            invite_id = await invite_service.consume_invite(db, data.invite_code or "", email)
        except invite_service.RegistrationRefusedError as exc:
            await db.rollback()
            return _refusal(exc.code, exc.message)
    # Hash BEFORE the existence lookup so new and existing emails pay the same Argon2 cost.
    hashed_password = hash_password(data.password)
    existing = (
        await db.execute(select(User.id).where(func.lower(User.email) == email.lower()).limit(1))
    ).first()
    require_verification = verification_service.verification_required()
    if existing is not None:
        if require_verification:
            # Commit (invite stays consumed) exactly like a fresh signup, so the invite's state
            # is not a second existence oracle.
            await db.commit()
            # No account-existence oracle: answer exactly like a fresh signup and tell the
            # real owner by email. (Without verification the 201 would carry the new user, so
            # that mode keeps the explicit 409.)
            background.add_task(mailer.send_account_exists_email, email)
            return RegisterVerificationResponse(email=email)
        await db.rollback()
        return _registration_failed()
    user = User(
        email=email,
        email_verified_at=None if require_verification else datetime.now(UTC),
        hashed_password=hashed_password,
        full_name=data.full_name,
        terms_version=data.terms_version,
        terms_accepted_at=datetime.now(UTC),
        age_attested_at=datetime.now(UTC),
        invited_by_code_id=invite_id,
    )
    db.add(user)
    try:
        await db.commit()
    except DBIntegrityError:
        # Two concurrent registrations for the same email both pass the check above; the loser's
        # unique-constraint violation becomes a clean 409 rather than an uncaught 500.
        await db.rollback()
        if require_verification:
            background.add_task(mailer.send_account_exists_email, email)
            return RegisterVerificationResponse(email=email)
        return _registration_failed()
    await db.refresh(user)
    logger.info("user_registered", user_id=user.id)
    if require_verification:
        await verification_service.send_verification(db, user, background)
        return RegisterVerificationResponse(email=user.email)
    return UserResponse.model_validate(user)


@router.post("/login", response_model=TokenResponse, dependencies=[_AUTH_RATE])
async def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    db: Annotated[AsyncSession, Depends(get_db)],
    response: Response,
) -> TokenResponse | JSONResponse:
    """Authenticate (OAuth2 password flow) and return an access token."""
    # Lockout first: a locked account is refused even with the correct password.
    if await login_lockout.is_locked(form.username):
        raise AutoApplyError(
            "Too many failed sign-in attempts. Please try again later.",
            code="ACCOUNT_TEMPORARILY_LOCKED",
        )
    user = await password_reset_service.find_user_by_email(db, form.username)
    # Always run the (slow) Argon2 verification — against DUMMY_HASH when the email is
    # unknown — so the response time does not reveal whether an account exists.
    pw_ok = verify_password(form.password, user.hashed_password if user else None)
    if user is None or not pw_ok or not user.is_active or user.deleted_at is not None:
        await login_lockout.record_failure(form.username)
        return _auth_failure(*_BAD_CREDENTIALS)

    await login_lockout.clear_failures(form.username)
    if verification_service.verification_required() and user.email_verified_at is None:
        raise _email_not_verified()

    access = await _issue_session(db, user, response)
    logger.info("user_login", user_id=user.id)
    return TokenResponse(access_token=access)


@router.post("/forgot-password", response_model=MessageResponse, dependencies=[_AUTH_RATE])
async def forgot_password(
    data: ForgotPasswordRequest,
    request: Request,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MessageResponse:
    """Email a password-reset link if the address maps to an active account.

    Always returns the same body regardless of whether the email exists, so it can't be used
    to enumerate accounts.
    """
    await verify_captcha(data.captcha_token, _client_ip(request))
    await password_reset_service.request_password_reset(
        db, invite_service.normalize_email(data.email), background
    )
    return MessageResponse(
        message="If that email is registered, a password-reset link is on its way."
    )


@router.post("/verify-email", response_model=VerifyEmailResponse, dependencies=[_AUTH_RATE])
async def verify_email(
    data: VerifyEmailRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> VerifyEmailResponse:
    """Redeem a verification token (single-use). Does not sign the user in."""
    await verification_service.verify_token(db, data.token)
    return VerifyEmailResponse()


@router.post(
    "/resend-verification",
    response_model=ResendVerificationResponse,
    status_code=202,
    dependencies=[_AUTH_RATE],
)
async def resend_verification(
    data: ResendVerificationRequest,
    request: Request,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ResendVerificationResponse:
    """Always 202; a fresh link is sent only for an existing unverified account."""
    await verify_captcha(data.captcha_token, _client_ip(request))
    await verification_service.resend(db, invite_service.normalize_email(data.email), background)
    return ResendVerificationResponse()


@router.post("/reset-password", response_model=MessageResponse, dependencies=[_AUTH_RATE])
async def reset_password(
    data: ResetPasswordRequest,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MessageResponse:
    """Redeem a reset token, set the new password, and revoke all existing sessions."""
    await password_reset_service.reset_password(db, data.token, data.password)
    _clear_refresh_cookie(response)
    return MessageResponse(message="Your password has been reset. Please sign in.")


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse | JSONResponse:
    """Rotate the refresh token and issue a new access token.

    Single-use with reuse-detection: presenting an already-used or revoked token revokes
    the entire token family (a stolen-token breach response).
    """
    raw = request.cookies.get(_REFRESH_COOKIE)
    if not raw:
        return _auth_failure(*_SESSION_EXPIRED)

    row = (
        await db.execute(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw)))
    ).scalar_one_or_none()
    if row is None:
        return _auth_failure(*_SESSION_EXPIRED)

    expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=UTC)
    if expires < datetime.now(UTC):
        return _auth_failure(*_SESSION_EXPIRED)

    # Serialize with a concurrent password change (row lock on PostgreSQL) so a revoke-all
    # cannot miss the refresh row inserted below.
    await db.execute(select(User.id).where(User.id == row.user_id).with_for_update())

    # Atomically claim the token (used False -> True). This single conditional UPDATE
    # closes the check-then-set TOCTOU race: only one of two concurrent refreshes presenting
    # the same token can succeed; a rowcount of 0 means it was already used/revoked (a replay
    # or the lost side of the race) -> reuse-detection revokes the whole family.
    claim = await db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.id == row.id,
            RefreshToken.used.is_(False),
            RefreshToken.revoked.is_(False),
        )
        .values(used=True)
    )
    if claim.rowcount == 0:
        if row.revoked and not row.used:
            # Revoked on purpose (password change, logout, family revoke) before ever being
            # presented: an ordinary ended session, not a replay of a spent token.
            _clear_refresh_cookie(response)
            return _auth_failure(*_SESSION_EXPIRED)
        await db.execute(
            update(RefreshToken).where(RefreshToken.family_id == row.family_id).values(revoked=True)
        )
        await db.commit()
        _clear_refresh_cookie(response)
        logger.warning("refresh_token_reuse_detected", user_id=row.user_id, family=row.family_id)
        return _auth_failure(*_SESSION_EXPIRED)

    user = await db.get(User, row.user_id)
    if user is None or not user.is_active or user.deleted_at is not None:
        return _auth_failure(*_SESSION_EXPIRED)
    if verification_service.verification_required() and user.email_verified_at is None:
        return _auth_failure(*_SESSION_EXPIRED)

    access = await _issue_session(db, user, response, family_id=row.family_id)
    return TokenResponse(access_token=access)


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Revoke the current refresh-token family and clear the cookie."""
    raw = request.cookies.get(_REFRESH_COOKIE)
    if raw:
        row = (
            await db.execute(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw)))
        ).scalar_one_or_none()
        if row is not None:
            await db.execute(
                update(RefreshToken)
                .where(RefreshToken.family_id == row.family_id)
                .values(revoked=True)
            )
            await db.commit()
    _clear_refresh_cookie(response)


@router.delete("/account", status_code=204)
async def delete_account(
    user: CurrentUser,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Soft-delete the current account (D9): hidden immediately, hard-purged after the grace
    period by the scheduled worker. Revokes all refresh tokens and clears the cookie."""
    db_user = await db.get(User, user.id)
    if db_user is not None and db_user.deleted_at is None:
        db_user.deleted_at = datetime.now(UTC)
        await account_service.revoke_user_access(db, user.id)
        await db.execute(
            update(RefreshToken).where(RefreshToken.user_id == user.id).values(revoked=True)
        )
        await db.commit()
        logger.info("account_soft_deleted", user_id=user.id)
    _clear_refresh_cookie(response)


@router.get("/me", response_model=UserResponse)
async def me(user: CurrentUser) -> UserResponse:
    """Return the authenticated user."""
    return UserResponse.model_validate(user)


@router.patch("/me", response_model=UserResponse)
async def update_me(
    data: UpdateProfileRequest,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse:
    """Update the signed-in user's display name."""
    updated = await profile_service.update_full_name(db, user, data.full_name)
    return UserResponse.model_validate(updated)


@router.post("/change-password", response_model=TokenResponse, dependencies=[_AUTH_RATE])
async def change_password(
    data: ChangePasswordRequest,
    user: CurrentUser,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse:
    """Change the password, sign out every other device, keep this session alive."""
    await profile_service.change_password(db, user, data.current_password, data.new_password)
    access = await _issue_session(db, user, response)
    return TokenResponse(access_token=access)


@router.post(
    "/accept-terms", response_model=UserResponse, responses={422: {"description": "Wrong version"}}
)
async def accept_terms(
    data: AcceptTermsRequest,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse | JSONResponse:
    """Record acceptance of the current terms version for the signed-in user."""
    if data.terms_version != get_settings().legal.terms_version:
        return _terms_refusal()
    user.terms_version = data.terms_version
    user.terms_accepted_at = datetime.now(UTC)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return UserResponse.model_validate(user)


@router.get("/ws-ticket", response_model=WSTicketResponse)
async def ws_ticket(user: CurrentUser) -> WSTicketResponse:
    """Issue a short-lived ticket for authenticating a WebSocket connection."""
    return WSTicketResponse(ticket=create_ws_ticket(user.id))
