"""Schemas for the public meta endpoints."""

from pydantic import BaseModel


class FeaturesResponse(BaseModel):
    """Public, secret-free description of what this deployment offers."""

    registration_mode: str
    live_apply: bool
    board_search: bool
    session_import: bool
    byo_llm_keys: bool = False
    support_email: str
    terms_version: str
    max_upload_mb: int
    captcha_site_key: str = ""
    email_verification_required: bool = False
