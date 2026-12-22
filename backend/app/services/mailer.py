"""Pluggable transactional mailer.

Providers: ``ses`` (SESv2 SendEmail via the task-role credential chain),
``log`` (default — writes the email to the logs, so the reset flow works in
dev/CI with no mail server) and ``smtp`` (real delivery via any SMTP relay: a mailbox provider,
AWS SES SMTP, Mailgun, etc.). The SMTP send is a stdlib ``smtplib`` call run in a thread so it
never blocks the event loop. Callers use :func:`send_password_reset_email`.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import smtplib
import time
from email.message import EmailMessage
from typing import Any

import structlog

from app.config.settings import Environment, get_settings
from app.db.redis import get_redis
from app.observability.redaction import mask_email

logger = structlog.get_logger(__name__)

_RESET_SUBJECT = "Reset your AutoApply AI password"
_VERIFY_SUBJECT = "Verify your AutoApply AI email address"


def _support_email() -> str:
    return (get_settings().support_email or "").strip()


def _footer() -> tuple[str, str]:
    """(text, html) footer: product name plus the support address when configured."""
    support = _support_email()
    if not support:
        return "\n\n--\nAutoApply AI", "<p>AutoApply AI</p>"
    return (
        f"\n\n--\nAutoApply AI. Questions? Write to {support}",
        f'<p>AutoApply AI. Questions? Write to <a href="mailto:{support}">{support}</a></p>',
    )


def _with_footer(text: str, html: str) -> tuple[str, str]:
    ft, fh = _footer()
    return text + ft, html + fh


def build_reset_link(raw_token: str) -> str:
    """Build the frontend URL the user clicks to complete a password reset."""
    base = get_settings().email.frontend_base_url.rstrip("/")
    return f"{base}/reset-password#token={raw_token}"


def build_verification_link(raw_token: str) -> str:
    """Build the frontend URL (token in the fragment, never sent to servers/logs)."""
    base = get_settings().email.frontend_base_url.rstrip("/")
    return f"{base}/verify-email#token={raw_token}"


def _verification_bodies(link: str) -> tuple[str, str]:
    text = (
        "Welcome to AutoApply AI. Please confirm your email address.\n\n"
        f"Verify it here: {link}\n\n"
        "This link expires and can be used once. "
        "If you didn't create an account, ignore this email."
    )
    html = (
        "<p>Welcome to AutoApply AI. Please confirm your email address.</p>"
        f'<p><a href="{link}">Verify your email</a></p>'
        "<p>This link expires and can be used once. "
        "If you didn't create an account, you can safely ignore this email.</p>"
    )
    return _with_footer(text, html)


def _reset_bodies(reset_link: str) -> tuple[str, str]:
    """Return (text, html) bodies for the reset email."""
    text = (
        "We received a request to reset your AutoApply AI password.\n\n"
        f"Reset it here: {reset_link}\n\n"
        "This link expires shortly and can be used once. "
        "If you didn't request this, ignore this email."
    )
    html = (
        "<p>We received a request to reset your AutoApply AI password.</p>"
        f'<p><a href="{reset_link}">Reset your password</a></p>'
        "<p>This link expires shortly and can be used once. "
        "If you didn't request this, you can safely ignore this email.</p>"
    )
    return _with_footer(text, html)


def _send_via_smtp(to: str, subject: str, text_body: str, html_body: str | None) -> None:
    """Synchronous SMTP send (run off the event loop via a worker thread)."""
    cfg = get_settings().email
    msg = EmailMessage()
    msg["From"] = f"{cfg.from_name} <{cfg.from_address}>"
    msg["To"] = to
    msg["Subject"] = subject
    if reply_to := _support_email():
        msg["Reply-To"] = reply_to
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30) as server:
        if cfg.smtp_starttls:
            server.starttls()
        if cfg.smtp_username:
            server.login(cfg.smtp_username, cfg.smtp_password.get_secret_value())
        server.send_message(msg)


@functools.lru_cache(maxsize=4)
def _ses_client_for(region: str) -> Any:
    import boto3  # type: ignore[import-untyped]

    return boto3.client("sesv2", region_name=region)


def _ses_client() -> Any:
    """Cached SESv2 client via the default credential chain (task role in AWS)."""
    return _ses_client_for(get_settings().email.ses_region)


RECIPIENT_MAIL_LIMIT = 3
RECIPIENT_MAIL_WINDOW_SECONDS = 3600


async def _recipient_over_cap(to: str) -> bool:
    """Per-recipient hourly cap shared by every link email (anti mail-bomb).

    Keyed on the hashed normalized address. Fails open when Redis is unavailable (the
    per-route rate limiter already fails closed in production).
    """
    redis = get_redis()
    if redis is None:
        return False
    digest = hashlib.sha256(to.strip().lower().encode()).hexdigest()
    bucket = f"mailcap:{digest}:{int(time.time() // RECIPIENT_MAIL_WINDOW_SECONDS)}"
    try:
        count = await redis.incr(bucket)
        if count == 1:
            await redis.expire(bucket, RECIPIENT_MAIL_WINDOW_SECONDS)
    except Exception:
        return False
    return bool(count > RECIPIENT_MAIL_LIMIT)


def _send_via_ses(to: str, subject: str, text_body: str, html_body: str | None) -> None:
    """Synchronous SESv2 SendEmail (run off the event loop via a worker thread)."""
    cfg = get_settings().email
    body: dict[str, dict[str, str]] = {"Text": {"Data": text_body, "Charset": "UTF-8"}}
    if html_body:
        body["Html"] = {"Data": html_body, "Charset": "UTF-8"}
    params: dict[str, object] = {
        "FromEmailAddress": f"{cfg.from_name} <{cfg.from_address}>",
        "Destination": {"ToAddresses": [to]},
        "Content": {"Simple": {"Subject": {"Data": subject, "Charset": "UTF-8"}, "Body": body}},
    }
    if reply_to := _support_email():
        params["ReplyToAddresses"] = [reply_to]
    if cfg.ses_configuration_set:
        params["ConfigurationSetName"] = cfg.ses_configuration_set
    _ses_client().send_email(**params)


async def _deliver(
    *,
    kind: str,
    to: str,
    link: str,
    subject: str,
    bodies: tuple[str, str],
    link_field: str,
) -> None:
    """Deliver a link email via the configured provider.

    Never raises for SES failures and never logs the link outside a non-production ``log``
    provider (the link is a credential).
    """
    if await _recipient_over_cap(to):
        logger.info(f"{kind}_email_skipped_recipient_cap", to=mask_email(to))
        return  # silent skip keeps the endpoint response uniform
    settings = get_settings()
    cfg = settings.email
    link_ref = hashlib.sha256(link.encode()).hexdigest()[:8]
    text_body, html_body = bodies
    if cfg.provider == "smtp":
        try:
            await asyncio.to_thread(_send_via_smtp, to, subject, text_body, html_body)
        except Exception as exc:
            # Uniform-response requirement: delivery failure must never change the response.
            logger.error(
                f"{kind}_email_failed",
                to=mask_email(to),
                provider="smtp",
                link_ref=link_ref,
                error_type=type(exc).__name__,
            )
            return
        logger.info(f"{kind}_email_sent", to=mask_email(to), provider="smtp", link_ref=link_ref)
        return
    if cfg.provider == "ses":
        try:
            await asyncio.to_thread(_send_via_ses, to, subject, text_body, html_body)
        except Exception as exc:
            # Uniform-response requirement: never raise; reduce the error to type / AWS code.
            code = (
                getattr(exc, "response", {}).get("Error", {}).get("Code")
                if hasattr(exc, "response")
                else None
            )
            logger.error(
                f"{kind}_email_failed",
                to=mask_email(to),
                provider="ses",
                link_ref=link_ref,
                error_type=type(exc).__name__,
                error_code=code,
            )
            return
        logger.info(f"{kind}_email_sent", to=mask_email(to), provider="ses", link_ref=link_ref)
        return
    if settings.environment == Environment.PRODUCTION:
        # Nothing is delivered and the link must not be logged. Do not raise (would let callers
        # distinguish existing accounts).
        logger.error(f"{kind}_email_not_sent_log_provider_in_production", link_ref=link_ref)
        return
    # Dev/CI convenience only: emit the link so the flow is exercisable without a mail server.
    logger.info(
        f"{kind}_email",
        to=mask_email(to),
        provider="log",
        link_ref=link_ref,
        dev_only=True,
        reply_to=_support_email() or None,
        **{link_field: link},
    )


async def send_password_reset_email(to: str, reset_link: str) -> None:
    """Deliver a password-reset email according to the configured provider."""
    await _deliver(
        kind="password_reset",
        to=to,
        link=reset_link,
        subject=_RESET_SUBJECT,
        bodies=_reset_bodies(reset_link),
        link_field="reset_link",
    )


async def send_verification_email(to: str, link: str) -> None:
    """Deliver an email-verification email according to the configured provider."""
    await _deliver(
        kind="email_verification",
        to=to,
        link=link,
        subject=_VERIFY_SUBJECT,
        bodies=_verification_bodies(link),
        link_field="verify_link",
    )


def build_signin_link() -> str:
    base = get_settings().email.frontend_base_url.rstrip("/")
    return f"{base}/login"


def _account_exists_bodies(link: str) -> tuple[str, str]:
    text = (
        "Someone tried to create an AutoApply AI account with this email address, "
        "but you already have one.\n\n"
        f"Sign in here: {link}\n\n"
        "If you forgot your password, use the reset link on the sign-in page. "
        "If this wasn't you, ignore this email."
    )
    html = (
        "<p>Someone tried to create an AutoApply AI account with this email address, "
        "but you already have one.</p>"
        f'<p><a href="{link}">Sign in</a></p>'
        "<p>If you forgot your password, use the reset link on the sign-in page. "
        "If this wasn't you, you can safely ignore this email.</p>"
    )
    return _with_footer(text, html)


async def send_account_exists_email(to: str) -> None:
    """Tell an existing user someone re-registered their address (no-enumeration signup)."""
    link = build_signin_link()
    await _deliver(
        kind="account_exists",
        to=to,
        link=link,
        subject="You already have an AutoApply AI account",
        bodies=_account_exists_bodies(link),
        link_field="signin_link",
    )
