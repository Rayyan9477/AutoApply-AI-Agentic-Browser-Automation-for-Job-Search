"""Process-tree kill for the isolated engine child (spec section 12).

Layers, strongest first: a Windows job object (kill-on-close), registry snapshots keyed by
``(pid, create_time)`` so a reused pid is never killed, SIGSTOP-then-SIGKILL on POSIX, a UID sweep
at ``uid`` level and a marker sweep (cmdline or cwd under the run root) at ``same_user`` level.
``kill_all`` is synchronous and never raises.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import psutil
import structlog

logger = structlog.get_logger(__name__)

#: How long ``kill_all`` waits for the tree to die (spec 16.4: the "kill wait (5)" line).
KILL_WAIT_S: Final = 5.0


@dataclass(frozen=True)
class ProcRef:
    pid: int
    create_time: float


@dataclass
class KillReport:
    killed: int = 0
    survivors: list[int] = field(default_factory=list)
    method: str = ""
    stray_killed: int = 0


class WindowsJob:
    """A kill-on-close job object. ``create()`` returns ``None`` off Windows or on failure."""

    def __init__(self, handle: Any, k32: Any) -> None:
        self._h = handle
        self._k = k32

    @classmethod
    def create(cls) -> WindowsJob | None:
        if sys.platform != "win32":
            return None
        import ctypes

        class Basic(ctypes.Structure):
            _fields_ = [  # noqa: RUF012
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class Extended(ctypes.Structure):
            _fields_ = [  # noqa: RUF012
                ("BasicLimitInformation", Basic),
                ("IoInfo", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.windll.kernel32
        h = ctypes.c_void_p
        k32.CreateJobObjectW.restype = k32.OpenProcess.restype = h
        k32.SetInformationJobObject.argtypes = [h, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        k32.AssignProcessToJobObject.argtypes = [h, h]
        k32.TerminateJobObject.argtypes = [h, ctypes.c_uint32]
        k32.IsProcessInJob.argtypes = [h, h, ctypes.POINTER(ctypes.c_int)]
        k32.QueryInformationJobObject.argtypes = [
            h,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        k32.CloseHandle.argtypes = [h]
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE, no BREAKAWAY_OK
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return None
        return cls(job, k32)

    def _open(self, pid: int) -> Any:
        return self._k.OpenProcess(0x0501, False, pid)  # SET_QUOTA|TERMINATE|QUERY_INFORMATION

    def assign(self, pid: int) -> bool:
        proc = self._open(pid)
        if not proc:
            return False
        try:
            return bool(self._k.AssignProcessToJobObject(self._h, proc))
        finally:
            self._k.CloseHandle(proc)

    def contains(self, pid: int) -> bool:
        import ctypes

        proc = self._open(pid)
        if not proc:
            return False
        try:
            res = ctypes.c_int(0)
            ok = self._k.IsProcessInJob(proc, self._h, ctypes.byref(res))
            return bool(ok and res.value)
        finally:
            self._k.CloseHandle(proc)

    def terminate(self) -> None:
        if self._h:
            self._k.TerminateJobObject(self._h, 1)

    def active_processes(self) -> int:
        import ctypes

        class Accounting(ctypes.Structure):
            _fields_ = [  # noqa: RUF012
                ("TotalUserTime", ctypes.c_int64),
                ("TotalKernelTime", ctypes.c_int64),
                ("ThisPeriodTotalUserTime", ctypes.c_int64),
                ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                ("TotalPageFaultCount", ctypes.c_uint32),
                ("TotalProcesses", ctypes.c_uint32),
                ("ActiveProcesses", ctypes.c_uint32),
                ("TotalTerminatedProcesses", ctypes.c_uint32),
            ]

        info = Accounting()
        ok = self._k.QueryInformationJobObject(
            self._h, 1, ctypes.byref(info), ctypes.sizeof(info), None
        )
        return int(info.ActiveProcesses) if ok else -1

    def close(self) -> None:
        if self._h:
            self._k.CloseHandle(self._h)
            self._h = None


def _ref(p: psutil.Process) -> ProcRef | None:
    try:
        return ProcRef(p.pid, p.create_time())
    except (psutil.Error, OSError):
        return None


def _alive(ref: ProcRef) -> psutil.Process | None:
    try:
        p = psutil.Process(ref.pid)
        if abs(p.create_time() - ref.create_time) < 0.01 and p.status() != psutil.STATUS_ZOMBIE:
            return p
    except (psutil.Error, OSError):
        pass
    return None


def _uids_of(p: psutil.Process) -> set[int]:
    u = p.uids()
    return {u.real, u.effective, u.saved}


_KILL_ALL_OF_MY_UID = (
    "import os,signal,time\n"
    "d=time.monotonic()+3\n"
    "while time.monotonic()<d:\n"
    "    try: os.kill(-1, signal.SIGKILL)\n"
    "    except ProcessLookupError: raise SystemExit(0)\n"
    "    time.sleep(0.01)\n"
    "raise SystemExit(3)\n"
)


def _slot_procs(uid: int) -> list[psutil.Process]:
    """Live (non-zombie) processes whose real, effective or saved uid is ``uid``."""
    me, out = os.getpid(), []
    for p in psutil.process_iter():
        try:
            if p.pid != me and uid in _uids_of(p) and p.status() != psutil.STATUS_ZOMBIE:
                out.append(p)
        except (psutil.Error, OSError):
            continue
    return out


def _kill_as_uid(uid: int, gid: int | None) -> None:
    """``kill(-1)`` from a process running AS the slot uid reaches every slot-uid task in one
    pass, and ``fork()`` fails once a fatal signal is pending, so a forking escapee cannot race
    it (a list-then-kill loop can be outrun). Needs the CAP_SETUID/SETGID the parent has."""
    with contextlib.suppress(Exception):
        subprocess.run(
            [sys.executable, "-I", "-S", "-c", _KILL_ALL_OF_MY_UID],
            user=uid,
            group=gid if gid is not None else uid,
            extra_groups=[],
            env={},
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            timeout=5,
        )


def sweep_uid(uid: int, *, gid: int | None = None, rounds: int = 5) -> tuple[int, list[int]]:
    """Linux: kill every process of the slot ``uid``. Returns ``(kill attempts, pids STILL
    alive)``: callers must never trust the sweep blind (a leftover quarantines the slot)."""
    if not hasattr(os, "getuid") or uid == 0 or uid == os.getuid():
        return 0, []
    killed = 0
    for _ in range(rounds):
        if not _slot_procs(uid):
            return killed, []
        _kill_as_uid(uid, gid)  # atomic with respect to fork
        for p in _slot_procs(uid):  # backstop if an escapee killed the helper first
            with contextlib.suppress(psutil.Error, OSError):
                p.kill()
                killed += 1
        time.sleep(0.2)
    return killed, [p.pid for p in _slot_procs(uid)]


def _under(path: str, root: str) -> bool:
    n = os.path.normcase(os.path.realpath(path)) if path else ""
    return bool(n) and (n == root or n.startswith(root + os.sep))


def sweep_marker(run_root: Path) -> int:
    """Same user: kill every process whose cwd or command line is under ``run_root``."""
    root = os.path.normcase(os.path.realpath(str(run_root)))
    me = os.getpid()
    parents = set()
    with contextlib.suppress(psutil.Error, OSError):
        parents = {a.pid for a in psutil.Process(me).parents()}
    killed = 0
    for p in psutil.process_iter():
        if p.pid == me or p.pid in parents:
            continue
        try:
            hit = _under(p.cwd(), root) if _safe_cwd(p) else False
            if not hit:
                hit = any(root in os.path.normcase(a) for a in p.cmdline())
            if hit:
                p.kill()
                killed += 1
        except (psutil.Error, OSError):
            continue
    return killed


def _safe_cwd(p: psutil.Process) -> str:
    try:
        return str(p.cwd())
    except (psutil.Error, OSError):
        return ""


class ProcessTreeGuard:
    """Tracks the child's tree and kills all of it (``kill_all`` never raises, fails closed).

    ``snapshot`` runs on the watchdog thread while ``kill_all`` runs on another: the registry is
    only ever read through ``_refs`` (a copy under a lock) and updated in one locked step.
    """

    def __init__(
        self,
        root_pid: int,
        *,
        run_root: Path,
        sweep_uid: int | None,
        job: WindowsJob | None,
        sweep_gid: int | None = None,
    ) -> None:
        self.root_pid = root_pid
        self.run_root = run_root
        self._sweep_uid = sweep_uid
        self._sweep_gid = sweep_gid
        self.job = job
        self._lock = threading.Lock()
        self._registry: dict[tuple[int, float], ProcRef] = {}
        self.extra_roots: list[int] = []
        self.snapshot()

    def snapshot(self) -> None:
        found: dict[tuple[int, float], ProcRef] = {}
        for pid in (self.root_pid, *list(self.extra_roots)):
            try:
                root = psutil.Process(pid)
                procs = [root, *root.children(recursive=True)]
            except (psutil.Error, OSError):
                continue
            for p in procs:
                ref = _ref(p)
                if ref is not None:
                    found[(ref.pid, ref.create_time)] = ref
        with self._lock:
            self._registry.update(found)

    def _refs(self) -> list[ProcRef]:
        with self._lock:
            return list(self._registry.values())

    def _live(self) -> list[psutil.Process]:
        out = []
        for ref in self._refs():
            p = _alive(ref)
            if p is not None and p.pid != os.getpid():
                out.append(p)
        return out

    def _suspend_all(self) -> None:
        for p in self._live():  # freeze first: nothing can fork while we kill
            with contextlib.suppress(psutil.Error, OSError):
                p.suspend()
        self.snapshot()

    def _kill_registry(self, live: list[psutil.Process]) -> None:
        root_pids = {r.pid for r in self._refs() if r.pid == self.root_pid}
        ordered = [p for p in live if p.pid not in root_pids]
        ordered += [p for p in live if p.pid in root_pids]
        for p in ordered:
            with contextlib.suppress(psutil.Error, OSError):
                p.kill()

    def kill_all(self, *, timeout: float = KILL_WAIT_S) -> KillReport:
        report = KillReport(method="psutil")
        errors: list[str] = []
        stragglers: list[int] = []

        def step(name: str, fn: Any) -> Any:
            """Each step is isolated: one failing never skips the others (fail closed below)."""
            try:
                return fn()
            except Exception as exc:
                errors.append(name)
                logger.warning("engine_child.tree_kill_error", step=name, error=type(exc).__name__)
                return None

        step("snapshot", self.snapshot)
        if self.job is not None:
            report.method = "job"
            step("job_terminate", self.job.terminate)
        elif hasattr(signal, "SIGSTOP"):
            step("suspend", self._suspend_all)
        live = step("live", self._live) or []
        report.killed = len(live)
        step("kill", lambda: self._kill_registry(live))
        if self._sweep_uid is not None:
            res = step("sweep_uid", lambda: sweep_uid(self._sweep_uid, gid=self._sweep_gid))
            if res is not None:
                report.stray_killed, left = res
                stragglers += left
        else:
            report.stray_killed = step("sweep_marker", lambda: sweep_marker(self.run_root)) or 0

        def wait_dead() -> None:
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if not self._live():
                    break
                time.sleep(0.05)

        step("wait", wait_dead)

        def survivors() -> list[int]:
            out = [p.pid for p in self._live()]
            if self._sweep_uid is not None:
                out += [p.pid for p in _slot_procs(self._sweep_uid)]
            return out

        found = step("survivors", survivors)
        report.survivors = sorted(set((found or []) + stragglers))
        if self.job is not None and not report.survivors:
            left_n = step("job_active", self.job.active_processes) or 0
            if left_n > 0:
                report.survivors = [-1] * left_n
        if errors and not report.survivors:
            report.survivors = [-1]  # could not prove the tree is dead: quarantine, copy nothing
        if report.survivors:
            logger.warning("engine_child.tree_kill_incomplete", survivors=len(report.survivors))
        return report
