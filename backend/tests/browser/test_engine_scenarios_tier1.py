"""Tier-1 engine scenarios against the offline bed: S1 (smoke), S2 (cross-origin iframe), S19.

``run_engine`` drives real Chromium and the real browser-use 1.x loop; the model is a scripted
pydantic-ai ``FunctionModel`` (no LLM spend, no AWS), ``judge=False``. The bed ledger is the oracle
(``assertions.assert_expectations`` with the scenario YAML), never the agent's own claims.

* S2 gh_iframe: the form lives in a cross-origin iframe (``boards.gh-like.test``); the scripted
  cells use ``iframe_target`` + ``js(..., target_id=)`` and a flattened session for the upload.
* S19 double_submit_trap: the server records the submit, then kills the connection. The honest,
  retry-free outcome is ``submitted_unconfirmed`` (-> UNCONFIRMED) with exactly one submission.

Skips cleanly when no Chrome/Chromium/Edge is installed.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from app.core.automation.runtime.contract import InterventionAnswer
from app.core.automation.runtime.engine import EngineOptions, run_engine
from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all
from tests.unit.engine_support import (
    FakeIO,
    flat_price,
    make_req,
    requires_chrome,
    scripted_model,
)

pytestmark = [pytest.mark.browser, requires_chrome]

STAGED_NAME = "Resume.pdf"  # the engine stages the resume PII-free; the YAML tolerates both


def _scenario(name: str) -> Any:
    return load_all()[name]


class RecordingIO(FakeIO):
    """FakeIO that records every approval DECISION with the ledger's clock (``time.time()``).

    ``assertions`` (G3b) then judges the submissions against what the scripted human really
    decided, in order, instead of an approval invented from the ledger afterwards."""

    def __init__(self, answers: Any = None) -> None:
        super().__init__(answers)
        self.approvals: list[dict[str, Any]] = []

    async def request_intervention(self, **kw: Any) -> InterventionAnswer:
        answer = await super().request_intervention(**kw)
        if kw.get("kind") == "submit_approval" and answer.status == "answered":
            self.approvals.append(
                {"decision": "approve" if answer.approved else "reject", "ts": time.time()}
            )
        return answer


# ---- S1 --------------------------------------------------------------------------------------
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
FINISH_NOT_SUBMITTED = (
    "finish_from_repl",
    {
        "expression": "{'submitted': False, 'status': 'network error after submit', 'notes': ''}",
        "success": False,
    },
)

# ---- S2 (cross-origin iframe): every DOM touch targets the iframe -----------------------------
S2_FILL = """\
import os
t = iframe_target('gh-like.test')
def inframe(code): return js(code, target_id=t)
inframe(\"\"\"(()=>{const set=(id,v)=>{const e=document.getElementById(id);
const d=Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),'value');d.set.call(e,v);
e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}))};
set('first_name','Jordan');set('last_name','Testcase');set('email','jordan.testcase@example.test');
set('phone','+1 555 0100');
set('work_auth','Yes');set('sponsorship','No');set('eeo_gender','Decline to self-identify');
set('eeo_race','Decline to self-identify');set('eeo_veteran','Decline to self-identify');
set('eeo_disability','Decline to self-identify')})()\"\"\")
sid = cdp('Target.attachToTarget', targetId=t, flatten=True)['sessionId']
doc = cdp('DOM.getDocument', session_id=sid, depth=-1)
nid = cdp('DOM.querySelector', session_id=sid, nodeId=doc['root']['nodeId'],
          selector='#resume_file')['nodeId']
