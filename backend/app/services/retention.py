"""Data-retention purge (Arq cron): bounded growth of telemetry and expired credentials.

Deletes, in batches and idempotently:
  * run-trajectory screenshot references (and their stored files) past ``screenshot_days``;
  * run-history blobs (``history_key``, the saved agent message log) past ``history_days``
    (default: the trajectory window, 90 days);
  * run trajectories past ``trajectory_days`` with their verdicts, diagnoses and history blobs;
  * used-or-expired password-reset / email-verification tokens past ``verification_token_days``;
  * refresh tokens expired or revoked more than ``refresh_token_days`` ago.

It NEVER touches users, resumes, jobs, applications or llm_usage. Runs unscoped
(``tenant_bypass``): the cron has no tenant.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config.settings import get_settings
from app.core.storage import get_storage
from app.core.storage.keys import user_prefix
from app.core.storage.service import StorageService
from app.db.session import async_session_factory
from app.db.tenant import tenant_bypass
from app.models.email_verification_token import EmailVerificationToken
from app.models.harness import RunDiagnosis, RunTrajectory, RunVerdict
from app.models.password_reset_token import PasswordResetToken
from app.models.refresh_token import RefreshToken

logger = structlog.get_logger(__name__)

BATCH = 1000


def _storage_keys(user_id: str, screenshots: Any) -> list[str]:
    """Entries of a screenshots JSON list that are tenant storage keys (others are local paths)."""
    prefix = user_prefix(user_id) + "/"
    out: list[str] = []
    for entry in screenshots if isinstance(screenshots, list) else []:
        if isinstance(entry, str) and entry.startswith(prefix):
            out.append(entry)
    return out


def _unmanaged_refs(user_id: str, entries: Any) -> list[str]:
    """Non-empty references that are NOT keys under the owner's tenant prefix.

    The storage contract says screenshots and ``history_key`` are keys from ``screenshot_key`` /
    ``trajectory_key``. Anything else (a local path, another tenant's key) can never be deleted
    here, so it is reported loudly instead of being silently dropped with its reference.
    """
    prefix = user_prefix(user_id) + "/"
    items = entries if isinstance(entries, list) else [entries]
    return [e for e in items if isinstance(e, str) and e and not e.startswith(prefix)]


def _warn_unmanaged(user_id: str, run_id: str, refs: list[str]) -> None:
    logger.warning("retention.unmanaged_ref", user_id=user_id, run_id=run_id, count=len(refs))


async def _delete_files(user_id: str, keys: list[str]) -> bool:
    """Delete stored files; True only when all deletions succeeded (else keep the references)."""
    if not keys:
        return True
    storage = StorageService(get_storage(), user_id)
    ok = True
    for key in keys:
        try:
            await storage.delete(key)
        except Exception as exc:
            ok = False
            logger.warning("retention.file_delete_failed", user_id=user_id, key=key, error=str(exc))
    return ok


async def _purge_screenshots(db: AsyncSession, cutoff: datetime) -> tuple[int, int]:
    """Clear screenshot refs on old trajectories. Returns (trajectories cleared, files removed)."""
    cleared = files = 0
    last = ""
    while True:
        rows = (
            await db.execute(
                select(RunTrajectory.id, RunTrajectory.user_id, RunTrajectory.screenshots)
                .where(RunTrajectory.created_at < cutoff, RunTrajectory.id > last)
                .order_by(RunTrajectory.id)
                .limit(BATCH)
            )
        ).all()
        if not rows:
            break
        last = rows[-1][0]
        for run_id, user_id, shots in rows:
            if not shots:
                continue
            keys = _storage_keys(user_id, shots)
            unmanaged = _unmanaged_refs(user_id, shots)
            if unmanaged:
                _warn_unmanaged(user_id, run_id, unmanaged)
            if not keys:
                continue  # nothing deletable here (only unmanaged refs): leave the row as is
            if not await _delete_files(user_id, keys):
                continue  # retry next run rather than orphan files
            await db.execute(
                update(RunTrajectory)
                .where(RunTrajectory.id == run_id)
                .values(screenshots=unmanaged)  # keep what we could not delete
                .execution_options(synchronize_session=False)
            )
            cleared += 1
            files += len(keys)
        await db.commit()
    return cleared, files


async def _purge_history(db: AsyncSession, cutoff: datetime) -> tuple[int, int]:
    """Delete history blobs past ``cutoff`` and clear their references (rows are kept)."""
    cleared = 0
    last = ""
    while True:
        rows = (
            await db.execute(
                select(RunTrajectory.id, RunTrajectory.user_id, RunTrajectory.history_key)
                .where(
                    RunTrajectory.created_at < cutoff,
                    RunTrajectory.history_key.isnot(None),
                    RunTrajectory.id > last,
                )
                .order_by(RunTrajectory.id)
                .limit(BATCH)
            )
        ).all()
        if not rows:
            break
        last = rows[-1][0]
        for run_id, user_id, key in rows:
            keys = _storage_keys(user_id, [key])
            unmanaged = _unmanaged_refs(user_id, [key])
            if unmanaged:
                _warn_unmanaged(user_id, run_id, unmanaged)
                continue  # not ours to delete: keep the reference so it stays visible
            if not await _delete_files(user_id, keys):
                continue  # retry next run rather than orphan the blob
            await db.execute(
                update(RunTrajectory)
                .where(RunTrajectory.id == run_id)
                .values(history_key=None)
                .execution_options(synchronize_session=False)
            )
            cleared += 1
        await db.commit()
    return cleared, cleared


async def _purge_trajectories(db: AsyncSession, cutoff: datetime) -> dict[str, int]:
    counts = {"trajectories": 0, "verdicts": 0, "diagnoses": 0, "files": 0}
    while True:
        rows = (
            await db.execute(
                select(
                    RunTrajectory.id,
                    RunTrajectory.user_id,
                    RunTrajectory.screenshots,
                    RunTrajectory.history_key,
                )
                .where(RunTrajectory.created_at < cutoff)
                .order_by(RunTrajectory.id)
                .limit(BATCH)
            )
        ).all()
        if not rows:
            break
        deletable: list[str] = []
        for run_id, user_id, shots, history_key in rows:
            refs = [*(shots if isinstance(shots, list) else []), history_key]
            keys = _storage_keys(user_id, refs)
            unmanaged = _unmanaged_refs(user_id, refs)
            if unmanaged:  # the row still expires (hard privacy window); the file is reported
                _warn_unmanaged(user_id, run_id, unmanaged)
            if await _delete_files(user_id, keys):
                deletable.append(run_id)
                counts["files"] += len(keys)
        if not deletable:
            break  # every batch row failed file deletion: stop, retry next run
        for model, name in ((RunVerdict, "verdicts"), (RunDiagnosis, "diagnoses")):
            res = await db.execute(delete(model).where(model.run_id.in_(deletable)))
            counts[name] += res.rowcount or 0
        res = await db.execute(delete(RunTrajectory).where(RunTrajectory.id.in_(deletable)))
        counts["trajectories"] += res.rowcount or 0
        await db.commit()
        if len(rows) < BATCH and len(deletable) == len(rows):
            break
    return counts


async def _delete_batched(db: AsyncSession, model: Any, condition: Any) -> int:
    total = 0
    while True:
        ids = (await db.execute(select(model.id).where(condition).limit(BATCH))).scalars().all()
        if not ids:
            return total
        res = await db.execute(delete(model).where(model.id.in_(ids)))
        await db.commit()
        total += res.rowcount or 0


async def purge_expired(
    now: datetime | None = None,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    history_days: int | None = None,
) -> dict[str, int]:
    """Run every retention purge once; returns per-category deleted counts.

    ``history_days`` overrides the history-blob window (default ``RETENTION__HISTORY_DAYS`` when
    the setting exists, else the trajectory window).
    """
    cfg = get_settings().retention
    now = now or datetime.now(UTC)
    if now.tzinfo is not None:
        now = now.astimezone(UTC).replace(tzinfo=None)  # columns store naive UTC

    shot_cutoff = now - timedelta(days=cfg.screenshot_days)
    traj_cutoff = now - timedelta(days=cfg.trajectory_days)
    history_cutoff = now - timedelta(
        days=history_days or getattr(cfg, "history_days", None) or cfg.trajectory_days
    )
    token_cutoff = now - timedelta(days=cfg.verification_token_days)
    refresh_cutoff = now - timedelta(days=cfg.refresh_token_days)

    result: dict[str, int] = {}
    with tenant_bypass():
        async with (session_factory or async_session_factory)() as db:
            cleared, shot_files = await _purge_screenshots(db, shot_cutoff)
            result["screenshots_cleared"] = cleared
            result["history_blobs"], history_files = await _purge_history(db, history_cutoff)
            traj = await _purge_trajectories(db, traj_cutoff)
            result["trajectories"] = traj["trajectories"]
            result["verdicts"] = traj["verdicts"]
            result["diagnoses"] = traj["diagnoses"]
            result["files"] = shot_files + history_files + traj["files"]
            for model, name in (
                (PasswordResetToken, "password_reset_tokens"),
                (EmailVerificationToken, "email_verification_tokens"),
            ):
                # Spent (used) or expired, and old enough that neither audit nor retry needs it.
                result[name] = await _delete_batched(
                    db,
                    model,
                    and_(
                        or_(model.used_at.isnot(None), model.expires_at < now),
                        model.created_at < token_cutoff,
                    ),
                )
            # Revoked tokens carry no timestamp of their own: age is measured from creation.
            result["refresh_tokens"] = await _delete_batched(
                db,
                RefreshToken,
                or_(
                    RefreshToken.expires_at < refresh_cutoff,
                    and_(RefreshToken.revoked.is_(True), RefreshToken.created_at < refresh_cutoff),
                ),
            )
    logger.info("retention.purged", **result)
    return result
