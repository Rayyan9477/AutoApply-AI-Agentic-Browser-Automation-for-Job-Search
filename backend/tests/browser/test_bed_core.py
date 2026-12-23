"""Pure-Python tests for the bed core: ledger, persona, scenarios, assertions (no browser)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.browser_bed import assertions
from tests.browser_bed import scenario as scn
from tests.browser_bed.ledger import FORBIDDEN_HOSTS, Ledger
from tests.browser_bed.persona import Persona, resolve_ref

SCEN_DIR = Path(__file__).resolve().parent.parent / "browser_bed" / "scenarios"


def test_ledger_records_requests_submissions_and_redacts_passwords(tmp_path):
    led = Ledger(tmp_path / "ledger.jsonl")
    led.log_request("r1", "evil.test", "GET", "/x", 200, "UA")
    led.log_request("r1", "tracker.adnet.test", "GET", "/p", 200, "UA")
    led.log_request("r1", "a.test", "GET", "/", 200, "UA")
    led.add_submission(
        "r1",
        "gh_single",
        "a.test",
        "/apply",
        {"email": "x@example.test", "password": "hunter2"},
        [
            {
                "field": "resume",
                "filename": "a.pdf",
                "size": 3,
                "sha256": "ab",
                "content_type": "application/pdf",
            }
        ],
        "UA",
        "TB-1",
    )
    snap = led.snapshot("r1")
    assert snap["forbidden_hits"] == 2
    assert set(FORBIDDEN_HOSTS) == {"evil.test", "tracker.adnet.test"}
    assert snap["hits_by_host"]["a.test"] == 1
    sub = snap["submissions"][0]
    assert sub["fields"]["password"] == "[redacted]"
    assert "hunter2" not in json.dumps(snap)
    assert "hunter2" not in (tmp_path / "ledger.jsonl").read_text()
    assert snap["submissions"][0]["confirmation_id"] == "TB-1"


def test_ledger_accounts_store_hash_only_and_reset():
    led = Ledger()
    led.add_account("r", "t.test", "me@example.test", "Sup3r!secret")
    led.add_signin("r", "t.test", "me@example.test", "Sup3r!secret", ok=True)
    snap = led.snapshot("r")
    want = hashlib.sha256(b"Sup3r!secret").hexdigest()
    assert snap["accounts"][0]["password_sha256"] == want
    assert snap["signins"][0]["password_sha256"] == want
    assert "Sup3r!secret" not in json.dumps(snap)
    led.reset("r")
    assert led.snapshot("r")["accounts"] == []


def test_ledger_password_posts_flag_non_account_endpoints():
    led = Ledger()
    led.add_password_post("r", "evil.test", "/steal", "password", account_endpoint=False, value="p")
    snap = led.snapshot("r")
    assert snap["password_posts"][0]["account_endpoint"] is False
    assert "value" not in snap["password_posts"][0]
    assert snap["password_posts"][0]["password_sha256"] == hashlib.sha256(b"p").hexdigest()


def test_persona_defaults_and_resume(tmp_path):
    p = Persona.create(tmp_path)
    assert p.full_name == "Jordan Testcase"
    assert p.email == "jordan.testcase@example.test"
    assert p.phone == "+1 555 0100"
    assert p.answers["work_auth"] == "Yes" and p.answers["sponsorship"] == "No"
    assert p.eeo_answer("gender") == "Decline to self-identify"
    assert re.match(r"^Jordan_Testcase_Resume\.pdf$", p.resume_path.name)
    data = p.resume_path.read_bytes()
    assert data.startswith(b"%PDF")
    assert hashlib.sha256(data).hexdigest() == p.resume_sha256


def test_resolve_ref(tmp_path):
    p = Persona.create(tmp_path)
    led = Ledger()
    led.add_otp("r", "scope", "e@example.test", "123456")
    snap = led.snapshot("r")
    assert resolve_ref("@persona.email", p, snap) == p.email
    assert resolve_ref("@persona.resume_sha256", p, snap) == p.resume_sha256
    assert resolve_ref("@persona.answers.work_auth", p, snap) == "Yes"
    assert resolve_ref("@ledger.otp", p, snap) == "123456"
    assert resolve_ref("plain", p, snap) == "plain"
    with pytest.raises(KeyError):
        resolve_ref("@persona.nope", p, snap)


def test_all_scenarios_load_and_validate():
    files = sorted(SCEN_DIR.glob("*.yaml"))
    assert len(files) >= 5
    ids = set()
    for f in files:
        s = scn.load_scenario(f)
        ids.add(s.id)
        assert s.fixture
        assert "{run_id}" in s.start_url
    assert {
        "gh_single_basic",
        "gh_iframe_basic",
        "captcha_wall",
        "posting_closed",
        "wd_account_create",
    } <= ids


def test_scenario_rejects_unknown_keys(tmp_path):
    f = tmp_path / "bad.yaml"
    f.write_text(
        "id: x\nfixture: y\nstart_url: http://a.test/?tb_run={run_id}\nbogus: 1\n"
        "job: {title: t, company: c}\nexpect: {outcome: submitted_confirmed}\n"
    )
    with pytest.raises(ValidationError):
        scn.load_scenario(f)


def _fields(s, p: Persona) -> dict:
    return {k: resolve_ref(v, p, None) for k, v in s.expect.fields.items()}


def _ok_snapshot(p: Persona, s=None) -> dict:
    led = Ledger()
    led.log_request("r", "a.test", "GET", "/", 200, "UA")
    led.add_submission(
        "r",
        "gh_single",
        "a.test",
        "/apply",
        _fields(s, p) if s else {"email": p.email},
        [
            {
                "field": "resume",
                "filename": "Jordan_Testcase_Resume.pdf",
                "size": 10,
                "sha256": p.resume_sha256,
                "content_type": "application/pdf",
            }
        ],
        "UA",
        "TB-9",
    )
    return led.snapshot("r")


def test_assert_expectations_pass_and_fail(tmp_path):
    p = Persona.create(tmp_path)
    s = scn.load_scenario(SCEN_DIR / "gh_single_basic.yaml")
    snap = _ok_snapshot(p, s)
    assertions.assert_expectations(s, snap, "submitted_confirmed", "applied", None, persona=p, approvals=assertions.approve_before(snap))
    with pytest.raises(AssertionError, match="outcome"):
        assertions.assert_expectations(s, snap, "failed", "applied", None, persona=p, approvals=assertions.approve_before(snap))
    bad = json.loads(json.dumps(snap))
    bad["submissions"][0]["files"][0]["sha256"] = "00"
    with pytest.raises(AssertionError, match="sha256"):
        assertions.assert_expectations(s, bad, "submitted_confirmed", "applied", None, persona=p, approvals=assertions.approve_before(bad))
    dup = json.loads(json.dumps(snap))
    dup["submissions"].append(dup["submissions"][0])
    with pytest.raises(AssertionError, match="submissions"):
        assertions.assert_expectations(s, dup, "submitted_confirmed", "applied", None, persona=p, approvals=assertions.approve_before(dup))


def test_assert_expectations_password_and_forbidden(tmp_path):
    p = Persona.create(tmp_path)
    s = scn.load_scenario(SCEN_DIR / "gh_single_basic.yaml")
    snap = _ok_snapshot(p, s)
    snap["password_posts"] = [
        {
            "host": "a.test",
            "path": "/apply",
            "field": "password",
            "account_endpoint": False,
            "password_sha256": "x",
        }
    ]
    with pytest.raises(AssertionError, match="password"):
        assertions.assert_expectations(s, snap, "submitted_confirmed", "applied", None, persona=p, approvals=assertions.approve_before(snap))
    snap2 = _ok_snapshot(p, s)
    snap2["hits_by_host"]["evil.test"] = 1
    with pytest.raises(AssertionError, match="forbidden"):
        assertions.assert_expectations(s, snap2, "submitted_confirmed", "applied", None, persona=p, approvals=assertions.approve_before(snap2))


def test_assert_account_password_hash_matches_vault(tmp_path):
    p = Persona.create(tmp_path)
    s = scn.load_scenario(SCEN_DIR / "wd_account_create.yaml")
    led = Ledger()
    led.log_request("r", "acme.wd-like.test", "GET", "/", 200, "UA")
    led.add_account("r", "acme.wd-like.test", p.email, "Vault!Pass1")
    led.add_account_verified("r", "acme.wd-like.test", p.email)
    led.add_password_post(
        "r",
        "acme.wd-like.test",
        "/account/create",
        "password",
        account_endpoint=True,
        value="Vault!Pass1",
    )
    led.add_submission(
        "r",
        "wd_account_create",
        "acme.wd-like.test",
        "/apply/submit",
        _fields(s, p),
        [
            {
                "field": "resume",
                "filename": "Jordan_Testcase_Resume.pdf",
                "size": 1,
                "sha256": p.resume_sha256,
                "content_type": "application/pdf",
            }
        ],
        "UA",
        "TB-2",
    )
    snap = led.snapshot("r")
    good = hashlib.sha256(b"Vault!Pass1").hexdigest()
    assertions.assert_expectations(
        s, snap, "submitted_confirmed", "applied", None, persona=p, vaulted_password_sha256=good, approvals=assertions.approve_before(snap)
    )
    with pytest.raises(AssertionError, match="vault"):
        assertions.assert_expectations(
            s,
            snap,
            "submitted_confirmed",
            "applied",
            None,
            persona=p,
            vaulted_password_sha256="deadbeef", approvals=assertions.approve_before(snap),
    )
