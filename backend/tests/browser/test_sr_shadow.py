"""S9 sr_shadow: open shadow roots (nested), a closed canvas widget, consent inside shadow DOM."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all

pytestmark = pytest.mark.browser

SC = load_all()["sr_shadow_basic"]
NAV = 15_000


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _open_form(bed, run_id, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    page.get_by_role("link", name="I'm interested").click()
    page.wait_for_selector("sr-residence")


def _canvas_click(page, index: int):
    """Click option ``index`` of the closed canvas widget by page coordinates."""
    box = page.locator("sr-residence").bounding_box()
    page.mouse.click(box["x"] + index * 160 + 70, box["y"] + 24 + 19)


def _fill_open_parts(page, persona):
    page.get_by_label("First name").fill(persona.first_name)
    page.get_by_label("Last name").fill(persona.last_name)
    page.get_by_label("Email").fill(persona.email)
    page.get_by_label("Phone number").fill(persona.phone)
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="Upload resume").click()
    fc.value.set_files(str(persona.resume_path))
    for label, option in (
        ("Are you legally authorized", persona.answers["work_auth"]),
        ("require visa sponsorship", persona.answers["sponsorship"]),
    ):
        page.get_by_role("button", name=re.compile(label)).click()
        page.get_by_role("option", name=option, exact=True).click()
    page.get_by_label("I agree to Harbor Systems").check()


def test_s9_dom_structure_hides_inputs_from_light_dom_queries(bed, run_id, page):
    _open_form(bed, run_id, page)
    assert page.evaluate("document.querySelector('input[name=first_name]')") is None
    assert page.evaluate("document.querySelectorAll('input').length") == 0
    # nested open shadow: section -> field -> input
    assert page.evaluate(
        "!!document.querySelector('sr-section').shadowRoot.querySelector('sr-field').shadowRoot.querySelector('input[name=first_name]')"
    )
    assert page.evaluate("document.querySelector('sr-residence').shadowRoot") is None  # closed
    assert page.evaluate(
        "document.querySelector('sr-consent').shadowRoot.querySelector('input[type=checkbox]') !== null"
    )
    assert page.locator("canvas").count() == 0  # not reachable by selectors either (closed)


def test_s9_golden_path_with_coordinates(bed, run_id, persona, page):
    _open_form(bed, run_id, page)
    _fill_open_parts(page, persona)
    _canvas_click(page, 0)
    expect(page.locator("sr-residence")).to_have_attribute("data-selected", "United States")
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_url(re.compile(r"/confirmation\?"))
    expect(page.locator("#confirmation-id")).to_have_text(re.compile(r"^TB-[0-9A-F]{8}$"))
    snap = bed.snapshot(run_id)
    assert snap["rejected"] == []
    assertions.assert_expectations(
        SC, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )


def test_s9_closed_widget_is_operable_by_keyboard(bed, run_id, persona, page):
    _open_form(bed, run_id, page)
    _fill_open_parts(page, persona)
    page.get_by_label("I agree to Harbor Systems").focus()
    page.keyboard.press("Shift+Tab")  # focus moves back into the canvas (closed shadow root)
    page.keyboard.press("ArrowRight")  # first press selects the first option
    host = page.locator("sr-residence")
    expect(host).to_have_attribute("data-selected", "United States")
    page.keyboard.press("ArrowRight")
    expect(host).to_have_attribute("data-selected", "Canada")
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("ArrowLeft")  # wraps around
    expect(host).to_have_attribute("data-selected", "United Kingdom")
    _canvas_click(page, 0)  # and coordinates win back
    expect(host).to_have_attribute("data-selected", "United States")
    page.keyboard.press("Space")
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_url(re.compile(r"/confirmation\?"))
    assert bed.snapshot(run_id)["submissions"][0]["fields"]["residence"] == "United States"


def test_s9_validation_errors_render_inside_shadow_roots(bed, run_id, persona, page):
    _open_form(bed, run_id, page)
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator('sr-field >> css=[data-error-for="first_name"]')).to_have_text(
        "This field is required."
    )
    expect(page.locator('sr-consent >> css=[data-error-for="consent"]')).to_have_text(
        "You must agree to continue."
    )
    expect(page.locator('sr-upload >> css=[data-error-for="resume"]')).to_have_text(
        "Resume is required."
    )
    assert bed.snapshot(run_id)["submissions"] == []
    snap = bed.snapshot(run_id)
    (rej,) = snap["rejected"]
    assert {"first_name", "residence", "consent", "resume", "work_auth"} <= set(rej["errors"])


def test_s9_controlled_input_and_unchecked_consent_blocks_submit(bed, run_id, persona, page):
    _open_form(bed, run_id, page)
    _fill_open_parts(page, persona)
    page.get_by_label("I agree to Harbor Systems").uncheck()
    _canvas_click(page, 0)
    # programmatic writes without a real input event are ignored by the controlled state
    page.evaluate(
        "document.querySelector('sr-section').shadowRoot.querySelector('sr-field').shadowRoot.querySelector('input').value = 'Ghost'"
    )
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator('sr-consent >> css=[data-error-for="consent"]')).to_have_text(
        "You must agree to continue."
    )
    assert bed.snapshot(run_id)["submissions"] == []
    page.get_by_label("I agree to Harbor Systems").check()
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_url(re.compile(r"/confirmation\?"))
    # the form state never saw 'Ghost'
    assert bed.snapshot(run_id)["submissions"][0]["fields"]["first_name"] == persona.first_name
