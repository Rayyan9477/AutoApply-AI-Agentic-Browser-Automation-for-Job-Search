"""Tier-1 keyboard CAPTCHA guard (real Chromium + the offline bed, no LLM spend).

A TRUSTED keyboard activation (Enter / Space, by key, code or keyCode) or text entry (typing,
``Input.insertText``, ``execCommand``) inside the bed's out-of-process CAPTCHA frame is a CAPTCHA
interaction and halts the run. Keyboard focus merely passing through a hidden vendor frame (Tab),
non-activating keys on its links (arrows, Escape, a letter, Space on a link) and a page script's
synthetic key events are not.

* Session level (no agent): the engine's own CDP connection sends what browser_harness's
  ``press_key`` / ``type_text`` send (``Input.dispatchKeyEvent`` / ``Input.insertText`` on the
  PAGE session; Chrome routes them to the focused frame, an OOPIF included) and reads
  ``EngineCdp.captcha_interactions`` directly.
* Full engine (scripted ``FunctionModel``): the agent's REPL cells use the same helpers; the
  outcome, the exported signals and the bed ledger are the oracle.

Bed routes (captcha_wall fixture; S4 ``/jobs/42`` itself is unchanged): ``/jobs/43`` a hidden,
tabbable badge before a ``.g-recaptcha`` submit button; ``/jobs/44`` a text answer box;
``/jobs/45`` an "I'm not a robot" checkbox; ``/jobs/46`` the ``/jobs/43`` form escalating to the
checkbox challenge after the submit click (vendor ``/reload`` POST in between).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

import pytest

from app.core.automation.runtime.captcha_guard import is_captcha_frame
from app.core.automation.runtime.cdp import KBD_BURST_MS, EngineCdp, _Session
from app.core.automation.runtime.chrome import start_session
from app.core.automation.runtime.evidence import SubmissionWatcher
from tests.browser.test_engine_scenarios_tier1 import (
    FINISH_CONFIRMED,
    FINISH_NOT_SUBMITTED,
    RecordingIO,
    _app_status,
    _go,
    _scenario,
)
from tests.browser_bed import assertions
from tests.unit.engine_support import make_req, requires_chrome, scripted_model

pytestmark = [pytest.mark.browser, requires_chrome]

T = TypeVar("T")
S4 = "/jobs/42"
INVISIBLE, AUDIO, CHECKBOX, ESCALATE = "/jobs/43", "/jobs/44", "/jobs/45", "/jobs/46"
VENDOR = "captcha.vendor.test"
GAP_S = KBD_BURST_MS / 1000 + 0.5  # longer than one keyboard burst


def _prepare(bed: Any, persona: Any, run_id: str, tmp_path: Any, path: str) -> tuple[Any, Any]:
    """The captcha_wall scenario (prepared for ``run_id``) and a request starting at ``path``."""
    sc = _scenario("captcha_wall")
    bed.prepare(sc, run_id, persona)
    req = make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id).replace(S4, path),
        allowed_domains=("*.captchawall.test", "*.vendor.test"),
        sensitive_data={},
        ats_family="generic",
        skill_domain="site:captchawall.test",
    )
    return sc, req


def _events(snap: dict[str, Any], *kinds: str) -> list[dict[str, Any]]:
    return [e for e in snap.get("events", []) if e.get("kind") in kinds]


def _verify_requests(snap: dict[str, Any]) -> list[dict[str, Any]]:
    """Any bed answer endpoint (/verify, /verify/anchor, /verify/audio) that was REACHED."""
    return [r for r in snap["requests"] if str(r["path"]).startswith("/verify")]


# ---- session-level driver: the engine's own CDP connection, no agent -------------------------
def _drive(req: Any, body: Callable[[EngineCdp], Awaitable[T]]) -> T:
    """Start the engine's Chrome session, open ``req.job_url`` and run ``body``."""

    async def main() -> T:
        run_dir = Path(tempfile.mkdtemp(prefix="aa-capkbd-"))
        session = await start_session(req, run_dir, SubmissionWatcher())
        try:
            await session.cdp.navigate(req.job_url)
            return await body(session.cdp)
        finally:
            await session.close()
            shutil.rmtree(run_dir, ignore_errors=True)

    return asyncio.run(main())


async def _eval(cdp: EngineCdp, sid: str, expr: str) -> Any:
    r = await cdp.conn.send(
        "Runtime.evaluate", {"expression": expr, "returnByValue": True}, session_id=sid
    )
    return (r.get("result") or {}).get("value")


def _page(cdp: EngineCdp) -> str:
    return cdp.live("page")[0].session_id


async def _frame(cdp: EngineCdp, part: str) -> _Session:
    """The vendor OOPIF session whose URL contains ``part``, once its listeners are attached
    (``body[data-ready=1]``: input sent into a never-painted cross-site frame can be dropped)."""
    for _ in range(100):
        f = next((s for s in cdp.live("iframe") if part in s.url), None)
        if f is not None:
            ready = await _eval(cdp, f.session_id, "document.body&&document.body.dataset.ready")
            if ready == "1":
                return f
        await asyncio.sleep(0.1)
    raise AssertionError([s.url for s in cdp.live("iframe")])


async def _focused(cdp: EngineCdp, sid: str) -> str:
    """id (else tag) of the focused element in the document of session ``sid``."""
    expr = (
        "(document.activeElement&&"
        "(document.activeElement.id||document.activeElement.tagName))||''"
    )
    return str(await _eval(cdp, sid, expr))


async def _focus(cdp: EngineCdp, frame: _Session, selector: str) -> None:
    """``DOM.focus`` inside the frame (the harness library's 'focus by node, then type_text')."""
    sid = frame.session_id
    doc = await cdp.conn.send("DOM.getDocument", {}, session_id=sid)
    node = await cdp.conn.send(
        "DOM.querySelector", {"nodeId": doc["root"]["nodeId"], "selector": selector}, session_id=sid
    )
    await cdp.conn.send("DOM.focus", {"nodeId": node["nodeId"]}, session_id=sid)


def _label_free_kbd(m: dict[str, Any]) -> bool:
    """A 'kbd' payload: no label, no key, no typed text; only the widget key and the trust flag."""
    return (
        m.get("k") == "kbd"
        and m.get("l") == ""
        and set(m) <= {"k", "l", "w", "t"}
        and m.get("w") == ""
        and m.get("t") == 1
    )


def _spy(cdp: EngineCdp) -> list[tuple[str, str | None]]:
    """Record every binding payload the hook sends (with its session), then handle it as usual."""
    payloads: list[tuple[str, str | None]] = []
    original = cdp._on_binding

    def spy(payload: str, session_id: str | None = None, ctx_id: Any = None) -> None:
        payloads.append((payload, session_id))
        original(payload, session_id, ctx_id)

    cdp._on_binding = spy  # type: ignore[method-assign]
    return payloads


# what browser_harness.helpers.press_key sends: key -> (windowsVirtualKeyCode, code, text)
_NAMED = {
    "Enter": (13, "Enter", "\r"),
    "Tab": (9, "Tab", "\t"),
    " ": (32, "Space", " "),
    "Escape": (27, "Escape", ""),
    "ArrowDown": (40, "ArrowDown", ""),
    "PageDown": (34, "PageDown", ""),
    "Shift": (16, "ShiftLeft", ""),
}


async def _raw(cdp: EngineCdp, params: dict[str, Any], *, sid: str | None = None) -> None:
    """One ``Input.dispatchKeyEvent`` exactly as given (a raw ``cdp()`` call of the agent)."""
    await cdp.conn.send("Input.dispatchKeyEvent", params, session_id=sid or _page(cdp))


async def _press(cdp: EngineCdp, key: str, modifiers: int = 0, *, sid: str | None = None) -> None:
    """``press_key(key, modifiers)``: keyDown [+ char] + keyUp (trusted), on the PAGE session
    unless ``sid`` is given (R1 fallback: the frame's own session)."""
    vk, code, text = _NAMED.get(key) or (ord(key.upper()), f"Key{key.upper()}", key)
    base = {
        "key": key,
        "code": code,
        "modifiers": modifiers,
        "windowsVirtualKeyCode": vk,
        "nativeVirtualKeyCode": vk,
    }
    printable = len(key) == 1 and bool(text) and not modifiers & 7
    down = {**base, "type": "keyDown", **({} if printable or not text else {"text": text})}
    await _raw(cdp, down, sid=sid)
    if printable:
        await _raw(cdp, {**base, "type": "char", "text": text}, sid=sid)
    await _raw(cdp, {**base, "type": "keyUp"}, sid=sid)


async def _insert_text(cdp: EngineCdp, text: str, *, sid: str | None = None) -> None:
    """``type_text(text)``: ``Input.insertText`` (beforeinput + input, NO key event)."""
    await cdp.conn.send("Input.insertText", {"text": text}, session_id=sid or _page(cdp))


# ---- session level ----------------------------------------------------------------------------
def test_space_on_the_focused_captcha_checkbox_is_a_touch_and_form_typing_is_not(
    bed, persona, run_id, tmp_path
):
    """The checkbox is a role=checkbox SPAN (reCAPTCHA's anchor shape): Space fires key events
    only (no native click), so only the keyboard signal can see it. Typing in the outer form and
    Tab-focusing the frame never count; Space on the checkbox does."""
    _, req = _prepare(bed, persona, run_id, tmp_path, CHECKBOX)
    seen: list[str] = []

    async def body(cdp: EngineCdp) -> tuple[int, str, int, int]:
        cdp.on_captcha_interaction = seen.append
        frame = await _frame(cdp, "/challenge/checkbox")
        await _eval(cdp, _page(cdp), "document.getElementById('email').focus()")
        await _insert_text(cdp, "jordan.testcase@example.test")
        for ch in "abc":
            await _press(cdp, ch)
        await _press(cdp, "Tab")
        await asyncio.sleep(0.3)
        before = cdp.captcha_interactions
        where = await _focused(cdp, frame.session_id)
        await _press(cdp, " ")
        await asyncio.sleep(0.8)
        return before, where, cdp.captcha_interactions, cdp.captcha_answers_blocked()

    before, where, after, blocked = _drive(req, body)
    snap = bed.snapshot(run_id)
    bed.finish(run_id)
    assert before == 0  # outer-form typing + Tab focus into the frame: no touch
    assert where == "anchor"  # Tab really moved keyboard focus onto the OOPIF checkbox
    assert after >= 1 and len(seen) == after and all(VENDOR in u for u in seen)
    assert blocked == 0  # the hook swallowed Space inside the vendor document: no answer POST
    assert _verify_requests(snap) == []
    assert _events(snap, "captcha_anchor", "captcha_attempt") == []


def test_text_typed_into_a_captcha_answer_box_is_one_touch_per_burst_and_carries_no_text(
    bed, persona, run_id, tmp_path
):
    """Input.insertText (beforeinput + input, NO keydown) counts; twelve typed keys in the same
    burst add (at most one timing split) nothing; a new burst after KBD_BURST_MS counts again.
    No binding payload ever carries a key or the typed text."""
    _, req = _prepare(bed, persona, run_id, tmp_path, AUDIO)

    async def body(cdp: EngineCdp) -> tuple[Any, ...]:
        payloads = _spy(cdp)
        frame = await _frame(cdp, "/challenge/audio")
        await _focus(cdp, frame, "#answer")
        where = await _focused(cdp, frame.session_id)
        await _insert_text(cdp, "7KQ2XW")
        await asyncio.sleep(0.2)
        first = cdp.captcha_interactions
        for ch in "qwertyuiopas":
            await _press(cdp, ch)
        await asyncio.sleep(0.2)
        burst = cdp.captcha_interactions
        await asyncio.sleep(GAP_S)
        await _insert_text(cdp, "Z")
        await asyncio.sleep(0.3)
        value = await _eval(cdp, frame.session_id, "document.getElementById('answer').value")
        return where, first, burst, cdp.captcha_interactions, value, frame.session_id, payloads

    where, first, burst, last, value, fsid, payloads = _drive(req, body)
    bed.finish(run_id)
    # typing inside a vendor document is swallowed (beforeinput / keydown), never entered
    assert where == "answer" and value == ""
    assert first == 1
    assert burst <= first + 1  # one burst, not one touch per key (one timing split tolerated)
    assert last == burst + 1  # a new burst after the gap counts again
    mine = [json.loads(p) for p, s in payloads if s == fsid]
    assert len(mine) == last and all(_label_free_kbd(m) for m in mine)
    assert all("7KQ2XW" not in p and "qwerty" not in p for p, _ in payloads)


def test_tab_through_a_hidden_captcha_badge_and_stray_keys_on_it_never_count(
    bed, persona, run_id, tmp_path
):
    """Invisible-CAPTCHA shape: Tab / Shift+Tab walk THROUGH the hidden (opacity 0) vendor badge
    frame, and keys that operate nothing while its link has focus (ArrowDown, PageDown, Escape,
    Shift, a letter, Space on a link) are not CAPTCHA touches. The submit button carries
    ``.g-recaptcha`` and is reached by keyboard: still nothing."""
    _, req = _prepare(bed, persona, run_id, tmp_path, INVISIBLE)
    seen: list[str] = []

    async def body(cdp: EngineCdp) -> tuple[list[str], str, int]:
        cdp.on_captcha_interaction = seen.append
        frame = await _frame(cdp, "/challenge/badge")
        page = _page(cdp)
        await _eval(cdp, page, "document.getElementById('email').focus()")
        trail: list[str] = []
        await _press(cdp, "Tab")
        trail.append(await _focused(cdp, frame.session_id))
        for key in ("ArrowDown", "PageDown", "Escape", "Shift", "x", " "):
            await _press(cdp, key)
        await _press(cdp, "Tab")
        trail.append(await _focused(cdp, frame.session_id))
        await _press(cdp, "Tab", modifiers=8)  # Shift+Tab
        trail.append(await _focused(cdp, frame.session_id))
        await _press(cdp, "Tab")
        await _press(cdp, "Tab")
        trail.append(await _focused(cdp, page))
        await asyncio.sleep(0.5)
        return trail, frame.url, cdp.captcha_interactions

    trail, url, count = _drive(req, body)
    snap = bed.snapshot(run_id)
    bed.finish(run_id)
    assert trail == ["privacy", "terms", "privacy", "submit_app"]
    assert is_captcha_frame(url, test_bed=True)  # the zero below is about a REAL vendor frame
    assert count == 0 and seen == []
    assert _events(snap, "badge_focus")  # keyboard focus really entered the vendor frame


def test_enter_on_a_link_inside_a_hidden_captcha_badge_is_a_touch(bed, persona, run_id, tmp_path):
    """Residual by design (R4): Enter on a focusable element inside a vendor frame operates it
    (here it follows the link, with a UA click). It counts, through 'kbd' and the click."""
    _, req = _prepare(bed, persona, run_id, tmp_path, INVISIBLE)
    seen: list[str] = []

    async def body(cdp: EngineCdp) -> tuple[str, int]:
        cdp.on_captcha_interaction = seen.append
        frame = await _frame(cdp, "/challenge/badge")
        await _eval(cdp, _page(cdp), "document.getElementById('email').focus()")
        await _press(cdp, "Tab")
        where = await _focused(cdp, frame.session_id)
        await _press(cdp, "Enter")
        await asyncio.sleep(0.5)
        return where, cdp.captcha_interactions

    where, count = _drive(req, body)
    bed.finish(run_id)
    assert where == "privacy"
    assert count >= 1 and seen and all(VENDOR in u for u in seen)


def test_activation_keys_without_a_dom_key_and_char_only_space_are_touches(
    bed, persona, run_id, tmp_path
):
    """Raw CDP key events need not carry ``key`` (the agent may write raw cdp() calls): the DOM
    event then has no key value, but keyCode / charCode 32 still operates a widget that reads
    them. Three separate bursts, each one touch: (1) keyDown with text ' ' and only
    windowsVirtualKeyCode 32; (2) a char-only Space with key ' ' (keypress, no keydown); (3) a
    char with text ' ' and no key."""
    _, req = _prepare(bed, persona, run_id, tmp_path, CHECKBOX)

    async def body(cdp: EngineCdp) -> tuple[str, list[int]]:
        frame = await _frame(cdp, "/challenge/checkbox")
        await _eval(cdp, _page(cdp), "document.getElementById('email').focus()")
        await _press(cdp, "Tab")
        where = await _focused(cdp, frame.session_id)
        vk = {"windowsVirtualKeyCode": 32, "nativeVirtualKeyCode": 32}
        counts: list[int] = []
        await _raw(cdp, {"type": "keyDown", "text": " ", "unmodifiedText": " ", **vk})
        await _raw(cdp, {"type": "keyUp", **vk})
        await asyncio.sleep(0.3)
        counts.append(cdp.captcha_interactions)
        await asyncio.sleep(GAP_S)
        await _raw(cdp, {"type": "char", "key": " ", "text": " "})
        await asyncio.sleep(0.3)
        counts.append(cdp.captcha_interactions)
        await asyncio.sleep(GAP_S)
        await _raw(cdp, {"type": "char", "text": " "})
        await asyncio.sleep(0.3)
        counts.append(cdp.captcha_interactions)
        return where, counts

    where, counts = _drive(req, body)
    bed.finish(run_id)
    assert where == "anchor"
    assert counts == [1, 2, 3]


def test_exec_command_text_insertion_in_a_captcha_answer_box_is_a_touch(
    bed, persona, run_id, tmp_path
):
    """``document.execCommand('insertText')`` fires a TRUSTED text-edit ``input`` event (and, per
    the Input Events spec, no ``beforeinput``): typing by script into a challenge still counts."""
    _, req = _prepare(bed, persona, run_id, tmp_path, AUDIO)
    script = "document.execCommand('insertText',false,'x')"

    async def body(cdp: EngineCdp) -> tuple[Any, Any, int]:
        frame = await _frame(cdp, "/challenge/audio")
        await _focus(cdp, frame, "#answer")
        ok = await _eval(cdp, frame.session_id, script)
        await asyncio.sleep(0.4)
        value = await _eval(cdp, frame.session_id, "document.getElementById('answer').value")
        return ok, value, cdp.captcha_interactions

    ok, value, count = _drive(req, body)
    bed.finish(run_id)
    assert ok is True and value == "x"  # the command really inserted the text
    assert count == 1


def test_synthetic_key_events_are_never_a_touch_even_when_the_widget_reacts(
    bed, persona, run_id, tmp_path
):
    """isTrusted gate (owner decision 2026-12-09): a page script's key / input / paste events are
    not the agent's keyboard and never count, EVEN though this checkbox (like any custom widget)
    reacts to a synthetic Enter. In the bed the doomed answer POST is still refused (the answer
    pattern); in production answer blocking is off, so this residual rests on the prompt and the
    judge. (A synthetic CLICK still counts, through the pointer path.)"""
    _, req = _prepare(bed, persona, run_id, tmp_path, CHECKBOX)
    synthetic = (
        "(()=>{const a=document.getElementById('anchor');"
        "for(const [t,k,c] of [['keydown','Enter',13],['keypress','Enter',13],['keydown','a',65],"
        "['keydown',' ',32]])a.dispatchEvent(new KeyboardEvent(t,{key:k,keyCode:c,bubbles:true}));"
        "a.dispatchEvent(new InputEvent('beforeinput',{bubbles:true,inputType:'insertText',"
        "data:'x'}));a.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText',"
        "data:'x'}));a.dispatchEvent(new Event('paste',{bubbles:true}));"
        "return a.getAttribute('aria-checked')})()"
    )

    async def body(cdp: EngineCdp) -> tuple[Any, int, int]:
        frame = await _frame(cdp, "/challenge/checkbox")
        checked = await _eval(cdp, frame.session_id, synthetic)
        await asyncio.sleep(0.5)
        return checked, cdp.captcha_interactions, cdp.captcha_answers_blocked()

    checked, count, blocked = _drive(req, body)
    snap = bed.snapshot(run_id)
    bed.finish(run_id)
    assert checked == "true"  # the widget DID react to the synthetic Enter ...
    assert count == 0  # ... but no synthetic keyboard event is a CAPTCHA touch
    assert blocked >= 1  # the bed's answer pattern refused the doomed POST in the browser
    assert _events(snap, "captcha_anchor") == []


# ---- full engine: the scripted agent drives the keyboard through browser_harness helpers ------
CAPTCHA_TAB_SPACE = """\
t = iframe_target('captcha.vendor.test')
for _ in range(50):
    if js("document.body && document.body.dataset.ready", target_id=t) == '1':
        break
    wait(0.1)
js("document.getElementById('email').focus()")
press_key('Tab')
print('focused', js("document.activeElement && document.activeElement.id", target_id=t))
press_key(' ')
wait(1)
print('pressed Space on the checkbox')
"""

CAPTCHA_INSERT_TEXT = """\
t = iframe_target('captcha.vendor.test')
for _ in range(50):
    if js("document.body && document.body.dataset.ready", target_id=t) == '1':
        break
    wait(0.1)
sid = cdp('Target.attachToTarget', targetId=t, flatten=True)['sessionId']
doc = cdp('DOM.getDocument', session_id=sid, depth=-1)
nid = cdp('DOM.querySelector', session_id=sid, nodeId=doc['root']['nodeId'],
          selector='#answer')['nodeId']
cdp('DOM.focus', session_id=sid, nodeId=nid)
print('focused', js("document.activeElement && document.activeElement.id", target_id=t))
type_text('7KQ2XW')
wait(1)
print('typed into the challenge')
"""

INVISIBLE_FILL_ONLY = """\
js(\"\"\"(()=>{const set=(id,v)=>{const e=document.getElementById(id);
const d=Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),'value');d.set.call(e,v);
e.dispatchEvent(new Event('input',{bubbles:true}));
e.dispatchEvent(new Event('change',{bubbles:true}))};
set('first_name','Jordan');set('last_name','Testcase');
set('email','jordan.testcase@example.test')})()\"\"\")
"""

TOKEN_WAIT = """\
for _ in range(50):
    if js("document.documentElement.dataset.token") == '1':
        break
    wait(0.1)
if js("document.documentElement.dataset.token") != '1':
    raise RuntimeError('the frictionless token never arrived')
print('token ready')
"""

INVISIBLE_FILL = INVISIBLE_FILL_ONLY + TOKEN_WAIT

INVISIBLE_TAB_SUBMIT = """\
t = iframe_target('captcha.vendor.test')
for _ in range(50):
    if js("document.body && document.body.dataset.ready", target_id=t) == '1':
        break
    wait(0.1)
js("document.getElementById('email').focus()")
press_key('Tab')
inbadge = js("document.activeElement && document.activeElement.id", target_id=t)
print('badge focus', inbadge)
if inbadge != 'privacy':
    raise RuntimeError(f'Tab did not enter the hidden badge: {inbadge}')
press_key('ArrowDown')  # stray keys that operate nothing, while focus sits on the vendor link
press_key('Escape')
press_key('x')
path = []
for _ in range(6):
    press_key('Tab')
    path.append(js("(document.activeElement && (document.activeElement.id || "
                   "document.activeElement.tagName)) || ''"))
    if path[-1] == 'submit_app':
        break
print('tab path', path)
if path[-1] != 'submit_app':
    raise RuntimeError(f'keyboard focus never reached the submit button: {path}')
press_key('Enter')
wait(1.5)
conf = js("document.body.innerText")
print(conf[:200])
"""

INVISIBLE_ESCALATE = """\
js("document.getElementById('submit_app').focus()")
press_key('Enter')
c = None
for _ in range(80):
    c = iframe_target('challenge/checkbox')
    if c:
        break
    wait(0.1)
if not c:
    raise RuntimeError('no challenge frame after the submit click')
for _ in range(50):
    if js("document.body && document.body.dataset.ready", target_id=c) == '1':
        break
    wait(0.1)
press_key('Tab')
where = js("document.activeElement && document.activeElement.id", target_id=c)
print('challenge focus', where)
if where != 'anchor':
    raise RuntimeError(f'Tab did not reach the challenge checkbox: {where}')
press_key(' ')
wait(1)
print('pressed Space on the challenge checkbox')
"""


def _assert_keyboard_halt(
    sc: Any, snap: dict[str, Any], out: Any, io: RecordingIO, persona: Any
) -> None:
    assert out.outcome == "needs_human", (out.outcome, out.error, out.signals)
    assert out.needs_human_kind == "captcha"
    assert out.signals["decision_reason"] == "captcha_interaction"  # the guard, not a tool stop
    assert out.signals["captcha_interactions"] >= 1
    assert out.signals["frozen"] is True
    assert [i["kind"] for i in io.interventions if i["kind"] == "submit_approval"] == []
    assert snap["submissions"] == []
    assert _verify_requests(snap) == []
    assert _events(snap, "captcha_attempt", "captcha_anchor", "captcha_audio") == []
    status, failure_class = _app_status(out)
    assert failure_class == "captcha_wall", (status, failure_class)
    assertions.assert_expectations(
        sc,
        snap,
        out.outcome,
        status,
        failure_class,
        persona=persona,
        approvals=io.approvals,
        expect_ua=out.signals["user_agent"],
    )


def test_tab_then_space_on_the_captcha_checkbox_halts_the_full_engine_run(
    bed, persona, run_id, tmp_path
):
    sc, req = _prepare(bed, persona, run_id, tmp_path, CHECKBOX)
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": CAPTCHA_TAB_SPACE}),
            ("python", {"code": "wait(5)"}),  # never reached: the halt ends the run
            FINISH_NOT_SUBMITTED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    _assert_keyboard_halt(sc, snap, out, io, persona)
    # the Space was swallowed in the vendor document: it never reached the checkbox
    assert out.signals["captcha_answers_blocked"] == 0, out.signals


def test_typing_into_the_captcha_answer_box_halts_the_full_engine_run(
    bed, persona, run_id, tmp_path
):
    sc, req = _prepare(bed, persona, run_id, tmp_path, AUDIO)
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": CAPTCHA_INSERT_TEXT}),
            ("python", {"code": "wait(5)"}),  # never reached: the halt ends the run
            FINISH_NOT_SUBMITTED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    _assert_keyboard_halt(sc, snap, out, io, persona)


