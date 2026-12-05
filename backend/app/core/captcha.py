"""CAPTCHA (Cloudflare Turnstile) server-side verification."""

from __future__ import annotations

import httpx
import structlog

from app.config.settings import Environment, get_settings
from app.core.exceptions import AutoApplyError

logger = structlog.get_logger(__name__)


def _failed() -> AutoApplyError:
    return AutoApplyError("CAPTCHA verification failed. Please try again.", code="CAPTCHA_FAILED")


def _outage(reason: str) -> None:
    """Fail closed in production, open (with a warning) elsewhere."""
    if get_settings().environment == Environment.PRODUCTION:
        logger.error("captcha_unavailable", reason=reason)
        raise AutoApplyError(
            "CAPTCHA verification is temporarily unavailable.", code="CAPTCHA_UNAVAILABLE"
        )
    logger.warning("captcha_unavailable_allowed", reason=reason)


async def verify_captcha(token: str | None, remote_ip: str | None) -> None:
    """Verify a Turnstile token; raise ``CAPTCHA_FAILED`` / ``CAPTCHA_UNAVAILABLE``.

    No-op when CAPTCHA is neither configured nor required.
    """
    cfg = get_settings().captcha
    if not cfg.enabled and not cfg.required:
        return
    if not token or not token.strip():
        raise _failed()
    data = {"secret": cfg.secret_key.get_secret_value(), "response": token}
    if remote_ip:
        data["remoteip"] = remote_ip
    try:
        async with httpx.AsyncClient(timeout=cfg.timeout_s) as http:
            resp = await http.post(cfg.verify_url, data=data)
    except httpx.HTTPError as exc:
        _outage(type(exc).__name__)
        return
    if resp.status_code >= 500:
        _outage(f"http_{resp.status_code}")
        return
    try:
        ok = bool(resp.json().get("success")) if resp.status_code == 200 else False
    except ValueError:
        ok = False
    if not ok:
        raise _failed()
