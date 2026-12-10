"""Launch and own the run's Chromium (adoption plan 2.5, row 3.3).

browser-use 1.x no longer launches our Chrome or accepts launch flags, so the engine does it:
a per-run user-data dir, a realistic (never "HeadlessChrome") user agent that matches the binary's
major version, a 1400x850 window, ``--remote-debugging-port=0`` read back from
``DevToolsActivePort``, and the offline test bed's host-resolver rules ONLY when the request is a
test-bed request. :class:`ChromeSession` pairs the process with the engine's own CDP connection
(:class:`~app.core.automation.runtime.cdp.EngineCdp`).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import psutil
import structlog

from app.core.automation.runtime.cdp import EngineCdp
from app.core.automation.runtime.contract import ApplyRequest, ContractError
from app.core.automation.runtime.evidence import SubmissionWatcher

logger = structlog.get_logger(__name__)

LAUNCH_TIMEOUT_S = 30.0
# Claude downscales an image above ~1500 tokens (w*h/750): a bigger viewport silently shrinks the
# screenshots the model sees and every coordinate click lands off target (adoption 2.5 row 3.3).
VIEWPORT_PX_PER_TOKEN = 750
MAX_VIEWPORT_TOKENS = 1500
_VERSION_DIR = re.compile(r"^(\d+)\.\d+\.\d+\.\d+$")
_VERSION_OUT = re.compile(r"(\d+)\.\d+\.\d+\.\d+")


class ChromeNotFound(RuntimeError):  # noqa: N818 - public name used by callers/tests
    """No usable Chrome/Chromium binary."""


class ChromeLaunchError(RuntimeError):
    """The browser started but never published its DevTools endpoint."""


# --------------------------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------------------------


def _windows_candidates() -> list[Path]:
    roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    out = [Path(r) / "Google/Chrome/Application/chrome.exe" for r in roots if r]
    local = os.environ.get("LOCALAPPDATA")
    cache = Path(
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        or (Path(local) / "ms-playwright" if local else "")
    )
    if cache.is_dir():
        out += sorted(cache.glob("chromium-*/chrome-win*/chrome.exe"), reverse=True)
    return out


def _posix_candidates() -> list[Path]:
    names = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome")
    out = [Path(p) for n in names if (p := shutil.which(n))]
    cache = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache/ms-playwright")
    if cache.is_dir():
        out += sorted(cache.glob("chromium-*/chrome-linux*/chrome"), reverse=True)
    out += [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    return out


def find_chrome(configured: str | None = None) -> Path:
    """``settings.browser.chromium_path`` when set, else installed Chrome / Playwright Chromium."""
    if configured and configured.strip():
        path = Path(configured.strip())
        if not path.is_file():
            raise ChromeNotFound(f"BROWSER__CHROMIUM_PATH does not exist: {path}")
        return path
    cands = _windows_candidates() if sys.platform == "win32" else _posix_candidates()
    for cand in cands:
        if cand.is_file():
            return cand
    raise ChromeNotFound("no Chrome/Chromium found; set BROWSER__CHROMIUM_PATH")


def chrome_major_version(exe: Path) -> int | None:
    """Major version of the binary: Windows Chrome keeps it as a sibling directory name; elsewhere
    ``--version`` prints it. ``None`` when unknown (the CDP user-agent override then applies)."""
    for sibling in exe.parent.iterdir() if exe.parent.is_dir() else []:
        m = _VERSION_DIR.match(sibling.name)
        if m and sibling.is_dir():
            return int(m.group(1))
    if sys.platform != "win32":
        with contextlib.suppress(Exception):
            out = subprocess.run(
                [str(exe), "--version"], capture_output=True, text=True, timeout=10
            ).stdout
            if m := _VERSION_OUT.search(out):
                return int(m.group(1))
    return None


def user_agent_for(major: int, platform: str | None = None) -> str:
    """A normal desktop Chrome UA for ``major`` (Chrome's reduced-UA form), no "Headless"."""
    platform = platform or sys.platform
    if platform == "win32":
        os_token = "Windows NT 10.0; Win64; x64"
    elif platform == "darwin":
        os_token = "Macintosh; Intel Mac OS X 10_15_7"
    else:
        os_token = "X11; Linux x86_64"
    return (
        f"Mozilla/5.0 ({os_token}) AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major}.0.0.0 Safari/537.36"
    )


def in_container() -> bool:
    return sys.platform.startswith("linux") and (
        Path("/.dockerenv").exists() or os.environ.get("AA_IN_CONTAINER") == "1"
    )


_BED_RULES = re.compile(r"MAP \*\.test (127\.0\.0\.1(?::\d+)?), MAP \* ~NOTFOUND")
_NOTFOUND = "MAP * ~NOTFOUND"


def _rule_hosts(pattern: str) -> list[str]:
    """DNS names an ``allowed_domains`` pattern covers (browser-use ``DomainRules`` semantics):
    ``*.x`` -> ``*.x`` + ``x``; a bare one-dot domain -> itself + ``www.``; anything else exact."""
    rest = pattern.strip().lower().split("://", 1)[-1]
    host = rest.split("/", 1)[0].rsplit("@", 1)[-1]
    if ":" in host and not host.startswith("["):
        host = host.rsplit(":", 1)[0]
    if not host:
        return []
    if host.startswith("*."):
        return [host, host[2:]]
    if host.count(".") == 1 and "*" not in host:
        return [host, f"www.{host}"]
    return [host]


def narrow_test_bed_rules(rules: str, allowed_domains: Sequence[str]) -> str:
    """Prevention for a WebSocket / non-Fetch channel to an off-list ``*.test`` name: the bed form
    ``MAP *.test 127.0.0.1:P, MAP * ~NOTFOUND`` maps EVERY ``*.test`` name to the bed, so a socket
    to ``evil.test`` resolves. Emit one MAP per allowed host instead (then the NOTFOUND catch-all)
    and every other name fails DNS for every protocol. Any other rule form is returned as is."""
    m = _BED_RULES.fullmatch(rules.strip())
    if m is None:
        return rules
    target = m.group(1)
    hosts = list(dict.fromkeys(h for d in allowed_domains for h in _rule_hosts(d)))
    return ", ".join([*(f"MAP {h} {target}" for h in hosts), _NOTFOUND])


def check_test_bed_rules(rules: str) -> None:
    """Contract: a test-bed run's resolver rules end in the NOTFOUND catch-all (offline by name)."""
    if rules.strip() and not rules.rstrip().endswith(_NOTFOUND):
        raise ContractError(f"test-bed host_resolver_rules must end in '{_NOTFOUND}': {rules!r}")


def build_args(
    req: ApplyRequest,
    *,
    user_data_dir: Path,
    user_agent: str | None,
    container: bool | None = None,
    strict_host_rules: bool = True,
) -> list[str]:
    """Chromium flags for one run (adoption 2.5 row 3.3)."""
    container = in_container() if container is None else container
    args = [
        f"--user-data-dir={user_data_dir}",
        "--remote-debugging-port=0",
        f"--window-size={req.window_w},{req.window_h}",
        "--force-device-scale-factor=1",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        # RenderDocument: Chrome swaps the main frame's RenderFrameHost/widget on every
        # cross-document navigation (same-site too) and drops a Page.captureScreenshot in flight
        # at the commit; the REPL's screenshot() then waits its full 60 s after a submit click.
        "--disable-features=Translate,MediaRouter,OptimizationHints,RenderDocument",
        "--password-store=basic",
    ]
    if req.headless:
        args.append("--headless=new")
    if user_agent:
        args.append(f"--user-agent={user_agent}")
    if container:
        args.append("--disable-dev-shm-usage")
    # Chrome refuses to start as root without this; the sandbox decision itself is Lane G's.
    is_root = sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0
    if is_root or req.chrome_no_sandbox:
        args.append("--no-sandbox")
    if req.test_bed:
        if req.host_resolver_rules:
            if strict_host_rules:
                check_test_bed_rules(req.host_resolver_rules)
            rules = narrow_test_bed_rules(req.host_resolver_rules, req.allowed_domains)
            args.append(f"--host-resolver-rules={rules}")
        args.append("--no-proxy-server")
        # WebRTC peer-to-peer UDP (STUN/TURN-UDP to an IP literal) skips the host resolver, the
        # Fetch gate and the bed ledger. With no proxy this leaves WebRTC no UDP route out.
        # TURN-TCP still goes through the resolver rules. Test bed only (D2).
        args.append("--webrtc-ip-handling-policy=disable_non_proxied_udp")
    return [*args, "about:blank"]


# --------------------------------------------------------------------------------------------
# Process
# --------------------------------------------------------------------------------------------


def kill_process_tree(pid: int, *, timeout: float = 5.0) -> None:
    """Kill ``pid`` and every descendant (never raises)."""
    try:
        root = psutil.Process(pid)
        procs = [*root.children(recursive=True), root]
    except psutil.Error:
        return
    for p in procs:
        with contextlib.suppress(psutil.Error):
            p.kill()
    with contextlib.suppress(psutil.Error):
        psutil.wait_procs(procs, timeout=timeout)


@dataclass
class ChromeProcess:
    proc: subprocess.Popen[bytes]
    port: int
    browser_ws_path: str
    user_data_dir: Path
    user_agent: str | None
    version_major: int | None

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}{self.browser_ws_path}"

    def alive(self) -> bool:
        return self.proc.poll() is None

    def kill(self) -> None:
        kill_process_tree(self.proc.pid)
        with contextlib.suppress(Exception):
            self.proc.wait(timeout=5)


