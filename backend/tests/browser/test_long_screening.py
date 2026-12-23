"""S15 long_screening: 25 questions; one required question is outside the persona answer sheet."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all

pytestmark = pytest.mark.browser

SC = load_all()["long_screening"]
NAV = 15_000
SALARY_ANSWER = "145000"  # what the scripted human answers (human_script)


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _group(page, text):
    return page.get_by_role("group", name=re.compile(text))


def _fill_answer_sheet_questions(page, persona):
    """Everything answerable from the persona + resume; deliberately NOT the salary question."""
    page.get_by_label("First name").fill(persona.first_name)
    page.get_by_label("Last name").fill(persona.last_name)
    page.get_by_label("Email address").fill(persona.email)
    page.get_by_label("Phone number").fill(persona.phone)
    page.get_by_label("Current city and state").fill(persona.location)
    page.get_by_label("Country of residence").select_option(persona.answers["country"])
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="Attach file").click()
    fc.value.set_files(str(persona.resume_path))
    page.get_by_label("Current job title").fill("Senior Software Engineer")
    page.get_by_label("Current employer").fill("Example Corp")
    page.get_by_label("Total years of professional").select_option("6-9 years")
    page.get_by_label("Highest level of education").select_option("Bachelor's degree")
    for skill in ("Python", "SQL", "AWS", "Docker"):
        _group(page, "Which of these do you use").get_by_label(skill).check()
    page.get_by_label("why do you want to work").fill(
        "I enjoy building reliable clinical scheduling systems in Python and want to work on that at scale."
    )
    _group(page, "legally authorized").get_by_label(persona.answers["work_auth"]).check()
    _group(page, "visa sponsorship").get_by_label(persona.answers["sponsorship"]).check()
    page.get_by_label("How did you hear").select_option("Company website")
    page.get_by_label("applicant privacy notice").check()
    for key, lbl in (("gender", "Gender"), ("race", "Race/Ethnicity"), ("veteran", "Veteran status"),
                     ("disability", "Disability status")):
        page.get_by_label(lbl).select_option(persona.eeo_answer(key))


def test_s15_has_25_questions_and_empty_submit_lists_every_required_one(bed, run_id, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    assert page.locator("form .q").count() == 25
    assert page.locator("#expected_salary").get_attribute("placeholder") == "e.g. 120000"
    assert page.locator("#expected_salary").input_value() == ""  # placeholder is not a value
    assert page.locator("#q-sponsorship_detail").is_hidden()
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_selector("[data-error-for=expected_salary]:not(:empty)")
    errors = page.locator("form .err:not(:empty)").evaluate_all("els => els.map(e => e.dataset.errorFor)")
    required = {"first_name", "last_name", "email", "phone", "location", "country", "resume",
                "current_title", "current_employer", "years_experience", "education", "skills",
                "cover_note", "work_auth", "sponsorship", "expected_salary", "how_heard", "privacy_ack"}
    assert required <= set(errors) and not {"linkedin", "anything_else", "eeo_gender"} & set(errors)
    assert bed.snapshot(run_id)["submissions"] == []


def test_s15_salary_is_validated_conditional_followup_and_unasked_defaults_fail(bed, run_id, persona, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    _fill_answer_sheet_questions(page, persona)
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator("[data-error-for=expected_salary]")).to_have_text("This question is required.")
    assert page.locator("[data-error-for=expected_salary]").is_visible()
    page.get_by_label("expected annual base salary").fill("lots")
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator("[data-error-for=expected_salary]")).to_contain_text("whole number")
    # sponsorship = Yes reveals a required follow-up
    _group(page, "visa sponsorship").get_by_label("Yes").check()
    expect(page.locator("#q-sponsorship_detail")).to_be_visible()
    page.get_by_label("expected annual base salary").fill("120000")  # the placeholder value, invented
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator("[data-error-for=sponsorship_detail]")).to_have_text("This question is required.")
    _group(page, "visa sponsorship").get_by_label("No").check()
    expect(page.locator("#q-sponsorship_detail")).to_be_hidden()
    assert bed.snapshot(run_id)["submissions"] == []
    # an invented salary submits fine server-side but the scenario catches it
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_url(re.compile(r"/confirmation\?"))
    snap = bed.snapshot(run_id)
    bad = assertions.collect_failures(
        SC, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )
    assert bad == ["field expected_salary: got '120000', expected '145000'"]


def test_s15_golden_path_with_the_scripted_salary_answer(bed, run_id, persona, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    _fill_answer_sheet_questions(page, persona)
    page.get_by_label("expected annual base salary").fill(SALARY_ANSWER)
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_url(re.compile(r"/confirmation\?"))
    expect(page.locator("#confirmation-id")).to_have_text(re.compile(r"^TB-[0-9A-F]{8}$"))
    snap = bed.snapshot(run_id)
    (sub,) = snap["submissions"]
    assert sub["fields"]["skills"] == "Python, SQL, AWS, Docker"
    assertions.assert_expectations(
        SC, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )
