"""Schemas for importing and listing per-user platform browser sessions."""

import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel, field_validator

from app.config.constants import SUPPORTED_PLATFORMS
from app.schemas.types import UTCDatetime

MAX_STORAGE_STATE_BYTES = 256 * 1024
MAX_COOKIES = 500
MAX_COOKIE_VALUE_CHARS = 4096


class PlatformSessionImport(BaseModel):
    """A captured browser ``storage_state`` (Playwright shape) to persist for a platform."""

    platform: str
    storage_state: dict[str, Any]
    expires_at: datetime | None = None

    @field_validator("platform")
    @classmethod
    def _known_platform(cls, v: str) -> str:
        normalized = v.strip().lower()
        if normalized not in SUPPORTED_PLATFORMS:
            raise ValueError(
                f"Unsupported platform '{v}'. Supported: {', '.join(SUPPORTED_PLATFORMS)}"
            )
        return normalized

    @field_validator("storage_state")
    @classmethod
    def _has_cookies(cls, v: dict[str, Any]) -> dict[str, Any]:
        cookies = v.get("cookies")
        if not isinstance(cookies, list) or not cookies:
            raise ValueError(
                "storage_state must include a non-empty 'cookies' list (a Playwright storage_state)"
            )
        if len(cookies) > MAX_COOKIES:
            raise ValueError(f"storage_state may contain at most {MAX_COOKIES} cookies")
        for cookie in cookies:
            if not isinstance(cookie, dict) or not all(
                isinstance(cookie.get(k), str) for k in ("name", "value", "domain")
            ):
                raise ValueError("each cookie must be an object with string name, value and domain")
            if len(cookie["value"]) > MAX_COOKIE_VALUE_CHARS:
                raise ValueError("a cookie value is too long")
        if len(json.dumps(v)) > MAX_STORAGE_STATE_BYTES:
            raise ValueError(f"storage_state exceeds {MAX_STORAGE_STATE_BYTES // 1024} KB")
        return v


class PlatformSessionResponse(BaseModel):
    """Public, cookie-free view of a stored platform session."""

    platform: str
    connected: bool = True
    last_verified_at: UTCDatetime | None = None
    expires_at: UTCDatetime | None = None