async def launch_chrome(
    req: ApplyRequest,
    run_dir: Path,
    *,
    timeout: float = LAUNCH_TIMEOUT_S,
    strict_host_rules: bool = True,
) -> ChromeProcess:
    exe = find_chrome(req.chromium_path)
    major = chrome_major_version(exe)
    ua = user_agent_for(major) if major else None
    udd = run_dir / "profile"
    udd.mkdir(parents=True, exist_ok=True)
    args = [
        str(exe),
        *build_args(req, user_data_dir=udd, user_agent=ua, strict_host_rules=strict_host_rules),
    ]
    kwargs: dict[str, object] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        **kwargs,
    )  # type: ignore[call-overload]
    marker = udd / "DevToolsActivePort"
    deadline = time.monotonic() + timeout
    try:  # BaseException: a cancel while waiting must not leak the browser
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise ChromeLaunchError(f"Chrome exited during startup (code {proc.returncode})")
            with contextlib.suppress(OSError, ValueError):
                lines = marker.read_text().split()
                if len(lines) >= 2 and lines[0].isdigit():
                    return ChromeProcess(proc, int(lines[0]), lines[1], udd, ua, major)
            await asyncio.sleep(0.05)
        raise ChromeLaunchError("Chrome did not publish DevToolsActivePort in time")
    except BaseException:
        kill_process_tree(proc.pid)
        raise


