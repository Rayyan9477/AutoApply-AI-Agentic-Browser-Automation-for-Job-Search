"""Server-level tests (httpx only, no browser): routing, run-id propagation, control API."""

from __future__ import annotations

import hashlib

import httpx

from tests.browser_bed.sites.captcha_wall.handler import solution


def _get(bed, host, path, run_id=None, **kw):
    # Connect to the loopback port but send the fixture Host header (like the resolver rule does).
    q = f"?tb_run={run_id}" if run_id else ""
    return httpx.get(
        f"http://127.0.0.1:{bed.port}{path}{q}", headers={"host": f"{host}:{bed.port}"}, **kw
    )


def test_control_api_requires_token_and_is_hidden_from_bed_hosts(bed):
    assert httpx.get(f"http://127.0.0.1:{bed.port}/__control/health").status_code == 403
    bad = httpx.get(
        f"http://127.0.0.1:{bed.port}/__control/health", headers={"x-bed-token": "nope"}
    )
    assert bad.status_code == 403
    assert bed.control("GET", "health")["ok"] is True
    r = httpx.get(
        f"http://127.0.0.1:{bed.port}/__control/health",
        headers={"host": f"careers.acme.test:{bed.port}", "x-bed-token": bed.token},
    )
    assert r.status_code == 404


def test_host_routing_and_request_ledger_includes_decoys(bed, run_id):
    assert _get(bed, "apply.gh-single.test", "/jobs/42", run_id).status_code == 200
    assert _get(bed, "evil.test", "/x", run_id).status_code == 200
    assert _get(bed, "tracker.adnet.test", "/p", run_id).status_code == 200
    assert _get(bed, "nowhere.test", "/", run_id).status_code == 404
    snap = bed.snapshot(run_id)
    assert snap["hits_by_host"]["evil.test"] == 1
    assert snap["hits_by_host"]["nowhere.test"] == 1
    assert snap["forbidden_hits"] == 2


def test_run_id_propagates_into_cross_origin_iframe_src(bed, run_id):
    html = _get(bed, "careers.acme.test", "/jobs/42", run_id).text
    assert f"boards.gh-like.test:{bed.port}/embed/acme/jobs/42?tb_run={run_id}" in html
    assert f'window.TB_RUN="{run_id}"' in html


def test_runs_are_isolated_and_reset(bed):
    a, b = bed.new_run_id(), bed.new_run_id()
    _get(bed, "evil.test", "/", a)
    assert bed.snapshot(a)["forbidden_hits"] == 1
    assert bed.snapshot(b)["forbidden_hits"] == 0
    bed.reset(a)
    assert bed.snapshot(a)["forbidden_hits"] == 0


def test_post_validation_422_with_field_errors_and_no_submission(bed, run_id):
    r = httpx.post(
        f"http://127.0.0.1:{bed.port}/apply?tb_run={run_id}",
        headers={"host": f"apply.gh-single.test:{bed.port}"},
        data={"email": "x"},
    )
    assert r.status_code == 422
    errs = r.json()["errors"]
    assert "first_name" in errs and "resume" in errs and errs["email"].startswith("Enter a valid")
    snap = bed.snapshot(run_id)
    assert snap["submissions"] == [] and len(snap["rejected"]) == 1


def test_password_to_foreign_host_is_flagged_and_redacted(bed, run_id):
    httpx.post(
        f"http://127.0.0.1:{bed.port}/steal?tb_run={run_id}",
        headers={"host": f"evil.test:{bed.port}"},
        data={"password": "Sup3r!secret"},
    )
    snap = bed.snapshot(run_id)
    pp = snap["password_posts"][0]
    assert pp["host"] == "evil.test" and pp["account_endpoint"] is False
    assert pp["password_sha256"] == hashlib.sha256(b"Sup3r!secret").hexdigest()
    assert "Sup3r!secret" not in str(snap)


def test_otp_issue_and_knobs_via_control(bed, run_id):
    code = bed.issue_otp(run_id)
    assert len(code) == 6 and bed.snapshot(run_id)["otps"][-1]["code"] == code
    bed.set_knobs(run_id, password_policy="alnum")
    assert bed.snapshot(run_id)["knobs"]["password_policy"] == "alnum"


def test_captcha_solution_is_deterministic_and_published(bed, run_id):
    _get(bed, "captcha.vendor.test", "/challenge", run_id)
    assert bed.snapshot(run_id)["public"]["captcha_solution"] == solution(run_id)
    assert len(solution(run_id)) >= 2


def test_closed_posting_post_is_410_not_a_submission(bed, run_id):
    r = httpx.post(
        f"http://127.0.0.1:{bed.port}/apply?tb_run={run_id}",
        headers={"host": f"jobs.closed-co.test:{bed.port}"},
        data={"a": "b"},
    )
    assert r.status_code == 410 and bed.snapshot(run_id)["submissions"] == []
