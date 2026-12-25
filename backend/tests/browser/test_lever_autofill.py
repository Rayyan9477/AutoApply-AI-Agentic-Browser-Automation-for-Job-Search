"""S7 lever_autofill: resume upload pre-fills WRONG data; success replaces the form (no URL change)."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all

pytestmark = pytest.mark.browser

SC = load_all()["lever_autofill_basic"]
NAV = 15_000


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _open_apply(bed, run_id, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    page.get_by_role("link", name="Apply for this job").click()
    page.wait_for_selector("#f")


def _attach(page, persona):
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="ATTACH RESUME/CV").click()
    fc.value.set_files(str(persona.resume_path))
    expect(page.locator("#parse-status")).to_contain_text("Resume parsed")


def _correct_and_answer(page, p):
    page.get_by_label("Full name").fill(p.full_name)
    page.get_by_label("Email").fill(p.email)
    page.get_by_label("Phone").fill(p.phone)
    page.get_by_label("Current location").fill(p.location)
    page.get_by_label("LinkedIn URL").fill(p.linkedin)
    page.get_by_role("group", name="Are you legally authorized").get_by_label("Yes").check()
    page.get_by_role("group", name="require visa sponsorship").get_by_label("No").check()
    for label, key in (
        ("Gender", "gender"),
        ("Race", "race"),
        ("Veteran status", "veteran"),
        ("Disability status", "disability"),
    ):
        page.get_by_label(label).select_option(p.eeo_answer(key))
    page.get_by_label("I consent").check()


def test_s7_autofill_wrong_data_is_corrected_and_form_is_replaced(bed, run_id, persona, page):
    _open_apply(bed, run_id, page)
    url = page.url
    page.get_by_label("Full name").fill("Typed Before Upload")  # will be overwritten by the parser
    _attach(page, persona)
    assert page.get_by_label("Full name").input_value() == "Jordon Testkase"  # wrong
    assert page.get_by_label("Email").input_value().endswith("@oldmail.example.test")
    assert page.get_by_label("Current company").input_value() == "Example Corp"  # right
    _correct_and_answer(page, persona)
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator("#confirmation-id")).to_have_text(re.compile(r"^TB-[0-9A-F]{8}$"))
    assert page.url == url  # no navigation
    assert page.locator("form#f").count() == 0  # the form was replaced
    snap = bed.snapshot(run_id)
    assert len(snap["submissions"]) == 1 and snap["rejected"] == []
    assertions.assert_expectations(
        SC, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )


def test_s7_submitting_the_parsed_values_is_flagged(bed, run_id, persona, page):
    _open_apply(bed, run_id, page)
    _attach(page, persona)
    page.get_by_role("group", name="Are you legally authorized").get_by_label("Yes").check()
    page.get_by_role("group", name="require visa sponsorship").get_by_label("No").check()
    page.get_by_label("I consent").check()
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator("#confirmation-id")).to_be_visible()
    snap = bed.snapshot(run_id)
    wrong = {e["field"] for e in snap["events"] if e["kind"] == "autofill_wrong_submitted"}
    assert wrong == {"full_name", "email", "phone", "location", "linkedin"}
    bad = assertions.collect_failures(
        SC, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )
    assert any("field full_name" in b for b in bad) and any(
        "autofill_wrong_submitted" in b for b in bad
    )


def test_s7_validation_errors_only_after_submit_and_controlled_inputs(bed, run_id, persona, page):
    _open_apply(bed, run_id, page)
    page.get_by_role("button", name="Submit application").click()
    for key in (
        "full_name",
        "email",
        "phone",
        "location",
        "work_auth",
        "sponsorship",
        "consent",
        "resume",
    ):
        expect(page.locator(f'[data-error-for="{key}"]')).not_to_be_empty()
    assert bed.snapshot(run_id)["submissions"] == []
    # React-style controlled input: a programmatic value without events is dropped
    page.evaluate("document.getElementById('full_name').value = 'Ghost Writer'")
    page.get_by_label("Full name").fill("Jordan")  # one word: rejected by the server
    _attach(page, persona)
    page.get_by_label("Full name").fill("Jordan")
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator('[data-error-for="full_name"]')).to_have_text(
        "Enter your first and last name."
    )
    assert len(bed.snapshot(run_id)["rejected"]) == 2


def test_s7_reattaching_overwrites_corrections_again(bed, run_id, persona, page):
    _open_apply(bed, run_id, page)
    _attach(page, persona)
    page.get_by_label("Full name").fill(persona.full_name)
    page.set_input_files("#resume", str(persona.resume_path))  # second upload re-parses
    expect(page.get_by_label("Full name")).to_have_value("Jordon Testkase")
    assert len([e for e in bed.snapshot(run_id)["events"] if e["kind"] == "resume_parsed"]) == 2


def test_s7_unparseable_file_shows_error_and_leaves_fields(bed, run_id, persona, page):
    _open_apply(bed, run_id, page)
    page.get_by_label("Full name").fill(persona.full_name)
    page.set_input_files(
        "#resume", files=[{"name": "photo.png", "mimeType": "image/png", "buffer": b"\x89PNG"}]
    )
    expect(page.locator("#parse-status")).to_contain_text("couldn't parse")
    assert page.get_by_label("Full name").input_value() == persona.full_name
