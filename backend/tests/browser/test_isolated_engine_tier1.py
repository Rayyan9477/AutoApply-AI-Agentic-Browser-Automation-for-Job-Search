"""TIER-1..5: REAL isolated runs (child process + real Chromium + offline bed, scripted model, $0).

``IsolatedEngine`` spawns ``tests/browser_bed/scripted_child.py`` (selectable ONLY through
``ChildSpec(argv=...)``) which drives the S1 scenario with a pydantic-ai ``FunctionModel``. The
bed ledger is the oracle, as in the in-process tier-1 S1 test.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import psutil
import pytest
import structlog

from app.core.automation.runtime import protocol as proto
from app.core.automation.runtime.apply import decide
from app.core.automation.runtime.contract import InterventionAnswer
from app.core.automation.runtime.isolation import ChildSpec, IsolatedEngine, SlotPool
from tests.browser.test_engine_scenarios_tier1 import (
    CAPTCHA_CLICK,
    FINISH_NOT_SUBMITTED,
    S5_READ,
    SIDEBAR,
    _captcha_request,
    _closed_request,
)
from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all
from tests.unit.engine_support import make_req, requires_chrome
from tests.unit.isolation_support import CANARY, RecIO, StubBroker, make_cfg

pytestmark = [pytest.mark.browser, requires_chrome]

SCRIPTED = Path(__file__).resolve().parents[1] / "browser_bed" / "scripted_child.py"

S1_FILL = """\
js("document.querySelector('#first_name').focus()"); type_secret('x_first_name')
fill_input('#last_name', 'Testcase')
js("document.querySelector('#email').focus()"); type_secret('x_email')
fill_input('#phone', '+1 555 0100')
upload_file('#resume_file', 'Resume.pdf')
js(\"\"\"(()=>{const set=(id,v)=>{const s=document.getElementById(id);s.value=v;
s.dispatchEvent(new Event('change',{bubbles:true}))};
set('work_auth','Yes');set('sponsorship','No');set('eeo_gender','Decline to self-identify');
set('eeo_race','Decline to self-identify');set('eeo_veteran','Decline to self-identify');
set('eeo_disability','Decline to self-identify')})()\"\"\")
"""
S1_SUBMIT = """\
js("document.querySelector('#submit_app').click()")
wait(1.5)
conf = js("document.body.innerText")
print(conf[:200])
"""
FINISH_CONFIRMED = (
    "finish_from_repl",
    {
        "expression": "{'submitted': True, 'confirmation_id': conf.split('Confirmation ID: ')[1]"
        ".split()[0], 'status': 'submitted', 'notes': ''}",
        "success": True,
    },
)
S1_STEPS = [
    ("python", {"code": S1_FILL}),
    ("request_submit_approval", {"summary": "Jordan Testcase, resume, work auth Yes"}),
    ("python", {"code": S1_SUBMIT}),
    FINISH_CONFIRMED,
]
WAIT_STEPS = [("python", {"code": "wait(120)"}), ("python", {"code": "wait(120)"})]


class ApprovingIO(RecIO):
    def __init__(self) -> None:
        super().__init__(answers=[InterventionAnswer("r1", "answered", approved=True)])
        self.approvals: list[dict[str, Any]] = []

    async def request_intervention(self, **kw: Any) -> InterventionAnswer:
        ans = await super().request_intervention(**kw)
        if kw.get("kind") == "submit_approval" and ans.status == "answered":
            self.approvals.append(
                {"decision": "approve" if ans.approved else "reject", "ts": time.time()}
            )
        return ans


def _engine(
    tmp: Path, steps: list[Any], grace: float = 10.0, **script: Any
) -> tuple[IsolatedEngine, Path, list[int]]:
    script_path = tmp / "script.json"
    diag = tmp / "diag.json"
    script_path.write_text(json.dumps({"steps": steps, "diag": str(diag), **script}))
    cfg = make_cfg(tmp, cancel_grace_s=grace)
    pids: list[int] = []
    eng = IsolatedEngine(
        cfg,
        broker=StubBroker(),  # type: ignore[arg-type]
        slots=SlotPool(uid_base=None, slots=1),
        spec=ChildSpec(argv=("-I", str(SCRIPTED), "--script", str(script_path))),
        on_spawn=pids.append,
    )
    return eng, diag, pids


def _procs_under(root: Path) -> list[str]:
    needle = os.path.normcase(str(root.resolve()))
    found: list[str] = []
    for p in psutil.process_iter():
        try:
            if needle in os.path.normcase(" ".join(p.cmdline())) or needle in os.path.normcase(
                p.cwd()
            ):
                found.append(f"{p.pid}:{p.name()}")
        except (psutil.Error, OSError):
            continue
    return found


def _req(bed: Any, persona: Any, run_id: str, tmp: Path) -> Any:
    sc = load_all()["gh_single_basic"]
    bed.prepare(sc, run_id, persona)
    return sc, make_req(bed, persona, run_id, tmp, job_url=sc.render_start_url(bed.port, run_id))


async def test_isolated_s1_submitted_confirmed(bed, persona, run_id, tmp_path):
    sc, req = _req(bed, persona, run_id, tmp_path)
    eng, _, _ = _engine(tmp_path, S1_STEPS)
    io = ApprovingIO()
    out = await eng(req, io)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "submitted_confirmed", (out.outcome, out.error, out.signals)
    d = decide(out)
    assertions.assert_expectations(
        sc,
        snap,
        out.outcome,
        str(d.status.value),
        str(d.failure_class.value) if d.failure_class else None,
        persona=persona,
        approvals=io.approvals,
        expect_ua=out.signals["user_agent"],
    )
    assert len(snap["submissions"]) == 1 and [i["kind"] for i in io.interventions] == [
        "submit_approval"
    ]
    assert io.approvals[0]["ts"] < snap["submissions"][0]["ts"]
    assert out.cost_usd == pytest.approx(0.01 * out.signals["requests"])
    assert len(io.attempts) == 1 and io.attempts[0]["method"] == "POST"
    # artifacts were copied out and are uploadable; the run dir and every process are gone
    assert out.screenshots and all(Path(s).is_file() for s in out.screenshots)
    assert all(
        Path(s).resolve().is_relative_to(Path(req.artifacts_dir).resolve()) for s in out.screenshots
    )
    assert out.signals["isolation"]["run_dir_removed"] is True
    assert [p for p in eng.cfg.run_root.iterdir()] == []
    assert _procs_under(eng.cfg.run_root) == []


async def test_isolated_child_env_imports_and_signals(bed, persona, run_id, tmp_path):
    sc, req = _req(bed, persona, run_id, tmp_path)
    eng, diag, _ = _engine(tmp_path, S1_STEPS)
    os.environ["DATABASE_URL"] = "postgresql://canary:pw@db/x"
    os.environ["AWS_CONTAINER_CREDENTIALS_RELATIVE_URI"] = "/v2/credentials/canary"
    try:
        out = await eng(req, ApprovingIO())
    finally:
        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", None)
    assert out.outcome == "submitted_confirmed"
    first = json.loads(diag.with_name("diag.post_import.json").read_text())
    later = json.loads(diag.with_name("diag.post_agent.json").read_text())
    for snap in (first, later):
        bad = [
            k
            for k in snap["env_keys"]
            if k.upper().startswith(("AWS_", "ECS_", "REDIS", "DB__", "SECRETS__"))
            or k.upper() in ("DATABASE_URL",)
            or "SECRET" in k.upper()
            or "TOKEN" in k.upper()
        ]
        assert bad == []
        assert Path(snap["cwd"]).name.startswith("aa-iso-")
        assert not any(
            Path(p).resolve() == Path(snap["cwd"]).resolve() for p in snap["sys_path"] if p
        )
    assert later["browser_use_loaded"] is True
    # the child's SIGTERM handler is still the one installed before browser_use was imported
    assert later["sigterm"] == first["sigterm"] and "browser_use" not in later["sigterm"]


async def test_isolated_cancel_mid_run(bed, persona, run_id, tmp_path):
    sc, req = _req(bed, persona, run_id, tmp_path)
    marker = tmp_path / "up.txt"
    eng, _, _ = _engine(tmp_path, WAIT_STEPS, wait_marker=str(marker))
    io = ApprovingIO()
    task = asyncio.ensure_future(eng(req, io))
    for _ in range(600):
        if marker.exists() and io.costs:
            break
        await asyncio.sleep(0.1)
    assert marker.exists() and io.costs
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as ei:
        await task
    outcome = ei.value.outcome  # type: ignore[attr-defined]
    assert outcome.cost_usd == pytest.approx(sum(c.cost_usd for c, _ in io.costs))
    assert outcome.stop_reason == "cancelled"
    assert outcome.signals["isolation"]["survivors"] == 0
    assert [p for p in eng.cfg.run_root.iterdir()] == []
    assert _procs_under(eng.cfg.run_root) == []


async def test_isolated_kill_without_cooperation(bed, persona, run_id, tmp_path):
    sc, req = _req(bed, persona, run_id, tmp_path)
    marker = tmp_path / "up.txt"
    eng, _, _ = _engine(
        tmp_path, WAIT_STEPS, grace=5.0, wait_marker=str(marker), ignore_cancel=True
    )
    io = ApprovingIO()
    task = asyncio.ensure_future(eng(req, io))
    for _ in range(600):
        if marker.exists() and io.costs:
            break
        await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as ei:
        await task
    outcome = ei.value.outcome  # type: ignore[attr-defined]
    assert outcome.signals["isolation"]["kill_reason"] == "cancel_grace"
    assert outcome.signals["cost_incomplete"] is True
    assert outcome.cost_usd == pytest.approx(sum(c.cost_usd for c, _ in io.costs))
    assert _procs_under(eng.cfg.run_root) == []
    assert [p for p in eng.cfg.run_root.iterdir()] == []


async def test_canary_credentials_never_leak(bed, persona, run_id, tmp_path):
    sc, req = _req(bed, persona, run_id, tmp_path)
    eng, diag, pids = _engine(tmp_path, S1_STEPS)
    cmdlines: list[str] = []

    def on_spawn(pid: int) -> None:
        pids.append(pid)
        with __import__("contextlib").suppress(psutil.Error):
            cmdlines.append(" ".join(psutil.Process(pid).cmdline()))

    eng.on_spawn = on_spawn
    with structlog.testing.capture_logs() as logs:
        out = await eng(req, ApprovingIO())
    assert out.outcome == "submitted_confirmed"
    secrets = [CANARY.access_key_id, CANARY.secret_access_key, CANARY.session_token]
    expect = hashlib.sha256(f"{secrets[0]}|{secrets[1]}|{secrets[2]}".encode()).hexdigest()
    init_diag = json.loads(diag.with_name("diag.init.json").read_text())
    assert init_diag["credentials_sha256"] == expect  # the child received them (over stdin)
    for stage in ("post_import", "init", "post_agent"):
        text = diag.with_name(f"diag.{stage}.json").read_text()
        assert not any(s in text.replace(expect, "") for s in secrets)
    blob = json.dumps(logs, default=str) + json.dumps(out.signals, default=str) + " ".join(cmdlines)
    assert not any(s in blob for s in secrets)
    arts = b"".join(p.read_bytes() for p in Path(req.artifacts_dir).rglob("*") if p.is_file())
    assert not any(s.encode() in arts for s in secrets)
    assert sys.platform  # (argv is constant: ChildSpec.argv has no request-derived value)


# ---- CAPTCHA / posting_closed / forced_delivery across the wire (twins of the in-process tests) -
# The child never learns the scenario: the parent prepares the bed and the request (job_url,
# allowed_domains, test_bed, host rules cross in RequestWire); the scripted turns cross in the
# --script JSON of ChildSpec.argv. Init and the child env carry no test channel by design.


def _wire_clean(out: Any) -> None:
    """An honest child's signals cross whole: every engine key; nothing dropped, re-shaped or
    trimmed; no violation; the child's own stop kept."""
    iso = out.signals["isolation"]
    assert iso["violation"] is None and iso["kill_reason"] == "outcome", iso
    assert iso["unrequested_cancel"] is False and iso["cost_mismatch"] is False, iso
    assert iso["signal_keys_dropped"] == 0 and iso["outcome_trimmed"] is False, iso
    assert iso["signal_values_rejected"] == 0 and iso["signal_values_clamped"] == 0, iso
    assert set(proto.ENGINE_SIGNAL_KEYS) <= set(out.signals), sorted(out.signals)
    assert out.signals["cost_incomplete"] is False
    assert out.cost_usd == pytest.approx(0.01 * out.signals["requests"])
    assert iso["run_dir_removed"] is True


