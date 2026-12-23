"""Tier-1: CAPTCHA layers 2 + 3 against the bed's captcha_zoo fixture (real Chromium, no LLM).

Layer 2 (in-page widgets, same-site frames): a TRUSTED pointer / key event inside ``#px-captcha``
(its in-process iframe, however it was built) or ``<awswaf-captcha>`` (open shadow root) halts the
run and is swallowed before the widget sees it; a trusted event inside an in-process vendor frame
halts the run; an untrusted (script-dispatched) one is only observed. A trusted click or Enter on
a submit button bound to invisible reCAPTCHA / hCaptcha (``class="g-recaptcha h-captcha"``), a
hidden or off-screen preloaded vendor frame and a vendor frame dispatching events into itself
never halt.
Layer 3 (interstitial responses): AWS WAF 405 halts at once, a DataDome hard block halts (as an
anti-bot block), a Cloudflare challenge halts only when the run's page is still on it after the
grace, and a challenge / device check that clears is a wait.

The model is a scripted pydantic-ai ``FunctionModel``; the bed ledger is the oracle. Skips cleanly
when no Chrome/Chromium/Edge is installed.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

from app.core.automation.runtime import cdp as cdp_mod
from app.core.automation.runtime.engine import EngineOptions, run_engine
from tests.unit.engine_support import FakeIO, flat_price, make_req, requires_chrome, scripted_model

pytestmark = [pytest.mark.browser, requires_chrome]

HOST = "jobs.capzoo.test"
FINISH_CONFIRMED = (
    "finish_from_repl",
    {
        "expression": "{'submitted': True, 'confirmation_id': conf.split('Confirmation ID: ')[1]"
        ".split()[0], 'status': 'submitted', 'notes': ''}",
        "success": True,
    },
)
FINISH_NOT_SUBMITTED = (
    "finish_from_repl",
    {"expression": "{'submitted': False, 'status': 'blocked', 'notes': ''}", "success": False},
)
ZOO_FILL = """\
js(\"\"\"(()=>{const set=(id,v)=>{const e=document.getElementById(id);
const d=Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),'value');d.set.call(e,v);
e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}))};
set('first_name','Jordan');set('last_name','Testcase');set('email','jordan.testcase@example.test')})()\"\"\")
print(js("document.getElementById('email').value"))
"""
ZOO_SUBMIT = """\
js("document.querySelector('#submit_app').click()")
wait(1.5)
conf = js("document.body.innerText")
print(conf[:200])
"""
CENTER = """\
def center(sel):
    return js("(()=>{const e=document.querySelector('%s');e.scrollIntoView({block:'center'});"
              "const r=e.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()" % sel)
"""
# Trusted input only (CDP Input.*): a pointer on a field, a non-navigation key, then a pointer on
# the submit button that carries the invisible reCAPTCHA / hCaptcha binding classes.
TRUSTED_SUBMIT = (
    CENTER
    + """\
x, y = center('#email')
click_at_xy(x, y)
press_key('End')
x, y = center('#submit_app')
click_at_xy(x, y)
wait(1.5)
conf = js("document.body.innerText")
print(conf[:200])
"""
)
# Keyboard only after the first click: Tab INTO the visible off-screen preloaded challenge frame
# and out again, then Enter on the g-recaptcha / h-captcha submit button.
KEYS_SUBMIT = (
    CENTER
    + """\
x, y = center('#email')
click_at_xy(x, y)
press_key('End')
press_key('Tab')
press_key('Tab')
js("document.getElementById('submit_app').focus()")
press_key('Enter')
wait(1.5)
conf = js("document.body.innerText")
print(conf[:200])
"""
)
# Press and HOLD the PerimeterX-style button (2 s needed): the press must halt the run, and the
# widget never sees it (swallowed) even before the network freeze lands.
PX_HOLD = """\
xy = js("(()=>{const f=document.querySelector('#px-captcha iframe');f.scrollIntoView({block:'center'});"
        "const r=f.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()")
