"""Public meta endpoints (no auth): feature flags the frontend codes against."""

from fastapi import APIRouter, Response

from app.config.settings import get_settings
from app.schemas.meta import FeaturesResponse

router = APIRouter()


@router.get("/features", response_model=FeaturesResponse)
async def get_features(response: Response) -> FeaturesResponse:
    """Return deployment feature flags derived from settings (never secrets)."""
    s = get_settings()
    response.headers["Cache-Control"] = "public, max-age=60"
    return FeaturesResponse(
        registration_mode=str(getattr(s.registration_mode, "value", s.registration_mode)),
        live_apply=s.browser.live_apply,
        board_search=s.features.board_search,
        session_import=s.features.session_import,
        byo_llm_keys=False,
        support_email=s.support_email,
        terms_version=s.legal.terms_version,
        max_upload_mb=s.limits.max_upload_bytes // (1024 * 1024),
        captcha_site_key=s.captcha.site_key,
        email_verification_required=s.auth.require_email_verification,
    )
