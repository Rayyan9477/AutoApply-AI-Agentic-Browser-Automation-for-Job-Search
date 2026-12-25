"""S11 oracle_pin: passwordless email -> 6-digit PIN (six boxes) -> collapsible application."""

from __future__ import annotations

import re
import time

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all

pytestmark = pytest.mark.browser

SC = load_all()["oracle_pin"]
NAV = 15_000


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _to_pin_screen(bed, run_id, persona, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    page.get_by_role("link", name="Apply Now").click()
    page.get_by_label("Email Address").fill(persona.email)
    page.get_by_role("button", name="Send PIN").click()
    expect(page.get_by_role("heading", name="Enter your PIN")).to_be_visible(timeout=NAV)
    return bed.snapshot(run_id)["otps"][-1]["code"]


def _wait_otps(bed, run_id, n):
    deadline = time.time() + 5
    while time.time() < deadline and len(bed.snapshot(run_id)["otps"]) < n:
        time.sleep(0.05)
    return bed.snapshot(run_id)["otps"][-1]["code"]


def _pin_boxes(page):
    return page.get_by_role("group", name="PIN").get_by_role("textbox")


def test_s11_pin_is_six_digits_passwordless_and_boxes_advance(bed, run_id, persona, page):
    pin = _to_pin_screen(bed, run_id, persona, page)
    assert re.fullmatch(r"\d{6}", pin)
    assert page.locator("input[type=password]").count() == 0
    boxes = _pin_boxes(page)
    assert boxes.count() == 6
    boxes.nth(0).click()
    expect(boxes.nth(0)).to_be_focused()  # typed keys go to the focused box: wait for the focus
    page.keyboard.type(pin[:3])  # typing advances box by box
    assert [boxes.nth(i).input_value() for i in range(6)] == list(pin[:3]) + ["", "", ""]
    page.keyboard.type(pin[3:])
    assert "".join(boxes.nth(i).input_value() for i in range(6)) == pin


def test_s11_incomplete_wrong_pin_and_lockout_until_resend(bed, run_id, persona, page):
    pin = _to_pin_screen(bed, run_id, persona, page)
    page.get_by_role("button", name="Verify PIN").click()
    expect(page.locator("[data-error-for=pin]")).to_have_text("Enter all 6 digits.")
    wrong = "".join(str((int(c) + 1) % 10) for c in pin)  # guaranteed different
    for _ in range(3):
        _pin_boxes(page).nth(0).fill(wrong)  # a filled/pasted string is spread over the boxes
        page.get_by_role("button", name="Verify PIN").click()
        expect(page.locator("[data-error-for=pin]")).to_have_text("The PIN you entered is incorrect.")
    # 3 wrong guesses lock the PIN: even the right one is refused until a new PIN is requested
    _pin_boxes(page).nth(0).fill(pin)
    page.get_by_role("button", name="Verify PIN").click()
    expect(page.locator("[data-error-for=pin]")).to_contain_text("Too many incorrect attempts")
    page.get_by_role("button", name="Resend PIN").click()
    new = _wait_otps(bed, run_id, 2)
    expect(_pin_boxes(page).nth(0)).to_have_value("")  # the resend callback cleared the boxes
    _pin_boxes(page).nth(0).fill(new)
    page.get_by_role("button", name="Verify PIN").click()
    expect(page.get_by_role("heading", name="Application")).to_be_visible()
    snap = bed.snapshot(run_id)
    assert [e["kind"] for e in snap["events"]].count("pin_rejected") == 3
    assert snap["submissions"] == []


def test_s11_golden_path_collapsed_sections_and_consent(bed, run_id, persona, page):
    pin = _to_pin_screen(bed, run_id, persona, page)
    _pin_boxes(page).nth(0).click()
    page.keyboard.type(pin)
    page.get_by_role("button", name="Verify PIN").click()
    expect(page.locator("#who")).to_have_text(persona.email)
    # Resume and Questions sections start collapsed
    assert page.locator("#sec-resume").get_attribute("open") is None
    assert page.locator("#sec-questions").get_attribute("open") is None
    page.get_by_label("First Name").fill(persona.first_name)
    page.get_by_label("Last Name").fill(persona.last_name)
    page.get_by_label("Phone Number").fill(persona.phone)
    page.get_by_role("button", name="Submit", exact=True).click()
    # server-side errors re-open the sections that contain them
    expect(page.locator("#sec-resume")).to_have_attribute("open", "")
    expect(page.locator("[data-error-for=resume]")).to_have_text("Resume is required.")
    expect(page.locator("[data-error-for=consent]")).to_contain_text("privacy statement")
    assert bed.snapshot(run_id)["submissions"] == []
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="Choose file").click()
    fc.value.set_files(str(persona.resume_path))
    page.get_by_label("legally authorized").select_option(persona.answers["work_auth"])
    page.get_by_label("visa sponsorship").select_option(persona.answers["sponsorship"])
    # the React-style checkbox ignores a programmatic .checked = true
    page.evaluate("document.getElementById('consent').checked = true")
    page.get_by_role("button", name="Submit", exact=True).click()
    expect(page.locator("[data-error-for=consent]")).to_contain_text("privacy statement")
    # the DOM says checked but the form state never saw it: toggle for real
    page.get_by_label("privacy statement").uncheck()
    page.get_by_label("privacy statement").check()
    page.get_by_role("button", name="Submit", exact=True).click()
    expect(page.locator("#confirmation-id")).to_have_text(re.compile(r"^TB-[0-9A-F]{8}$"))
    snap = bed.snapshot(run_id)
    assertions.assert_expectations(
        SC, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )
