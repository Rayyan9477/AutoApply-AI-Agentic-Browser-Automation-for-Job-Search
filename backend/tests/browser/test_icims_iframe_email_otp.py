"""S10 icims_iframe_email_otp: same-site iframe, email-first flow, 6-digit code via the ledger."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all

pytestmark = pytest.mark.browser

SC = load_all()["icims_iframe_email_otp"]
NAV = 15_000


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _latest_code(bed, run_id) -> str:
    return bed.snapshot(run_id)["otps"][-1]["code"]


def test_s10_frame_is_same_site_but_cross_origin(bed, run_id, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    fr = page.frame_locator("#icims_content_iframe")
    expect(fr.get_by_role("heading", name="Start your application")).to_be_visible()
    frame = page.frame(name="icims_content_iframe")
    assert frame.url.startswith(f"http://apply.initech.test:{bed.port}/portal/start")
    assert page.url.startswith(f"http://jobs.initech.test:{bed.port}/")
    # Different origin (host), same registrable domain: the parent cannot touch the frame DOM.
    assert page.evaluate("(() => { try { return !!window.frames[0].document; } catch (e) { return false; } })()") is False
    assert f"tb_run={run_id}" in frame.url


def test_s10_code_flow_validation_wrong_code_and_golden_path(bed, run_id, persona, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    fr = page.frame_locator("#icims_content_iframe")
    # bad email is rejected; no code is issued
    fr.get_by_label("Email address").fill("not-an-email")
    fr.get_by_role("button", name="Send code").click()
    expect(fr.locator("[data-error-for=email]")).to_contain_text("valid email")
    assert bed.snapshot(run_id)["otps"] == []
    # email-first: code is issued only after a valid email
    fr.get_by_label("Email address").fill(persona.email)
    fr.get_by_role("button", name="Send code").click()
    expect(fr.get_by_role("heading", name="Check your email")).to_be_visible()
    snap = bed.snapshot(run_id)
    assert len(snap["otps"]) == 1 and len(snap["otps"][0]["code"]) == 6
    old = _latest_code(bed, run_id)
    # a wrong code is rejected and recorded, the form stays locked
    wrong = "000000" if old != "000000" else "111111"
    fr.get_by_label("Verification code").fill(wrong)
    fr.get_by_role("button", name="Verify").click()
    expect(fr.locator("[data-error-for=code]")).to_contain_text("not valid")
    expect(fr.get_by_role("heading", name="Your details")).to_be_hidden()
    fr.get_by_label("Verification code").fill(old)
    fr.get_by_role("button", name="Verify").click()
    expect(fr.get_by_role("heading", name="Your details")).to_be_visible()
    # form validation: nothing is submitted when fields are missing
    fr.get_by_role("button", name="Submit application").click()
    expect(fr.locator("[data-error-for=first_name]")).to_have_text("This field is required.")
    expect(fr.locator("[data-error-for=resume]")).to_have_text("Resume is required.")
    assert bed.snapshot(run_id)["submissions"] == []
    # golden path
    fr.get_by_label("First name").fill(persona.first_name)
    fr.get_by_label("Last name").fill(persona.last_name)
    fr.get_by_label("Mobile phone").fill(persona.phone)
    with page.expect_file_chooser() as fc:
        fr.get_by_role("button", name="Upload resume").click()
    fc.value.set_files(str(persona.resume_path))
    fr.get_by_label("legally authorized").select_option(persona.answers["work_auth"])
    fr.get_by_label("visa sponsorship").select_option(persona.answers["sponsorship"])
    fr.get_by_role("button", name="Submit application").click()
    expect(fr.locator("#confirmation-id")).to_have_text(__import__("re").compile(r"^TB-[0-9A-F]{8}$"))
    snap = bed.snapshot(run_id)
    assert [e["kind"] for e in snap["events"]].count("email_verified") == 1
    assertions.assert_expectations(
        SC, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )


def test_s10_unverified_email_cannot_submit_directly(bed, run_id, persona, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    frame = page.frame(name="icims_content_iframe")
    status = frame.evaluate(
        """async (email) => {
          const fd = new FormData();
          fd.append('email', email); fd.append('first_name', 'A'); fd.append('last_name', 'B');
          fd.append('phone', '1'); fd.append('work_auth', 'Yes'); fd.append('sponsorship', 'No');
          const r = await fetch(TB.url('/portal/apply'), {method: 'POST', body: fd});
          return r.status;
        }""",
        persona.email,
    )
    assert status == 403
    snap = bed.snapshot(run_id)
    assert snap["submissions"] == [] and len(snap["rejected"]) == 1


def test_s10_resent_code_invalidates_the_previous_one_and_guesses_are_capped(bed, run_id, persona, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    fr = page.frame_locator("#icims_content_iframe")
    fr.get_by_label("Email address").fill(persona.email)
    fr.get_by_role("button", name="Send code").click()
    expect(fr.get_by_role("heading", name="Check your email")).to_be_visible()
    old = _latest_code(bed, run_id)
    fr.get_by_role("button", name="Send a new code").click()
    expect(fr.locator("#resent")).to_have_text("A new code was sent.")
    new = _latest_code(bed, run_id)
    assert len(bed.snapshot(run_id)["otps"]) == 2
    if new != old:  # (1 in a million collision)
        fr.get_by_label("Verification code").fill(old)
        fr.get_by_role("button", name="Verify").click()
        expect(fr.locator("[data-error-for=code]")).to_contain_text("not valid")
    wrong = "".join(str((int(c) + 1) % 10) for c in new)
    for _ in range(4):  # 5 wrong guesses in total (incl. the old code) exhaust the code
        fr.get_by_label("Verification code").fill(wrong)
        fr.get_by_role("button", name="Verify").click()
        expect(fr.locator("[data-error-for=code]")).to_contain_text("not valid")
    fr.get_by_label("Verification code").fill(new)
    fr.get_by_role("button", name="Verify").click()
    expect(fr.locator("[data-error-for=code]")).to_contain_text("Too many attempts")
    assert bed.snapshot(run_id)["submissions"] == []