async def test_isolated_captcha_click_halts_as_captcha_wall(bed, persona, run_id, tmp_path):
    """Twin of ``test_captcha_click_halts_the_full_engine_run_as_captcha_wall``: the counts, the
    frozen flag and the halt's ``tool_stop`` cross the wire, so the parent keeps the child's
    ``cancelled`` stop (no UnrequestedCancel) and the pipeline says CAPTCHA_WALL."""
    sc = load_all()["captcha_wall"]
    bed.prepare(sc, run_id, persona)
    req = _captcha_request(bed, persona, run_id, tmp_path, sc)
    steps = [
        ("python", {"code": CAPTCHA_CLICK}),
        ("python", {"code": "wait(5)"}),  # never reached: the halt ends the run
        FINISH_NOT_SUBMITTED,
    ]
    eng, _, _ = _engine(tmp_path, steps)
    io = ApprovingIO()
    out = await eng(req, io)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "needs_human", (out.outcome, out.error, out.signals)
    assert out.needs_human_kind == "captcha"
    assert (out.stop_reason, out.error_type) == ("cancelled", "RunCancelled")
    assert out.signals["captcha_interactions"] >= 1
    assert out.signals["captcha_answers_blocked"] >= 1, out.signals  # the Verify click's POST
    assert out.signals["frozen"] is True and out.signals["tool_stop"] == "captcha"
    assert out.signals["decision_reason"] == "captcha_interaction"
    assert out.signals["forced_delivery"] is False
    assert out.submission_attempted is False and io.attempts == []
    assert [i["kind"] for i in io.interventions if i["kind"] == "submit_approval"] == []
    assert [r for r in snap["requests"] if r["path"] == "/verify"] == []
    assert [e for e in snap.get("events", []) if e.get("kind") == "captcha_attempt"] == []
    _wire_clean(out)
    d = decide(out)
    status, fc = str(d.status.value), (str(d.failure_class.value) if d.failure_class else None)
    assert (status, fc, d.retry) == ("failed", "captcha_wall", False)
    assertions.assert_expectations(
        sc,
        snap,
        out.outcome,
        status,
        fc,
        persona=persona,
        approvals=io.approvals,
        expect_ua=out.signals["user_agent"],
    )
    assert [p for p in eng.cfg.run_root.iterdir()] == []
    assert _procs_under(eng.cfg.run_root) == []


