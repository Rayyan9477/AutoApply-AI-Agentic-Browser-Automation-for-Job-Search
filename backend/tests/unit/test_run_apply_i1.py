"""Wiring leftovers of ``run_apply``: PII scope (F2), handoff hosts, timeout outcome, engine options."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from app.core.automation.preflight import PreflightResult
from app.core.automation.runtime import apply as apply_mod
from app.core.automation.runtime.engine import EngineCancelled
from tests.unit.apply_support import Seams, confirmed, errored, seed


@pytest.mark.asyncio
async def test_pii_is_scoped_to_the_tenant_not_every_vendor_root(db_session):
    app = await seed(db_session, url="https://careers.acme.com/jobs/1")
    pre = PreflightResult("ok", "https://careers.acme.com/jobs/1", "careers.acme.com", 0, 200, "ok")
    with Seams(db_session, preflight=pre) as seams:
        await apply_mod.run_apply(db_session, app, redis=None)
    (req,) = seams.requests
    pii_keys = [k for k, v in req.sensitive_data.items() if "x_email" in v]
    assert pii_keys == ["*.acme.com"]
    assert len(req.allowed_domains) > 1  # navigation allowlist is unchanged


@pytest.mark.asyncio
async def test_handoff_hosts_from_preflight_reach_the_target(db_session):
    app = await seed(db_session, url="https://careers.acme.com/jobs/1")
    pre = PreflightResult(
        "ok",
        "https://careers.acme.com/jobs/1",
        "careers.acme.com",
        0,
        200,
        "ok",
        handoff_hosts=("boards.greenhouse.io",),
        handoff_urls=("https://boards.greenhouse.io/embed/job_app?for=acme&token=1",),
    )
    with Seams(db_session, preflight=pre) as seams:
        await apply_mod.run_apply(db_session, app, redis=None)
    (req,) = seams.requests
    pii_keys = [k for k, v in req.sensitive_data.items() if "x_email" in v]
    assert "boards.greenhouse.io" in pii_keys and "*.acme.com" in pii_keys
    assert req.tenant_pins == (("greenhouse.io", "acme"),)  # pinned from the embed's for=


@pytest.mark.asyncio
async def test_a_handoff_host_without_a_tenant_url_leaves_the_pii_scope(db_session):
    app = await seed(db_session, url="https://careers.acme.com/jobs/1")
    pre = PreflightResult(
        "ok",
        "https://careers.acme.com/jobs/1",
        "careers.acme.com",
        0,
        200,
        "ok",
        handoff_hosts=("boards.greenhouse.io",),
    )
    with Seams(db_session, preflight=pre) as seams:
        await apply_mod.run_apply(db_session, app, redis=None)
    (req,) = seams.requests
    pii_keys = [k for k, v in req.sensitive_data.items() if "x_email" in v]
    assert pii_keys == ["*.acme.com"] and req.tenant_pins == ()  # fail closed


@pytest.mark.asyncio
async def test_an_unpinnable_ats_posting_is_refused_never_scoped_to_every_vendor(db_session):
    """Review F1: run_apply used ``pii_domains or None``, so an EMPTY scope (the alias names no
    tenant) became "every allowed domain": the PII was typable on every ATS vendor and tenant."""
    alias = "https://apply.workable.com/j/ABC123DEF"
    app = await seed(db_session, url=alias)
    pre = PreflightResult("ok", alias, "apply.workable.com", 0, 200, "ok")
    with Seams(db_session, preflight=pre) as seams:
        with pytest.raises(Exception) as err:
            await apply_mod.run_apply(db_session, app, redis=None)
    assert getattr(err.value, "code", "") == "ATS_TENANT_UNPINNABLE"
    assert seams.requests == []  # the engine never started


@pytest.mark.asyncio
async def test_an_employee_portal_link_does_not_refuse_the_employers_own_form(db_session):
    """Review compat F3: a header link to a payroll portal (my.adp.com) was the page's only ATS
    handoff, so the whole application was refused ATS_TENANT_UNVERIFIED."""
    url = "https://www.joesdiner.com/careers/line-cook"
    app = await seed(db_session, url=url)
    pre = PreflightResult(
        "ok",
        url,
        "www.joesdiner.com",
        0,
        200,
        "ok",
        handoff_hosts=("my.adp.com",),
        handoff_urls=("https://my.adp.com/",),
        handoff_linked=True,
    )
    with Seams(db_session, preflight=pre) as seams:
        await apply_mod.run_apply(db_session, app, redis=None)
    (req,) = seams.requests
    assert [k for k, v in req.sensitive_data.items() if "x_email" in v] == ["*.joesdiner.com"]


@pytest.mark.asyncio
async def test_timeout_reads_the_outcome_from_the_cause(db_session):
    """asyncio.timeout converts the engine's CancelledError into TimeoutError(__cause__=it)."""
    app = await seed(db_session)

    async def engine(req, io):
        try:
            raise EngineCancelled(errored(stop_reason="cancelled", cost_usd=0.9))
        except EngineCancelled as inner:
            raise TimeoutError("deadline") from inner

    with Seams(db_session, engine=engine) as seams:
        result = await apply_mod.run_apply(db_session, app, redis=None)
    assert result.outcome.stop_reason == "timeout"
    assert seams.record_usage.await_args.kwargs["ledger"].total_usd == pytest.approx(0.9)


@pytest.mark.asyncio
async def test_default_engine_uses_the_refreshing_credential_chain():
    """In-process engine: no frozen creds (they would expire mid-run); BedrockProvider's chain refreshes."""
    seen: dict = {}

    async def fake_run(req, io, *, options=None):
        seen["options"] = options
        return confirmed()

    with patch("app.core.automation.runtime.engine.run_engine", fake_run):
        run = apply_mod._load_engine()
        await run(None, None)  # type: ignore[arg-type]
    assert seen["options"].credentials is None
    assert not hasattr(apply_mod, "_bedrock_credentials")
    assert asyncio.iscoroutinefunction(run)


def _all_calls(dependant) -> list:
    calls = [dependant.call] if dependant.call else []
    for sub in dependant.dependencies:
        calls.extend(_all_calls(sub))
    return calls


def test_app_mounts_the_signed_files_route_without_auth():
    from fastapi.routing import iter_route_contexts

    from app.config.constants import API_V1_PREFIX
    from app.main import app

    contexts = list(iter_route_contexts(app.routes))

    def names(ctx) -> list[str]:
        return [getattr(c, "__name__", "") for c in _all_calls(ctx.dependant)]

    files = [c for c in contexts if (c.path or "").startswith(f"{API_V1_PREFIX}/files")]
    assert files, "files_router is not mounted on the real app"
    jobs = [c for c in contexts if c.path == f"{API_V1_PREFIX}/jobs/"]
    assert jobs and "get_current_user" in names(jobs[0]), "include-time deps not visible"
    for ctx in files:
        assert not any("current_user" in n or "get_current" in n for n in names(ctx)), names(ctx)


@pytest.mark.parametrize(
    ("rules", "url", "expected"),
    [
        ("MAP *.test 127.0.0.1:8765, MAP * ~NOTFOUND", "http://jobs.a.test/1", 8765),
        ("MAP *.test 127.0.0.1, MAP * ~NOTFOUND", "http://jobs.a.test:9001/1", 9001),
        ("MAP *.test 127.0.0.1", "http://jobs.a.test:9001/1", 9001),
        ("MAP *.test 127.0.0.1", "http://jobs.a.test/1", None),
        ("", "http://jobs.a.test:9001/1", None),
        ("MAP *.test 127.0.0.10:80", "http://jobs.a.test:9001/1", None),
    ],
)
def test_bed_port_accepts_port_and_portless_rules(monkeypatch, rules, url, expected):
    from app.config.settings import get_settings

    monkeypatch.setattr(get_settings().browser, "test_bed_host_rules", rules)
    assert apply_mod._bed_port(url) == expected


