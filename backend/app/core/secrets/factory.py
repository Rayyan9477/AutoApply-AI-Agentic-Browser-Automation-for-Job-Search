"""Secrets provider factory. The Fernet envelope provider (``SECRETS__PROVIDER=local``,
keys via ``SECRETS__APP_KEYS``) is the shipped default; ``kms`` selects the AWS KMS envelope
provider (any ``SECRETS__APP_KEYS`` are kept as a legacy Fernet decryptor for migration)."""

from __future__ import annotations

from functools import lru_cache

from cryptography.fernet import Fernet

from app.config.settings import Environment, get_settings
from app.core.secrets.base import SecretsProvider
from app.core.secrets.local import LocalSecretsProvider


@lru_cache(maxsize=2)
def get_secrets_provider(*, for_rotation: bool = False) -> SecretsProvider:
    """Return the configured secrets provider (process-cached).

    ``for_rotation=True`` never refuses legacy blobs (``SECRETS__REFUSE_LEGACY`` is ignored):
    ``CredentialStore.rotate_all`` is the one place a legacy ``envelope-fernet-v1`` row must
    still be readable, so it can be re-bound. Normal reads keep refusing them.
    """
    settings = get_settings()
    cfg = settings.secrets
    refuse = bool(cfg.refuse_legacy) and not for_rotation
    if cfg.provider == "local":
        keys = [k.strip() for k in cfg.app_keys.split(",") if k.strip()]
        if not keys:
            if settings.environment == Environment.PRODUCTION:
                raise ValueError("SECRETS__APP_KEYS must be set in production")
            # Ephemeral dev key: fine for single-process local/test use.
            keys = [Fernet.generate_key().decode()]
        return LocalSecretsProvider(keys, refuse_legacy=refuse)
    if cfg.provider == "kms":
        from app.core.secrets.kms import KmsSecretsProvider

        if not cfg.kms_key_id:
            raise ValueError("SECRETS__KMS_KEY_ID must be set when SECRETS__PROVIDER=kms")
        keys = [k.strip() for k in cfg.app_keys.split(",") if k.strip()]
        return KmsSecretsProvider(
            key_id=cfg.kms_key_id,
            region=cfg.kms_region,
            dek_cache_ttl_s=cfg.dek_cache_ttl_s,
            dek_cache_max=cfg.dek_cache_max,
            legacy=LocalSecretsProvider(keys, refuse_legacy=refuse) if keys else None,
        )
    raise ValueError(f"Unknown secrets provider: {cfg.provider}")