async def test_isolated_posting_closed_is_posting_closed(bed, persona, run_id, tmp_path):
    """Twin of ``test_s5_posting_closed_engine_classifies_without_preflight``."""
    sc = load_all()["posting_closed"]
    bed.prepare(sc, run_id, persona)
    req = _closed_request(bed, persona, run_id, tmp_path, sc)
    eng, _, _ = _engine(tmp_path, [("python", {"code": S5_READ}), FINISH_NOT_SUBMITTED])
    io = ApprovingIO()
    out = await eng(req, io)
    bed.finish(run_id)
    assert out.outcome == "not_submitted", (out.outcome, out.error, out.signals)
    assert (out.stop_reason, out.error_type) == ("done", None)
    assert out.detector["posting_closed"] is True
    assert out.signals["decision_reason"] == "posting_closed"
    assert out.signals["confidence"] == "medium"
    assert out.signals["forced_delivery"] is False
    assert (out.signals["captcha_interactions"], out.signals["captcha_answers_blocked"]) == (0, 0)
    assert io.interventions == [] and io.attempts == []
    _wire_clean(out)
    d = decide(out)
    status, fc = str(d.status.value), (str(d.failure_class.value) if d.failure_class else None)
    assert (status, fc, d.retry) == ("failed", "posting_closed", False)
    assertions.assert_expectations(
        sc,
        bed.snapshot(run_id),
        out.outcome,
        status,
        fc,
        persona=persona,
        expect_ua=out.signals["user_agent"],
    )


async def test_isolated_forced_delivery_flag_crosses_the_wire(bed, persona, run_id, tmp_path):
    """Twin of ``test_forced_delivery_with_a_closed_looking_sidebar_is_not_posting_closed``."""
    sc = load_all()["gh_single_basic"]
    bed.prepare(sc, run_id, persona)
    req = make_req(
        bed, persona, run_id, tmp_path, job_url=sc.render_start_url(bed.port, run_id), max_steps=3
    )
    stall = ("python", {"code": "wait(0.2)\nprint('still thinking')"})
    eng, _, _ = _engine(tmp_path, [("python", {"code": SIDEBAR}), stall])
    out = await eng(req, ApprovingIO())
    bed.finish(run_id)
    assert out.detector["posting_closed"] is True  # the page text does match
    assert out.signals["forced_delivery"] is True, out.signals
    assert out.signals["forced_by"] == "max_steps", out.signals
    assert out.signals["decision_reason"] != "posting_closed", out.signals
    _wire_clean(out)
    d = decide(out)
    assert (str(d.failure_class.value) if d.failure_class else None) != "posting_closed"


# ---- Linux-only acceptance tests (run in the Lane G container; skipped on Windows / non-root) --

_ON_LINUX = sys.platform.startswith("linux")
_UID_BASE = os.environ.get("AA_TEST_ISOLATION_UID_BASE")
_ROOT4_SKIP = pytest.mark.skipif(
    not _ON_LINUX or os.geteuid() != 0 or not _UID_BASE,
    reason="ROOT-4 needs Linux root and AA_TEST_ISOLATION_UID_BASE",
)
_LNX2_SKIP = pytest.mark.skipif(
    not _ON_LINUX or os.geteuid() == 0,
    reason="LNX-2 needs Linux, non-root (a same_user child refuses to start as root)",
)
_BACKEND = Path(__file__).resolve().parents[2]


@pytest.mark.linux_root
@_ROOT4_SKIP
async def test_isolated_s1_as_slot_uid(bed, persona, run_id, tmp_path):
    """ROOT-4: the whole TIER-1 S1 run under the production privilege model.

    The engine child runs as the slot uid (``user=``/``group=``), ``chrome_no_sandbox`` comes from
    the environment (``BROWSER__CHROME_NO_SANDBOX``, as in the worker container), the run dir is
    chowned to the slot, and every process is gone afterwards.
    """
    import shutil
    import tempfile

    from app.config.settings import BrowserSettings

    uid = int(_UID_BASE or "0")
    gid = int(os.environ.get("AA_TEST_ISOLATION_GID", str(uid)))
    root = Path(tempfile.mkdtemp(prefix="aar4", dir="/tmp"))
    os.chmod(root, 0o711)  # the slot uid must be able to reach its own run dir below
    try:
        sc, req = _req(bed, persona, run_id, tmp_path)
        # NOT tmp_path: pytest makes it root-owned 0o700, which the slot uid cannot traverse.
        # (cfg.python, the checkout (SCRIPTED, backend/app) and site-packages must also be
        # readable and traversable by the slot uid in the container.)
        script_path = root / "script.json"
        script_path.write_text(json.dumps({"steps": S1_STEPS}))
        os.chmod(script_path, 0o644)
        cfg = make_cfg(
            root,
            level="uid",
            uid_base=uid,
            gid=gid,
            slots=1,
            chrome_no_sandbox=BrowserSettings().chrome_no_sandbox,
        )
        eng = IsolatedEngine(
            cfg,
            broker=StubBroker(),  # type: ignore[arg-type]
            slots=SlotPool(uid_base=uid, slots=1, gid=gid),
            spec=ChildSpec(argv=("-I", str(SCRIPTED), "--script", str(script_path))),
        )
        io = ApprovingIO()
        out = await eng(req, io)
        bed.finish(run_id)
        snap = bed.snapshot(run_id)
        assert out.outcome == "submitted_confirmed", (out.outcome, out.error, out.signals)
        iso = out.signals["isolation"]
        assert iso["level"] == "uid" and iso["uid_switch"] is True and iso["survivors"] == 0
        assert len(snap["submissions"]) == 1 and out.screenshots
        assert iso["run_dir_removed"] is True
        assert list(cfg.run_root.iterdir()) == [] and _procs_under(cfg.run_root) == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _lnx2_redis_url() -> str:
    return os.environ.get("AA_TEST_REDIS_URL", "redis://localhost:6379/15")


@pytest.mark.linux
@_LNX2_SKIP
async def test_sigterm_to_worker_keeps_arq_handler_kills_child_tree_no_chromium(
    bed, persona, run_id, tmp_path
):
    """LNX-2: a real Arq worker (the production ``BrowserWorkerSettings``) runs an isolated scripted
    run with a long wait cell. SIGTERM: Arq's own handler is untouched, the job is cancelled after
    the drain with the run's cost reported, no Chromium or engine process is left and the run dir
    is gone. Needs Redis (``AA_TEST_REDIS_URL``, default redis://localhost:6379/15)."""
    import pickle
    import shutil
    import signal
    import subprocess
    import tempfile
    import uuid

    from arq import create_pool
    from arq.connections import RedisSettings

    try:
        pool = await create_pool(RedisSettings.from_dsn(_lnx2_redis_url()))
        await pool.ping()
    except Exception as exc:
        pytest.skip(f"LNX-2 needs Redis: {type(exc).__name__}")
    queue = f"aa-lnx2-{uuid.uuid4().hex[:8]}"
    sc, req = _req(bed, persona, run_id, tmp_path)
    marker, result = tmp_path / "up.txt", tmp_path / "result.json"
    script_path = tmp_path / "script.json"
    script_path.write_text(json.dumps({"steps": WAIT_STEPS, "wait_marker": str(marker)}))
    req_path = tmp_path / "req.pkl"
    req_path.write_bytes(pickle.dumps(req))
    run_root = Path(tempfile.mkdtemp(prefix="aal2", dir="/tmp"))
    drain = os.environ.get("AA_LNX2_DRAIN_S", "6")  # production is 80: see TIME-1 for that value
    env = {
        **os.environ,
        "AA_LNX2_REDIS_URL": _lnx2_redis_url(),
        "AA_LNX2_QUEUE": queue,
        "AA_LNX2_DRAIN_S": drain,
        "PYTHONPATH": str(_BACKEND),
    }
    worker = subprocess.Popen(
        [sys.executable, "-m", "arq", "tests.unit.fake_children.arq_sigterm_worker.Settings"],
        cwd=_BACKEND,
        env=env,
        start_new_session=True,
    )
    try:
        job = await pool.enqueue_job(
            "run_isolated",
            str(req_path),
            str(script_path),
            str(run_root),
            str(result),
            _queue_name=queue,
        )
        assert job is not None
        for _ in range(900):  # worker boot + Chromium start
            if marker.exists() and result.with_suffix(".cost").exists():
                break
            assert worker.poll() is None, "the worker died before the run started"
            await asyncio.sleep(0.2)
        assert marker.exists(), "the isolated run never reached its first model request"
        t0 = time.monotonic()
        worker.send_signal(signal.SIGTERM)
        rc = await asyncio.to_thread(worker.wait, int(drain) + 90)
        took = time.monotonic() - t0
        assert rc != -signal.SIGKILL and took < int(drain) + 60, (rc, took)
        data = json.loads(result.read_text())
        assert data["cancelled"] is True and data["stop_reason"] == "cancelled"
        # Arq's own drain handler (job_completion_wait > 0), still installed when the job cancels
        want = "Worker.handle_sig_wait_for_completion"
        assert data["handler_before"] == data["handler_at_cancel"] == want
        assert data["browser_use_in_worker"] is False  # the engine never loads in the worker
        assert data["cost_usd"] == pytest.approx(float(result.with_suffix(".cost").read_text()))
        assert data["cost_usd"] > 0 and data["survivors"] == 0 and data["run_dir_removed"]
        assert list((run_root / "rr").iterdir()) == [] and _procs_under(run_root) == []
        assert not any(psutil.pid_exists(p) for p in data["pids"])
    finally:
        if worker.poll() is None:
            worker.kill()
        keys = [k async for k in pool.scan_iter(match=f"*{queue}*")]
        if keys:
            await pool.delete(*keys)
        await pool.aclose()
        shutil.rmtree(run_root, ignore_errors=True)
