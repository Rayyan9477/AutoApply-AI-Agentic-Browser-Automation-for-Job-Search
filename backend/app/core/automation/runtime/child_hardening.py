"""Child-side process hardening and protocol fd isolation (stdlib only, mock-testable on Windows).

Linux controls (prctl, /proc, rlimits, uid checks) are applied through an injectable ``libc`` and
``read_status`` so the order and the refusals are unit-tested everywhere; on Windows and macOS
``harden`` only sets the umask and every Linux field of the report is ``None``.
Spec section 7 steps 1-2.
"""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

PR_SET_PDEATHSIG = 1
PR_SET_DUMPABLE = 4
PR_GET_DUMPABLE = 3
PR_SET_NO_NEW_PRIVS = 38
PR_GET_NO_NEW_PRIVS = 39
PR_CAP_AMBIENT = 47
PR_CAP_AMBIENT_CLEAR_ALL = 4
SIGTERM = 15


@dataclass(frozen=True)
class Expected:
    level: str
    uid: int | None
    gid: int | None
    parent_pid: int
    max_procs: int


@dataclass(frozen=True)
class HardeningReport:
    platform: str
    uid: int | None = None
    euid: int | None = None
    gid: int | None = None
    groups: tuple[int, ...] = ()
    dumpable: bool | None = None
    no_new_privs: bool | None = None
    caps_zero: bool | None = None
    core_zero: bool | None = None


class HardeningRefused(RuntimeError):  # noqa: N818 - public name in the spec
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def parse_proc_status(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            out[key.strip()] = value.strip()
    return out


def take_protocol_fds() -> tuple[int, int]:
    """Move the protocol to private non-inheritable fds; fd 0 -> NUL, fd 1 -> stderr."""
    with contextlib.suppress(Exception):  # stdout may already be unusable
        sys.stdout.flush()
    proto_in = os.dup(0)
    proto_out = os.dup(1)
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.close(devnull)
    os.dup2(2, 1)
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        msvcrt.setmode(proto_in, os.O_BINARY)
        msvcrt.setmode(proto_out, os.O_BINARY)
        k32 = ctypes.windll.kernel32
        k32.SetStdHandle.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        # STD_INPUT_HANDLE = -10, STD_OUTPUT_HANDLE = -11: match the CRT fds so a Popen without
        # explicit stdio inherits NUL / stderr, never the protocol pipes.
        k32.SetStdHandle(0xFFFFFFF6, msvcrt.get_osfhandle(0))
        k32.SetStdHandle(0xFFFFFFF5, msvcrt.get_osfhandle(1))
    return proto_in, proto_out


def _default_libc() -> Any:
    import ctypes

    return ctypes.CDLL(None, use_errno=True)


def _default_status() -> str:
    with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
        return fh.read()


def _check(rc: int, what: str) -> None:
    if rc != 0:
        raise HardeningRefused("hardening_refused", f"{what} failed")


def harden(
    expected: Expected,
    *,
    libc: Any | None = None,
    read_status: Callable[[], str] | None = None,
    platform: str = sys.platform,
    resource_mod: Any | None = None,
) -> HardeningReport:
    """Apply and verify the child's process hardening (raises ``HardeningRefused``)."""
    if not platform.startswith("linux"):
        os.umask(0o077)
        if platform != "win32" and hasattr(os, "geteuid") and os.geteuid() == 0:
            raise HardeningRefused("hardening_refused", "refusing to run as root")
        return HardeningReport(platform=platform)

    libc = libc if libc is not None else _default_libc()
    status_reader = read_status or _default_status
    _check(libc.prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0), "clear ambient caps")
    _check(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "no_new_privs")
    if libc.prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0) != 1:
        raise HardeningRefused("hardening_refused", "no_new_privs not set")
    _check(libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0), "dumpable")
    if libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise HardeningRefused("hardening_refused", "dumpable still set")
    _check(libc.prctl(PR_SET_PDEATHSIG, SIGTERM, 0, 0, 0), "pdeathsig")
    if os.getppid() != expected.parent_pid:
        raise HardeningRefused("parent_gone", "parent changed before PDEATHSIG took effect")

    res: Any = resource_mod if resource_mod is not None else __import__("resource")
    res.setrlimit(res.RLIMIT_CORE, (0, 0))
    if tuple(res.getrlimit(res.RLIMIT_CORE)) != (0, 0):
        raise HardeningRefused("hardening_refused", "core limit not applied")
    if expected.level == "uid":
        res.setrlimit(res.RLIMIT_NPROC, (expected.max_procs, expected.max_procs))
    os.umask(0o077)

    status = parse_proc_status(status_reader())
    caps = [status.get(k, "ffffffff").strip("0") == "" for k in ("CapPrm", "CapEff", "CapAmb")]
    uid_f = status.get("Uid", "").split()
    gid_f = status.get("Gid", "").split()
    groups = tuple(int(g) for g in status.get("Groups", "").split())
    uid_vals = tuple(int(x) for x in uid_f)
    gid_vals = tuple(int(x) for x in gid_f)
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    if expected.level == "uid":
        if expected.uid in (None, 0) or expected.gid is None:
            raise HardeningRefused("hardening_refused", "uid level needs a non-root uid and gid")
        if not uid_vals or any(u != expected.uid for u in uid_vals):
            raise HardeningRefused("hardening_refused", "wrong uid")
        if not gid_vals or any(g != expected.gid for g in gid_vals):
            raise HardeningRefused("hardening_refused", "wrong gid")
        if any(g != expected.gid for g in groups):
            raise HardeningRefused("hardening_refused", "extra groups")
        if not all(caps):
            raise HardeningRefused("hardening_refused", "capabilities present")
    elif euid == 0:
        raise HardeningRefused("hardening_refused", "refusing to run as root")
    return HardeningReport(
        platform=platform,
        uid=uid_vals[0] if uid_vals else None,
        euid=euid,
        gid=gid_vals[0] if gid_vals else None,
        groups=groups,
        dumpable=False,
        no_new_privs=True,
        caps_zero=all(caps),
        core_zero=True,
    )