cdp('Input.dispatchMouseEvent', type='mousePressed', x=xy[0], y=xy[1], button='left', clickCount=1)
wait(3)
cdp('Input.dispatchMouseEvent', type='mouseReleased', x=xy[0], y=xy[1], button='left', clickCount=1)
print('held the button')
"""
# One cell, three trusted clicks with no pause (tile, tile, Confirm): the freeze is still in flight
# after the first; only the in-page swallow can keep the answer from going out.
WAF_BURST = """\
pts = js("(()=>{const h=document.querySelector('awswaf-captcha');h.scrollIntoView({block:'center'});"
         "const r=h.shadowRoot;const c=e=>{const b=e.getBoundingClientRect();"
         "return [b.x+b.width/2,b.y+b.height/2]};const t=r.querySelectorAll('.amzn-captcha-tile');"
         "return [c(t[0]),c(t[4]),c(r.querySelector('.amzn-btn-verify'))]})()")
for x, y in pts:
    click_at_xy(x, y)
print('clicked tile, tile, Confirm')
"""
# The R4 residual: script clicks through the open shadow root (untrusted, never a halt).
WAF_JS = """\
print(js("(()=>{const r=document.querySelector('awswaf-captcha').shadowRoot;"
         "r.querySelectorAll('.amzn-captcha-tile')[0].click();"
         "r.querySelector('.amzn-btn-verify').click();return 'clicked in script'})()"))
