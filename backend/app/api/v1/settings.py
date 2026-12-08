"""User settings API routes with per-user database persistence."""

import structlog
from fastapi import APIRouter, Depends, Response
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, SuperUser, get_tenant_db
from app.config.settings import get_settings as get_app_settings
from app.core.exceptions import RecordNotFoundError
from app.core.secrets.credential_store import CredentialStore
from app.models.user import User
from app.models.user_settings import UserSettings
from app.schemas.settings import (
    ApplicationAnswers,
    EEOAnswers,
    LiveApplyUpdate,
    LLMProviderStatus,
    SettingsResponse,
    SettingsUpdate,
)
from app.schemas.site_accounts import (
    SiteAccountResponse,
    SiteAccountRevealRequest,
    SiteAccountRevealResponse,
)
from app.services import site_accounts
from app.services.user_prefs import get_user_settings

logger = structlog.get_logger(__name__)
router = APIRouter()


async def _get_or_create_settings(db: AsyncSession, user_id: str) -> UserSettings:
    """Return the user's settings row, persisting the defaults if absent.

    Reads through :func:`get_user_settings`, so the API and the apply pipeline agree on
    what a user who never saved settings gets.
    """
    settings = await get_user_settings(db, user_id)
    if sa_inspect(settings).transient:
        db.add(settings)
        try:
            await db.commit()
        except IntegrityError:
            # Concurrent first-write from the same user — re-fetch the winner's row.
            await db.rollback()
            settings = (
                await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            ).scalar_one()
        else:
            await db.refresh(settings)
            logger.info("settings_created_defaults", user_id=user_id)
    return settings


@router.get("/", response_model=SettingsResponse, summary="Get current settings")
async def get_settings(
    user: CurrentUser,
    db: AsyncSession = Depends(get_tenant_db),
) -> SettingsResponse:
    """Get the current user's settings from the database."""
    settings = await _get_or_create_settings(db, user.id)
    return SettingsResponse.model_validate(settings)


@router.put("/", response_model=SettingsResponse, summary="Update settings")
async def update_settings(
    update: SettingsUpdate,
    user: CurrentUser,
    db: AsyncSession = Depends(get_tenant_db),
) -> SettingsResponse:
    """Update the current user's settings. Only provided fields are changed."""
    settings = await _get_or_create_settings(db, user.id)

    update_data = update.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(settings, field, value)

    await db.commit()
    await db.refresh(settings)

    logger.info("settings_updated", user_id=user.id, changed_fields=list(update_data.keys()))
    return SettingsResponse.model_validate(settings)


@router.get(
    "/llm-providers",
    response_model=list[LLMProviderStatus],
    summary="List LLM provider statuses",
)
async def list_llm_providers() -> list[LLMProviderStatus]:
    """List configured LLM providers and their real configuration status."""
    settings = get_app_settings()
    llm = settings.llm

    providers_config = [
        ("openai", llm.openai_api_key, "gpt-4o"),
        ("groq", llm.groq_api_key, "llama-3.1-70b-versatile"),
        ("gemini", llm.gemini_api_key, "gemini-pro"),
        ("openrouter", llm.openrouter_api_key, llm.default_model),
        ("github", llm.github_token, "gpt-4o"),
    ]

    return [
        LLMProviderStatus(
            provider=name,
            configured=bool(key.get_secret_value()),
            model=model,
            is_primary=llm.preferred_provider == name,
        )
        for name, key, model in providers_config
    ]


# ---- Application answer sheet --------------------------------------------------------------


@router.get(
    "/application-answers",
    response_model=ApplicationAnswers,
    summary="Get the reusable application answer sheet",
)
async def get_application_answers(
    user: CurrentUser, db: AsyncSession = Depends(get_tenant_db)
) -> ApplicationAnswers:
    """The user's answers to recurring application questions (defaults if never saved)."""
    settings = await get_user_settings(db, user.id)
    return ApplicationAnswers.model_validate(settings.application_answers or {})


