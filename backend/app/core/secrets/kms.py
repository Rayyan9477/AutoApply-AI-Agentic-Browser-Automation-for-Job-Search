"""AWS KMS envelope-encryption secrets provider.

Per secret: ``GenerateDataKey`` (AES_256) under the configured CMK with
``EncryptionContext={"user_id": ...}``; the plaintext DEK encrypts the data with AES-256-GCM
(full ``context`` bound as AAD) and only the KMS-wrapped DEK is persisted. Decryption calls
KMS ``Decrypt`` with the same ``user_id`` context, so a blob cannot be opened for another
user. Plaintext DEKs are held in a bounded in-memory TTL cache (never logged, never in repr)
to avoid a KMS round trip per read. The sync boto3 client runs in a worker thread.

Legacy Fernet blobs (``scheme == "envelope-fernet-v1"``) still decrypt through an optional
``legacy`` provider so ``CredentialStore.rotate_all`` can migrate Fernet -> KMS.
"""

from __future__ import annotations

import asyncio
import base64
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.secrets.base import EncryptedBlob, SecretsProvider, context_aad
from app.core.secrets.local import LOCAL_SCHEME_V2

SCHEME = "envelope-kms-v1"
_LEGACY_SCHEME = "envelope-fernet-v1"
_NONCE_LEN = 12


_aad = context_aad


def _user_id(context: dict[str, str]) -> str:
    uid = context.get("user_id")
    if not uid:
        raise ValueError("KMS secrets context requires user_id")
    return uid


class KmsSecretsProvider(SecretsProvider):
    """Envelope encryption with AWS KMS-wrapped data keys and AES-GCM data encryption."""

    def __init__(
        self,
        *,
        key_id: str,
        region: str = "us-east-1",
        dek_cache_ttl_s: int = 300,
        dek_cache_max: int = 256,
        client: Any | None = None,
        legacy: SecretsProvider | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not key_id:
            raise ValueError("SECRETS__KMS_KEY_ID must be set for the kms secrets provider")
        if client is None:
            import boto3  # type: ignore[import-untyped]

            client = boto3.client("kms", region_name=region)
        self._client = client
        self._key_id = key_id
        self._ttl = dek_cache_ttl_s
        self._max = dek_cache_max
        self._legacy = legacy
        self._clock = clock
        # (user_id, wrapped_dek) -> (expires_at, plaintext DEK)
        self._cache: OrderedDict[tuple[str, str], tuple[float, bytes]] = OrderedDict()

    def __repr__(self) -> str:
        return f"KmsSecretsProvider(key_id={self._key_id!r})"

    @property
    def current_kek_id(self) -> str:
        return self._key_id

    # --- DEK cache -------------------------------------------------------------------
    def _cache_size(self) -> int:
        return len(self._cache)

    def _cache_get(self, key: tuple[str, str]) -> bytes | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        if entry[0] <= self._clock():
            del self._cache[key]
            return None
        self._cache.move_to_end(key)
        return entry[1]

    def _cache_put(self, key: tuple[str, str], dek: bytes) -> None:
        if self._ttl <= 0 or self._max <= 0:
            return
        self._cache[key] = (self._clock() + self._ttl, dek)
        self._cache.move_to_end(key)
        while len(self._cache) > self._max:
            self._cache.popitem(last=False)

    @property
    def current_scheme(self) -> str:
        return SCHEME

    # --- interface -------------------------------------------------------------------
    async def encrypt(self, plaintext: bytes, *, context: dict[str, str]) -> EncryptedBlob:
        uid = _user_id(context)
        resp = await asyncio.to_thread(
            self._client.generate_data_key,
            KeyId=self._key_id,
            KeySpec="AES_256",
            EncryptionContext={"user_id": uid},
        )
        dek: bytes = resp["Plaintext"]
        wrapped = base64.b64encode(resp["CiphertextBlob"]).decode()
        nonce = os.urandom(_NONCE_LEN)
        ct = AESGCM(dek).encrypt(nonce, plaintext, _aad(context))
        self._cache_put((uid, wrapped), dek)
        return EncryptedBlob(
            kek_id=self._key_id,
            wrapped_dek=wrapped,
            ciphertext=base64.b64encode(nonce + ct).decode(),
            scheme=SCHEME,
        )

    async def decrypt(self, blob: EncryptedBlob, *, context: dict[str, str]) -> bytes:
        if blob.scheme in {_LEGACY_SCHEME, LOCAL_SCHEME_V2}:
            if self._legacy is None:
                raise ValueError(
                    "legacy Fernet blob but no legacy provider configured (set SECRETS__APP_KEYS)"
                )
            return await self._legacy.decrypt(blob, context=context)
        if blob.scheme != SCHEME:
            raise ValueError(f"unsupported secrets scheme: {blob.scheme}")
        uid = _user_id(context)
        cache_key = (uid, blob.wrapped_dek)
        dek = self._cache_get(cache_key)
        if dek is None:
            resp = await asyncio.to_thread(
                self._client.decrypt,
                CiphertextBlob=base64.b64decode(blob.wrapped_dek),
                KeyId=blob.kek_id,
                EncryptionContext={"user_id": uid},
            )
            dek = resp["Plaintext"]
            self._cache_put(cache_key, dek)
        raw = base64.b64decode(blob.ciphertext)
        return AESGCM(dek).decrypt(raw[:_NONCE_LEN], raw[_NONCE_LEN:], _aad(context))

    async def rotate(self, blob: EncryptedBlob, *, context: dict[str, str]) -> EncryptedBlob:
        plaintext = await self.decrypt(blob, context=context)
        return await self.encrypt(plaintext, context=context)