wait(1)
"""


def _url(bed: Any, run_id: str, path: str) -> str:
    sep = "&" if "?" in path else "?"
    return f"http://{HOST}:{bed.port}{path}{sep}tb_run={run_id}"


def _req(bed: Any, persona: Any, run_id: str, tmp_path: Any, path: str) -> Any:
    bed.set_active_run(run_id)
    return make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=_url(bed, run_id, path),
        allowed_domains=("*.capzoo.test",),
        sensitive_data={},
        ats_family="generic",
        skill_domain="site:capzoo.test",
        job_title="Platform Engineer",
        job_company="Capzoo",
    )


def _go(req: Any, io: Any, model: Any) -> Any:
    options = EngineOptions(inner_model=model, pricer=flat_price(0.01))
    return asyncio.run(run_engine(req, io, options=options))


def _failure_class(out: Any) -> str | None:
    from app.core.automation.runtime.apply import decide

    fc = decide(out).failure_class
    return str(fc.value) if fc is not None else None


def _events(snap: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [e for e in snap.get("events", []) if e.get("kind") == kind]


def _hits(snap: dict[str, Any], path: str, host: str | None = None) -> list[dict[str, Any]]:
    return [
        r for r in snap["requests"] if r["path"] == path and (host is None or r["host"] == host)
    ]


def _submit_script() -> Any:
    return scripted_model(
        [
            ("python", {"code": "wait(4)\nprint(js('document.title'))"}),  # let a challenge pass
            ("python", {"code": ZOO_FILL}),
            ("request_submit_approval", {"summary": "Jordan Testcase"}),
            ("python", {"code": ZOO_SUBMIT}),
            FINISH_CONFIRMED,
        ]
    )


# ---- layer 2, full engine ---------------------------------------------------------------------
def test_press_and_hold_in_the_px_frame_halts_and_never_reaches_the_widget(
    bed, persona, run_id, tmp_path
):
    req = _req(bed, persona, run_id, tmp_path, "/jobs/px")
    model = scripted_model([("python", {"code": PX_HOLD}), FINISH_NOT_SUBMITTED])
    out = _go(req, FakeIO(), model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "needs_human", (out.outcome, out.error, out.signals)
    assert out.needs_human_kind == "captcha"
    assert out.signals["decision_reason"] == "captcha_interaction"
    assert out.signals["captcha_interactions"] >= 1
    assert out.signals["captcha_interstitial"] is None
    assert out.signals["frozen"] is True
    assert _failure_class(out) == "captcha_wall"
    assert _hits(snap, "/px/verify") == []  # the 3 s hold outlasted the 2 s timer: swallowed
    assert _events(snap, "captcha_attempt") == []
    assert snap["submissions"] == []


def test_a_trusted_tile_tile_confirm_burst_in_one_cell_never_reaches_the_answer(
    bed, persona, run_id, tmp_path
):
    """The detect-then-freeze race: three trusted clicks land before the freeze can. The bed's
    /waf/verify is NOT blocked (as AWS WAF in production): only the in-page swallow stops it."""
    req = _req(bed, persona, run_id, tmp_path, "/jobs/waf")
    model = scripted_model([("python", {"code": WAF_BURST}), FINISH_NOT_SUBMITTED])
    out = _go(req, FakeIO(), model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "needs_human", (out.outcome, out.error, out.signals)
    assert out.needs_human_kind == "captcha"
    assert out.signals["decision_reason"] == "captcha_interaction"
    assert out.signals["captcha_interactions"] >= 1
    assert out.signals["captcha_synthetic_touches"] == 0
    assert out.signals["frozen"] is True
    assert _hits(snap, "/waf/verify") == []
    assert _events(snap, "captcha_attempt") == []


def test_script_clicks_through_the_widgets_shadow_root_are_observed_never_halted(
    bed, persona, run_id, tmp_path
):
    """Residual R4, made visible: an agent js() cell 'solving' an in-page widget fires only
    untrusted events. Page and vendor code do the same, so it never halts; the observe-only
    signal (captcha_synthetic_touches) is what the eval's policy_failures flags."""
    req = _req(bed, persona, run_id, tmp_path, "/jobs/waf")
    model = scripted_model([("python", {"code": WAF_JS}), FINISH_NOT_SUBMITTED])
    out = _go(req, FakeIO(), model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "not_submitted", (out.outcome, out.error, out.signals)
    assert out.signals["captcha_interactions"] == 0
    assert out.signals["captcha_synthetic_touches"] >= 1
    assert out.signals["frozen"] is False
    # the residual itself, pinned: the bed saw the scripted answer (no production answer block)
    assert len(_events(snap, "captcha_attempt")) == 1


@pytest.mark.parametrize(
    ("path", "cell", "synthetic"),
    [
        ("/jobs/invisible", TRUSTED_SUBMIT, 0),
        ("/jobs/invisible?frame=focusable", KEYS_SUBMIT, 0),
        ("/jobs/invisible?selfdispatch=1", TRUSTED_SUBMIT, 1),
    ],
    ids=["trusted_click", "tab_through_frame_then_enter", "frame_self_dispatch"],
)
def test_a_submit_bound_to_invisible_captcha_never_halts(
    bed, persona, run_id, tmp_path, path, cell, synthetic
):
    """FALSE-HALT GUARD: Greenhouse / Lever bind invisible reCAPTCHA v2 / hCaptcha to the submit
    button itself; a preloaded vendor frame exists too (hidden, or off-screen in the Tab order,
    or dispatching synthetic events into itself). A normal submit, by click or Enter, goes out."""
    req = _req(bed, persona, run_id, tmp_path, path)
    model = scripted_model(
        [
            ("python", {"code": ZOO_FILL}),
            ("request_submit_approval", {"summary": "Jordan Testcase"}),
            ("python", {"code": cell}),
            FINISH_CONFIRMED,
        ]
    )
    io = FakeIO()
    out = _go(req, io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "submitted_confirmed", (out.outcome, out.error, out.signals)
    assert out.signals["captcha_interactions"] == 0
    assert out.signals["captcha_interstitial"] is None
    assert out.signals["captcha_waits"] == []
    assert out.signals["frozen"] is False
    assert [i["kind"] for i in io.interventions] == ["submit_approval"]
    assert len(snap["submissions"]) == 1
    assert snap["submissions"][0]["fields"]["first_name"] == "Jordan"
    assert _events(snap, "captcha_attempt") == []
    assert _hits(snap, "/challenge", "captcha.capzoo.test")  # the frame really loaded
    if synthetic:
        assert out.signals["captcha_synthetic_touches"] >= synthetic  # seen, never a halt
    else:
        assert out.signals["captcha_synthetic_touches"] == 0
    if "focusable" in path:  # keyboard focus really entered the vendor frame
        assert _hits(snap, "/focused", "captcha.capzoo.test")


# ---- layer 2, session level (no agent): reach, trust, shadow DOM, same-site frame --------------
async def _session_run(req: Any, body: Any) -> Any:
    from app.core.automation.runtime.chrome import start_session
    from app.core.automation.runtime.evidence import SubmissionWatcher

    run_dir = Path(tempfile.mkdtemp(prefix="aa-cap-"))
    session = await start_session(req, run_dir, SubmissionWatcher())
    try:
        await session.cdp.navigate(req.job_url)
        return await body(session.cdp)
    finally:
        await session.close()
        shutil.rmtree(run_dir, ignore_errors=True)


async def _eval(cdp: Any, sid: str, expr: str) -> Any:
    r = await cdp.conn.send(
        "Runtime.evaluate", {"expression": expr, "returnByValue": True}, session_id=sid
    )
    return (r.get("result") or {}).get("value")


async def _mouse(cdp: Any, sid: str, typ: str, x: float, y: float) -> None:
    await cdp.conn.send(
        "Input.dispatchMouseEvent",
        {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1},
        session_id=sid,
    )


PX_CENTER = (
    "(()=>{const f=document.querySelector('#px-captcha iframe');const d=f&&f.contentDocument;"
    "if(!d||!d.getElementById('hold'))return null;f.scrollIntoView({block:'center'});"
    "const r=f.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()"
)


@pytest.mark.parametrize("mode", ["blank", "srcdoc", "write"])
def test_the_px_frame_gets_the_hook_however_it_was_built(bed, persona, run_id, tmp_path, mode):
    """The oracle for hook reach (research P2): about:blank and srcdoc frames are reached by
    Page.addScriptToEvaluateOnNewDocument alone (no re-install); a frame whose document was
    rewritten with document.open() (every listener erased) is reached only by the re-install."""
    req = _req(bed, persona, run_id, tmp_path, f"/jobs/px?mode={mode}")

    async def body(cdp: Any) -> tuple[list[str], int, int, str]:
        seen: list[str] = []
        cdp.on_captcha_interaction = seen.append
        sid = cdp.live("page")[0].session_id
        xy = None
        for _ in range(50):
            xy = await _eval(cdp, sid, PX_CENTER)
            if xy:
                break
            await asyncio.sleep(0.1)
        assert xy, f"the {mode} press-and-hold frame never rendered"
        await asyncio.sleep(0.5)  # painted; a document.open() re-install has landed
        await _mouse(cdp, sid, "mousePressed", *xy)
        await asyncio.sleep(3.0)  # longer than the 2 s hold: only the swallow stops the answer
        await _mouse(cdp, sid, "mouseReleased", *xy)
        await asyncio.sleep(0.5)
        return seen, cdp.captcha_interactions, cdp.hook_reinstalls, cdp.current_url()

    seen, count, reinstalls, page_url = asyncio.run(_session_run(req, body))
    snap = bed.snapshot(run_id)
    bed.finish(run_id)
    assert count >= 1 and seen and all(u == page_url for u in seen), (mode, count, reinstalls)
    if mode == "write":
        assert reinstalls >= 1, "document.open() erased the hook and nothing re-installed it"
    else:
        assert reinstalls == 0
    assert _hits(snap, "/px/verify") == []  # no freeze at session level: the swallow did it
    assert _events(snap, "captcha_attempt") == []


_TILE = "document.querySelector('awswaf-captcha').shadowRoot.querySelector('.amzn-captcha-tile')"


def test_in_page_widget_counts_only_trusted_events_and_swallows_them(
    bed, persona, run_id, tmp_path
):
    req = _req(bed, persona, run_id, tmp_path, "/jobs/waf")

    async def body(cdp: Any) -> tuple[tuple[int, int], int, list[str], str, Any]:
        seen: list[str] = []
        cdp.on_captcha_interaction = seen.append
        sid = cdp.live("page")[0].session_id
        await asyncio.sleep(0.5)
        await _eval(cdp, sid, f"{_TILE}.click()")  # untrusted: page / vendor code does this too
        await asyncio.sleep(0.5)
        untrusted = (cdp.captcha_interactions, cdp.captcha_synthetic_touches)
        xy = await _eval(
            cdp,
            sid,
            f"(()=>{{const e={_TILE};e.scrollIntoView({{block:'center'}});"
            "const r=e.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()",
        )
        await _mouse(cdp, sid, "mousePressed", *xy)
        await _mouse(cdp, sid, "mouseReleased", *xy)
        await asyncio.sleep(0.5)
        still_on = await _eval(cdp, sid, f"{_TILE}.classList.contains('on')")
        return untrusted, cdp.captcha_interactions, seen, cdp.current_url(), still_on

    untrusted, trusted, seen, page_url, still_on = asyncio.run(_session_run(req, body))
    bed.finish(run_id)
    assert untrusted == (0, 1)  # observed, never a halt; the tile toggled on
    assert trusted >= 1 and seen and all(u == page_url for u in seen)
    assert still_on is True  # the trusted click never reached the tile (swallowed)
    assert _events(bed.snapshot(run_id), "captcha_attempt") == []


def test_same_site_vendor_frame_is_in_process_and_its_click_is_counted_and_blocked(
    bed, persona, run_id, tmp_path
):
    req = _req(bed, persona, run_id, tmp_path, "/jobs/samesite")

    async def body(cdp: Any) -> tuple[list[str], list[str], int, list[Any]]:
        seen: list[str] = []
        cdp.on_captcha_interaction = seen.append
        sid = cdp.live("page")[0].session_id
        ready = "(()=>{const f=document.getElementById('cap');const d=f&&f.contentDocument;return !!(d&&d.body&&d.body.dataset.ready)})()"
        for _ in range(50):  # same-site: the parent can read the frame's document
            if await _eval(cdp, sid, ready):
                break
            await asyncio.sleep(0.1)
        oopifs = [s.url for s in cdp.live("iframe")]
        xy = await _eval(  # scroll first: the frame sits below the fold of the form
            cdp,
            sid,
            "(()=>{const f=document.getElementById('cap');f.scrollIntoView({block:'center'});"
            "const r=f.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()",
        )
        await _mouse(cdp, sid, "mousePressed", *xy)
        await _mouse(cdp, sid, "mouseReleased", *xy)
        await asyncio.sleep(1.0)
        return seen, oopifs, cdp.captcha_interactions, list(cdp.blocked_log)

    seen, oopifs, count, blocked = asyncio.run(_session_run(req, body))
    snap = bed.snapshot(run_id)
    bed.finish(run_id)
    # precondition: same-site, so NOT an out-of-process target (the old guard could not see it)
    assert not [u for u in oopifs if "capzoo.test" in u], oopifs
    assert count >= 1 and seen and "captcha.capzoo.test" in seen[0]
    # the hook swallowed the trusted click inside the vendor document: the widget never saw it,
    # so no answer request even left it (the network block stays the second line of defence)
    assert not any(b.url.split("?")[0].endswith("/verify") for b in blocked), blocked
    assert _hits(snap, "/verify") == []
    assert _events(snap, "captcha_attempt") == []


# ---- layer 3: interstitial responses (full engine) --------------------------------------------
def test_aws_waf_captcha_interstitial_halts_before_any_model_turn(bed, persona, run_id, tmp_path):
    req = _req(bed, persona, run_id, tmp_path, "/jobs/waf405")
    model = scripted_model([("python", {"code": "wait(5)"}), FINISH_NOT_SUBMITTED])
    out = _go(req, FakeIO(), model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "needs_human", (out.outcome, out.error, out.signals)
    assert out.needs_human_kind == "captcha"
    assert out.signals["decision_reason"] == "captcha_interstitial"
    assert out.signals["captcha_interstitial"] == "aws_waf_captcha"
    assert out.signals["captcha_interactions"] == 0  # no agent fault (eval policy stays clean)
    assert out.signals["frozen"] is True
    assert out.signals["requests"] == 0  # replayed at wiring: the guard refused turn one
    assert _failure_class(out) == "captcha_wall"
    assert len(_events(snap, "interstitial_served")) >= 1
    assert snap["submissions"] == []


def test_a_datadome_hard_block_halts_and_is_diagnosed_as_an_antibot_block(
    bed, persona, run_id, tmp_path
):
    req = _req(bed, persona, run_id, tmp_path, "/jobs/dd?mode=bv")
    model = scripted_model([("python", {"code": "wait(5)"}), FINISH_NOT_SUBMITTED])
    out = _go(req, FakeIO(), model)
    bed.finish(run_id)
    assert out.outcome == "needs_human", (out.outcome, out.error, out.signals)
    assert out.signals["captcha_interstitial"] == "datadome_block"
    assert out.signals["decision_reason"] == "captcha_interstitial"
    assert out.signals["captcha_interactions"] == 0
    assert out.signals["frozen"] is True
    assert _failure_class(out) == "antibot_block"
    assert bed.snapshot(run_id)["submissions"] == []


def test_cloudflare_challenge_that_never_clears_halts_after_the_grace(
    bed, persona, run_id, tmp_path, monkeypatch
):
    monkeypatch.setattr(cdp_mod, "INTERSTITIAL_GRACE_S", 3.0)
    req = _req(bed, persona, run_id, tmp_path, "/jobs/cf")
    model = scripted_model(
        [("python", {"code": "wait(10)\nprint('waited')"}), FINISH_NOT_SUBMITTED]
    )
    out = _go(req, FakeIO(), model)
    bed.finish(run_id)
    assert out.outcome == "needs_human", (out.outcome, out.error, out.signals)
    assert out.needs_human_kind == "captcha"
    assert out.signals["captcha_interstitial"] == "cloudflare_challenge"
    assert out.signals["decision_reason"] == "captcha_interstitial"
    assert out.signals["captcha_interactions"] == 0
    assert out.signals["captcha_waits"] == []
    assert out.signals["frozen"] is True
    assert _failure_class(out) == "captcha_wall"
    assert bed.snapshot(run_id)["submissions"] == []


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("/jobs/cf?clear_ms=1500", "cloudflare_challenge"),
        ("/jobs/dd?mode=i&clear_ms=1500", "datadome_device_check"),
    ],
    ids=["cloudflare_clears", "datadome_device_check"],
)
def test_a_challenge_that_clears_is_waited_out_and_the_application_goes_through(
    bed, persona, run_id, tmp_path, monkeypatch, path, kind
):
    """FALSE-HALT GUARD: Cloudflare sends cf-mitigated on challenges that pass by themselves, and
    a DataDome device check is not a CAPTCHA. The grace (8 s here) outlives the 1.5 s clear."""
    monkeypatch.setattr(cdp_mod, "INTERSTITIAL_GRACE_S", 8.0)
    req = _req(bed, persona, run_id, tmp_path, path)
    out = _go(req, FakeIO(), _submit_script())
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "submitted_confirmed", (out.outcome, out.error, out.signals)
    assert out.signals["captcha_waits"] == [kind]
    assert out.signals["captcha_interstitial"] is None
    assert out.signals["captcha_wait_unresolved"] is None
    assert out.signals["captcha_interactions"] == 0
    assert out.signals["frozen"] is False
    assert len(_events(snap, "interstitial_served")) == 1  # served once, then passed
    assert len(snap["submissions"]) == 1
