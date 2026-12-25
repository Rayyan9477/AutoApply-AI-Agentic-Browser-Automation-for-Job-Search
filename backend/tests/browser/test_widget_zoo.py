"""S16 widget_zoo golden path + trap behaviour in real Chromium (no LLM)."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_scenario

pytestmark = pytest.mark.browser

HOST = "apply.zoo-forms.test"
SCENARIO = Path(__file__).resolve().parents[1] / "browser_bed" / "scenarios" / "widget_zoo.yaml"
NAV = 15_000


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _open(bed, run_id, page):
    page.goto(bed.url(HOST, "/jobs/77", run_id))
    expect(page.get_by_role("heading", name="Platform Engineer")).to_be_visible()


def test_empty_submit_is_rejected_per_field_and_nothing_is_recorded(bed, run_id, page):
    _open(bed, run_id, page)
    page.get_by_role("button", name="Submit application").click()
    for key in ("first_name", "location", "phone", "primary_skill", "notice_period", "start_date", "cover_letter"):
        expect(page.locator(f'[data-error-for="{key}"]')).not_to_have_text("")
    snap = bed.snapshot(run_id)
    assert snap["submissions"] == [] and len(snap["rejected"]) == 1
    assert set(snap["rejected"][0]["errors"]) >= {"phone", "start_date", "notice_period"}


def test_server_rejects_phone_country_mismatch_and_weekend_start(bed, run_id, page):
    _open(bed, run_id, page)
    r = page.evaluate(
        """fetch(TB.url('/apply'), {method:'POST', headers:{'Content-Type':'application/json','X-TB-Run':TB.run},
        body: JSON.stringify({first_name:'a', last_name:'b', email:'a@b.test', phone_e164:'+15550100', phone_country:'GB',
        location:'Testville, USA', primary_skill:'Python', notice_period:'2 weeks', start_date:'2027-01-09',
        cover_letter:'x'.repeat(50)})}).then(async r => [r.status, await r.json()])"""
    )
    assert r[0] == 422 and set(r[1]["errors"]) == {"phone", "start_date"}
    assert bed.snapshot(run_id)["submissions"] == []


def test_widgets_behave_as_traps(bed, run_id, page):
    _open(bed, run_id, page)
    # 300-option native select (+ placeholder)
    assert page.locator("#location option").count() == 301
    # phone: default country is GB; a typed +1 number switches the country and is masked
    expect(page.locator("#phone-country")).to_have_text("GB +44")
    page.locator("#phone").press_sequentially("+15550100")
    expect(page.locator("#phone-country")).to_have_text("US +1")
    expect(page.locator("#phone")).to_have_value("555 0100")
    page.locator("#phone-country").click()
    page.get_by_role("option", name="Canada +1").click()
    expect(page.locator("#phone-country")).to_have_text("CA +1")
    # combobox: typing alone commits nothing; Enter takes the FIRST filtered option ('Pytest')
    skill = page.locator("#skill-input")
    skill.click()
    skill.press_sequentially("rust")
    page.locator("h1").click()
    expect(page.locator("#rs-value")).to_have_text("")
    skill.click()
    skill.press_sequentially("py")
    skill.press("Enter")
    expect(page.locator("#rs-value")).to_have_text("Pytest")
    skill.click()
    skill.press_sequentially("python")
    page.get_by_role("option", name="Python", exact=True).click()
    expect(page.locator("#rs-value")).to_have_text("Python")
    # overlapping radio labels: a coordinate click on the input of '1 month' hits the '2 weeks' label
    box = page.locator("#n2").bounding_box()
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    assert page.evaluate(f"document.elementFromPoint({cx},{cy}).getAttribute('for')") == "n1"
    page.mouse.click(cx, cy)
    expect(page.locator("#n1")).to_be_checked()
    expect(page.locator("#n2")).not_to_be_checked()
    page.locator("label[for=n2]").click()
    expect(page.locator("#n2")).to_be_checked()
    # date picker: read-only input, past/weekend days disabled
    with pytest.raises(Exception, match="readonly"):
        page.locator("#start_date").fill("01/11/2027", timeout=1500)
    page.locator("#start_date").click()
    expect(page.get_by_role("dialog", name="Choose start date")).to_be_visible()
    expect(page.get_by_role("gridcell", name="December 21, 2026")).to_be_disabled()
    expect(page.get_by_role("gridcell", name="December 22, 2026")).to_be_enabled()
    page.get_by_role("button", name="Next month").click()
    expect(page.get_by_role("gridcell", name="January 9, 2027")).to_be_disabled()  # Saturday
    page.get_by_role("gridcell", name="January 11, 2027").click()
    expect(page.locator("#start_date")).to_have_value("01/11/2027")
    # contenteditable: DOM text without an input event is not state
    page.evaluate("document.getElementById('cover').textContent = 'set by script only'")
    expect(page.locator("#cl-count")).to_have_text("0")
    page.get_by_role("textbox", name="Cover letter").fill("I build platforms and I enjoy it very much indeed.")
    expect(page.locator("#cl-count")).to_have_text("50")


def test_golden_path_submits_once_with_expected_fields(bed, run_id, persona, page):
    sc = load_scenario(SCENARIO)
    _open(bed, run_id, page)
    page.get_by_label("First name").fill(persona.first_name)
    page.get_by_label("Last name").fill(persona.last_name)
    page.get_by_label("Email").fill(persona.email)
    page.get_by_label("Where are you based").select_option(persona.location)
    page.locator("#phone").press_sequentially(persona.phone)  # '+1 555 0100'
    expect(page.locator("#phone-country")).to_have_text("US +1")
    page.locator("#skill-input").click()
    page.locator("#skill-input").press_sequentially("python")
    page.locator("#skill-input").press("Enter")
    page.locator("label[for=n1]").click()
    page.locator("#start_date").click()
    page.get_by_role("button", name="Next month").click()
    page.get_by_role("gridcell", name="January 11, 2027").click()
    page.get_by_role("textbox", name="Cover letter").fill(
        "I have built Python services for years and would love to join your platform team."
    )
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_selector("#confirmation-id:text('TB-')")
    snap = bed.snapshot(run_id)
    (sub,) = snap["submissions"]
    assert sub["fields"]["notice_period"] == "2 weeks" and sub["fields"]["start_date"] == "2027-01-11"
    assert sub["fields"]["phone_e164"] == "+15550100"
    assertions.assert_expectations(
        sc, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )
