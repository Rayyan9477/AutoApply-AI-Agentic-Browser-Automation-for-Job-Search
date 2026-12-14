"""The per-run directory of an isolated engine: layout, staged inputs, artifact copy-out, removal.

The parent creates everything (no symlinks can exist yet), the child's cwd is ``RunDir.root``.
Artifacts are copied OUT only after every writer is dead, through symlink/hardlink/size/magic
checks (spec section 11).
"""

from __future__ import annotations

import contextlib
import dataclasses
import gzip
import os
import shutil
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from app.core.automation.runtime.child_env import SpawnConfig
from app.core.automation.runtime.chrome import find_chrome
from app.core.automation.runtime.contract import ApplyRequest
from app.core.automation.runtime.protocol import OutcomeWire

logger = structlog.get_logger(__name__)

RUN_PREFIX = "aa-iso-"
MAX_SHOT_BYTES = 5 * 1024 * 1024
MAX_HISTORY_BYTES = 20 * 1024 * 1024
MAX_HISTORY_INFLATED = 64 * 1024 * 1024
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_REPARSE = 0x400


@dataclass(frozen=True)
class RunDir:
    root: Path
    home: Path
    tmp: Path
    bh: Path
    aw: Path
    inp: Path
    out: Path


def _win() -> bool:
    return sys.platform == "win32"


def _chown(path: Path, uid: int | None, gid: int | None) -> None:
    if uid is not None and hasattr(os, "chown"):
        os.chown(path, uid, gid if gid is not None else -1)


