"""The engine child's environment, built from NOTHING, and its spawn keyword arguments.

``build_child_env`` never copies the parent env wholesale: every key is either set here or taken
from a short allowlist. ``assert_env_safe`` is the last-line guard. Spec sections 8.1 and 9.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app.core.automation.runtime.errors import IsolationUnavailable

IsolationLevel = Literal["uid", "same_user"]

_WIN_COPY = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "PATH",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)",
    "PROGRAMDATA",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "USERNAME",
)
_CA_VARS = ("SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE")
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
_FORCED = {
    "ANONYMIZED_TELEMETRY": "false",
    "BH_TELEMETRY": "0",
    "BROWSER_USE_NO_UPDATE_CHECK": "1",
    "BROWSER_USE_AUTO_LOGIN": "false",
    "BROWSER_USE_SETUP_LOGGING": "false",
    "BH_UPDATE_CHECK": "0",
    "BH_TAB_MARKER": "0",
    "LITELLM_MODE": "PRODUCTION",
    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    "TZ": "UTC",
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONNOUSERSITE": "1",
}

_DENY_NAMES = re.compile(
    r"(?i)^(AWS_|ECS_|DATABASE_URL$|DB__|REDIS|SECRETS__|AUTH__|LLM__|EXA_|SENTRY|METRICS_TOKEN$|"
    r"CAPTCHA__|EMAIL__|STORAGE__|BROWSER_USE_API_KEY$|COVERAGE_|LD_|PYTHONPATH$|PYTHONHOME$|"
    r"PYTHONSTARTUP$)"
)
_DENY_GENERIC = re.compile(r"(?i)(KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH)")


@dataclass(frozen=True)
class SpawnConfig:
    """Validated isolation settings; built only by ``isolation.isolation_preflight``."""

    level: IsolationLevel
    python: str
    run_root: Path
    environment: str
    uid_base: int | None
    gid: int | None
    slots: int
    max_procs: int
    start_timeout_s: float
    cancel_grace_s: float
    heartbeat_timeout_s: float
    chrome_no_sandbox: bool
    role_arn: str


def assert_env_safe(env: Mapping[str, str]) -> None:
    """Raise ``RuntimeError`` (a programming error) when a forbidden name is present."""
    for key in env:
        if _DENY_NAMES.match(key) or _DENY_GENERIC.search(key):
            raise RuntimeError(f"forbidden variable in the child environment: {key}")


def _abs_existing(value: str) -> bool:
    return os.path.isabs(value) and os.path.exists(value)


def build_child_env(
    parent_env: Mapping[str, str],
    *,
    run: Any,
    level: IsolationLevel,
    uid: int | None,
    gid: int | None,
    max_procs: int,
    headless: bool,
    environment: str,
    in_container: bool,
    parent_pid: int,
    python: str | None = None,
    platform: str = sys.platform,
) -> dict[str, str]:
    """The child's complete environment (``run`` is a ``rundir.RunDir``)."""
    home, tmp = str(run.home), str(run.tmp)
    env: dict[str, str] = dict(_FORCED)
    env.update(
        HOME=home,
        TMPDIR=tmp,
        TEMP=tmp,
        TMP=tmp,
        BH_HOME=str(run.bh),
        BH_RUNTIME_DIR=str(run.bh / "rt"),
        BH_TMP_DIR=str(run.bh / "tmp"),
        BH_AGENT_WORKSPACE=str(run.aw),
        AA_ISOLATED_CHILD="1",
        AA_PARENT_PID=str(parent_pid),
        AA_LEVEL=level,
    )
    if level == "uid":
        env["AA_EXPECTED_UID"] = str(uid)
        env["AA_EXPECTED_GID"] = str(gid)
        env["AA_MAX_PROCS"] = str(max_procs)
    if platform == "win32":
        for name in _WIN_COPY:
            if name in parent_env:
                env[name] = parent_env[name]
        env["USERPROFILE"] = home
        env["APPDATA"] = str(Path(home) / "AppData" / "Roaming")
        env["LOCALAPPDATA"] = str(Path(home) / "AppData" / "Local")
    else:
        py_dir = os.path.dirname(python) if python else os.path.dirname(sys.executable)
        env["PATH"] = os.pathsep.join([py_dir, "/usr/local/bin", "/usr/bin", "/bin"])
        env["LANG"] = env["LC_ALL"] = "C.UTF-8"
        env["XDG_CONFIG_HOME"] = str(Path(home) / ".config")
        env["XDG_CACHE_HOME"] = str(Path(home) / ".cache")
        env["XDG_DATA_HOME"] = str(Path(home) / ".local" / "share")
        name = f"aa-engine-{uid}" if level == "uid" else parent_env.get("USER", "aa-engine")
        env["USER"] = env["LOGNAME"] = name
        if in_container:
            env["AA_IN_CONTAINER"] = "1"
    for name in _CA_VARS:
        value = parent_env.get(name)
        if value and _abs_existing(value):
            env[name] = value
    for base in _PROXY_VARS:
        for name in (base, base.lower()):
            value = parent_env.get(name)
            if not value:
                continue
            if "@" in value:
                raise IsolationUnavailable("a proxy URL with credentials cannot be passed on")
            env[name] = value
    if not headless and environment != "production":
        for name in ("DISPLAY", "WAYLAND_DISPLAY"):
            if name in parent_env:
                env[name] = parent_env[name]
    assert_env_safe(env)
    return env


def spawn_kwargs(
    *, platform: str, level: IsolationLevel, uid: int | None, gid: int | None
) -> dict[str, Any]:
    """Extra ``create_subprocess_exec`` arguments for this platform and level."""
    if platform == "win32":
        if level == "uid" or uid is not None:
            raise IsolationUnavailable("a dedicated UID cannot be used on Windows")
        import subprocess

        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    kwargs: dict[str, Any] = {"start_new_session": True, "umask": 0o077}
    if level == "uid":
        kwargs.update(user=uid, group=gid, extra_groups=[])
    return kwargs
