"""Per-user encrypted credential storage.

Stores BYO LLM keys (``kind=llm_key``) and platform browser session state
(``kind=platform_cookies`` — an encrypted ``storage_state`` from an assisted login, D7).
``user_id`` is always passed explicitly — ``UserCredential`` is intentionally not a
``TenantMixin`` entity (reads may run outside a tenant context, e.g. in the worker).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.secrets.base import EncryptedBlob, SecretsProvider
from app.core.secrets.factory import get_secrets_provider
from app.models.user_credential import UserCredential

logger = structlog.get_logger(__name__)

_KIND_LLM_KEY = "llm_key"
_KIND_COOKIES = "platform_cookies"
KIND_ATS_ACCOUNT = "ats_account"
KIND_APPLICANT_EEO = "applicant_eeo"
_EEO_PROVIDER = "self"  # one EEO blob per user
_PROVIDER_MAX = 50  # user_credentials.provider column width


def ats_account_ref(scope: str) -> str:
    """Stable ``provider`` key for an ATS-account blob (the scope may exceed the column width).

    The scope is lower-cased and hashed, so ``Acme.WD5.myworkdayjobs.com`` and the same host in
    lower case address one blob. Stored in ``site_accounts.credential_ref``.
    """
    digest = hashlib.sha256(scope.strip().lower().encode()).hexdigest()[:40]
    ref = f"acct:{digest}"
    assert len(ref) <= _PROVIDER_MAX
    return ref


class CredentialStore:
    """Reads and writes envelope-encrypted credentials for a user."""

    def __init__(self, provider: SecretsProvider | None = None) -> None:
        self._provider = provider or get_secrets_provider()
        self.last_failed = 0  # rows the last ``rotate_all`` could not re-wrap

    async def _put(
        self,
        db: AsyncSession,
        user_id: str,
        kind: str,
        provider: str,
        plaintext: bytes,
        *,
        commit: bool = True,
    ) -> None:
        context = {"user_id": user_id, "kind": kind, "provider": provider}
        blob = await self._provider.encrypt(plaintext, context=context)
        existing = (
            await db.execute(
                select(UserCredential).where(
                    UserCredential.user_id == user_id,
                    UserCredential.kind == kind,
                    UserCredential.provider == provider,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                UserCredential(
                    user_id=user_id,
                    kind=kind,
                    provider=provider,
                    blob=blob.model_dump(),
                    kek_id=blob.kek_id,
                )
            )
        else:
            existing.blob = blob.model_dump()
            existing.kek_id = blob.kek_id
        if commit:
            await db.commit()
        else:
            await db.flush()

    async def _get(self, db: AsyncSession, user_id: str, kind: str, provider: str) -> bytes | None:
        row = (
            await db.execute(
                select(UserCredential).where(
                    UserCredential.user_id == user_id,
                    UserCredential.kind == kind,
                    UserCredential.provider == provider,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        context = {"user_id": user_id, "kind": kind, "provider": provider}
        return await self._provider.decrypt(EncryptedBlob(**row.blob), context=context)

    async def put_llm_key(
        self, db: AsyncSession, user_id: str, provider_name: str, api_key: str
    ) -> None:
        """Encrypt and upsert a user's BYO LLM provider key."""
        await self._put(db, user_id, _KIND_LLM_KEY, provider_name, api_key.encode())

    async def get_llm_key(self, db: AsyncSession, user_id: str, provider_name: str) -> str | None:
        """Return a user's decrypted LLM provider key, or ``None`` if not set."""
        data = await self._get(db, user_id, _KIND_LLM_KEY, provider_name)
        return data.decode() if data is not None else None

    async def save_session_cookies(
        self, db: AsyncSession, user_id: str, platform: str, storage_state: dict[str, Any]
    ) -> None:
        """Encrypt and upsert a platform's browser ``storage_state`` (assisted-login session)."""
        await self._put(db, user_id, _KIND_COOKIES, platform, json.dumps(storage_state).encode())

    async def load_session_cookies(
        self, db: AsyncSession, user_id: str, platform: str
    ) -> dict[str, Any] | None:
        """Return a platform's decrypted browser ``storage_state``, or ``None`` if not set."""
        data = await self._get(db, user_id, _KIND_COOKIES, platform)
        return json.loads(data.decode()) if data is not None else None

    async def delete_session_cookies(self, db: AsyncSession, user_id: str, platform: str) -> bool:
        """Delete a platform's stored session cookies. Returns True if a row was removed."""
        result = await db.execute(
            delete(UserCredential).where(
                UserCredential.user_id == user_id,
                UserCredential.kind == _KIND_COOKIES,
                UserCredential.provider == platform,
            )
        )
        await db.commit()
        return result.rowcount > 0

    async def _delete(self, db: AsyncSession, user_id: str, kind: str, provider: str) -> bool:
        result = await db.execute(
            delete(UserCredential).where(
                UserCredential.user_id == user_id,
                UserCredential.kind == kind,
                UserCredential.provider == provider,
            )
        )
        return (result.rowcount or 0) > 0

    async def put_ats_account(
        self,
        db: AsyncSession,
        user_id: str,
        scope: str,
        payload: dict[str, Any],
        *,
        commit: bool = True,
    ) -> str:
        """Encrypt and upsert an ATS site account (``{login_email, password}``) for ``scope``.

        Returns the ``credential_ref`` (the blob's provider key). With ``commit=False`` the
        caller owns the transaction, so the blob and its ``site_accounts`` row land atomically.
        """
        ref = ats_account_ref(scope)
        await self._put(
            db, user_id, KIND_ATS_ACCOUNT, ref, json.dumps(payload).encode(), commit=commit
        )
        return ref

    async def get_ats_account(
        self, db: AsyncSession, user_id: str, scope: str
    ) -> dict[str, Any] | None:
        """Return the decrypted ATS account payload for ``scope``, or ``None``."""
        data = await self._get(db, user_id, KIND_ATS_ACCOUNT, ats_account_ref(scope))
        return json.loads(data.decode()) if data is not None else None

    async def delete_ats_account(
        self, db: AsyncSession, user_id: str, scope: str, *, commit: bool = True
    ) -> bool:
        """Delete the ATS account blob for ``scope``. Returns True if a row was removed."""
        removed = await self._delete(db, user_id, KIND_ATS_ACCOUNT, ats_account_ref(scope))
        if commit:
            await db.commit()
        return removed

    async def put_applicant_eeo(
        self, db: AsyncSession, user_id: str, answers: dict[str, Any]
    ) -> None:
        """Encrypt and upsert the user's EEO self-identification answers."""
        await self._put(
            db, user_id, KIND_APPLICANT_EEO, _EEO_PROVIDER, json.dumps(answers).encode()
        )

    async def get_applicant_eeo(self, db: AsyncSession, user_id: str) -> dict[str, Any] | None:
        """Return the user's decrypted EEO answers, or ``None`` if never set."""
        data = await self._get(db, user_id, KIND_APPLICANT_EEO, _EEO_PROVIDER)
        return json.loads(data.decode()) if data is not None else None

    async def rotate_all(self, db: AsyncSession) -> int:
        """Re-wrap every stored credential under the provider's CURRENT KEK.

        Run after prepending a new key to ``SECRETS__APP_KEYS`` (MultiFernet still decrypts
        old blobs; this re-encrypts them to the new KEK). Skips rows already on the current
        KEK and scheme (so legacy unbound blobs are upgraded to context-bound ones).
        Returns the number of rows rotated; rows that cannot be re-wrapped are skipped and counted
        in ``last_failed``. Run it with ``get_secrets_provider(for_rotation=True)`` so
        ``SECRETS__REFUSE_LEGACY`` does not block the legacy rows it exists to retire. Runs
        UNSCOPED (all tenants); an admin op.
        """
        current = self._provider.current_kek_id
        scheme = self._provider.current_scheme
        rows = (await db.execute(select(UserCredential))).scalars().all()
        rotated = 0
        failed = 0
        for row in rows:
            if row.kek_id == current and (
                scheme is None or (row.blob or {}).get("scheme") == scheme
            ):
                continue
            context = {"user_id": row.user_id, "kind": row.kind, "provider": row.provider}
            try:
                new_blob = await self._provider.rotate(EncryptedBlob(**row.blob), context=context)
            except Exception as exc:  # one bad row must not abort the batch; id only, no blob
                failed += 1
                logger.warning("rotate_all_row_failed", row_id=row.id, error=type(exc).__name__)
                continue
            row.blob = new_blob.model_dump()
            row.kek_id = new_blob.kek_id
            rotated += 1
        self.last_failed = failed
        if rotated:
            await db.commit()
        return rotated
