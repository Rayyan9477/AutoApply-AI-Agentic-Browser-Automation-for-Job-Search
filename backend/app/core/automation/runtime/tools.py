"""Custom browser-use tools for the apply agent: ask the user for help (CAPTCHA / 2FA).

``request_human_help`` is the agent-side half of the intervention rendezvous in
``core.automation.intervention``: it publishes an ``intervention_required`` event on the user's
WebSocket channel, then blocks on the per-application Redis key until the API's
``POST /applications/{id}/intervention`` delivers the user's answer (or the timeout elapses).

It never handles a password. Only ``kind`` in ``HELP_KINDS`` (CAPTCHA, 2FA, verification) is
relayed; a ``login`` kind, any other kind, or a prompt that mentions a password is refused with
``LOGIN_REFUSED`` before anything is published, because a login wall means the saved session
must be re-imported, not that the user should type credentials into a WebSocket prompt.

Registration follows browser-use 0.11.5: ``Tools.action(description)`` builds the param model
from the function signature (``kind``, ``prompt``), and a returned ``ActionResult`` is handed
back to the agent as-is (``extracted_content`` on success, ``error`` when no one answered).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

import structlog

from app.api.websocket.bus import publish_progress
from app.config.settings import get_settings
from app.core.automation.intervention import (
    intervention_key,
    needs_intervention_event,
    request_intervention,
)

logger = structlog.get_logger(__name__)

HELP_ACTION = "request_human_help"
NO_RESPONSE = "No human response"
HELP_KINDS: frozenset[str] = frozenset({"captcha", "2fa", "verification"})
LOGIN_REFUSED = (
    "Login walls can't be solved here; stop and report that the saved session must be "
    "re-imported."
)


def _norm(text: str) -> str:
    """NFKD, casefold, strip combining marks and format chars (soft hyphen, zero-width joiners):
    applied identically to prompts and stems."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(
        c for c in decomposed if not unicodedata.combining(c) and unicodedata.category(c) != "Cf"
    )


# Password words in many languages, normalised like the prompt. Never relayed to the user.
_PASSWORD_STEMS = (
    r"password|passwd|passphrase|pass[\s_-]*(?:word|wd|phrase)|contrasena|mot de passe|mdp|"
    r"passwort|kennwort|senha|parola d.ordine|wachtwoord|sifre|пароль|كلمة المرور|كلمة السر|"
    "密码|パスワード|暗証|비밀번호|पासवर्ड"
)
_PASSWORD = re.compile(_norm(_PASSWORD_STEMS))

# One-time codes are legitimate 2FA help: stripped before the password check, for the
# 2fa / verification kinds only.
_TWO_FACTOR_PHRASES = re.compile(
    _norm(
        r"(?:one[\s-]*time|temporary|single[\s-]*use|verification|security)\s+"
        r"(?:password|passcode|code)|\b(?:t?otp)\b|mot de passe à usage unique|"
        r"einmalpasswort|contraseña de un solo uso|contraseña temporal"
    )
)


def _mentions_password(kind: str, prompt: str) -> bool:
    text = _norm(prompt)
    if kind in {"2fa", "verification"}:
        text = _TWO_FACTOR_PHRASES.sub(" ", text)
    return _PASSWORD.search(text) is not None


_HELP_DESCRIPTION = (
    "Ask the user for help when you are blocked by something only a human can resolve: a "
    "CAPTCHA, or a 2FA / verification code. kind is one of 'captcha', '2fa' or "
    "'verification'; prompt tells the user exactly what you need (e.g. 'Enter the 6-digit code "
    "sent to your phone'). Never use this to request a password or other login credentials: "
    "a login wall can't be solved here, so stop and report that the saved session must be "
    "re-imported. Returns the user's answer, or an error if nobody responded."
)


async def ask_human(
    redis: Any | None, user_id: str, application_id: str, kind: str, prompt: str
) -> Any:
    """Prompt the user over the WS bus and wait for their answer; never raises.

    A request outside ``HELP_KINDS``, or one whose prompt mentions a password, is refused with
    ``LOGIN_REFUSED`` without publishing anything: this tool never handles a password.
    """
    from browser_use import ActionResult

    kind = kind.strip().lower()
    if kind not in HELP_KINDS or _mentions_password(kind, prompt):
        # Log the kind only: the prompt is model-written text that may quote page content.
        logger.warning("apply.human_help_refused", application_id=application_id, kind=kind[:32])
        return ActionResult(error=LOGIN_REFUSED)
    if redis is None:  # standalone spike / CI: there is no channel to reach the user on
        return ActionResult(error=NO_RESPONSE)
    timeout = get_settings().browser.intervention_timeout_s
    try:
        # Drop any late answer to an earlier, timed-out prompt so it can't answer this one.
        await redis.delete(intervention_key(application_id))
        await publish_progress(
            redis, user_id, needs_intervention_event(application_id, kind, prompt)
        )
        logger.info("apply.human_help_requested", application_id=application_id, kind=kind)
        response = await request_intervention(redis, application_id, timeout=timeout)
    except Exception as exc:  # a broken channel means no answer, not a crashed step
        logger.warning("apply.human_help_failed", application_id=application_id, error=str(exc))
        return ActionResult(error=NO_RESPONSE)
    if response is None:
        logger.info("apply.human_help_timed_out", application_id=application_id, kind=kind)
        return ActionResult(error=NO_RESPONSE)
    return ActionResult(extracted_content=response)


def build_apply_tools(redis: Any | None, user_id: str, application_id: str) -> Any:
    """A browser-use ``Tools`` (default actions) plus ``request_human_help`` for this run."""
    from browser_use import Tools

    tools: Any = Tools()  # browser_use is untyped; keep the decorator dynamic

    async def request_human_help(kind: str, prompt: str) -> Any:
        return await ask_human(redis, user_id, application_id, kind, prompt)

    tools.action(_HELP_DESCRIPTION)(request_human_help)
    return tools