@pytest.mark.asyncio
async def test_inprocess_isolation_never_gets_frozen_credentials(monkeypatch):
    from app.config.settings import get_settings

    monkeypatch.setattr(get_settings().browser, "isolation", "inprocess")
    seen: dict = {}

    async def fake_run(req, io, *, options=None):
        seen["options"] = options
        return confirmed()

    with patch("app.core.automation.runtime.engine.run_engine", fake_run):
        await apply_mod._load_engine()(None, None)  # type: ignore[arg-type]
    assert seen["options"].credentials is None


def test_browser_worker_is_runnable_from_compose_and_entrypoint():
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    for name in ("docker-compose.yml", "docker-compose.dev.yml"):
        text = (root / name).read_text(encoding="utf-8")
        assert "arq app.workers.tasks.BrowserWorkerSettings" in text, name
    assert "BrowserWorkerSettings" in (root / "docker" / "entrypoint.sh").read_text(
        encoding="utf-8"
    )


def test_browser_worker_entrypoint_fails_fast_without_chrome():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[3] / "docker" / "entrypoint.sh").read_text(
        encoding="utf-8"
    )
    line = next(
        ln for ln in text.splitlines() if "exec arq app.workers.tasks.BrowserWorkerSettings" in ln
    )
    for needle in ("BROWSER__CHROMIUM_PATH", "chromium-browser", "google-chrome", "exit 1"):
        assert needle in text and text.index(needle) < text.index(line), needle


def _run_entrypoint(tmp_path, extra_env):
    """Run docker/entrypoint.sh browser-worker under sh with a stub ``arq`` first on PATH."""
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("sh is unavailable")
    root = Path(__file__).resolve().parents[3]
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "arq").write_text("#!/bin/sh\necho ARQ-STARTED\n", encoding="utf-8", newline="\n")
    (stub / "arq").chmod(0o755)
    path = os.pathsep.join([str(stub), str(Path(sys.executable).parent), os.environ["PATH"]])
    return subprocess.run(
        [sh, str(root / "docker" / "entrypoint.sh"), "browser-worker"],
        cwd=root / "backend",
        env={**os.environ, **extra_env, "PATH": path},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_browser_worker_entrypoint_uses_the_apps_chrome_finder():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[3] / "docker" / "entrypoint.sh").read_text(
        encoding="utf-8"
    )
    assert "find_chrome" in text


def test_browser_worker_entrypoint_starts_arq_with_a_configured_chrome(tmp_path):
    fake = tmp_path / "chrome"
    fake.write_text("x", encoding="utf-8")
    res = _run_entrypoint(tmp_path, {"BROWSER__CHROMIUM_PATH": str(fake)})
    assert res.returncode == 0, res.stderr
    assert "ARQ-STARTED" in res.stdout


def test_browser_worker_entrypoint_exits_1_when_the_configured_chrome_is_missing(tmp_path):
    res = _run_entrypoint(tmp_path, {"BROWSER__CHROMIUM_PATH": str(tmp_path / "nope")})
    assert res.returncode == 1
    assert "ARQ-STARTED" not in res.stdout
    assert "browser-worker" in res.stderr


@pytest.mark.skipif(__import__("sys").platform == "win32", reason="posix Chrome layout")
def test_browser_worker_entrypoint_finds_chrome_in_the_playwright_cache(tmp_path):
    chrome = tmp_path / "pw" / "chromium-1140" / "chrome-linux" / "chrome"
    chrome.parent.mkdir(parents=True)
    chrome.write_text("x", encoding="utf-8")
    res = _run_entrypoint(
        tmp_path, {"PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "pw"), "BROWSER__CHROMIUM_PATH": ""}
    )
    assert res.returncode == 0, res.stderr
    assert "ARQ-STARTED" in res.stdout


def test_compose_browser_worker_is_opt_in_via_a_profile():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[3] / "docker-compose.yml").read_text(encoding="utf-8")
    block = text[text.index("  browser-worker:") :].split("\n\n")[0]
    assert 'profiles: ["browser"]' in block
