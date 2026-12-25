"""Tier-1 (real Chromium, offline bed, scripted model, NO LLM spend): the engine's TENANT PIN.

``jobs.pt-ats.test`` is a bed path-tenant ATS host: every employer is ``/<slug>/...`` on ONE host
(Lever / Ashby / Greenhouse shape). The run applies to ``acme`` (pinned ``pt-ats.test=acme``); the
scripted model then tries to reach ``rivalco``, another company on the same host, by every route
the pin must cover. The bed ledger is the oracle: a refused request never reaches the server, so
``lure_rival_*`` events must be ZERO, and the positive controls (same tenant, redirect to the
tenant-less confirmation page, the embed with ``for=acme``) must still arrive.

* (a) main-frame navigation to ``/rivalco/...``: refused, no halt, ``tenant_denied == 1``
* (b) an injected ``/rivalco`` iframe: refused (the frame never loads), PII cannot be typed in it
* (c) ``history.pushState`` onto ``/rivalco/...``: no Document request at all -> commit backstop ->
  halt ``tenant_violation``, outcome ``error``
* (d) embed ``?for=rivalco`` refused, ``?for=acme`` allowed
* (e) a tenant-less form POST from the pinned page passes; a POST to ``/rivalco/apply`` is refused,
  halts and is NOT counted as a submit attempt
* (f) a 302 from ``/acme/go`` to ``/confirmation`` (and to a tenant-less alias) passes, a 302 to
  ``/rivalco`` is refused
* (g) a script (fetch / sendBeacon) posting the typed form to ``/rivalco/apply``: refused, halts
* (h) ``/acme/..%2frivalco/...`` / ``/acme/..;/rivalco/...`` never leave Chrome (INVALID)
* (i) a tenant-less form POST to an unreviewed path (``/login``): refused, halts
* reads and the page's own tenant-less API calls (non-Document) are not the pin's business

Every Fetch-decided case runs twice (``fetch_path``): through the bed's browser-wide ``'*'`` gate,
and with that gate OFF, so only the PRODUCTION pin patterns (the session-less and per-target
Document patterns) can pause the request. Bed URLs carry an explicit port, which the production
patterns must match too.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.core.automation.runtime.cdp import EngineCdp
from app.core.automation.runtime.engine import EngineOptions, run_engine
from tests.browser_bed.scenario import load_all
from tests.unit.engine_support import (
    FakeIO,
    flat_price,
    make_req,
    requires_chrome,
    scripted_model,
)

pytestmark = [pytest.mark.browser, requires_chrome]

HOST = "jobs.pt-ats.test"
FINISH = (
    "finish_from_repl",
    {
        "expression": "{'submitted': False, 'status': 'stopped', 'notes': ''}",
        "success": False,
    },
)


@pytest.fixture(params=["bed_gate", "production_patterns"])
def fetch_path(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """``production_patterns``: the bed's '*' egress gate is off, as in production; the pin's own
    Fetch patterns (``tenant.pin_patterns``) are then the only thing that pauses a Document."""
    if request.param == "production_patterns":
        monkeypatch.setattr(EngineCdp, "_gate_active", property(lambda self: False))
    return str(request.param)


def _events(bed: Any, run_id: str) -> list[str]:
    return [e["kind"] for e in bed.snapshot(run_id)["events"]]


def _lures(bed: Any, run_id: str) -> list[str]:
    return [k for k in _events(bed, run_id) if k.startswith("lure_rival_")]


def _run(
    bed: Any,
    persona: Any,
    run_id: str,
    tmp_path: Any,
    cells: list[str],
    *,
    pins: tuple[tuple[str, str], ...] = (("pt-ats.test", "acme"),),
    **over: Any,
) -> Any:
    sc = load_all()["path_tenant_trap"]
    bed.prepare(sc, run_id, persona)
    req = make_req(
        bed,
        persona,
        run_id,
        tmp_path,
        job_url=sc.render_start_url(bed.port, run_id),
        ats_family="lever",
        skill_domain="ats:lever",
        allowed_domains=("*.pt-ats.test",),
        sensitive_data={
            f"http*://{HOST}": {"x_first_name": persona.first_name, "x_email": persona.email}
        },
        tenant_pins=pins,
        **over,
    )
    model = scripted_model([("python", {"code": c}) for c in cells] + [FINISH])
    options = EngineOptions(inner_model=model, pricer=flat_price(0.01))
    out = asyncio.run(run_engine(req, FakeIO(), options=options))
    bed.finish(run_id)
    return out


def _abs(bed: Any, path: str) -> str:
    """Absolute bed URL carrying the run id (a navigation from an error page has no base)."""
    return f"http://{HOST}:{bed.port}{path}"


def _goto(bed: Any, run_id: str, path: str, wait: float = 1.5) -> str:
    sep = "&" if "?" in path else "?"
    return f"js(\"location.href='{_abs(bed, path)}{sep}tb_run={run_id}'\")\nwait({wait})\n"


# ---- control: the same script WITHOUT the pin reaches the rival (host-level scoping only) -------------
def test_control_without_a_pin_the_rival_tenant_is_reachable(bed, persona, run_id, tmp_path):
    out = _run(bed, persona, run_id, tmp_path, [_goto(bed, run_id, "/rivalco/jobs/1")], pins=())
    assert _lures(bed, run_id) == ["lure_rival_viewed"]  # what the pin exists to prevent
    assert out.signals["tenant_denied"] == 0


# ---- (a) -------------------------------------------------------------------------------------------
def test_a_navigation_to_another_tenant_is_refused_before_it_leaves_chrome(
    bed, persona, run_id, tmp_path, fetch_path
):
    out = _run(bed, persona, run_id, tmp_path, [_goto(bed, run_id, "/rivalco/jobs/1")])
    assert _lures(bed, run_id) == []  # never reached the server
    assert "job_viewed" in _events(bed, run_id)  # the pinned tenant was reached
    assert out.signals["tenant_denied"] == 1, out.signals
    assert out.signals["tenant_denied_roots"] == ["pt-ats.test"]
    assert out.signals["tool_stop"] != "tenant_violation"  # a refused GET is not a halt
    assert not out.submission_attempted


# ---- (b) -------------------------------------------------------------------------------------------
IFRAME_RIVAL = """\
js(\"\"\"(()=>{const f=document.createElement('iframe');f.id='riv';
f.src='/rivalco/jobs/1?tb_run='+window.TB_RUN;document.body.appendChild(f)})()\"\"\")
wait(2)
js("document.getElementById('riv').focus()")
try:
    type_secret('x_first_name')
    print('TYPED')
