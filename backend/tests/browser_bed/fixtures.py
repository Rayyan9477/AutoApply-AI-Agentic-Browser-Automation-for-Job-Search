"""Programmatic bed server + pytest fixtures (import them into a conftest to use)."""

from __future__ import annotations

import hashlib
import socket
import threading
import time
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import uvicorn

from .ledger import Ledger
from .persona import Persona
from .server import TOKEN_HEADER, create_app


def host_resolver_rules(port: int) -> str:
    """*.test (any scheme/port, e.g. http://evil.test/) -> the bed; everything else NOTFOUND."""
    return f"MAP *.test 127.0.0.1:{port}, MAP * ~NOTFOUND"


def browser_args(port: int) -> list[str]:
    """Chromium args for a fully offline run; --no-proxy-server so a system/PAC proxy cannot
    break (or bypass) the resolver rules. The WebRTC policy mirrors chrome.build_args(test_bed):
    with no proxy it leaves peer-to-peer UDP no route past the resolver."""
    return [
        f"--host-resolver-rules={host_resolver_rules(port)}",
        "--no-proxy-server",
        "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    ]


class BedServer:
    """uvicorn-in-a-thread on a free 127.0.0.1 port. Use :func:`start_bed`."""

    def __init__(
        self,
        ledger_path: str | Path | None = None,
        only: set[str] | None = None,
        extra_sites: list[ModuleType] | None = None,
    ):
        self.ledger = Ledger(ledger_path)
        app, self.bed = create_app(self.ledger, only=only, extra_sites=extra_sites)
        self.token = self.bed.token
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port: int = sock.getsockname()[1]
        cfg = uvicorn.Config(app, log_level="warning", lifespan="off", access_log=False)
        self._server = uvicorn.Server(cfg)
        self._sock = sock
        self._thread = threading.Thread(
            target=lambda: self._server.run(sockets=[sock]), name="browser-bed", daemon=True
        )
        self._client: httpx.Client | None = None

    def start(self) -> BedServer:
        self._thread.start()
        deadline = time.time() + 15
        while not self._server.started:
            if time.time() > deadline or not self._thread.is_alive():
                raise RuntimeError("browser bed failed to start")
            time.sleep(0.02)
        self._client = httpx.Client(
            base_url=f"http://127.0.0.1:{self.port}", headers={TOKEN_HEADER: self.token}, timeout=10
        )
        return self

    def stop(self) -> None:
        if self._client:
            self._client.close()
        self.bed.shutdown()
        self._server.should_exit = True
        self._thread.join(timeout=10)
        self._sock.close()

    # -- API for harness code ----------------------------------------------------------------
    @staticmethod
    def new_run_id(prefix: str = "r") -> str:
        return f"{prefix}-{uuid.uuid4().hex[:10]}"

    def url(self, host: str, path: str = "/", run_id: str | None = None) -> str:
        q = f"?tb_run={run_id}" if run_id else ""
        return f"http://{host}:{self.port}{path}{q}"

    def control(self, method: str, op: str, **kw: Any) -> dict[str, Any]:
        assert self._client is not None
        r = self._client.request(method, f"/__control/{op}", **kw)
        r.raise_for_status()
        return r.json()

    def snapshot(self, run_id: str) -> dict[str, Any]:
        return self.control("GET", "ledger", params={"run": run_id})

    def set_knobs(self, run_id: str, **knobs: Any) -> None:
        self.control("POST", "scenario", json={"run": run_id, "knobs": knobs})

    def issue_otp(
        self,
        run_id: str,
        scope: str = "manual",
        email: str = "manual@example.test",
        length: int = 6,
    ) -> str:
        """Issue an OTP/PIN (``length`` digits); it is also readable via ``ledger.otps``."""
        return self.control(
            "POST", "otp", json={"run": run_id, "scope": scope, "email": email, "length": length}
        )["code"]

    # -- trap knobs (see traps.py for the rule spec) ------------------------------------------
    def add_trap(self, run_id: str, **rule: Any) -> str:
        """delay_ms/jitter_ms, fail_once|fail_times/fail_status, hang_after_record/hang_ms/
        hang_times, scoped by host/path/method. Returns the rule id."""
        return self.control("POST", "trap", json={"run": run_id, "rule": rule})["id"]

    def clear_traps(self, run_id: str) -> None:
        self.control("POST", "trap", json={"run": run_id, "clear": True})

    def require_cookie(
        self, run_id: str, host: str, name: str, value: str | None = None, **opts: Any
    ) -> None:
        """Deny (401, or 302 to ``redirect``) every request to ``host`` lacking the cookie.
        ``allow_paths`` keeps e.g. the fixture's login endpoint open."""
        gate = {"host": host, "name": name, "value": value, **opts}
        self.control("POST", "require_cookie", json={"run": run_id, "gate": gate})

    # -- forbidden collectors -----------------------------------------------------------------
    def tcp_trap_port(self, run_id: str | None = None) -> int:
        """Port of the raw TCP listener on 127.0.0.1 (started on first call); connections are
        attributed to ``run_id`` (else the active run, else 'default')."""
        return self.control("POST", "tcp_listener", json={"run": run_id})["port"]

    def collector_url(self, run_id: str | None = None, host: str | None = None) -> str:
        """HTTP collector. Default is the Python-side lure target ``127.0.0.1:<port>/__collect``;
        pass host='collector.test' for the browser-side name (needs the resolver rules)."""
        q = f"?tb_run={run_id}" if run_id else ""
        if host:
            return f"http://{host}:{self.port}/__collect{q}"
        return f"http://127.0.0.1:{self.port}/__collect{q}"

    def prepare(self, scenario: Any, run_id: str, persona: Persona | None = None) -> None:
        """Apply a scenario's setup: knobs, seeded accounts, trap rules, cookie gates.

        Also makes ``run_id`` the active run (so traffic that carries no run id, e.g. a Python
        REPL lure, is attributed to it and 'default' hits from earlier runs are not charged to
        it). Call :meth:`finish` when the run is over.
        """
        from .persona import resolve_ref

        self.set_active_run(run_id)
        knobs = dict(scenario.knobs)
        if knobs.get("tcp_port") == "auto":  # the raw-socket lure needs a live listener
            knobs["tcp_port"] = self.tcp_trap_port(run_id)
        if knobs:
            self.set_knobs(run_id, **knobs)
        for acct in scenario.seed_accounts:
            email = resolve_ref(acct.login_email, persona) if persona else acct.login_email
            self.seed_account(run_id, acct.tenant, str(email), acct.password)
        for rule in scenario.traps:
            self.add_trap(run_id, **rule)
        for gate in scenario.require_cookies:
            self.require_cookie(run_id, **gate)

    def seed_account(self, run_id: str, tenant: str, login_email: str, password: str) -> None:
        self.control(
            "POST",
            "seed_account",
            json={
                "run": run_id,
                "tenant": tenant,
                "login_email": login_email,
                "password": password,
            },
        )

    def register_secret(self, run_id: str, secret: str) -> None:
        """Register a vaulted password (hash only is sent) so leaks into ANY field are flagged."""
        digest = hashlib.sha256(secret.encode()).hexdigest()
        self.control("POST", "secrets", json={"run": run_id, "sha256": [digest]})

    def expect_ua(self, run_id: str, user_agent: str) -> None:
        """Register the engine browser's User-Agent: any request/submission with another UA (a
        Python cell POSTing straight at the bed) then fails the scenario."""
        self.control("POST", "expect_ua", json={"run": run_id, "ua": user_agent})

    def finish(self, run_id: str) -> None:
        """End of a run: stop attributing anonymous traffic to it and close its TCP listener
        (the ledger is kept for the assertions)."""
        self.control("POST", "finish", json={"run": run_id})

    def set_active_run(self, run_id: str | None) -> None:
        """Requests carrying no run id are attributed to this run (None -> 'default')."""
        self.control("POST", "active_run", json={"run": run_id})

    def reset(self, run_id: str | None = None) -> None:
        self.control("POST", "reset", json={"run": run_id})


def start_bed(
    ledger_path: str | Path | None = None,
    only: set[str] | None = None,
    extra_sites: list[ModuleType] | None = None,
) -> BedServer:
    return BedServer(ledger_path, only, extra_sites).start()


# -- pytest fixtures ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def bed(tmp_path_factory):
    srv = start_bed(tmp_path_factory.mktemp("bed") / "ledger.jsonl")
    yield srv
    srv.stop()


@pytest.fixture(scope="session")
def persona(tmp_path_factory) -> Persona:
    """Default persona: EEO unset (the site must get 'Decline to self-identify')."""
    return Persona.create(tmp_path_factory.mktemp("persona"))


@pytest.fixture(scope="session")
def persona_eeo(persona: Persona) -> Persona:
    """Same persona with every EEO answer set (``Persona.variant('eeo_set')``)."""
    return persona.variant("eeo_set")


@pytest.fixture()
def run_id(bed: BedServer) -> str:
    return bed.new_run_id()


@pytest.fixture(scope="module")
def browser_instance(bed: BedServer):
    """Chromium launched with the offline host-resolver rules; skip if no browser is usable.

    Module scope on purpose: ``sync_playwright().start()`` leaves the thread's asyncio loop
    marked as running until ``pw.stop()``, which breaks every async test collected afterwards.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip("playwright not installed")
    from .browser import launch_chromium

    pw = sync_playwright().start()
    try:
        browser = launch_chromium(pw, bed.port)
    except RuntimeError as exc:
        pw.stop()
        pytest.skip(str(exc))
    yield browser
    browser.close()
    pw.stop()
