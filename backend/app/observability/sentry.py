"""Optional Sentry error tracking. No-op unless SENTRY_DSN is configured."""

from __future__ import annotations

import os
from typing import Any

import structlog

from app.config.settings import get_settings
from app.observability.redaction import redact_value, strip_url

logger = structlog.get_logger(__name__)

_initialized = False


def scrub_event(event: Any, _hint: Any = None) -> Any:
    """Sentry ``before_send``: drop request bodies/cookies/headers and apply log redaction."""
    request = event.get("request")
    if isinstance(request, dict):
        for dropped in ("data", "cookies", "headers", "query_string"):
            request.pop(dropped, None)
        url = request.get("url")
        if isinstance(url, str):
            request["url"] = strip_url(url)
    for section in (
        "extra",
        "contexts",
        "tags",
        "user",
        "breadcrumbs",
        "exception",
        "message",
        "logentry",
    ):
        if section in event:
            event[section] = redact_value(section, event[section])
    return event


def scrub_breadcrumb(crumb: Any, _hint: Any = None) -> Any:
    """Sentry ``before_breadcrumb``: same redaction for breadcrumb data and messages."""
    redacted = redact_value("breadcrumb", crumb)
    return redacted if isinstance(redacted, dict) else crumb


# The app's own stack: the non-AI integrations sentry-sdk 2.34 auto-enabled here.
_INTEGRATIONS = (
    ("starlette", "StarletteIntegration"),
    ("fastapi", "FastApiIntegration"),
    ("arq", "ArqIntegration"),
    ("sqlalchemy", "SqlalchemyIntegration"),
    ("asyncpg", "AsyncPGIntegration"),  # the ``postgres`` extra
    ("redis", "RedisIntegration"),
    ("httpx", "HttpxIntegration"),
    ("boto3", "Boto3Integration"),  # botocore: the ``aws`` extra
)


def _integrations() -> list[Any]:
    """Instances of ``_INTEGRATIONS`` whose library is installed (an optional extra may not be)."""
    from importlib import import_module

    from sentry_sdk.integrations import DidNotEnable

    out: list[Any] = []
    for module, name in _INTEGRATIONS:
        try:
            out.append(getattr(import_module(f"sentry_sdk.integrations.{module}"), name)())
        except (DidNotEnable, ImportError):
            continue
    return out


def init_sentry(component: str) -> bool:
    """Initialize Sentry for a process (API or worker). Returns True if enabled.

    Safe to call when SENTRY_DSN is unset (no-op) or the SDK is not installed. Idempotent.
    """
    global _initialized
    if _initialized:
        return True

    settings = get_settings()
    dsn = settings.sentry_dsn.get_secret_value()
    if not dsn:
        return False

    try:
        import sentry_sdk
    except ImportError:  # pragma: no cover - defensive; sentry-sdk is declared in pyproject
        logger.warning("sentry_sdk_not_installed")
        return False

    sentry_sdk.init(
        dsn=dsn,
        environment=settings.environment.value,
        release=os.environ.get("RELEASE") or os.environ.get("GIT_SHA"),
        traces_sample_rate=0.0,  # error tracking only by default; opt into tracing later
        send_default_pii=False,
        include_local_variables=False,
        max_request_body_size="never",
        before_send=scrub_event,
        before_breadcrumb=scrub_breadcrumb,
        # An explicit list, never the SDK's auto-enabling: since 2.7x that also turns on the
        # PydanticAI / MCP / GoogleGenAI integrations, whose import alone pulls pydantic_ai into
        # the API and worker (``runtime.factory`` keeps it off that path) and which report every
        # handled browser-use tool retry, argument text included, as an error event.
        auto_enabling_integrations=False,
        integrations=_integrations(),
    )
    sentry_sdk.set_tag("component", component)
    _initialized = True
    logger.info("sentry_initialized", component=component, environment=settings.environment.value)
    return True
