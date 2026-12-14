"""Run the apply engine in an ISOLATED CHILD PROCESS (lane A2; parent side).

``IsolatedEngine`` satisfies ``contract.RunEngine``: ``await engine(req, io) -> ApplyOutcome``.
The child (``runtime.child``) runs ``run_engine`` with model-written Python in its REPL, so the
parent treats every child frame as UNTRUSTED: schema + size validated, state-machine ordered,
costs mirrored, submit attempts persisted the moment they arrive, interventions re-gated.
The parent never imports ``browser_use``. Spec:
docs/superpowers/plans/2026-12-08-a2-process-isolation-spec.md (sections 3, 6, 8, 10, 14).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import dataclasses
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import psutil
import structlog

from app.core.automation.runtime import protocol as proto
from app.core.automation.runtime.child_env import (
    IsolationLevel,
    SpawnConfig,
    assert_env_safe,
    build_child_env,
    spawn_kwargs,
)
from app.core.automation.runtime.chrome import in_container
from app.core.automation.runtime.contract import (
    ApplyOutcome,
    ApplyRequest,
    ContractError,
    CostEntry,
    EngineIO,
)
from app.core.automation.runtime.credentials import CredentialBroker
from app.core.automation.runtime.errors import (
    EngineUnavailable,
    IsolationUnavailable,
    SlotWaitTimeout,
)
from app.core.automation.runtime.proctree import (
    KillReport,
    ProcessTreeGuard,
    WindowsJob,
    sweep_marker,
    sweep_uid,
)
from app.core.automation.runtime.rundir import (
    RunDir,
    copy_artifacts,
    prepare_run_dir,
    remove_run_dir,
    stage_inputs,
    stale_run_dirs,
)
from app.core.automation.runtime.textguard import (
    APPROVAL_NEUTRAL_PROMPT,
    host_allowed,
    mentions_password,
)

logger = structlog.get_logger(__name__)

__all__ = [
    "CHILD_MODULE",
    "PRODUCTION_ARGV",
    "ChildSpec",
    "IsolatedEngine",
    "IsolationLevel",
    "SlotPool",
    "SpawnConfig",
    "isolation_preflight",
    "janitor",
]

CHILD_MODULE: Final = "app.core.automation.runtime.child"
PRODUCTION_ARGV: Final = ("-I", "-B", "-X", "utf8", "-m", CHILD_MODULE)
MAX_RUN_ROOT_BYTES: Final = 60
EXIT_WAIT_S: Final = 10.0
MARKER_WAIT_S: Final = 15.0
WRITE_DRAIN_S: Final = 10.0
ARTIFACT_COPY_S: Final = 30.0
IV_GRACE_S: Final = 30.0
WATCHDOG_STOP_S: Final = 2.0
#: Outer-cancel path (SIGTERM drain end, Arq abort), spec 16.4: cancel grace G + kill wait (5) +
#: cleanup (5) is ONE deadline. No artifact copy; the submit-marker wait is capped short.
OUTER_CANCEL_KILL_S: Final = 5.0
OUTER_CANCEL_CLEANUP_S: Final = 5.0
OUTER_CANCEL_HARD_S: Final = 2.0  # the last wait after ``task.cancel()``, inside the deadline
MARKER_WAIT_CANCEL_S: Final = 3.0
SLOT_RECOVER_INTERVAL_S: Final = 30.0  # at most one recovery sweep per quarantined slot per this
IO_QUEUE_MAX: Final = 256
STDERR_LINES_MAX: Final = 2000
STDERR_LINE_CAP: Final = 2048
_PNG_MAGIC: Final = b"\x89PNG\r\n\x1a\n"
_MAX_SHOT_BYTES: Final = 5 * 1024 * 1024
_CAPS_NEEDED: Final = {
    "CHOWN": 0,
    "DAC_OVERRIDE": 1,
    "FOWNER": 3,
    "KILL": 5,
    "SETGID": 6,
    "SETUID": 7,
}
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

# Synthetic error texts: NONE may contain a ``apply._TRANSIENT_HINTS`` word (a dead or killed
# child must never be auto-retried; test PAR-12).
SYNTHETIC_TEXT: Final = {
    "eof": ("EngineChildDied", "The isolated engine stopped without a result"),
    "heartbeat": ("EngineChildUnresponsive", "The isolated engine stopped responding"),
    "stdin_stuck": ("EngineChildUnresponsive", "The isolated engine stopped responding"),
    "violation": ("EngineProtocolViolation", "The isolated engine broke its protocol"),
    "fatal": ("EngineChildFatal", "The isolated engine reported a fatal error"),
    "cancel_grace": ("RunCancelled", "The run was cancelled"),
    "outer_cancel": ("RunCancelled", "The run was cancelled"),
    "bad_outcome": ("EngineProtocolViolation", "The isolated engine sent an invalid result"),
}


@dataclass(frozen=True)
class ChildSpec:
    """How the child is started. ONLY a constructor argument selects it (never a setting)."""

    argv: tuple[str, ...] = PRODUCTION_ARGV

    @property
    def is_production(self) -> bool:
        return self.argv == PRODUCTION_ARGV


# ---- preflight ----------------------------------------------------------------------------


def _cap_eff() -> int | None:
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("CapEff:"):
                    return int(line.split(":", 1)[1].strip(), 16)
    except OSError:
        pass
    return None


def _code_dirs() -> list[Path]:
    import app

    pkg = Path(app.__file__).resolve().parent
    dirs = [pkg, pkg / "core" / "automation" / "runtime"]
    with contextlib.suppress(Exception):
        import site

        dirs.extend(Path(p) for p in site.getsitepackages())
    return dirs


def isolation_preflight(
    settings: Any,
    *,
    platform: str = sys.platform,
    euid: int | None = None,
    cap_eff: int | None = None,
    code_dirs: list[Path] | None = None,
) -> SpawnConfig:
    """Validate the isolation configuration BEFORE any work; raises ``IsolationUnavailable``."""
    b = settings.browser
    environment = str(getattr(getattr(settings, "environment", ""), "value", "") or "development")
    production = environment == "production"
    posix = platform != "win32"
    if euid is None and posix and hasattr(os, "geteuid"):
        euid = os.geteuid()
    uid_base: int | None = b.isolation_uid_base
    if uid_base is not None and not platform.startswith("linux"):
        raise IsolationUnavailable("a dedicated engine UID needs a Linux worker")
    level: IsolationLevel = "uid" if uid_base is not None else "same_user"
    if level == "same_user" and production:
        raise IsolationUnavailable("production needs BROWSER__ISOLATION_UID_BASE (uid isolation)")
    if level == "same_user" and posix and euid == 0:
        raise IsolationUnavailable("refusing to run the engine as root")
    if level == "uid":
        assert uid_base is not None
        slots = list(range(uid_base, uid_base + b.isolation_uid_slots))
        if 0 in slots or (euid is not None and euid in slots) or b.isolation_gid is None:
            raise IsolationUnavailable("the engine UID slots overlap root or the worker")
        if euid != 0:
            caps = cap_eff if cap_eff is not None else _cap_eff()
            missing = [n for n, bit in _CAPS_NEEDED.items() if caps is None or not caps >> bit & 1]
            if missing:
                raise IsolationUnavailable("the worker lacks capabilities for uid isolation")
        if not b.bedrock_role_arn:
            raise IsolationUnavailable("BROWSER__BEDROCK_ROLE_ARN is required at uid level")
        for d in code_dirs if code_dirs is not None else _code_dirs():
            try:
                st = d.stat()
            except OSError:
                continue
            if st.st_uid in slots or st.st_mode & 0o022:
                raise IsolationUnavailable("engine code directories are writable by the engine")
    run_root = _check_run_root(b.run_root, posix=posix, euid=euid)
    return SpawnConfig(
        level=level,
        python=sys.executable,
        run_root=run_root,
        environment=environment,
        uid_base=uid_base,
        gid=b.isolation_gid,
        slots=b.isolation_uid_slots,
        max_procs=b.child_max_procs,
        start_timeout_s=float(b.child_start_timeout_s),
        cancel_grace_s=float(b.child_cancel_grace_s),
        heartbeat_timeout_s=float(b.child_heartbeat_timeout_s),
        chrome_no_sandbox=b.chrome_no_sandbox,
        role_arn=b.bedrock_role_arn,
    )


def _check_run_root(configured: str, *, posix: bool, euid: int | None) -> Path:
    root = Path(configured) if configured else Path(tempfile.gettempdir()) / "aa-runs"
    try:
        if root.is_symlink():
            raise IsolationUnavailable("the run root must not be a symlink")
        if not root.exists():
            root.mkdir(parents=True, exist_ok=True)
            if posix:
                os.chmod(root, 0o711)
        resolved = root.resolve()
        if len(str(resolved).encode()) > MAX_RUN_ROOT_BYTES:
            raise IsolationUnavailable("the run root path is too long for the harness socket")
        st = os.lstat(resolved)
        if not stat.S_ISDIR(st.st_mode):
            raise IsolationUnavailable("the run root is not a directory")
        if posix and hasattr(os, "geteuid"):  # (st_uid / st_mode carry no meaning on Windows)
            if euid is not None and st.st_uid != euid:
                raise IsolationUnavailable("the run root is not owned by the worker")
            if st.st_mode & 0o022:
                raise IsolationUnavailable("the run root is group or world writable")
            if not shutil.rmtree.avoids_symlink_attacks:
                raise IsolationUnavailable("this platform's rmtree is not symlink-safe")
    except OSError as exc:
        raise IsolationUnavailable(f"the run root is unusable: {type(exc).__name__}") from None
    return resolved


# ---- UID slots ----------------------------------------------------------------------------


DIRTY_SLOTS: set[int] = set()  # filled by ``janitor``: slot uids that still had processes


class SlotPool:
    """Distinct engine UIDs per concurrent run (``None`` slots at ``same_user`` level)."""

    def __init__(self, *, uid_base: int | None, slots: int, gid: int | None = None) -> None:
        self._uid_base = uid_base
        self._slots = slots
        self._gid = gid
        self._free: asyncio.Queue[int] = asyncio.Queue()
        self.quarantined: list[int] = []
        self._recovering: set[int] = set()
        self._last_recover: dict[int, float] = {}
        self._bg: set[asyncio.Task[None]] = set()
        if uid_base is not None:
            for k in range(slots):
                if uid_base + k in DIRTY_SLOTS:
                    self.quarantined.append(uid_base + k)
                else:
                    self._free.put_nowait(uid_base + k)

    async def _recover_slot(self, q: int) -> None:
        """One recovery sweep (runs to completion even when the caller stopped waiting)."""
        try:
            _, left = await asyncio.to_thread(sweep_uid, q, gid=self._gid)
            if not left and q in self.quarantined:
                self.quarantined.remove(q)
                self._free.put_nowait(q)
                logger.warning("engine_child.slot_recovered", uid=q)
        finally:
            self._recovering.discard(q)

    async def _recover(self, cancel: asyncio.Event | None, timeout: float | None) -> bool:
        """A quarantined slot comes back once a sweep leaves no process with that uid.

        At most one sweep per slot per ``SLOT_RECOVER_INTERVAL_S``; the caller waits for it only
        until its own cancel or its slot-wait timeout (a sweep that is still running goes on in
        the background and frees the slot when it finishes). Returns True when every sweep it
        started ran to completion in this call (their verdict is fresh).
        """
        now = time.monotonic()
        started: list[asyncio.Task[None]] = []
        for q in list(self.quarantined):
            last = self._last_recover.get(q, -1e12)
            if q in self._recovering or now - last < SLOT_RECOVER_INTERVAL_S:
                continue
            self._last_recover[q] = now
            self._recovering.add(q)
            task = asyncio.ensure_future(self._recover_slot(q))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)
            started.append(task)
        if not started:
            return False
        stop = asyncio.ensure_future(cancel.wait()) if cancel is not None else None
        all_done = asyncio.ensure_future(asyncio.wait(started))
        try:
            await asyncio.wait(
                {all_done, *([stop] if stop else [])},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:  # the sweeps themselves are never cancelled: they finish in the background
            all_done.cancel()
            if stop is not None:
                stop.cancel()
        if cancel is not None and cancel.is_set():
            raise asyncio.CancelledError
        return all(t.done() for t in started)

    async def _take(self, cancel: asyncio.Event | None, timeout: float | None) -> int:
        get: asyncio.Future[int] = asyncio.ensure_future(self._free.get())
        stop: asyncio.Future[Any] | None = asyncio.ensure_future(cancel.wait()) if cancel else None
        uid: int | None = None
        try:
            await asyncio.wait(
                {get, stop} if stop else {get},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if get.done() and not get.cancelled():
                uid = get.result()
            if cancel is not None and cancel.is_set():
                raise asyncio.CancelledError
            if uid is None:
                raise SlotWaitTimeout("no engine UID slot became free in time")
            return uid
        except BaseException:
            if uid is not None:
                self._free.put_nowait(uid)  # never lose a slot on cancel or timeout
            raise
        finally:
            if stop is not None:
                stop.cancel()
            if not get.done():
                get.cancel()

    async def acquire(
        self, cancel: asyncio.Event | None = None, *, timeout: float | None = None
    ) -> int | None:
        """A clean slot uid (``None`` at same_user level). Cancel-aware; never hands out a slot
        that still has processes (those are quarantined and the next one is taken)."""
        if self._uid_base is None:
            return None
        deadline = None if timeout is None else time.monotonic() + timeout
        fresh = await self._recover(cancel, timeout)
        while True:
            all_out = len(self.quarantined) >= self._slots and not self._recovering
            if self._free.empty() and all_out:
                if not fresh:  # rate-limited: no sweep has confirmed the survivors just now
                    raise SlotWaitTimeout("every engine UID slot is quarantined; recovery pending")
                raise IsolationUnavailable("every engine UID slot is quarantined")
            left_s = None if deadline is None else max(0.05, deadline - time.monotonic())
            uid = await self._take(cancel, left_s)
            try:
                _, left = await asyncio.shield(asyncio.to_thread(sweep_uid, uid, gid=self._gid))
            except BaseException:
                self._free.put_nowait(uid)  # cancelled mid-sweep: the next acquire sweeps again
                raise
            if not left:
                return uid
            self.quarantined.append(uid)
            fresh = True  # this very sweep confirmed the survivors
            logger.error("engine_child.slot_quarantined", uid=uid, survivors=len(left))

    def release(self, uid: int | None, *, clean: bool) -> None:
        if uid is None:
            return
        if clean:
            self._free.put_nowait(uid)
        else:
            self.quarantined.append(uid)
            logger.error("engine_child.slot_quarantined", uid=uid)


# ---- verification of the child's own report -----------------------------------------------


def _proc_status(pid: int) -> dict[str, str]:
    with open(f"/proc/{pid}/status", encoding="ascii", errors="replace") as fh:
        out: dict[str, str] = {}
        for line in fh:
            k, _, v = line.partition(":")
            out[k.strip()] = v.strip()
        return out


def verify_child_isolation(
    hello: Any,
    *,
    proc_pid: int,
    cfg: SpawnConfig,
    uid: int | None,
    job: WindowsJob | None,
    platform: str = sys.platform,
    status_of: Callable[[int], dict[str, str]] = _proc_status,
) -> None:
    """Independent checks on a ``hello`` BEFORE credentials are sent (spec 8.2)."""
    pid = hello.pid
    if pid != proc_pid:
        try:
            if proc_pid not in {a.pid for a in psutil.Process(pid).parents()}:
                raise IsolationUnavailable("engine child failed its isolation checks")
        except psutil.Error:
            raise IsolationUnavailable("engine child failed its isolation checks") from None
    if job is not None and not job.contains(pid) and not (job.assign(pid) and job.contains(pid)):
        raise IsolationUnavailable("engine child failed its isolation checks")
    if not platform.startswith("linux"):
        return
    try:
        st = status_of(pid)
        if st.get("NoNewPrivs") != "1":
            raise IsolationUnavailable("engine child failed its isolation checks")
        owner = os.stat(f"/proc/{pid}/environ").st_uid
        real = int(st.get("Uid", "0").split()[0])
        if owner == real:  # a dumpable process's /proc files belong to its owner
            raise IsolationUnavailable("engine child failed its isolation checks")
        if cfg.level == "uid":
            uids = {int(x) for x in st.get("Uid", "").split()}
            gids = {int(x) for x in st.get("Gid", "").split()}
            groups = {int(x) for x in st.get("Groups", "").split()}
            caps_zero = all(st.get(k, "1").strip("0") == "" for k in ("CapPrm", "CapEff", "CapAmb"))
            if uids != {uid} or gids != {cfg.gid} or not groups <= {cfg.gid} or not caps_zero:
                raise IsolationUnavailable("engine child failed its isolation checks")
    except (OSError, ValueError):
        raise IsolationUnavailable("engine child failed its isolation checks") from None


# ---- the engine ---------------------------------------------------------------------------


def outer_cancel_budget_s(cancel_grace_s: float) -> float:
    """The whole outer-cancel path (cancel grace G + kill wait + cleanup), spec 16.4."""
    return cancel_grace_s + OUTER_CANCEL_KILL_S + OUTER_CANCEL_CLEANUP_S


class IsolatedEngine:
    """``contract.RunEngine`` backed by one child process per run."""

    def __init__(
        self,
        cfg: SpawnConfig,
        *,
        broker: CredentialBroker,
        slots: SlotPool,
        spec: ChildSpec | None = None,
        on_spawn: Callable[[int], None] | None = None,
    ) -> None:
        spec = spec or ChildSpec()
        if not spec.is_production and cfg.environment == "production":
            raise RuntimeError("a non-default child spec is refused in production")
        self.cfg, self.broker, self.slots, self.spec, self.on_spawn = (
            cfg,
            broker,
            slots,
            spec,
            on_spawn,
        )

    async def __call__(self, req: ApplyRequest, io: EngineIO) -> ApplyOutcome:
        run = _Run(self, req, io)
        task = asyncio.ensure_future(run.lifecycle())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if task.done():  # the lifecycle itself ended with a cancel: nothing to wait for
                raise
            run.request_cancel(outer=True)
            budget = outer_cancel_budget_s(self.cfg.cancel_grace_s)
            deadline = time.monotonic() + budget - OUTER_CANCEL_HARD_S
            while not task.done() and time.monotonic() < deadline:
                with contextlib.suppress(asyncio.CancelledError):  # a second cancel is remembered
                    await asyncio.wait({task}, timeout=min(1.0, deadline - time.monotonic()))
            if not task.done():  # never leave a lifecycle task pending (it would take a slot later)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait({task}, timeout=OUTER_CANCEL_HARD_S)
            outcome: ApplyOutcome | None = None
            if task.done() and not task.cancelled() and task.exception() is None:
                outcome = task.result()
            elif task.done() and not task.cancelled():
                task.exception()  # retrieved: the original cancel is what propagates
            if outcome is None:
                outcome = run.synthetic("outer_cancel")
            exc.outcome = outcome  # type: ignore[attr-defined]
            raise


class _Run:
    """State of ONE isolated run (kept out of ``IsolatedEngine`` so runs never share state)."""

    def __init__(self, eng: IsolatedEngine, req: ApplyRequest, io: EngineIO) -> None:
        self.eng, self.req, self.io, self.cfg = eng, req, io, eng.cfg
        self.t0 = time.monotonic()
        self.proc: asyncio.subprocess.Process | None = None
        self.sm = proto.ChildStateMachine()
        self.mirror: list[CostEntry] = []
        self.mirror_total = 0.0
        self.expected_model = proto.sanitize_model(req.model)
        self.attempted = False
        self.violation: str | None = None
        self.kill_reason: str | None = None
        self.hello: Any = None
        self.child_outcome: proto.OutcomeWire | None = None
        self.fatal: Any = None
        self.init_sent = False
        self.last_seen = time.monotonic()
        self.hello_ev = asyncio.Event()
        self.terminal = asyncio.Event()
        self.cancel_ev = asyncio.Event()
        self._stop_watch = asyncio.Event()
        self._watchdog_task: asyncio.Task[Any] | None = None
        self.cancel_sent = False
        self.cancelled_by_parent = False
        self.outer_cancel = False  # the job itself is being cancelled: shortest cleanup
        self.counters: dict[str, int] = dict.fromkeys(
            (
                "frames",
                "steps_dropped",
                "stderr_dropped",
                "signal_keys_dropped",
                "signal_values_rejected",
                "signal_values_clamped",
                "artifacts_rejected",
                "intervention_host_mismatch",
                "intervention_over_count",
                "screenshots_dropped",
                "approval_prompt_neutralised",
            ),
            0,
        )
        self.flags: dict[str, Any] = {
            "cost_mismatch": False,
            "unrequested_cancel": False,
            "outcome_trimmed": False,
        }
        self._wlock = asyncio.Lock()
        self._pseq = 0
        self._marker_tasks: set[asyncio.Task[Any]] = set()
        self._io_q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=IO_QUEUE_MAX)
        self._iv_q: asyncio.Queue[Any] = asyncio.Queue()
        self._iv_abandoned: set[int] = set()
        self._iv_current: tuple[int, asyncio.Future[Any]] | None = None
        self._iv_counts = {"other": 0, "approval": 0}
        self._iv_wait = 0.0
        self._secrets: list[str] = []
        self._stderr_logged = 0
        self._tasks: list[asyncio.Task[Any]] = []
        self.report = KillReport()
        self.uid_switch = False
        self.copied: tuple[tuple[str, ...], str | None] = ((), None)
        self.run_dir_removed = False

    # ---- lifecycle ---------------------------------------------------------------------

    def request_cancel(self, *, outer: bool = False) -> None:
        self.cancelled_by_parent = True
        self.outer_cancel = self.outer_cancel or outer
        self.cancel_ev.set()

    def _finish(self, reason: str) -> None:
        if self.kill_reason is None:
            self.kill_reason = reason
        self.terminal.set()

    async def lifecycle(self) -> ApplyOutcome:
        cfg, req = self.cfg, self.req
        try:  # refuse an oversize request BEFORE a slot, STS credentials or a child are spent
            proto.request_to_wire(req)
        except ValueError:
            raise IsolationUnavailable("the apply request is too large for the child") from None
        uid: int | None = None
        acquired = False
        run: RunDir | None = None
        guard: ProcessTreeGuard | None = None
        job: WindowsJob | None = None
        prereq: BaseException | None = None
        try:
            uid = await self.eng.slots.acquire(self.cancel_ev, timeout=cfg.start_timeout_s)
            acquired = True
            run = prepare_run_dir(cfg, uid)
            child_req = stage_inputs(run, req, uid=uid, gid=cfg.gid)
            child_req = dataclasses.replace(child_req, chrome_no_sandbox=cfg.chrome_no_sandbox)
            creds = await self._or_cancel(self.eng.broker.issue(req))
            env = build_child_env(
                os.environ,
                run=run,
                level=cfg.level,
                uid=uid,
                gid=cfg.gid,
                max_procs=cfg.max_procs,
                headless=req.headless,
                environment=cfg.environment,
                in_container=in_container(),
                parent_pid=os.getpid(),
                python=cfg.python,
            )
            assert_env_safe(env)
            kwargs = spawn_kwargs(platform=sys.platform, level=cfg.level, uid=uid, gid=cfg.gid)
            job = WindowsJob.create() if sys.platform == "win32" else None
            if self.cancel_ev.is_set():
                raise asyncio.CancelledError
            self.proc = await asyncio.create_subprocess_exec(
                cfg.python,
                *self.eng.spec.argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=run.root,
                env=env,
                limit=proto.MAX_FRAME_BYTES,
                **kwargs,
            )
            if self.eng.on_spawn is not None:
                self.eng.on_spawn(self.proc.pid)
            if job is not None:
                job.assign(self.proc.pid)
            guard = ProcessTreeGuard(
                self.proc.pid, run_root=run.root, sweep_uid=uid, job=job, sweep_gid=cfg.gid
            )
            self._secrets = _secret_values(req, creds)
            self._watchdog_task = asyncio.ensure_future(self._watchdog(guard))
            self._tasks = [
                asyncio.ensure_future(self._read_loop()),
                asyncio.ensure_future(self._stderr_loop()),
                self._watchdog_task,
                asyncio.ensure_future(self._io_worker()),
                asyncio.ensure_future(self._iv_worker()),
            ]
            await self._handshake(child_req, run, creds, uid, job, guard)
            del creds  # the secrets live only in the init line
            await self._pump()
        except (asyncio.CancelledError, Exception) as exc:
            prereq = exc
        finally:
            await self._cleanup(run, guard, job, uid, acquired=acquired)
        if prereq is not None:
            if isinstance(prereq, asyncio.CancelledError | KeyboardInterrupt):
                return self.synthetic("outer_cancel")
            if isinstance(prereq, IsolationUnavailable | EngineUnavailable) or not self.init_sent:
                raise prereq
            if isinstance(prereq, ContractError | ValueError):
                return self.synthetic("bad_outcome")
            logger.warning("engine_child.run_failed", error_type=type(prereq).__name__)
            return self.synthetic("eof")
        return self._reconcile()

    async def _or_cancel(self, coro: Any) -> Any:
        """Await ``coro`` unless the outer cancel arrives first (then abandon it and cancel)."""
        task: asyncio.Future[Any] = asyncio.ensure_future(coro)
        stop = asyncio.ensure_future(self.cancel_ev.wait())
        try:
            await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
        if not task.done():
            task.cancel()
            raise asyncio.CancelledError
        return task.result()

    async def _handshake(
        self,
        child_req: ApplyRequest,
        run: RunDir,
        creds: Any,
        uid: int | None,
        job: WindowsJob | None,
        guard: ProcessTreeGuard,
    ) -> None:
        assert self.proc is not None
        try:
            await asyncio.wait_for(
                _first_of(self.hello_ev, self.terminal, self.cancel_ev), self.cfg.start_timeout_s
            )
        except TimeoutError:
            raise IsolationUnavailable("engine child did not start in time") from None
        if self.hello is None and self.cancel_ev.is_set():
            raise asyncio.CancelledError
        if self.hello is None:
            fatal = self.fatal
            if fatal is not None and fatal.code == "engine_import_failed":
                raise EngineUnavailable("The browser engine is not available in this build")
            raise IsolationUnavailable("engine child failed before it started")
        verify_child_isolation(self.hello, proc_pid=self.proc.pid, cfg=self.cfg, uid=uid, job=job)
        if self.hello.pid != self.proc.pid:
            guard.extra_roots.append(self.hello.pid)
        guard.snapshot()
        self.uid_switch = self.cfg.level == "uid"
        wire_creds = None
        if creds is not None:
            wire_creds = proto.Credentials(
                access_key_id=creds.access_key_id,
                secret_access_key=creds.secret_access_key,
                session_token=creds.session_token,
                expires_at=creds.expires_at,
            )
        limits = proto.Limits(
            cancel_teardown_s=max(1.0, self.cfg.cancel_grace_s - 2),
            heartbeat_s=proto.HEARTBEAT_INTERVAL_S,
        )
        try:
            await self._send(
                proto.Init,
                run_root=str(run.root),
                request=proto.request_to_wire(child_req),
                credentials=wire_creds,
                limits=limits,
                log_level="INFO",
            )
        except ValueError:
            raise IsolationUnavailable("the apply request is too large for the child") from None
        self.init_sent = True

    async def _pump(self) -> None:
        assert self.proc is not None
        await _first_of(self.terminal, self.cancel_ev)
        if not self.terminal.is_set():
            self.cancel_sent = True
            with contextlib.suppress(Exception):
                await self._send(
                    proto.Cancel,
                    reason="job_cancel",
                    teardown_s=max(1.0, self.cfg.cancel_grace_s - 2),
                )
            try:
                await asyncio.wait_for(self.terminal.wait(), self.cfg.cancel_grace_s)
            except TimeoutError:
                self.kill_reason = self.kill_reason or "cancel_grace"
        elif self.kill_reason == "outcome":
            with contextlib.suppress(TimeoutError, Exception):
                await asyncio.wait_for(self.proc.wait(), EXIT_WAIT_S)

    async def _cleanup(
        self,
        run: RunDir | None,
        guard: ProcessTreeGuard | None,
        job: WindowsJob | None,
        uid: int | None,
        *,
        acquired: bool = True,
    ) -> None:
        """Every exit path: kill the tree, settle pending work, copy artifacts, remove the dir."""
        report = KillReport()
        copy_stuck = False
        try:
            if self.proc is not None and self.proc.stdin is not None:
                with contextlib.suppress(Exception):
                    self.proc.stdin.close()
            if guard is not None:
                # Stop the watchdog FIRST: a snapshot thread must not race the tree kill.
                self._stop_watch.set()
                if self._watchdog_task is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.wait({self._watchdog_task}, timeout=WATCHDOG_STOP_S)
                self.report = KillReport(survivors=[-1])  # until the kill proves otherwise
                report = await asyncio.to_thread(guard.kill_all)
                if self.proc is not None and self.proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        self.proc.kill()  # last resort when the registry kill could not run
            self.report = report
            for t in self._tasks:
                t.cancel()
            if self._tasks:
                await asyncio.gather(*self._tasks, return_exceptions=True)
            if self._iv_current is not None:
                self._iv_current[1].cancel()
            if self._marker_tasks:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        asyncio.shield(asyncio.gather(*self._marker_tasks, return_exceptions=True)),
                        MARKER_WAIT_CANCEL_S if self.outer_cancel else MARKER_WAIT_S,
                    )
            if (
                run is not None
                and not self.outer_cancel  # no artifact copy inside the SIGTERM budget
                and self.child_outcome is not None
                and not report.survivors
                and self.violation is None
            ):
                try:
                    shots, hist, rejected = await asyncio.wait_for(
                        asyncio.to_thread(
                            copy_artifacts,
                            run,
                            self.child_outcome,
                            Path(self.req.artifacts_dir),
                            keep=self.req.screenshots_keep,
                            owner_uid=uid,
                        ),
                        ARTIFACT_COPY_S,
                    )
                    self.copied = (shots, hist)
                    self.counters["artifacts_rejected"] += rejected
                except TimeoutError:
                    copy_stuck = True  # a planted FIFO or a hung mount: never wait on it forever
                    self.counters["artifacts_rejected"] += 1
                    logger.error("engine_child.artifact_copy_timeout")
                except Exception as exc:
                    logger.warning("engine_child.artifact_copy_failed", error=type(exc).__name__)
        finally:
            try:
                if run is not None:
                    self.run_dir_removed = await asyncio.to_thread(remove_run_dir, run)
            finally:
                if acquired:
                    self.eng.slots.release(uid, clean=not self.report.survivors and not copy_stuck)
                if job is not None:
                    job.close()

    # ---- writing -----------------------------------------------------------------------

    async def _send(self, cls: Any, **fields: Any) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        async with self._wlock:
            frame = cls.model_validate({"seq": self._pseq, **fields}, strict=False)
            data = proto.encode(frame)
            self._pseq += 1
            self.proc.stdin.write(data)
            try:
                await asyncio.wait_for(self.proc.stdin.drain(), WRITE_DRAIN_S)
            except TimeoutError:
                self._finish("stdin_stuck")
                raise
            except (ConnectionError, OSError):
                raise BrokenPipeError("child stdin closed") from None

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        self._marker_tasks.add(task)
        task.add_done_callback(self._marker_tasks.discard)
        return task

    async def _send_quiet(self, cls: Any, **fields: Any) -> None:
        with contextlib.suppress(Exception):
            await self._send(cls, **fields)

    # ---- reading -----------------------------------------------------------------------

    async def _read_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        while True:
            try:
                line = await self.proc.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError):
                self._violate("frame_too_large")
                return
            if not line:
                self._finish("eof")
                return
            try:
                frame = proto.decode_child(line)
                self.sm.accept(frame, len(line))
                self.counters["frames"] += 1
                self.last_seen = time.monotonic()
                self._handle(frame)
            except proto.ProtocolViolation as exc:
                self._violate(exc.code)
                return
            if self.terminal.is_set():
                return

    def _violate(self, code: str) -> None:
        if self.violation is None:
            self.violation = code
        logger.warning("engine_child.protocol_violation", code=code)
        self._finish("violation")

    def _handle(self, f: Any) -> None:
        t = f.t
        if t == "hello":
            self.hello = f
            self.hello_ev.set()
        elif t == "step":
            self._queue_io(("step", f))
        elif t == "cost":
            self._on_cost(f)
        elif t == "submit_attempt":
            self.attempted = True  # synchronously, before anything else can happen
            self._spawn(self._mark(f))
        elif t == "intervention_request":
            self._on_intervention(f)
        elif t == "intervention_abandon":
            self._on_abandon(f.re)
        elif t == "outcome":
            self.child_outcome = f.outcome
            self._finish("outcome")
        elif t == "fatal":
            self.fatal = f
            self._finish("fatal")

    def _queue_io(self, item: tuple[str, Any]) -> None:
        try:
            self._io_q.put_nowait(item)
        except asyncio.QueueFull:
            self.counters["steps_dropped"] += 1

    def _on_cost(self, f: Any) -> None:
        if f.model != self.expected_model:  # only the run's own model is billable
            raise proto.ProtocolViolation("schema")
        if len(self.mirror) >= proto.MAX_USAGE_ROWS:
            raise proto.ProtocolViolation("flood")
        entry = CostEntry(
            model=f.model,
            input_tokens=f.input_tokens,
            output_tokens=f.output_tokens,
            cache_read_tokens=f.cache_read_tokens,
            cache_write_tokens=f.cache_write_tokens,
            cost_usd=f.cost_usd,
            price_known=f.price_known,
        )
        self.mirror.append(entry)
        self.mirror_total += entry.cost_usd  # O(1): the sum is never recomputed per frame
        if abs(f.spent_usd - self.mirror_total) > 1e-6:
            self.flags["cost_mismatch"] = True
        if self.mirror_total > self.req.budget_usd + self.req.budget_reserve_usd + 1.0:
            raise proto.ProtocolViolation("budget_overrun")
        self._queue_io(("cost", (entry, self.mirror_total)))

    async def _mark(self, f: Any) -> None:
        ok = True
        try:
            await self.io.emit_submit_attempt(url=f.url, method=f.method, step=f.step)
        except Exception as exc:
            ok = False
            logger.error("engine_child.submit_marker_failed", error=type(exc).__name__)
        await self._send_quiet(proto.Ack, re=f.seq, ok=ok)

    async def _io_worker(self) -> None:
        while True:
            kind, payload = await self._io_q.get()
            try:
                if kind == "step":
                    await self.io.emit_step(payload.n, payload.detail)
                else:
                    entry, total = payload
                    await self.io.emit_cost(entry, total)
            except Exception as exc:
                logger.debug("engine_child.io_emit_failed", error=type(exc).__name__)

    # ---- interventions (spec 10) -------------------------------------------------------

    def _on_intervention(self, f: Any) -> None:
        req = self.req
        if f.kind == "submit_approval" and req.submit_mode != "approve":
            raise proto.ProtocolViolation("approval_mode")
        if mentions_password(f.kind, f.prompt) or any(
            mentions_password(f.kind, o) for o in f.options
        ):
            if f.kind != "submit_approval":
                raise proto.ProtocolViolation("password_prompt")
            # an honest sign-up summary may name the password FIELDS: show a neutral prompt
            self.counters["approval_prompt_neutralised"] += 1
            f = f.model_copy(update={"prompt": APPROVAL_NEUTRAL_PROMPT, "options": []})
        bucket, limit = (
            ("approval", 5) if f.kind == "submit_approval" else ("other", req.max_interventions)
        )
        self._iv_counts[bucket] += 1
        if self._iv_counts[bucket] > limit:
            self.counters["intervention_over_count"] += 1
            self._spawn(self._answer(f.seq, "over-count", "timed_out"))
            return
        self._iv_q.put_nowait(f)

    def _on_abandon(self, seq: int) -> None:
        self._iv_abandoned.add(seq)
        if self._iv_current is not None and self._iv_current[0] == seq:
            self._iv_current[1].cancel()

    async def _answer(
        self,
        re_seq: int,
        request_id: str,
        status: str,
        text: str | None = None,
        approved: bool | None = None,
    ) -> None:
        await self._send_quiet(
            proto.Answer,
            re=re_seq,
            request_id=request_id[:64] or "answer",
            status=status,
            text=text,
            approved=approved,
        )

    async def _iv_worker(self) -> None:
        req = self.req
        while True:
            f = await self._iv_q.get()
            if f.seq in self._iv_abandoned:
                continue
            left = req.intervention_allowance_s + IV_GRACE_S - self._iv_wait
            if left <= 0:
                await self._answer(f.seq, "allowance", "timed_out")
                continue
            timeout = min(f.timeout_s, req.intervention_timeout_s, left)
            host = f.host if f.host and host_allowed(f.host, req.allowed_domains) else None
            if f.host and host is None:
                self.counters["intervention_host_mismatch"] += 1
            shot = f.screenshot_b64 if self._shot_ok(f.screenshot_b64) else None
            if f.screenshot_b64 and shot is None:
                self.counters["screenshots_dropped"] += 1
            summary = f.summary.model_dump() if f.summary is not None else None
            fut: asyncio.Future[Any] = asyncio.ensure_future(
                self.io.request_intervention(
                    kind=f.kind,
                    prompt=f.prompt,
                    options=list(f.options),
                    required=f.required,
                    timeout_s=timeout,
                    screenshot_b64=shot,
                    host=host,
                    summary=summary,
                )
            )
            self._iv_current = (f.seq, fut)
            t0 = time.monotonic()
            try:
                await asyncio.wait({fut})
            except asyncio.CancelledError:
                fut.cancel()
                raise
            finally:
                self._iv_current = None
                self._iv_wait += time.monotonic() - t0
            if fut.cancelled() or fut.exception() is not None:
                if f.seq not in self._iv_abandoned:
                    await self._answer(f.seq, "failed", "timed_out")
                continue
            ans = fut.result()
            await self._answer(f.seq, ans.request_id, ans.status, ans.text, ans.approved)

    @staticmethod
    def _shot_ok(b64: str | None) -> bool:
        if not b64:
            return False
        try:
            raw = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            return False
        return 0 < len(raw) <= _MAX_SHOT_BYTES and raw.startswith(_PNG_MAGIC)

    # ---- liveness + stderr -------------------------------------------------------------

    async def _watchdog(self, guard: ProcessTreeGuard) -> None:
        while not (self.terminal.is_set() or self._stop_watch.is_set()):
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_watch.wait(), 1.0)
            if self._stop_watch.is_set():
                return  # the kill is starting: no snapshot may overlap it
            await asyncio.to_thread(guard.snapshot)
            if self.hello is not None and (
                time.monotonic() - self.last_seen > self.cfg.heartbeat_timeout_s
            ):
                self._finish("heartbeat")

    async def _stderr_loop(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        buf = b""
        while True:
            chunk = await self.proc.stderr.read(65536)
            if not chunk:
                break
            buf += chunk
            *lines, buf = buf.split(b"\n")
            buf = buf[-STDERR_LINE_CAP:]
            for raw in lines:
                self._log_line(raw)
        if buf:
            self._log_line(buf)

    def _log_line(self, raw: bytes) -> None:
        if self._stderr_logged >= STDERR_LINES_MAX:
            self.counters["stderr_dropped"] += 1
            return
        text = raw[:STDERR_LINE_CAP].decode("utf-8", errors="replace")
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        self._stderr_logged += 1
        logger.info("engine_child.log", line=_CTRL.sub("", text))

    # ---- outcome -----------------------------------------------------------------------

    def _signals(self) -> dict[str, Any]:
        rep = self.report
        return {
            "level": self.cfg.level,
            "uid_switch": self.uid_switch,
            "non_dumpable": bool(self.hello and self.hello.report.dumpable is False)
            or sys.platform.startswith("linux"),
            "job_object": sys.platform == "win32",
            "killed": rep.killed,
            "kill_reason": self.kill_reason,
            "child_exit": self.proc.returncode if self.proc is not None else None,
            "violation": self.violation,
            "cost_mismatch": self.flags["cost_mismatch"],
            "survivors": len(rep.survivors),
            "stray_killed": rep.stray_killed,
            "unrequested_cancel": self.flags["unrequested_cancel"],
            "outcome_trimmed": self.flags["outcome_trimmed"],
            "run_dir_removed": self.run_dir_removed,
            **{k: v for k, v in self.counters.items()},
        }

    def synthetic(self, reason: str) -> ApplyOutcome:
        etype, text = SYNTHETIC_TEXT.get(reason, SYNTHETIC_TEXT["eof"])
        cancelled = reason in ("cancel_grace", "outer_cancel")
        return ApplyOutcome(
            outcome="error",
            stop_reason="cancelled" if cancelled else "crash",
            submission_attempted=self.attempted,
            error=text,
            error_type=etype,
            signals={"isolation": self._signals(), "cost_incomplete": True},
            usage=tuple(_rows(self.mirror)),
            cost_usd=self.mirror_total,
            duration_s=time.monotonic() - self.t0,
        )

    def _reconcile(self) -> ApplyOutcome:
        if self.violation is not None:
            return self.synthetic("violation")
        wire = self.child_outcome
        if wire is None:
            if self.kill_reason == "fatal":
                return self.synthetic("fatal")
            if self.cancelled_by_parent:
                return self.synthetic(
                    "cancel_grace" if self.kill_reason == "cancel_grace" else "outer_cancel"
                )
            return self.synthetic(self.kill_reason if self.kill_reason in SYNTHETIC_TEXT else "eof")
        try:
            return self._from_wire(wire)
        except (ContractError, ValueError):
            self.violation = "bad_outcome"
            return self.synthetic("bad_outcome")

    def _from_wire(self, w: proto.OutcomeWire) -> ApplyOutcome:
        # Robustness, not security (a compromised child can still send well-shaped lies): only
        # engine keys survive, each only in its declared shape (counts, numbers, text clamped), so
        # a type-confused value from an honest bug never reaches apply / diagnose / storage.
        kept, drops = proto.clean_engine_signals(w.signals)
        self.counters["signal_keys_dropped"] += drops.unknown
        self.counters["signal_values_rejected"] += len(drops.rejected)
        self.counters["signal_values_clamped"] += len(drops.clamped)
        for key in drops.rejected:  # an ENGINE_SIGNAL_SHAPES key; unknown (child) keys never logged
            logger.warning("engine_child.signal_value_rejected", key=key)
        if w.trimmed:  # the child sent the lean form: a free-form payload broke its cap
            self.flags["outcome_trimmed"] = True
            logger.warning("engine_child.outcome_trimmed")
        stop_reason, outcome, error_type = w.stop_reason, w.outcome, w.error_type
        if (
            stop_reason == "cancelled"
            and not self.cancel_sent
            and not self.cancelled_by_parent
            and not kept.get("tool_stop")  # the CLEANED value (a tools.STOP_* token)
        ):
            self.flags["unrequested_cancel"] = True
            stop_reason, error_type = "crash", "UnrequestedCancel"
            if outcome == "not_submitted":
                outcome = "error"
        attempted = w.submission_attempted or self.attempted
        if attempted and outcome == "ready_to_submit":
            outcome = "submitted_unconfirmed"
        if not self.mirror and any(r.model != self.expected_model for r in w.usage):
            raise ValueError("foreign model in the outcome usage")
        rows = _rows(self.mirror) if self.mirror else [r.model_dump() for r in w.usage]
        cost = max(w.cost_usd, self.mirror_total)
        if abs(w.cost_usd - self.mirror_total) > 1e-6:
            self.flags["cost_mismatch"] = True
        shots, hist = self.copied
        self.counters["screenshots_dropped"] += max(0, len(w.screenshots) - len(shots))
        signals = {**kept, "isolation": self._signals(), "cost_incomplete": False}
        return ApplyOutcome(
            outcome=outcome,  # type: ignore[arg-type]
            stop_reason=stop_reason,  # type: ignore[arg-type]
            submission_attempted=attempted,
            confirmation_id=w.confirmation_id,
            confirmation_text=w.confirmation_text,
            agent_result=w.agent_result,
            judgement=w.judgement,
            detector=w.detector,
            final_url=w.final_url,
            final_page_excerpt=w.final_page_excerpt,
            steps=tuple(w.steps),
            signals=signals,
            screenshots=shots,
            history_path=hist,
            usage=tuple(rows),
            cost_usd=cost,
            duration_s=w.duration_s,
            needs_human_kind=w.needs_human_kind,
            error=w.error,
            error_type=error_type,
            cookies=None,
        )


# ---- helpers ------------------------------------------------------------------------------


async def _first_of(*events: asyncio.Event) -> None:
    waiters = [asyncio.ensure_future(e.wait()) for e in events]
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waiters:
            w.cancel()


def _rows(entries: list[CostEntry]) -> list[dict[str, Any]]:
    return [
        {
            "model": e.model,
            "input_tokens": e.input_tokens,
            "output_tokens": e.output_tokens,
            "cache_read_tokens": e.cache_read_tokens,
            "cache_write_tokens": e.cache_write_tokens,
            "cost_usd": e.cost_usd,
            "price_known": e.price_known,
        }
        for e in entries
    ]


def _secret_values(req: ApplyRequest, creds: Any) -> list[str]:
    values = [v for names in req.sensitive_data.values() for v in names.values() if len(v) >= 4]
    if creds is not None:
        values += [
            v for v in (creds.access_key_id, creds.secret_access_key, creds.session_token) if v
        ]
    return sorted(set(values), key=len, reverse=True)


# ---- startup janitor ----------------------------------------------------------------------


def janitor(cfg: SpawnConfig, *, older_than_s: float) -> int:
    """Worker startup: clean what a SIGKILLed parent left (returns the dirs removed)."""
    if cfg.level == "uid" and cfg.uid_base is not None:
        for k in range(cfg.slots):
            _, left = sweep_uid(cfg.uid_base + k, gid=cfg.gid)
            if left:  # a slot that still has processes starts quarantined (pools made later)
                DIRTY_SLOTS.add(cfg.uid_base + k)
                logger.error("engine_child.slot_quarantined", uid=cfg.uid_base + k)
    removed = 0
    for d in stale_run_dirs(cfg.run_root, older_than_s=older_than_s):
        if cfg.level != "uid":
            sweep_marker(d)
        shutil.rmtree(d, ignore_errors=True)
        removed += 0 if d.exists() else 1
    return removed