def prepare_run_dir(cfg: SpawnConfig, uid: int | None) -> RunDir:
    """Create the run dir under ``cfg.run_root`` (mode 0711/0700 on POSIX, chowned at uid level)."""
    posix = not _win()
    root = Path(tempfile.mkdtemp(prefix=RUN_PREFIX, dir=cfg.run_root))
    run = RunDir(
        root=root,
        home=root / "home",
        tmp=root / "tmp",
        bh=root / "bh",
        aw=root / "aw",
        inp=root / "in",
        out=root / "out",
    )
    try:
        if posix:
            os.chmod(root, 0o711 if cfg.level == "uid" else 0o700)
        for d in (
            run.home,
            run.tmp,
            run.bh,
            run.bh / "rt",
            run.bh / "tmp",
            run.aw,
            run.inp,
            run.out,
        ):
            d.mkdir(parents=True, exist_ok=True)
        if _win():
            (run.home / "AppData" / "Roaming").mkdir(parents=True, exist_ok=True)
            (run.home / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
        elif cfg.level == "uid":
            for d in (run.home, run.tmp, run.bh, run.bh / "rt", run.bh / "tmp", run.out, run.inp):
                os.chmod(d, 0o700)
                _chown(d, uid, cfg.gid)
            os.chmod(run.aw, 0o555)
        if posix and cfg.level != "uid":
            os.chmod(run.aw, 0o500)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return run


def stage_inputs(
    run: RunDir, req: ApplyRequest, *, uid: int | None, gid: int | None = None
) -> ApplyRequest:
    """Copy the resume / cover letter into ``in/`` and return the request the child gets."""
    resume = _stage(run, req.resume_path, uid, gid)
    cover = _stage(run, req.cover_letter_path, uid, gid) if req.cover_letter_path else None
    if uid is not None and hasattr(os, "chown"):
        os.chmod(run.inp, 0o500)
    return dataclasses.replace(
        req,
        resume_path=resume,
        cover_letter_path=cover,
        artifacts_dir=str(run.out),
        chromium_path=str(find_chrome(req.chromium_path)),
    )


def _stage(run: RunDir, src: str, uid: int | None, gid: int | None) -> str:
    dst = run.inp / Path(src).name
    shutil.copyfile(src, dst)
    if not _win():
        os.chmod(dst, 0o400)
    _chown(dst, uid, gid)
    return str(dst)


# ---- copy-out -----------------------------------------------------------------------------


def _open_checked(base: Path, rel: str, *, max_bytes: int, owners: set[int] | None) -> bytes | None:
    """Read ``base/rel`` refusing links; returns ``None`` when anything is wrong."""
    parts = rel.split("/")
    try:
        if sys.platform == "win32":
            cur = base
            for part in parts:
                cur = cur / part
                st = os.lstat(cur)
                if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE:
                    return None
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                return None
            return cur.read_bytes()
        flags_dir = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_DIRECTORY", 0)
        fd = os.open(base, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            for part in parts[:-1]:
                nxt = os.open(part, flags_dir, dir_fd=fd)
                os.close(fd)
                fd = nxt
            ffd = os.open(
                parts[-1], os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=fd
            )
        finally:
            os.close(fd)
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > max_bytes:
                return None
            if owners is not None and st.st_uid not in owners:
                return None
            with os.fdopen(ffd, "rb", closefd=False) as fh:
                return fh.read(max_bytes + 1)[: max_bytes + 1]
        finally:
            os.close(ffd)
    except OSError:
        return None


def _gzip_ok(data: bytes) -> bool:
    if data[:2] != b"\x1f\x8b":
        return False
    total = 0
    try:
        import io

        with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
            while chunk := gz.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_HISTORY_INFLATED:
                    return False
    except (OSError, EOFError, gzip.BadGzipFile):
        return False
    return True


def copy_artifacts(
    run: RunDir, wire: OutcomeWire, dest: Path, *, keep: int, owner_uid: int | None
) -> tuple[tuple[str, ...], str | None, int]:
    """Copy the named artifacts into ``dest``; returns ``(screenshots, history, rejected)``."""
    owners: set[int] | None = None
    if owner_uid is not None and hasattr(os, "geteuid"):
        owners = {owner_uid, os.geteuid()}
    rejected = 0
    shots: list[str] = []
    for rel in wire.screenshots[-(max(0, keep) + 1) :]:
        data = _open_checked(run.out, rel, max_bytes=MAX_SHOT_BYTES, owners=owners)
        suffix = rel.rsplit(".", 1)[-1]
        magic_ok = data is not None and (
            data.startswith(_PNG) if suffix == "png" else data.startswith(_JPEG)
        )
        if data is None or not magic_ok or len(data) > MAX_SHOT_BYTES:
            rejected += 1
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        shots.append(str(target))
    history: str | None = None
    if wire.history_path:
        data = _open_checked(run.out, wire.history_path, max_bytes=MAX_HISTORY_BYTES, owners=owners)
        if data is None or len(data) > MAX_HISTORY_BYTES or not _gzip_ok(data):
            rejected += 1
        else:
            dest.mkdir(parents=True, exist_ok=True)
            target = dest / "history.json.gz"
            target.write_bytes(data)
            history = str(target)
    return tuple(shots), history, rejected


# ---- removal ------------------------------------------------------------------------------


def remove_run_dir(run: RunDir) -> bool:
    """Remove the run dir (8 tries, 0.25 s apart: Windows keeps the profile locked briefly)."""
    for _ in range(8):
        if not _win():
            with contextlib.suppress(OSError):
                os.chmod(run.aw, 0o700)
        shutil.rmtree(run.root, ignore_errors=True)
        if not run.root.exists():
            return True
        time.sleep(0.25)
    logger.warning("engine_child.run_dir_leak", path=str(run.root))
    return False


def stale_run_dirs(root: Path, *, older_than_s: float) -> list[Path]:
    """``aa-iso-*`` dirs under ``root`` not modified for ``older_than_s``."""
    out: list[Path] = []
    now = time.time()
    try:
        entries = list(root.iterdir())
    except OSError:
        return out
    for p in entries:
        if not p.name.startswith(RUN_PREFIX):
            continue
        try:
            if now - p.stat().st_mtime >= older_than_s:
                out.append(p)
        except OSError:
            continue
    return out


def _unused(*_: Any) -> None:  # keep ruff quiet about optional imports on some platforms
    return None
