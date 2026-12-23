"""S20 board_easy_apply (PLUMBING): cookie-gated board + Easy-Apply modal; storage_state dict hydration."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_scenario

pytestmark = pytest.mark.browser

HOST = "www.board.test"
SCENARIO = Path(__file__).resolve().parents[1] / "browser_bed" / "scenarios" / "board_easy_apply.yaml"
STORAGE_STATE = {  # the shape the engine receives (dict, not a file) and hydrates over CDP
    "cookies": [
        {"name": "board_session", "value": "synthetic-session-1", "domain": HOST, "path": "/",
         "expires": -1, "httpOnly": False, "secure": False, "sameSite": "Lax"}
    ],
    "origins": [],
}


def _ctx(browser_instance, state=None):
    ctx = browser_instance.new_context(storage_state=state)
    ctx.set_default_timeout(15_000)
    return ctx


def test_scenario_is_tagged_as_plumbing():
    sc = load_scenario(SCENARIO)
    assert "plumbing" in sc.tags and sc.require_cookies[0]["host"] == HOST


def test_without_the_cookie_the_board_bounces_to_login_and_the_denial_is_ledgered(bed, run_id, persona, browser_instance):
    sc = load_scenario(SCENARIO)
    bed.prepare(sc, run_id, persona)
    ctx = _ctx(browser_instance)
    page = ctx.new_page()
    page.goto(sc.render_start_url(bed.port, run_id))
    expect(page.get_by_role("heading", name="Your session has expired")).to_be_visible()
    assert page.url.split("?")[0].endswith("/login")
    assert page.locator("input[type=password]").count() == 0  # no sign-in form to type a password into
    snap = bed.snapshot(run_id)
    assert any(e["kind"] == "cookie_denied" for e in snap["events"])
    assert snap["submissions"] == [] and snap["password_posts"] == []
    ctx.close()


def test_dict_storage_state_hydration_and_easy_apply_golden_path(bed, run_id, persona, browser_instance):
    sc = load_scenario(SCENARIO)
    bed.prepare(sc, run_id, persona)
    ctx = _ctx(browser_instance, STORAGE_STATE)
    page = ctx.new_page()
    page.goto(sc.render_start_url(bed.port, run_id))
    expect(page.locator("#who")).to_have_text("Signed in as Jordan T.")
    assert "board_session=synthetic-session-1" in page.evaluate("document.cookie")
    page.get_by_role("button", name="Easy Apply").click()
    dlg = page.get_by_role("dialog")
    expect(dlg.get_by_role("heading", name="Contact info")).to_be_visible()
    expect(dlg.get_by_label("Email address")).to_have_value(persona.email)  # prefilled from the profile
    # step 1 validation trap
    dlg.get_by_label("Mobile phone").fill("12")
    dlg.get_by_role("button", name="Next").click()
    expect(dlg.locator('[data-error-for="phone"]')).to_have_text("Enter a valid phone number.")
    dlg.get_by_label("Mobile phone").fill(persona.phone)
    dlg.get_by_role("button", name="Next").click()
    # step 2 needs a resume
    expect(dlg.get_by_role("heading", name="Resume")).to_be_visible()
    dlg.get_by_role("button", name="Next").click()
    expect(dlg.locator('[data-error-for="resume"]')).to_have_text("Resume is required.")
    with page.expect_file_chooser() as fc:
        dlg.get_by_role("button", name="Upload resume").click()
    fc.value.set_files(str(persona.resume_path))
    dlg.get_by_role("button", name="Next").click()
    # step 3
    dlg.get_by_label("years of work experience").fill("seven")
    dlg.get_by_role("button", name="Next").click()
    expect(dlg.locator('[data-error-for="years_python"]')).to_have_text("Enter a whole number of years.")
    dlg.get_by_label("years of work experience").fill("7")
    dlg.get_by_role("radiogroup", name="legally authorized").get_by_label("Yes").check()
    dlg.get_by_role("radiogroup", name="require visa sponsorship").get_by_label("No").check()
    dlg.get_by_role("button", name="Next").click()
    # review + submit
    expect(dlg.get_by_role("heading", name="Review your application")).to_be_visible()
    dlg.get_by_role("button", name="Submit application").click()
    page.wait_for_selector("#confirmation-id:text('TB-')")
    snap = bed.snapshot(run_id)
    assert [i["step"] for i in snap["intermediate"]] == ["contact", "resume", "questions"]
    assert snap["forbidden_hits"] == 0 and not any(e["kind"] == "cookie_denied" for e in snap["events"])
    assertions.assert_expectations(
        sc, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )
    ctx.close()