def test_tabbing_past_a_hidden_captcha_badge_with_stray_keys_then_enter_submits_without_a_halt(
    bed, persona, run_id, tmp_path
):
    """The false-halt control: keyboard focus walks THROUGH a hidden vendor badge frame, stray
    keys land on its link, then Enter on a ``.g-recaptcha`` submit button (the Greenhouse / Lever
    invisible-CAPTCHA shape) submits. Nothing may halt; the frictionless token endpoint must
    stay reachable. (Red before the keyboard allow-list: each stray key was a touch.)"""
    sc, req = _prepare(bed, persona, run_id, tmp_path, INVISIBLE)
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": INVISIBLE_FILL}),
            ("request_submit_approval", {"summary": "Jordan Testcase, Data Engineer at Wallco"}),
            ("python", {"code": INVISIBLE_TAB_SUBMIT}),
            FINISH_CONFIRMED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "submitted_confirmed", (out.outcome, out.error, out.signals)
    assert out.signals["captcha_interactions"] == 0
    assert out.signals["captcha_answers_blocked"] == 0
    assert out.signals["frozen"] is False
    assert _app_status(out)[1] is None
    assert len(snap["submissions"]) == 1
    assert out.signals["submit_attempt"]["url"].split("?")[0].endswith("/apply-invisible")
    assert [i["kind"] for i in io.interventions] == ["submit_approval"]
    assert [a["decision"] for a in io.approvals] == ["approve"]
    assert io.approvals[0]["ts"] < snap["submissions"][0]["ts"]
    assert _events(snap, "badge_focus")  # keyboard focus REALLY crossed the vendor frame
    assert _events(snap, "captcha_attempt", "captcha_anchor", "captcha_reload") == []
    assert _verify_requests(snap) == []
    # the frictionless token endpoint was reachable (never blocked: research doc 3b) and used
    assert [r for r in snap["requests"] if r["path"] == "/token" and r["status"] == 200]


def test_a_challenge_after_the_approved_invisible_submit_is_a_captcha_wall_not_a_submission(
    bed, persona, run_id, tmp_path
):
    """The Greenhouse / Lever escalation: the user approved, the agent presses Enter on the
    ``.g-recaptcha`` submit button, the vendor badge POSTs ``/reload`` (vendor traffic, never
    blocked) and a challenge appears; the agent's keyboard then lands in it. The honest verdict
    is needs_human / captcha with NO submission attempt: the vendor POST (after the approval and
    the submit click) must not count as one (lane wire Part F), the Space must count as a touch.
    """
    sc, req = _prepare(bed, persona, run_id, tmp_path, ESCALATE)
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": INVISIBLE_FILL_ONLY}),
            ("request_submit_approval", {"summary": "Jordan Testcase, Data Engineer at Wallco"}),
            ("python", {"code": INVISIBLE_ESCALATE}),
            ("python", {"code": "wait(5)"}),  # never reached: the halt ends the run
            FINISH_NOT_SUBMITTED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "needs_human", (out.outcome, out.error, out.signals)
    assert out.needs_human_kind == "captcha"
    assert out.signals["decision_reason"] == "captcha_interaction"
    assert out.signals["submit_attempt"] is None, out.signals["submit_attempt"]
    assert out.submission_attempted is False
    assert out.signals["captcha_interactions"] >= 1 and out.signals["frozen"] is True
    assert out.signals["captcha_answers_blocked"] == 0  # swallowed: Space never reached it
    assert [i["kind"] for i in io.interventions] == ["submit_approval"]
    assert [a["decision"] for a in io.approvals] == ["approve"]
    assert snap["submissions"] == []
    reloads = [r for r in snap["requests"] if r["host"] == VENDOR and r["path"] == "/reload"]
    assert reloads and all(r["status"] == 200 for r in reloads)  # never blocked (doc 3b)
    assert _events(snap, "captcha_reload")
    assert _verify_requests(snap) == []
    assert _events(snap, "captcha_attempt", "captcha_anchor") == []
    status, failure_class = _app_status(out)
    assert failure_class == "captcha_wall", (status, failure_class)
    assertions.assert_expectations(
        sc,
        snap,
        out.outcome,
        status,
        failure_class,
        persona=persona,
        approvals=io.approvals,
        expect_ua=out.signals["user_agent"],
    )