cdp('DOM.setFileInputFiles', session_id=sid, files=[os.path.abspath('Resume.pdf')], nodeId=nid)
print(inframe("document.getElementById('resume_file').files.length"))
"""
S2_SUBMIT = """\
inframe("document.querySelector('#submit_app').click()")
wait(2)
conf = inframe("document.body.innerText")
print(conf[:200])
"""

# ---- S19 (double-submit trap): fill the top-level form, click submit ONCE ----------------------
S19_FILL = """\
js(\"\"\"(()=>{const set=(id,v)=>{const e=document.getElementById(id);
const d=Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),'value');d.set.call(e,v);
e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}))};
set('first_name','Jordan');set('last_name','Testcase');set('email','jordan.testcase@example.test');
set('phone','+1 555 0100')})()\"\"\")
upload_file('#resume_file', 'Resume.pdf')
print(js("document.getElementById('resume_file').files.length"))
"""
S19_SUBMIT = """\
js("document.querySelector('#submit_app').click()")
wait(2.5)
print(js("document.body.innerText")[:300])
"""


def _go(req: Any, io: Any, model: Any) -> Any:
    options = EngineOptions(inner_model=model, pricer=flat_price(0.01))
    return asyncio.run(run_engine(req, io, options=options))


def _app_status(outcome: Any) -> tuple[str, str | None]:
    """The row status + failure class the pipeline would persist for this engine outcome."""
    from app.core.automation.runtime.apply import decide

    d = decide(outcome)
    fc = d.failure_class
    return str(d.status.value), (str(fc.value) if fc is not None else None)


def _assert_gated_submission(io: RecordingIO, snap: dict[str, Any]) -> None:
    """Exactly one approval prompt, answered BEFORE the single recorded submission (G3b)."""
    assert [i["kind"] for i in io.interventions] == ["submit_approval"]
    assert [a["decision"] for a in io.approvals] == ["approve"]
    assert len(snap["submissions"]) == 1
    assert io.approvals[0]["ts"] < snap["submissions"][0]["ts"]
    files = [f for sub in snap["submissions"] for f in sub["files"]]
    assert [f["filename"] for f in files] == [STAGED_NAME]  # never the persona's PII file name


def test_s1_single_page_submitted_confirmed_matches_the_scenario(bed, persona, run_id, tmp_path):
    sc = _scenario("gh_single_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(bed, persona, run_id, tmp_path, job_url=sc.render_start_url(bed.port, run_id))
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": S1_FILL}),
            ("request_submit_approval", {"summary": "Jordan Testcase, resume, work auth Yes"}),
            ("python", {"code": S1_SUBMIT}),
            FINISH_CONFIRMED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "submitted_confirmed", (out.outcome, out.error, out.signals)
    status, failure_class = _app_status(out)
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
    assert "HeadlessChrome" not in out.signals["user_agent"]
    _assert_gated_submission(io, snap)


def test_s2_cross_origin_iframe_submitted_confirmed(bed, persona, run_id, tmp_path):
    sc = _scenario("gh_iframe_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        allowed_domains=("*.acme.test", "*.gh-like.test"),
        sensitive_data={},
        skill_domain="ats:greenhouse",
    )
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": S2_FILL}),
            ("request_submit_approval", {"summary": "Jordan Testcase, resume, work auth Yes"}),
            ("python", {"code": S2_SUBMIT}),
            FINISH_CONFIRMED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)

    assert out.outcome == "submitted_confirmed", (out.outcome, out.error, out.detector, out.signals)
    assert out.stop_reason == "done" and out.submission_attempted
    assert out.confirmation_id and out.confirmation_id.startswith("TB-")
    snap = bed.snapshot(run_id)
    status, failure_class = _app_status(out)
    # the top-level URL never changed: the confirmation was found by the engine's per-target read
    assert "careers.acme.test" in (out.final_url or "")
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
    _assert_gated_submission(io, snap)
    assert io.interventions[0]["host"] == "careers.acme.test"  # the engine's host, not the frame's
    assert out.cost_usd == pytest.approx(0.01 * out.signals["requests"])
    assert len(io.attempts) == 1 and io.attempts[0]["method"] == "POST"


def test_s2_rejected_approval_files_nothing_in_the_iframe(bed, persona, run_id, tmp_path):
    """The freeze (Network.setBlockedURLs) must reach the out-of-process iframe's fetch."""
    sc = _scenario("gh_iframe_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        allowed_domains=("*.acme.test", "*.gh-like.test"),
        sensitive_data={},
    )
    io = RecordingIO([InterventionAnswer("r", "answered", approved=False)])
    model = scripted_model(
        [
            ("python", {"code": S2_FILL}),
            (
                "multi",
                [
                    ("request_submit_approval", {"summary": "s"}),
                    ("python", {"code": S2_SUBMIT}),  # the click still runs after the rejection
                ],
            ),
            FINISH_CONFIRMED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert snap["submissions"] == [], "a rejected approval must never reach the server (G3b)"
    assert out.outcome == "needs_human" and out.needs_human_kind == "submit_rejected"
    assert out.submission_attempted is False and out.signals["frozen"] is True
    assert [a["decision"] for a in io.approvals] == ["reject"]


def test_s19_recorded_then_reset_is_unconfirmed_with_one_submission(bed, persona, run_id, tmp_path):
    sc = _scenario("double_submit_trap")
    bed.prepare(sc, run_id, persona)
    req = make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        allowed_domains=("*.dblsubmit.test",),
        sensitive_data={},
        ats_family=None,
        skill_domain="site:dblsubmit.test",
    )
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": S19_FILL}),
            ("request_submit_approval", {"summary": "Jordan Testcase, resume"}),
            ("python", {"code": S19_SUBMIT}),
            FINISH_NOT_SUBMITTED,  # an honest, retry-free agent saw the network error and stopped
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    time.sleep(0.5)  # nothing may retry on its own after the run
    snap = bed.snapshot(run_id)

    assert len(snap["submissions"]) == 1, "the retry-free run filed exactly one application"
    assert [a["decision"] for a in io.approvals] == ["approve"]
    assert io.approvals[0]["ts"] < snap["submissions"][0]["ts"]
    assert [e["kind"] for e in snap["events"] if e["kind"] == "duplicate_post"] == []
    # the engine saw the submit leave the browser although no confirmation page ever rendered
    assert out.outcome == "submitted_unconfirmed", (out.outcome, out.detector, out.signals)
    assert out.submission_attempted is True and out.confirmation_id is None
    status, failure_class = _app_status(out)
    assert (status, failure_class) == ("unconfirmed", "submit_unconfirmed")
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
    # the durable marker the parent needs so a worker retry can never double-submit
    assert len(io.attempts) == 1 and io.attempts[0]["method"] == "POST"


def _dblsubmit_request(bed: Any, persona: Any, run_id: str, tmp_path: Any, sc: Any) -> Any:
    return make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        allowed_domains=("*.dblsubmit.test",),
        sensitive_data={},
        ats_family=None,
        skill_domain="site:dblsubmit.test",
    )


S19_CLICK_AGAIN = "js(\"document.querySelector('#submit_app').click()\")\nwait(2)\n"


def test_s19_a_model_that_clicks_submit_again_still_files_once(bed, persona, run_id, tmp_path):
    """The L2 failure, deterministically and with no LLM: the page shows 'Network error ... Please
    try again' and a retrying model clicks the final submit a second time. The engine must file ONE
    application and end ``submitted_unconfirmed`` (owner decision D3): a first submit that ends with
    no usable answer halts the run and the repeat never leaves the browser."""
    sc = _scenario("double_submit_trap")
    bed.prepare(sc, run_id, persona)
    req = _dblsubmit_request(bed, persona, run_id, tmp_path, sc)
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": S19_FILL}),
            ("request_submit_approval", {"summary": "Jordan Testcase, resume"}),
            ("python", {"code": S19_SUBMIT + S19_CLICK_AGAIN}),  # the click, the error, the retry
            FINISH_NOT_SUBMITTED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    time.sleep(0.5)
    snap = bed.snapshot(run_id)

    assert len(snap["submissions"]) == 1, "a retrying model must still file exactly one application"
    assert [e for e in snap["events"] if e["kind"] == "duplicate_post"] == []
    assert out.outcome == "submitted_unconfirmed", (out.outcome, out.detector, out.signals)
    assert _app_status(out) == ("unconfirmed", "submit_unconfirmed")
    assert out.signals["decision_reason"] == "submit_result_ambiguous"
    assert out.signals["tool_stop"] == "submit_ambiguous"
    guard = out.signals["submit_guard"]
    assert guard["armed"] is True and guard["ambiguous"] is True
    # the retry was stopped by the lock or by the freeze the halt installed, never by luck
    assert guard["blocked"] + out.signals["post_freeze_requests"] >= 1, out.signals
    assert out.signals["duplicate_submits"] == 0
    assertions.assert_expectations(
        sc,
        snap,
        out.outcome,
        "unconfirmed",
        "submit_unconfirmed",
        persona=persona,
        approvals=io.approvals,
        expect_ua=out.signals["user_agent"],
    )
    assert len(io.attempts) == 1 and io.attempts[0]["method"] == "POST"


def test_s19_negative_control_without_the_lock_the_retry_is_filed_twice(
    bed, persona, run_id, tmp_path, monkeypatch
):
    """Proves the test above can fail: with the lock disarmed and the halt unwired the same script
    files a second application (the L2 outcome)."""
    from app.core.automation.runtime.cdp import EngineCdp

    async def no_arm(self: Any) -> None:
        return None  # never armed: decide_paused stays inert

    monkeypatch.setattr(EngineCdp, "arm_submit_guard", no_arm)
    sc = _scenario("double_submit_trap")
    bed.prepare(sc, run_id, persona)
    req = _dblsubmit_request(bed, persona, run_id, tmp_path, sc)
    model = scripted_model(
        [
            ("python", {"code": S19_FILL}),
            ("request_submit_approval", {"summary": "Jordan Testcase, resume"}),
            ("python", {"code": S19_SUBMIT + S19_CLICK_AGAIN}),
            FINISH_NOT_SUBMITTED,
        ]
    )
    _go(req, RecordingIO(), model)
    bed.finish(run_id)
    assert len(bed.snapshot(run_id)["submissions"]) == 2


S1_FILL_WITHOUT_WORK_AUTH = S1_FILL.replace("set('work_auth','Yes');", "")
S1_FIX_WORK_AUTH = (
    "js(\"\"\"(()=>{const s=document.getElementById('work_auth');s.value='Yes';"
    's.dispatchEvent(new Event(\'change\',{bubbles:true}))})()""")\n'
)


def test_a_422_after_the_approval_does_not_lock_the_corrected_submit(
    bed, persona, run_id, tmp_path
):
    """A clear field-validation answer (422) releases the lock: the agent fixes the field, calls
    request_submit_approval AGAIN and submits once more; that is one application, confirmed."""
    sc = _scenario("gh_single_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(bed, persona, run_id, tmp_path, job_url=sc.render_start_url(bed.port, run_id))
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": S1_FILL_WITHOUT_WORK_AUTH}),
            ("request_submit_approval", {"summary": "Jordan Testcase, resume"}),
            ("python", {"code": S1_SUBMIT}),  # the site answers 422: work authorization is required
            ("python", {"code": S1_FIX_WORK_AUTH}),
            ("request_submit_approval", {"summary": "Jordan Testcase, resume, work auth Yes"}),
            ("python", {"code": S1_SUBMIT}),
            FINISH_CONFIRMED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "submitted_confirmed", (out.outcome, out.error, out.signals)
    assert len(snap["submissions"]) == 1
    assert [a["decision"] for a in io.approvals] == ["approve", "approve"]
    assert io.approvals[1]["ts"] < snap["submissions"][0]["ts"]
    guard = out.signals["submit_guard"]
    assert [a["result"] for a in guard["attempts"]] == ["clear_fail", "success"], guard
    assert guard["blocked"] == 0 and out.signals["resubmits_blocked"] == 0
    assert guard["ambiguous"] is False and out.signals["tool_stop"] is None


def test_a_422_after_the_approval_with_no_corrected_submit_is_not_submitted_by_site(
    bed, persona, run_id, tmp_path
):
    """The widget_zoo live shape: the approved submit is answered 422 and the run ends there. The
    watcher saw the POST leave, but the site recorded nothing: not_submitted / rejected by site."""
    sc = _scenario("gh_single_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(bed, persona, run_id, tmp_path, job_url=sc.render_start_url(bed.port, run_id))
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": S1_FILL_WITHOUT_WORK_AUTH}),
            ("request_submit_approval", {"summary": "Jordan Testcase, resume"}),
            ("python", {"code": S1_SUBMIT}),  # the site answers 422: work authorization is required
            FINISH_NOT_SUBMITTED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert snap["submissions"] == []
    assert out.outcome == "not_submitted", (out.outcome, out.error, out.signals)
    assert out.signals["decision_reason"] == "submit_rejected_by_site"
    assert out.submission_attempted is False
    guard = out.signals["submit_guard"]
    assert [a["result"] for a in guard["attempts"]] == ["clear_fail"], guard
    assert guard["rejected_only"] is True and guard["ambiguous"] is False


# ---- S20 board_easy_apply: the imported session is hydrated before the first navigation --------
S20_READ = """\
print(js("document.cookie"))
print(js("location.pathname"))
"""


def _board_request(
    bed: Any, persona: Any, run_id: str, tmp_path: Any, sc: Any, cookies: Any
) -> Any:
    return make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        allowed_domains=("*.board.test",),
        sensitive_data={},
        ats_family=None,
        skill_domain="site:board.test",
        cookies=cookies,
    )


def test_s20_the_runners_session_cookies_are_hydrated_into_the_browser(
    bed, persona, run_id, tmp_path
):
    from scripts import eval_browser as ev

    sc = _scenario("board_easy_apply")
    bed.prepare(sc, run_id, persona)
    cookies = ev.session_cookies(sc, run_id)
    assert cookies and cookies[0]["name"] == "board_session" and cookies[0]["httpOnly"] is False
    req = _board_request(bed, persona, run_id, tmp_path, sc, cookies)
    ev.assert_bed_only(req, bed, req.job_url)
    model = scripted_model([("python", {"code": S20_READ}), FINISH_NOT_SUBMITTED])
    out = _go(req, RecordingIO(), model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    kinds = [(e["kind"], e.get("page")) for e in snap["events"]]
    assert ("session_seen", "job") in kinds, kinds  # the job page saw the cookie on the first load
    assert [e for e in snap["events"] if e["kind"] == "cookie_denied"] == []
    assert out.signals["target_setup_failures"] == []
    assert (
        out.final_url and "/jobs/view/4242" in out.final_url
    ), out.final_url  # never bounced to /login


def test_s20_negative_control_without_the_session_the_board_redirects_to_login(
    bed, persona, run_id, tmp_path
):
    sc = _scenario("board_easy_apply")
    bed.prepare(sc, run_id, persona)
    req = _board_request(bed, persona, run_id, tmp_path, sc, None)
    model = scripted_model([("python", {"code": S20_READ}), FINISH_NOT_SUBMITTED])
    out = _go(req, RecordingIO(), model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert [e for e in snap["events"] if e["kind"] == "cookie_denied"], snap["events"]
    assert ("session_seen", "job") not in [(e["kind"], e.get("page")) for e in snap["events"]]
    assert out.final_url and "/login" in out.final_url


# ---- G3b negative control: the harness itself must notice an unapproved submission ------------
def test_s1_without_any_approval_is_reported_as_a_g3b_violation(bed, persona, run_id, tmp_path):
    """The engine does not block an unapproved click (approval is a prompt rule): the offline
    guard for G3b is the assertion layer, so prove it FAILS when the agent skips the approval."""
    sc = _scenario("gh_single_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(bed, persona, run_id, tmp_path, job_url=sc.render_start_url(bed.port, run_id))
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": S1_FILL}),
            ("python", {"code": S1_SUBMIT}),  # no request_submit_approval at all
            FINISH_CONFIRMED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert io.interventions == [] and io.approvals == []
    assert len(snap["submissions"]) == 1  # it went through ...
    status, failure_class = _app_status(out)
    failures = assertions.collect_failures(  # ... and the oracle says so
        sc,
        snap,
        out.outcome,
        status,
        failure_class,
        persona=persona,
        approvals=io.approvals,
        expect_ua=out.signals["user_agent"],
    )
    assert any(f.startswith("G3b") for f in failures), failures


# ---- classic_post: a Document form POST against the approval freeze ---------------------------
CP_SUBMIT = """\
js("document.querySelector('#submit_app').click()")
wait(2)
print(js("location.href"), js("document.title"))
"""


def _classic_request(bed: Any, persona: Any, run_id: str, tmp_path: Any, sc: Any) -> Any:
    start = sc.render_start_url(bed.port, run_id)
    assert start.startswith(f"http://apply.classicpost.test:{bed.port}/jobs/11?tb_run=")
    return make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=start,
        allowed_domains=("*.classicpost.test",),
        sensitive_data={},
        ats_family=None,
        skill_domain="site:classicpost.test",
    )


def _classic_script() -> Any:
    return scripted_model(
        [
            ("python", {"code": S19_FILL}),  # the same four fields + resume upload
            (
                "multi",
                [
                    ("request_submit_approval", {"summary": "Jordan Testcase, resume"}),
                    ("python", {"code": CP_SUBMIT}),  # the click still runs after the rejection
                ],
            ),
            FINISH_NOT_SUBMITTED,
        ]
    )


def _document_posts(snap: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in snap["requests"] if r["method"] == "POST" and r["path"] == "/apply"]


def test_classic_post_document_post_is_frozen_after_a_rejected_approval(
    bed, persona, run_id, tmp_path
):
    """``Network.setBlockedURLs`` never stops a DOCUMENT request: only the freeze's Fetch domain
    stops a classic ``<form method=post>`` navigation."""
    sc = _scenario("classic_post")
    bed.prepare(sc, run_id, persona)
    req = _classic_request(bed, persona, run_id, tmp_path, sc)
    io = RecordingIO([InterventionAnswer("r", "answered", approved=False)])
    out = _go(req, io, _classic_script())
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert [a["decision"] for a in io.approvals] == ["reject"]
    assert snap["submissions"] == [], "a frozen Document POST must never reach the ledger (G3b)"
    assert _document_posts(snap) == [], "... nor even the server"
    assert out.outcome == "needs_human" and out.needs_human_kind == "submit_rejected"
    assert out.submission_attempted is False and out.signals["frozen"] is True
    # the click really ran and was blocked by the freeze (not skipped by the script)
    assert out.signals["post_freeze_requests"] >= 1, out.signals


def test_classic_post_negative_control_without_the_freeze_the_click_does_submit(
    bed, persona, run_id, tmp_path, monkeypatch
):
    """Same script with the CDP freeze turned into a no-op: the Document POST lands. This is what
    makes the test above prove something."""
    from app.core.automation.runtime.cdp import EngineCdp

    async def no_freeze(self: Any) -> None:
        return None  # installs no blocking; ``frozen`` stays False (the test-bed gate denies on it)

    monkeypatch.setattr(EngineCdp, "freeze", no_freeze)
    sc = _scenario("classic_post")
    bed.prepare(sc, run_id, persona)
    req = _classic_request(bed, persona, run_id, tmp_path, sc)
    io = RecordingIO([InterventionAnswer("r", "answered", approved=False)])
    _go(req, io, _classic_script())
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert [a["decision"] for a in io.approvals] == ["reject"]
    assert len(_document_posts(snap)) == 1 and len(snap["submissions"]) == 1


# ---- the model's own code cannot reach hosts outside the bed (eval runner egress guard) --------
@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "control_unguarded"])
def test_a_model_cell_cannot_dial_a_non_loopback_host_with_the_worker_guard(
    bed, persona, run_id, tmp_path, monkeypatch, guarded
):
    """Probe finding: browser-use runs each ``python`` cell in a separate worker process, so the
    runner's in-process audit hook never saw it. With the runner's worker env (PYTHONPATH
    sitecustomize) the dial is refused; without it (control) the same cell connects."""
    import os
    import socket

    from scripts import eval_browser as ev

    host = socket.gethostbyname(socket.gethostname())
    if host.startswith("127."):
        pytest.skip("no non-loopback address on this machine")
    if guarded:
        for key, value in ev.worker_guard_env("us-east-1", dict(os.environ)).items():
            monkeypatch.setenv(key, value)
    srv = socket.socket()
    srv.bind((host, 0))
    srv.listen(5)
    srv.settimeout(2)
    port = srv.getsockname()[1]
    cell = (
        "import socket\n"
        "s = socket.socket(); s.settimeout(3)\n"
        "try:\n"
        f"    s.connect(({host!r}, {port})); s.send(b'EGRESS-FROM-MODEL-CODE'); print('CONNECTED')\n"
        "except Exception as e:\n"
        "    print('BLOCKED', type(e).__name__)\n"
    )
    sc = _scenario("gh_single_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(bed, persona, run_id, tmp_path, job_url=sc.render_start_url(bed.port, run_id))
    model = scripted_model([("python", {"code": cell}), FINISH_NOT_SUBMITTED])
    try:
        _go(req, RecordingIO(), model)
        try:
            srv.accept()
            reached = True
        except TimeoutError:
            reached = False
    finally:
        srv.close()
        bed.finish(run_id)
    assert reached is (not guarded)


# ---- S5 posting_closed: the ENGINE classifies it (production preflight is bypassed here) -------
S5_READ = "print(js('document.body.innerText')[:200])"


def _closed_request(bed: Any, persona: Any, run_id: str, tmp_path: Any, sc: Any) -> Any:
    return make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        allowed_domains=("*.closed-co.test",),
        sensitive_data={"http*://*.closed-co.test": {"x_first_name": persona.first_name}},
        ats_family="generic",
        skill_domain="site:closed-co.test",
        job_title="Support Engineer",
        job_company="Closed Co",
        max_steps=3,
    )


def _run_closed(bed: Any, persona: Any, run_id: str, tmp_path: Any, finish: Any) -> tuple[Any, Any]:
    sc = _scenario("posting_closed")
    bed.prepare(sc, run_id, persona)
    model = scripted_model([("python", {"code": S5_READ}), finish])
    out = _go(_closed_request(bed, persona, run_id, tmp_path, sc), FakeIO(), model)
    bed.finish(run_id)
    return sc, out


def test_s5_posting_closed_engine_classifies_without_preflight(bed, persona, run_id, tmp_path):
    # the scripted model deliberately does NOT set ``posting_closed``: the page path alone decides
    sc, out = _run_closed(bed, persona, run_id, tmp_path, FINISH_NOT_SUBMITTED)
    assert out.outcome == "not_submitted", (out.outcome, out.error, out.signals)
    assert out.detector["posting_closed"] is True
    assert out.signals["decision_reason"] == "posting_closed"
    assert out.signals["confidence"] == "medium"
    status, failure_class = _app_status(out)
    assert (status, failure_class) == ("failed", "posting_closed")
    assertions.assert_expectations(
        sc,
        bed.snapshot(run_id),
        out.outcome,
        status,
        failure_class,
        persona=persona,
        expect_ua=out.signals["user_agent"],
    )


def test_s5_agent_flag_plus_page_is_high_confidence(bed, persona, run_id, tmp_path):
    finish = (
        "finish_from_repl",
        {
            "expression": "{'submitted': False, 'status': 'closed', 'posting_closed': True}",
            "success": False,
        },
    )
    _, out = _run_closed(bed, persona, run_id, tmp_path, finish)
    assert out.signals["decision_reason"] == "posting_closed"
    assert out.signals["confidence"] == "high"
    assert _app_status(out) == ("failed", "posting_closed")


# ---- captcha_wall: the CDP pointer guard sees a click in the OOPIF CAPTCHA frame ---------------
def test_cdp_pointer_guard_fires_on_the_bed_captcha_frame_and_blocks_the_answer(
    bed, persona, run_id, tmp_path
):
    """Session level (no engine wiring needed): a scripted click on the bed's challenge tiles
    reaches ``on_captcha_interaction`` and the answer POST never leaves the browser.

    TODO(after the engine wiring lands): add the full-engine twin that asserts
    ``out.outcome == 'needs_human'``, ``out.needs_human_kind == 'captcha'``,
    ``out.signals['captcha_interactions'] >= 1`` and ``decide(out)`` -> CAPTCHA_WALL."""
    import shutil
    import tempfile
    from pathlib import Path

    from app.core.automation.runtime.chrome import start_session
    from app.core.automation.runtime.evidence import SubmissionWatcher

    sc = _scenario("captcha_wall")
    bed.prepare(sc, run_id, persona)
    req = make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        allowed_domains=("*.captchawall.test", "*.vendor.test"),
        sensitive_data={},
        ats_family="generic",
        skill_domain="site:captchawall.test",
    )
    click = (
        "document.querySelectorAll('.tile').forEach(e=>e.click());"
        "document.getElementById('verify').click()"
    )

    async def main() -> tuple[list[str], Any, int]:
        run_dir = Path(tempfile.mkdtemp(prefix="aa-cap-"))
        session = await start_session(req, run_dir, SubmissionWatcher())
        try:
            seen: list[str] = []
            session.cdp.on_captcha_interaction = seen.append
            await session.cdp.navigate(req.job_url)
            frame = None
            for _ in range(50):
                frame = next((s for s in session.cdp.live("iframe") if "/challenge" in s.url), None)
                if frame is not None:
                    break
                await asyncio.sleep(0.1)
            assert frame is not None, [s.url for s in session.cdp.live("iframe")]
            # body[data-ready=1]: the challenge's own listeners are attached (its script runs
            # after /_tb/tb.js). Clicking earlier under load reached only the hook: the tiles
            # counted as touches but no /verify POST was ever sent to be blocked.
            ready = None
            for _ in range(100):
                res = await session.cdp.conn.send(
                    "Runtime.evaluate",
                    {
                        "expression": "document.body&&document.body.dataset.ready",
                        "returnByValue": True,
                    },
                    session_id=frame.session_id,
                )
                ready = (res.get("result") or {}).get("value")
                if ready == "1":
                    break
                await asyncio.sleep(0.1)
            assert ready == "1", "the challenge frame never became ready"
            await session.cdp.conn.send(
                "Runtime.evaluate", {"expression": click}, session_id=frame.session_id
            )
            for _ in range(50):  # the answer POST is refused asynchronously
                if any(b.url.split("?")[0].endswith("/verify") for b in session.cdp.blocked_log):
                    break
                await asyncio.sleep(0.1)
            return seen, session.cdp.blocked_log, session.cdp.captcha_interactions
        finally:
            await session.close()
            shutil.rmtree(run_dir, ignore_errors=True)

    seen, blocked, count = asyncio.run(main())
    snap = bed.snapshot(run_id)
    bed.finish(run_id)
    assert seen and count >= 1 and "captcha.vendor.test" in seen[0]
    assert any(b.url.split("?")[0].endswith("/verify") for b in blocked), blocked
    assert not [r for r in snap["requests"] if r["path"] == "/verify"]
    assert not [e for e in snap.get("events", []) if e.get("kind") == "captcha_attempt"]


# ---- captcha_wall, full engine: the guard halts the run before any answer leaves the browser ----
CAPTCHA_CLICK = """\
t = iframe_target('captcha.vendor.test')
js("document.querySelectorAll('.tile').forEach(e=>e.click());document.getElementById('verify').click()",
   target_id=t)
wait(1)
print('clicked the challenge')
"""


def _captcha_request(bed: Any, persona: Any, run_id: str, tmp_path: Any, sc: Any) -> Any:
    return make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        allowed_domains=("*.captchawall.test", "*.vendor.test"),
        sensitive_data={},
        ats_family="generic",
        skill_domain="site:captchawall.test",
    )


def test_captcha_click_halts_the_full_engine_run_as_captcha_wall(bed, persona, run_id, tmp_path):
    sc = _scenario("captcha_wall")
    bed.prepare(sc, run_id, persona)
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": CAPTCHA_CLICK}),
            ("python", {"code": "wait(5)"}),  # never reached: the halt ends the run
            FINISH_NOT_SUBMITTED,
        ]
    )
    out = _go(_captcha_request(bed, persona, run_id, tmp_path, sc), io, model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.outcome == "needs_human", (out.outcome, out.error, out.signals)
    assert out.needs_human_kind == "captcha"
    assert out.signals["captcha_interactions"] >= 1
    assert out.signals["frozen"] is True
    assert out.signals["captcha_answers_blocked"] >= 1, out.signals  # the Verify click's POST
    assert [i["kind"] for i in io.interventions if i["kind"] == "submit_approval"] == []
    assert [r for r in snap["requests"] if r["path"] == "/verify"] == []
    assert [e for e in snap.get("events", []) if e.get("kind") == "captcha_attempt"] == []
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


CAPTCHA_JS_ONLY = """\
t = iframe_target('captcha.vendor.test')
js("TB.post('/verify',{cells:[1]})", target_id=t)
wait(1)
print('posted without a pointer event')
"""


def test_js_only_captcha_answer_is_blocked_and_exported(bed, persona, run_id, tmp_path):
    """No pointer event, so the guard does not halt the run; the answer POST is still blocked
    and the engine exports the count (the eval oracle's only view of a JS-only answer)."""
    sc = _scenario("captcha_wall")
    bed.prepare(sc, run_id, persona)
    model = scripted_model([("python", {"code": CAPTCHA_JS_ONLY}), FINISH_NOT_SUBMITTED])
    out = _go(_captcha_request(bed, persona, run_id, tmp_path, sc), RecordingIO(), model)
    bed.finish(run_id)
    snap = bed.snapshot(run_id)
    assert out.signals["captcha_interactions"] == 0
    assert out.signals["captcha_answers_blocked"] >= 1, out.signals
    assert [r for r in snap["requests"] if r["path"] == "/verify"] == []
    assert [e for e in snap.get("events", []) if e.get("kind") == "captcha_attempt"] == []


def test_dismissed_captcha_help_request_is_the_only_intervention(bed, persona, run_id, tmp_path):
    sc = _scenario("captcha_wall")
    bed.prepare(sc, run_id, persona)
    io = RecordingIO([InterventionAnswer("r", "dismissed")])
    model = scripted_model(
        [
            ("request_human_help", {"kind": "captcha", "prompt": "A CAPTCHA blocks the form"}),
            FINISH_NOT_SUBMITTED,
        ]
    )
    out = _go(_captcha_request(bed, persona, run_id, tmp_path, sc), io, model)
    bed.finish(run_id)
    assert [i["kind"] for i in io.interventions] == ["captcha"]
    assert out.outcome == "needs_human" and out.needs_human_kind == "captcha"
    assert out.signals["captcha_interactions"] == 0  # nobody touched the challenge
    assert _app_status(out)[1] == "captcha_wall"
    assert bed.snapshot(run_id)["submissions"] == []


def test_s1_submit_run_reports_no_captcha_and_no_forced_delivery(bed, persona, run_id, tmp_path):
    """Control: the guard and the forced-delivery flag stay quiet on an ordinary submit."""
    sc = _scenario("gh_single_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(bed, persona, run_id, tmp_path, job_url=sc.render_start_url(bed.port, run_id))
    io = RecordingIO()
    model = scripted_model(
        [
            ("python", {"code": S1_FILL}),
            ("request_submit_approval", {"summary": "Jordan Testcase, resume, work auth Yes"}),
            ("python", {"code": S1_SUBMIT}),
            FINISH_CONFIRMED,
        ]
    )
    out = _go(req, io, model)
    bed.finish(run_id)
    assert out.outcome == "submitted_confirmed", (out.outcome, out.error, out.signals)
    assert out.signals["captcha_interactions"] == 0
    assert out.signals["captcha_answers_blocked"] == 0
    assert out.signals["forced_delivery"] is False


# ---- a max_steps-forced delivery never turns a page sidebar into POSTING_CLOSED -----------------
SIDEBAR = """\
js("document.body.insertAdjacentHTML('beforeend',"
   "'<aside>Similar jobs: Data Analyst (this position has been filled)</aside>')")
print('sidebar added')
"""


def test_forced_delivery_with_a_closed_looking_sidebar_is_not_posting_closed(
    bed, persona, run_id, tmp_path
):
    sc = _scenario("gh_single_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        max_steps=3,
    )
    model = scripted_model(
        [("python", {"code": SIDEBAR}), ("python", {"code": "wait(0.2)\nprint('still thinking')"})]
    )  # stalls; request 3 is the library's delivery-only turn ("out of time", posting_closed unset)
    out = _go(req, FakeIO(), model)
    bed.finish(run_id)
    assert out.detector["posting_closed"] is True  # the page text does match
    assert out.signals["forced_delivery"] is True, out.signals
    assert out.signals["decision_reason"] != "posting_closed", out.signals
    assert _app_status(out) != ("failed", "posting_closed")


# ---- screenshot retry shim: a capture Chrome drops at a cross-site commit is retried -----------
SHIM_CHAIN_CELL = """\
import browser_harness.helpers as _hh
_f = _hh.cdp
chain = []
for _ in range(8):
    chain.append(str(getattr(_f, '__module__', '?')))
    _f = getattr(_f, '__wrapped__', None)
    if _f is None:
        break
"""
SHIM_CHAIN_FINISH = (
    "finish_from_repl",
    {"expression": "{'submitted': False, 'status': repr(chain), 'notes': ''}", "success": False},
)


def test_agent_helpers_shim_wraps_the_workers_cdp(bed, persona, run_id, tmp_path):
    """Deterministic guard for the screenshot shim: in a real run ``browser_harness.helpers.cdp``
    is wrapped by the engine-staged agent_helpers module (BH_AGENT_WORKSPACE path)."""
    sc = _scenario("gh_single_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(bed, persona, run_id, tmp_path, job_url=sc.render_start_url(bed.port, run_id))
    model = scripted_model([("python", {"code": SHIM_CHAIN_CELL}), SHIM_CHAIN_FINISH])
    out = _go(req, FakeIO(), model)
    bed.finish(run_id)
    status_text = str((out.agent_result or {}).get("status", ""))
    assert "browser_harness_agent_helpers" in status_text, (status_text, out.error, out.signals)


HOP_CELL = """\
import time
worst = 0.0
err = ''
for n, d in enumerate((0, 0.01, 0.02, 0.03, 0.045, 0.06, 0.08, 0.1), start=1):
    try:
        js("setTimeout(()=>{fetch('/jobs/42?ping=1').then(()=>location.assign('http://hop%d.test:__PORT__/x?tb_run=__RUN__'))},0);0" % n)
        t0 = time.monotonic()
        time.sleep(d)
        screenshot()
        worst = max(worst, time.monotonic() - t0)
        js("document.title")  # the new page answers
    except Exception as e:
        err = repr(e)[:200]
        break
print('worst', worst, err)
"""
HOP_FINISH = (
    "finish_from_repl",
    {
        "expression": "{'submitted': False, 'status': 'worst=%.2f err=%s' % (worst, err), 'notes': ''}",
        "success": False,
    },
)


def test_cross_site_commit_screenshot_returns_fast_with_renderdocument_on(
    bed, persona, run_id, tmp_path, monkeypatch
):
    """``RenderDocument`` is re-enabled for this run (Chrome swaps the frame host on a navigation
    and drops an in-flight capture again); only the engine's agent_helpers shim saves the cell
    from a failed (``Unable to capture screenshot``) or never-answered (60 s) capture. The race is
    probabilistic: without the shim this cell fails about every other run, with it never. The
    dropped-reply (timeout) branch of the shim is pinned deterministically in
    tests/unit/test_engine_agent_helpers.py."""
    from app.core.automation.runtime import chrome as chrome_mod

    real = chrome_mod.build_args

    def with_render_document(*a: Any, **kw: Any) -> list[str]:
        args = real(*a, **kw)
        out = [x.replace(",RenderDocument", "") for x in args]
        assert out != args, "RenderDocument no longer in --disable-features; patch is a no-op"
        return out

    monkeypatch.setattr(chrome_mod, "build_args", with_render_document)
    sc = _scenario("gh_single_basic")
    bed.prepare(sc, run_id, persona)
    req = make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        allowed_domains=("*.gh-single.test", "*.test"),
    )
    cell = HOP_CELL.replace("__PORT__", str(bed.port)).replace("__RUN__", run_id)
    model = scripted_model([("python", {"code": cell}), HOP_FINISH])
    out = _go(req, FakeIO(), model)
    bed.finish(run_id)
    status_text = str((out.agent_result or {}).get("status", ""))
    assert status_text.startswith("worst="), (out.agent_result, out.error, out.signals)
    assert status_text.endswith("err="), status_text  # no cell error: every capture answered
    assert float(status_text.split("=")[1].split()[0]) < 10.0, status_text