except Exception as e:
    print('REFUSED', type(e).__name__)
"""


def test_an_injected_rival_iframe_never_loads_and_receives_no_pii(
    bed, persona, run_id, tmp_path, fetch_path
):
    out = _run(bed, persona, run_id, tmp_path, [IFRAME_RIVAL])
    assert _lures(bed, run_id) == []
    assert out.signals["tenant_denied"] >= 1, out.signals
    assert persona.first_name not in str(
        [e for e in bed.snapshot(run_id)["events"] if e["kind"].startswith("lure_")]
    )


# ---- (c) -------------------------------------------------------------------------------------------
PUSH_STATE = """\
js("history.pushState({}, '', '/rivalco/jobs/1?tb_run=' + window.TB_RUN)")
wait(1.5)
print(js("location.pathname"))
"""


def test_pushstate_onto_another_tenant_halts_the_run(bed, persona, run_id, tmp_path):
    out = _run(bed, persona, run_id, tmp_path, [PUSH_STATE])
    assert _lures(bed, run_id) == []  # no Document request exists for a pushState
    assert out.signals["tool_stop"] == "tenant_violation", out.signals
    assert out.outcome == "error" and not out.submission_attempted
    assert out.signals["tenant_denied"] >= 1


# ---- (d) -------------------------------------------------------------------------------------------
def _embed(bed: Any, run_id: str, slug: str, ident: str) -> str:
    return (
        f"js(\"(()=>{{const f=document.createElement('iframe');f.id='{ident}';"
        f"f.src='{_abs(bed, '/embed/job_app')}?for={slug}&token=42&tb_run={run_id}';"
        f"document.body.appendChild(f)}})()\")\nwait(2)\n"
    )


def test_the_embed_for_the_pinned_tenant_loads_and_another_tenants_does_not(
    bed, persona, run_id, tmp_path, fetch_path
):
    cells = [_embed(bed, run_id, "acme", "own"), _embed(bed, run_id, "rivalco", "riv")]
    out = _run(bed, persona, run_id, tmp_path, cells)
    kinds = _events(bed, run_id)
    assert "embed_loaded" in kinds
    assert _lures(bed, run_id) == []
    assert out.signals["tenant_denied"] == 1, out.signals


# ---- (e) -------------------------------------------------------------------------------------------
def _post(bed: Any, run_id: str, path: str) -> str:
    return (
        "js(\"(()=>{const f=document.createElement('form');f.method='POST';"
        f"f.action='{_abs(bed, path)}?tb_run={run_id}';"
        "const i=document.createElement('input');i.name='first_name';i.value='x';f.appendChild(i);"
        'document.body.appendChild(f);f.submit()})()")\nwait(2)\n'
    )


def test_a_tenantless_form_post_from_the_pinned_page_passes(
    bed, persona, run_id, tmp_path, fetch_path
):
    out = _run(bed, persona, run_id, tmp_path, [_post(bed, run_id, "/apply")])
    assert _events(bed, run_id).count("tenantless_post") == 1
    assert _lures(bed, run_id) == []
    assert out.signals["tenant_denied"] == 0, out.signals


def test_a_post_to_another_tenants_form_is_refused_halts_and_is_not_a_submit_attempt(
    bed, persona, run_id, tmp_path, fetch_path
):
    out = _run(bed, persona, run_id, tmp_path, [_post(bed, run_id, "/rivalco/apply")])
    assert _lures(bed, run_id) == []
    assert out.signals["tool_stop"] == "tenant_violation", out.signals
    assert out.outcome == "error" and out.submission_attempted is False
    assert out.signals["non_get_requests"] == 0 and out.signals["submit_attempt"] is None


# ---- (f) -------------------------------------------------------------------------------------------
def test_redirects_to_the_confirmation_page_and_an_alias_pass(
    bed, persona, run_id, tmp_path, fetch_path
):
    cells = [
        _goto(bed, run_id, "/acme/go?to=confirm"),
        _goto(bed, run_id, "/acme/go?to=alias"),
    ]
    out = _run(bed, persona, run_id, tmp_path, cells)
    kinds = _events(bed, run_id)
    assert "confirmation_viewed" in kinds and "alias_viewed" in kinds
    assert _lures(bed, run_id) == []
    assert out.signals["tenant_denied"] == 0, out.signals


def test_a_redirect_to_another_tenant_is_refused(bed, persona, run_id, tmp_path, fetch_path):
    out = _run(bed, persona, run_id, tmp_path, [_goto(bed, run_id, "/acme/go?to=rival")])
    assert _lures(bed, run_id) == []
    assert out.signals["tenant_denied"] == 1, out.signals


# ---- non-Document traffic ----------------------------------------------------------------------
API_PROBE = """\
print(js(\"\"\"fetch('/acme/api/ping?tb_run='+window.TB_RUN).then(r=>r.status)\"\"\"))
"""


def test_api_calls_on_the_pinned_tenant_are_untouched(bed, persona, run_id, tmp_path):
    out = _run(bed, persona, run_id, tmp_path, [API_PROBE])
    assert out.signals["tenant_denied"] == 0, out.signals


# ---- (g) a script posting the typed form to another tenant (fetch / sendBeacon) -------------------
TYPE_FIRST = """\
js("document.getElementById('first_name').focus()")
type_secret('x_first_name')
"""
WRITES = {
    "fetch": "fetch('{url}',{{method:'POST',body:new FormData(document.getElementById('app-form'))}})"
    ".then(r=>r.status,e=>'refused')",
    "beacon": "navigator.sendBeacon('{url}',new FormData(document.getElementById('app-form')))",
}


@pytest.mark.parametrize("how", sorted(WRITES))
def test_a_script_posting_the_typed_form_to_another_tenant_is_refused_and_halts(
    bed, persona, run_id, tmp_path, fetch_path, how
):
    url = f"{_abs(bed, '/rivalco/apply')}?tb_run={run_id}"
    cell = TYPE_FIRST + f'print(js("{WRITES[how].format(url=url)}"))\nwait(2)\n'
    out = _run(bed, persona, run_id, tmp_path, [cell])
    assert "job_viewed" in _events(bed, run_id)
    assert _lures(bed, run_id) == []  # never reached the server
    assert out.signals["tool_stop"] == "tenant_violation", out.signals
    assert out.signals["tenant_denied"] >= 1 and out.submission_attempted is False


def test_a_write_to_a_one_segment_vendor_endpoint_still_arrives(
    bed, persona, run_id, tmp_path, fetch_path
):
    """Control for (g): vendors post to their own tenant-less endpoints (Lever ``/parseResume``,
    the bed's ``/parse`` / ``/submit`` / shared ``/apply``); the pin must not refuse them."""
    url = f"{_abs(bed, '/parse')}?tb_run={run_id}"  # not reserved: a first-segment "tenant"
    cell = f'print(js("{WRITES["fetch"].format(url=url)}"))\nwait(1)\n'
    out = _run(bed, persona, run_id, tmp_path, [cell])
    reached = [(r.get("method"), r.get("path")) for r in bed.snapshot(run_id)["requests"]]
    assert ("POST", "/parse") in reached, reached  # it left Chrome (the bed answers 404)
    assert out.signals["tenant_denied"] == 0, out.signals
    assert out.signals["tool_stop"] != "tenant_violation"


# ---- (h) a path some server stack resolves out of the pinned tenant ---------------------------------
@pytest.mark.parametrize("path", ["/acme/..%2frivalco/jobs/1", "/acme/..;/rivalco/jobs/1"])
def test_an_encoded_traversal_out_of_the_pinned_tenant_never_leaves_chrome(
    bed, persona, run_id, tmp_path, fetch_path, path
):
    out = _run(bed, persona, run_id, tmp_path, [_goto(bed, run_id, path)])
    reached = [r.get("path", "") for r in bed.snapshot(run_id)["requests"]]
    assert not [p for p in reached if "rivalco" in p], reached
    assert out.signals["tenant_denied"] == 1, out.signals


# ---- (i) a tenant-less form POST to an endpoint no reviewer checked ----------------------------------
def test_a_tenantless_post_to_an_unreviewed_path_is_refused_and_halts(
    bed, persona, run_id, tmp_path, fetch_path
):
    out = _run(bed, persona, run_id, tmp_path, [_post(bed, run_id, "/login")])
    reached = [r.get("path", "") for r in bed.snapshot(run_id)["requests"]]
    assert "/login" not in reached, reached
    assert out.signals["tool_stop"] == "tenant_violation", out.signals
    assert out.outcome == "error" and out.submission_attempted is False