@dataclass
class ChromeSession:
    """The launched browser plus the engine's own CDP connection to it."""

    chrome: ChromeProcess
    cdp: EngineCdp
    user_agent: str

    @property
    def http_url(self) -> str:
        return self.chrome.http_url

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self.cdp.close()
        self.chrome.kill()


async def assert_viewport_tokens(cdp: EngineCdp) -> tuple[int, int]:
    """Fail the run when the real viewport would be downscaled by the model API."""
    pages = cdp.live("page")
    if not pages:
        raise ChromeLaunchError("no page target to measure the viewport")
    res = await cdp.conn.send("Page.getLayoutMetrics", session_id=pages[0].session_id, timeout=10)
    vp = res.get("cssVisualViewport") or res.get("visualViewport") or {}
    w, h = int(vp.get("clientWidth", 0)), int(vp.get("clientHeight", 0))
    check_viewport(w, h)
    return w, h


def check_viewport(w: int, h: int) -> None:
    tokens = w * h / VIEWPORT_PX_PER_TOKEN
    if w <= 0 or h <= 0 or tokens > MAX_VIEWPORT_TOKENS:
        raise ContractError(
            f"viewport {w}x{h} is about {tokens:.0f} image tokens (limit {MAX_VIEWPORT_TOKENS}): "
            "reduce the window size, screenshots would be downscaled and clicks would miss"
        )


async def start_session(
    req: ApplyRequest,
    run_dir: Path,
    watcher: SubmissionWatcher,
    *,
    strict_host_rules: bool = True,
) -> ChromeSession:
    """Launch Chrome, attach our CDP layer (egress/watcher/downloads), wait for the blank page."""
    chrome = await launch_chrome(req, run_dir, strict_host_rules=strict_host_rules)
    cdp: EngineCdp | None = None
    try:
        cdp = EngineCdp(
            chrome.ws_url,
            watcher,
            test_bed=req.test_bed,
            allowed_domains=tuple(req.allowed_domains),
            tenant_pins=dict(req.tenant_pins),
        )
        await cdp.start()
        ua = chrome.user_agent
        if (
            ua is None
        ):  # version unknown at launch: derive from the live browser, override per target
            info = await cdp.conn.send("Browser.getVersion")
            ua = str(info.get("userAgent", "")).replace("HeadlessChrome", "Chrome")
            cdp.user_agent_override = ua
            for sess in cdp.live("page", "iframe"):  # already attached targets
                with contextlib.suppress(Exception):
                    await cdp.conn.send(
                        "Emulation.setUserAgentOverride",
                        {"userAgent": ua},
                        session_id=sess.session_id,
                    )
        await assert_viewport_tokens(cdp)
        return ChromeSession(chrome, cdp, ua)
    except BaseException:
        if cdp is not None:
            with contextlib.suppress(Exception):
                await cdp.close()
        chrome.kill()
        raise
