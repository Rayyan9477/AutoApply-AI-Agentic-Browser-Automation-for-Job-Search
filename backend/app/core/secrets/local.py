"""Fernet/MultiFernet envelope-encryption secrets provider (the shipped default).

Each secret gets a fresh 256-bit data key (DEK); the plaintext is sealed with AES-GCM under
the DEK with the full ``context`` (user_id/kind/provider) as AAD, so a blob copied to another
user or credential kind fails to decrypt. The DEK is wrapped by the app's KEK
(``MultiFernet``, so KEK rotation is supported by prepending a new key to
``SECRETS__APP_KEYS``). Legacy ``envelope-fernet-v1`` blobs (no context binding) still
decrypt; ``CredentialStore.rotate_all`` upgrades them. AWS production uses the KMS provider
(``SECRETS__PROVIDER=kms``, see ``kms.py``).
"""

from __future__ import annotations

import base64
import hashlib
import os

from cryptography.fernet import Fernet, MultiFernet
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.secrets.base import EncryptedBlob, SecretsProvider, context_aad

LEGACY_SCHEME = "envelope-fernet-v1"
LOCAL_SCHEME_V2 = "envelope-fernet-aead-v1"
_NONCE_LEN = 12


def _kek_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16]


class LocalSecretsProvider(SecretsProvider):
    """Envelope encryption with app-held Fernet keys (first key is the current KEK)."""

    def __init__(self, app_keys: list[str], *, refuse_legacy: bool = False) -> None:
        if not app_keys:
            raise ValueError("LocalSecretsProvider requires at least one key (SECRETS__APP_KEYS)")
        self._kek = MultiFernet([Fernet(k) for k in app_keys])
        self._current_kek_id = _kek_id(app_keys[0])
        self._refuse_legacy = refuse_legacy

    @property
    def current_kek_id(self) -> str:
        return self._current_kek_id

    @property
    def current_scheme(self) -> str:
        return LOCAL_SCHEME_V2

    async def encrypt(self, plaintext: bytes, *, context: dict[str, str]) -> EncryptedBlob:
        dek = AESGCM.generate_key(bit_length=256)
        nonce = os.urandom(_NONCE_LEN)
        ct = AESGCM(dek).encrypt(nonce, plaintext, context_aad(context))
        return EncryptedBlob(
            kek_id=self._current_kek_id,
            wrapped_dek=self._kek.encrypt(dek).decode(),
            ciphertext=base64.b64encode(nonce + ct).decode(),
            scheme=LOCAL_SCHEME_V2,
        )

    async def decrypt(self, blob: EncryptedBlob, *, context: dict[str, str]) -> bytes:
        if blob.scheme == LEGACY_SCHEME:
            if self._refuse_legacy:
                raise ValueError("legacy unbound secrets blob refused")
            dek = self._kek.decrypt(blob.wrapped_dek.encode())
            return Fernet(dek).decrypt(blob.ciphertext.encode())
        if blob.scheme != LOCAL_SCHEME_V2:
            raise ValueError(f"unsupported secrets scheme: {blob.scheme}")
        dek = self._kek.decrypt(blob.wrapped_dek.encode())
        raw = base64.b64decode(blob.ciphertext)
        return AESGCM(dek).decrypt(raw[:_NONCE_LEN], raw[_NONCE_LEN:], context_aad(context))

    async def rotate(self, blob: EncryptedBlob, *, context: dict[str, str]) -> EncryptedBlob:
        plaintext = await self.decrypt(blob, context=context)
        return await self.encrypt(plaintext, context=context)
