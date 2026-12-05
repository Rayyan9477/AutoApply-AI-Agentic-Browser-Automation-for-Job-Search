"""Fail-fast production config gate, shared by the API and the worker.

Lives outside ``app.main`` so the worker can run it without importing the FastAPI app
(``app.main`` builds the API at import time and initialises Sentry as ``component=api``).
"""

from __future__ import annotations

from app.config.settings import Environment
from app.core.secrets.factory import get_secrets_provider


def validate_production_settings(cfg: object) -> None:
    """Fail-closed at startup if production is misconfigured with insecure defaults.

    Mirrors the secrets-factory guard so a forgotten/placeholder secret can't silently ship
    (a default JWT key = trivial token forgery; a '*' credentialed CORS = any-origin access).
    """
    if cfg.environment != Environment.PRODUCTION:  # type: ignore[attr-defined]
        return
    problems: list[str] = []
    secret = cfg.auth.secret_key.get_secret_value()  # type: ignore[attr-defined]
    if secret in ("", "dev-insecure-change-me") or len(secret) < 16:
        problems.append("AUTH__SECRET_KEY must be a strong, non-default secret")
    if "*" in cfg.cors_origins:  # type: ignore[attr-defined]
        problems.append("CORS_ORIGINS must not contain '*' with credentialed CORS")
    storage = cfg.storage  # type: ignore[attr-defined]
    if storage.provider == "local" and storage.url_signing_secret.get_secret_value() == (
        "dev-insecure-change-me"
    ):
        problems.append("STORAGE__URL_SIGNING_SECRET must be set for local storage")
    problems.extend(cfg.production_problems())  # type: ignore[attr-defined]
    if problems:
        raise RuntimeError("Invalid production configuration: " + "; ".join(problems))


def ensure_secrets_provider(cfg: object) -> None:
    """In production build the (process-cached) secrets provider at boot.

    A malformed ``SECRETS__APP_KEYS`` or missing KMS key id then fails the container start instead
    of surfacing as a 500 on the first encrypt/decrypt.
    """
    if cfg.environment != Environment.PRODUCTION:  # type: ignore[attr-defined]
        return
    get_secrets_provider()
