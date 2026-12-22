"""GDPR data export: a zip of everything the platform stores about one user.

``data.json`` holds the user's profile plus, generically, every model that inherits
:class:`TenantMixin` (read through the tenant filter, so another user's rows can never appear)
plus the few user-owned tables that predate the mixin. A column denylist strips secrets, and
``EXPORT_EXCLUDED`` documents every model deliberately left out; a test fails if a new model
is neither exported nor explicitly excluded. ``files/`` holds the stored resume and
cover-letter files, read through the tenant-confined storage service.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import zipfile
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime
from enum import Enum
from pathlib import PurePosixPath
from typing import IO, Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapper

from app.core.secrets.credential_store import CredentialStore
from app.core.storage import get_storage
from app.core.storage.service import StorageService
from app.db.tenant import tenant_as
from app.models.application import Application
from app.models.base import Base, TenantMixin
from app.models.platform_session import PlatformSession
from app.models.resume import Resume
from app.models.user import User
from app.models.user_llm_config import UserLLMConfig
from app.models.user_settings import UserSettings
from app.schemas.settings import EEOAnswers

logger = structlog.get_logger(__name__)

SPOOL_MAX_BYTES = 10 * 1024 * 1024
_BATCH = 500
# File reads run concurrently under a wall-clock budget so the response always starts before the
# CloudFront origin read timeout (60 s); files not fetched in time are listed in missing_files.
FILE_FETCH_CONCURRENCY = 8
FILE_FETCH_BUDGET_S = 40.0

# User-owned models that are NOT TenantMixin but belong in the export (filtered by user_id).
EXPORT_EXTRA_MODELS: tuple[type[Any], ...] = (UserSettings, UserLLMConfig, PlatformSession)

# Every other model, and why it is not exported. tests/unit/test_data_export.py fails when a
# model is in none of {TenantMixin, EXPORT_EXTRA_MODELS, EXPORT_EXCLUDED}.
EXPORT_EXCLUDED: dict[str, str] = {
    "User": "exported as the profile section (hashed_password stripped)",
    "UserCredential": (
        "encrypted secrets (LLM keys, platform cookies, ATS account passwords); the user's own "
        "EEO answers are exported separately, decrypted, as the top-level 'eeo' section"
    ),
    "RefreshToken": "authentication secrets",
    "PasswordResetToken": "authentication secrets",
    "EmailVerificationToken": "authentication secrets",
    "InviteCode": "platform-level, not user data",
    "SkillFeedback": "derived from per-user skills, has no user_id; system telemetry",
    "SystemIssue": "platform-level anomaly records",
}

# Columns never exported, by exact name or substring (applies to every table).
DENY_COLUMNS = frozenset(
    {
        "hashed_password",
        "token_hash",
        "blob",
        "kek_id",
        "fingerprint_hash",
        "storage_state",
        # site_accounts: metadata is exported (scope, login_email, status, dates); the pointer to
        # the encrypted password blob is not, and the password itself never leaves the vault.
        "credential_ref",
    }
)
DENY_SUBSTRINGS = (
    "password",
    "secret",
    "api_key",
    "cookie",
    "ciphertext",
    "encrypted",
    "wrapped",
    "access_token",
    "refresh_token",
    "private_key",
    "signing_key",
)
# Credential-looking names (``*_token``, ``*_key``, bare ``token``/``key``) are denied unless they
# are harmless usage counters. A new secret-looking column is therefore hidden by default.
ALLOWED_CREDENTIAL_LOOKALIKES = frozenset(
    {"tokens", "prompt_tokens", "completion_tokens", "total_tokens"}
)


def column_denied(name: str) -> bool:
    lowered = name.lower()
    if lowered in ALLOWED_CREDENTIAL_LOOKALIKES:
        return False
    if lowered in DENY_COLUMNS or any(s in lowered for s in DENY_SUBSTRINGS):
        return True
    return lowered in ("token", "key") or lowered.endswith(("_token", "_key"))


def exported_tenant_mappers() -> list[Mapper[Any]]:
    return sorted(
        (m for m in Base.registry.mappers if issubclass(m.class_, TenantMixin)),
        key=lambda m: m.class_.__name__,
    )


def _serialise(value: Any) -> Any:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    return value


def row_to_dict(row: Any, mapper: Mapper[Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in mapper.column_attrs:
        if column_denied(col.key):
            continue
        value = getattr(row, col.key)
        if isinstance(value, bytes | bytearray | memoryview):
            continue  # binary payloads are never inlined
        out[col.key] = _serialise(value)
    return out


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, default=str, ensure_ascii=False).encode()


async def _iter_rows(db: AsyncSession, model: Any, owner: str | None) -> AsyncIterator[Any]:
    """Yield rows in primary-key order, in batches (bounded memory)."""
    pk = model.__mapper__.primary_key[0]
    last = None
    while True:
        stmt = select(model).order_by(pk).limit(_BATCH)
        if owner is not None:  # explicit-owner (non-tenant) tables
            stmt = stmt.where(model.user_id == owner)
        if last is not None:
            stmt = stmt.where(pk > last)
        rows = (await db.execute(stmt)).scalars().all()
        if not rows:
            return
        last = getattr(rows[-1], pk.key)
        for row in rows:
            yield row


async def _collect_files(db: AsyncSession) -> list[tuple[str, str]]:
    """(archive name, storage key) for every stored resume file and cover letter."""
    pairs: list[tuple[str, str]] = []
    resumes = await db.execute(select(Resume.id, Resume.file_path_pdf, Resume.file_path_docx))
    for rid, pdf, docx in resumes.all():
        for key in (pdf, docx):
            if key:
                pairs.append((f"files/resumes/{rid}{PurePosixPath(key).suffix}", key))
    covers = await db.execute(select(Application.id, Application.cover_letter_path))
    for aid, key in covers.all():
        if key:
            pairs.append((f"files/cover_letters/{aid}{PurePosixPath(key).suffix}", key))
    return pairs


async def _fetch_files(
    storage: StorageService, uid: str, pairs: list[tuple[str, str]]
) -> AsyncIterator[tuple[str, str, bytes | None]]:
    """Yield ``(arc_name, key, data)`` as each read completes (None = unavailable).

    Bounded concurrency inside a wall-clock budget; the caller writes each buffer into the zip
    and drops it, so peak memory is ~FILE_FETCH_CONCURRENCY files, not the user's whole corpus.
    """
    deadline = time.monotonic() + FILE_FETCH_BUDGET_S
    sem = asyncio.Semaphore(FILE_FETCH_CONCURRENCY)

    async def one(arc: str, key: str) -> tuple[str, str, bytes | None]:
        return arc, key, await read(key)

    async def read(key: str) -> bytes | None:
        async with sem:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.info("account.export_file_skipped", user_id=uid, key=key, reason="budget")
                return None
            try:
                return await asyncio.wait_for(storage.get(key), timeout=remaining)
            except (FileNotFoundError, KeyError, PermissionError) as exc:
                logger.info(
                    "account.export_file_unavailable",
                    user_id=uid,
                    key=key,
                    error=type(exc).__name__,
                )
            except TimeoutError:
                logger.warning(
                    "account.export_file_unavailable", user_id=uid, key=key, error="TimeoutError"
                )
            except Exception as exc:  # IAM/KMS denial, throttling, network: skip but surface it
                logger.warning(
                    "account.export_file_unavailable",
                    user_id=uid,
                    key=key,
                    error=type(exc).__name__,
                )
            return None

    for fut in asyncio.as_completed([one(arc, key) for arc, key in pairs]):
        yield await fut


async def _eeo_section(db: AsyncSession, uid: str) -> dict[str, Any]:
    """The user's own EEO self-identification, decrypted and normalised like GET /settings/eeo.

    Special-category data the user can already read back via the API; ``{}`` when never set.
    ATS passwords, LLM keys and cookies stay excluded.
    """
    stored = await CredentialStore().get_applicant_eeo(db, uid)
    return EEOAnswers.model_validate(stored).model_dump(mode="json") if stored else {}


async def build_export(db: AsyncSession, user: User) -> IO[bytes]:
    """Build the export zip for ``user`` into a spooled temp file, rewound to the start.

    The caller owns (and must close) the returned file object.
    """
    uid = user.id
    spool = tempfile.SpooledTemporaryFile(max_size=SPOOL_MAX_BYTES)
    try:
        with tenant_as(uid), zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED) as zf:
            storage = StorageService(get_storage(), uid)
            missing: list[str] = []
            pairs = await _collect_files(db)
            async for arc_name, key, data in _fetch_files(storage, uid, pairs):
                if data is None:
                    missing.append(key)
                else:
                    zf.writestr(arc_name, data)
                del data
            missing.sort()

            profile_row = await db.get(User, uid)
            profile = row_to_dict(profile_row or user, User.__mapper__)
            eeo = await _eeo_section(db, uid)

            targets: list[tuple[Any, str | None]] = [
                (m.class_, None) for m in exported_tenant_mappers()
            ] + [(model, uid) for model in EXPORT_EXTRA_MODELS]
            with zf.open("data.json", "w", force_zip64=True) as out:
                head = (
                    b'{"format_version":1,"exported_at":%b,"profile":%b,"eeo":%b,'
                    b'"missing_files":%b,'
                )
                out.write(
                    head
                    % (
                        _dumps(datetime.now(UTC).isoformat()),
                        _dumps(profile),
                        _dumps(eeo),
                        _dumps(missing),
                    )
                )
                out.write(b'"tables":{')
                for i, (model, owner) in enumerate(targets):
                    mapper = model.__mapper__
                    out.write((b"," if i else b"") + _dumps(mapper.local_table.name) + b":[")
                    first = True
                    async for row in _iter_rows(db, model, owner):
                        out.write((b"" if first else b",") + _dumps(row_to_dict(row, mapper)))
                        first = False
                    out.write(b"]")
                out.write(b"}}")
        size = spool.seek(0, 2)
        spool.seek(0)
        logger.info("account.export_built", user_id=uid, bytes=size)
        return spool
    except BaseException:
        spool.close()
        raise


def iter_file(fh: IO[bytes], chunk: int = 64 * 1024) -> Iterator[bytes]:
    """Stream ``fh`` in chunks and close it when exhausted or abandoned."""
    try:
        while data := fh.read(chunk):
            yield data
    finally:
        fh.close()