@router.put(
    "/application-answers",
    response_model=ApplicationAnswers,
    summary="Replace the reusable application answer sheet",
)
async def put_application_answers(
    answers: ApplicationAnswers,
    user: CurrentUser,
    db: AsyncSession = Depends(get_tenant_db),
) -> ApplicationAnswers:
    """Replace the whole answer sheet (validated, length-capped). EEO is a separate resource."""
    settings = await _get_or_create_settings(db, user.id)
    settings.application_answers = answers.model_dump(mode="json")
    await db.commit()
    logger.info("application_answers_updated", user_id=user.id)
    return answers


async def _no_store(response: Response) -> None:
    """Special-category data: forbid any browser/proxy cache from keeping the response."""
    response.headers["Cache-Control"] = "no-store"


# ---- EEO (stored encrypted) ----------------------------------------------------------------


@router.get(
    "/eeo",
    response_model=EEOAnswers,
    dependencies=[Depends(_no_store)],
    summary="Get your EEO self-identification answers",
)
async def get_eeo(user: CurrentUser, db: AsyncSession = Depends(get_tenant_db)) -> EEOAnswers:
    """The user's OWN EEO answers; unanswered questions read as 'decline'."""
    stored = await CredentialStore().get_applicant_eeo(db, user.id)
    return EEOAnswers.model_validate(stored or {})


@router.put(
    "/eeo",
    response_model=EEOAnswers,
    dependencies=[Depends(_no_store)],
    summary="Save your EEO self-identification answers",
)
async def put_eeo(
    eeo: EEOAnswers, user: CurrentUser, db: AsyncSession = Depends(get_tenant_db)
) -> EEOAnswers:
    """Store the EEO answers envelope-encrypted (kind ``applicant_eeo``); never logged."""
    await CredentialStore().put_applicant_eeo(db, user.id, eeo.model_dump(mode="json"))
    logger.info("eeo_updated", user_id=user.id)
    return eeo


# ---- ATS site accounts ---------------------------------------------------------------------


@router.get(
    "/site-accounts",
    response_model=list[SiteAccountResponse],
    summary="List the career-site accounts created for you (no passwords)",
)
async def list_site_accounts(
    user: CurrentUser, db: AsyncSession = Depends(get_tenant_db)
) -> list[SiteAccountResponse]:
    rows = await site_accounts.list_accounts(db, user.id)
    return [SiteAccountResponse.model_validate(r) for r in rows]


@router.post(
    "/site-accounts/{scope}/reveal",
    response_model=SiteAccountRevealResponse,
    summary="Reveal a site-account password (re-enter your AutoApply password)",
)
async def reveal_site_account(
    scope: str,
    body: SiteAccountRevealRequest,
    response: Response,
    user: CurrentUser,
    db: AsyncSession = Depends(get_tenant_db),
) -> SiteAccountRevealResponse:
    """Rate limited (5/hour/user, wrong passwords included); the audit log never has the secret."""
    password = await site_accounts.reveal(db, user, scope, body.current_password)
    response.headers["Cache-Control"] = "no-store"
    return SiteAccountRevealResponse(password=password)


@router.delete(
    "/site-accounts/{scope}",
    status_code=204,
    summary="Forget a career-site account (deletes the vaulted credentials)",
)
async def forget_site_account(
    scope: str, user: CurrentUser, db: AsyncSession = Depends(get_tenant_db)
) -> Response:
    if not await site_accounts.forget(db, user.id, scope):
        raise RecordNotFoundError("SiteAccount", scope)
    return Response(status_code=204)


# ---- Admin: live apply switch --------------------------------------------------------------


@router.put(
    "/admin/users/{user_id}/live-apply",
    response_model=LiveApplyUpdate,
    summary="Enable or disable live apply (and its larger LLM budget) for a user",
)
async def set_live_apply(
    user_id: str,
    body: LiveApplyUpdate,
    admin: SuperUser,
    db: AsyncSession = Depends(get_tenant_db),
) -> LiveApplyUpdate:
    target = await db.get(User, user_id)
    if target is None or target.deleted_at is not None:
        raise RecordNotFoundError("User", user_id)
    settings = await _get_or_create_settings(db, user_id)
    settings.live_apply_enabled = body.enabled
    await db.commit()
    logger.info("live_apply_switched", admin_id=admin.id, user_id=user_id, enabled=body.enabled)
    return body
