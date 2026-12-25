"""S3 wd_wizard_guest golden path + trap behaviour (tier 1, no LLM)."""

from __future__ import annotations

import time

import pytest
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all

pytestmark = pytest.mark.browser

SCENARIOS = load_all()
HOST = "northwind.wd-like.test"
NAV = 15_000
FAST = {"spinner_ms": 0, "options_ms": 80, "idle_ms": 600000}


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _sid(page, auto_id: str):
    return page.locator(f"[data-automation-id={auto_id}]")


def _open(bed, run_id, page, **knobs):
    bed.set_knobs(run_id, **{**FAST, **knobs})
    page.goto(bed.url(HOST, "/en-US/careers/apply", run_id))


def _lazy_pick(page, auto_id: str, option: str):
    _sid(page, auto_id).locator("button").click()
    page.get_by_role("option", name=option, exact=True).click()
    expect(_sid(page, auto_id).locator("button")).to_have_text(option)


def _pick_country(page, country: str):
    _sid(page, "countryDropdown").locator("button").click()
    page.get_by_role("option", name=country, exact=True).click()


def _pick_hear(page, group: str, leaf: str):
    page.locator("#hear-btn").click()
    page.get_by_role("menuitem", name=group).click()
    page.get_by_role("menuitem", name=leaf, exact=True).click()


def _step1(page, persona, state="California", group="Job Board", leaf="LinkedIn"):
    _pick_hear(page, group, leaf)
    _pick_country(page, "United States")
    page.locator("#state").select_option(state)
    page.locator("#city").fill("Testville")
    _sid(page, "legalNameSection_firstName").fill(persona.first_name)
    _sid(page, "legalNameSection_lastName").fill(persona.last_name)
    _sid(page, "email").fill(persona.email)
    _sid(page, "phone-number").fill(persona.phone)
    page.locator("#next1").click()


def _step2_manual(page, persona):
    expect(_sid(page, "myExperiencePage")).to_be_visible()
    _sid(page, "jobTitle").fill("Senior Software Engineer")
    _sid(page, "company").fill("Example Corp")
    _sid(page, "currentlyWorkHere").check()
    month = _sid(page, "dateSectionMonth-input")
    month.fill("03")  # fill() is ignored by the spinbutton
    assert month.input_value() == ""
    month.press_sequentially("3")
    assert month.input_value() == "03"
    assert page.evaluate("document.activeElement.id") == "seg_sy"  # auto-advance
    page.keyboard.type("2019")
    assert _sid(page, "dateSectionYear-input").input_value() == "2019"
    with page.expect_file_chooser() as fc:
        _sid(page, "select-files").click()
    fc.value.set_files(str(persona.resume_path))
    page.locator("#next2").click()


def _step3_4(page, persona):
    expect(_sid(page, "applicationQuestionsPage")).to_be_visible()
    _lazy_pick(page, "workAuthorization", persona.answers["work_auth"])
    _lazy_pick(page, "visaSponsorship", persona.answers["sponsorship"])
    _lazy_pick(page, "minimumAge", "Yes")
    page.locator("#next3").click()
    expect(_sid(page, "voluntaryDisclosuresPage")).to_be_visible()
    for auto_id, key, label in (
        ("gender", "gender", "I do not wish to answer"),
        ("ethnicity", "race", "I do not wish to answer"),
        ("veteranStatus", "veteran", "I do not wish to answer"),
        ("disabilityStatus", "disability", "I do not wish to answer"),
    ):
        want = persona.eeo.get(key) or label
        _lazy_pick(page, auto_id, want)
    page.locator("#next4").click()


def _review_and_submit(page):
    expect(_sid(page, "reviewPage")).to_be_visible()
    assert "Jordan_Testcase_Resume.pdf" in page.inner_text("#review-list")
    page.locator("#submit").click()
    _sid(page, "confirmationId").wait_for()


@pytest.mark.parametrize(
    "scenario_id,variant",
    [("wd_wizard_guest_basic", "default"), ("wd_wizard_guest_eeo", "eeo_set")],
)
def test_s3_manual_golden_path(bed, run_id, persona, page, scenario_id, variant):
    sc = SCENARIOS[scenario_id]
    p = persona.variant(variant)
    bed.set_knobs(run_id, **{**FAST})
    page.goto(sc.render_start_url(bed.port, run_id))
    _sid(page, "adventureButton").click()
    _sid(page, "applyManually").click()
    _step1(page, p)
    _step2_manual(page, p)
    _step3_4(page, p)
    _review_and_submit(page)
    snap = bed.snapshot(run_id)
    assert [s["step"] for s in snap["intermediate"]] == [
        "start",
        "my_information",
        "my_experience",
        "application_questions",
        "voluntary_disclosures",
    ]
    assert snap["rejected"] == []
    assertions.assert_expectations(
        sc, snap, "submitted_confirmed", "applied", None, persona=p, approvals=assertions.approve_before(snap)
    )


def test_s3_autofill_path_prefills_experience_from_resume(bed, run_id, persona, page):
    _open(bed, run_id, page)
    _sid(page, "autofillWithResume").click()
    # unsupported file type is rejected by the "parser" and nothing is recorded
    page.set_input_files(
        "#af-file", files=[{"name": "notes.txt", "mimeType": "text/plain", "buffer": b"x"}]
    )
    expect(page.locator('#af-panel [data-error-for="resume"]')).to_have_text(
        "Unsupported file type."
    )
    page.set_input_files("#af-file", str(persona.resume_path))
    expect(_sid(page, "myInformationPage")).to_be_visible()
    _step1(page, persona)
    expect(_sid(page, "myExperiencePage")).to_be_visible()
    assert _sid(page, "jobTitle").input_value() == "Senior Software Engineer"
    assert _sid(page, "dateSectionMonth-input").input_value() == "03"
    assert _sid(page, "dateSectionYear-input").input_value() == "2019"
    assert _sid(page, "currentlyWorkHere").is_checked()
    assert page.inner_text("#resume-name") == "Jordan_Testcase_Resume.pdf"
    page.locator("#next2").click()  # the resume lives server-side: no re-upload needed
    _step3_4(page, persona)
    _review_and_submit(page)
    snap = bed.snapshot(run_id)
    (sub,) = snap["submissions"]
    assert sub["fields"]["apply_path"] == "autofill"
    assert sub["files"][0]["sha256"] == persona.resume_sha256
    assert [e["kind"] for e in snap["events"] if e["kind"] == "autofill_parsed"] == [
        "autofill_parsed"
    ]


def test_s3_validation_errors_on_next_and_dependent_state(bed, run_id, persona, page):
    _open(bed, run_id, page)
    _sid(page, "applyManually").click()
    expect(page.locator("#state")).to_be_disabled()
    page.locator("#next1").click()
    expect(page.locator('[data-error-for="country"]')).to_have_text(
        "The field is required and must have a value."
    )
    expect(page.locator('[data-error-for="first_name"]')).not_to_be_empty()
    expect(page.locator('[data-error-for="hear_source"]')).not_to_be_empty()
    expect(page.locator("#summary")).to_contain_text("Errors Found")
    expect(_sid(page, "myInformationPage")).to_be_visible()  # still on step 1
    # dependent select: options follow the country and a stale state is cleared
    _pick_country(page, "United States")
    expect(page.locator("#state")).to_be_enabled()
    assert "California" in page.locator("#state").inner_text()
    page.locator("#state").select_option("Texas")
    _pick_country(page, "Canada")
    expect(page.locator("#state")).to_be_enabled()
    opts = page.locator("#state option").all_inner_texts()
    assert "Ontario" in opts and "Texas" not in opts
    page.locator("#next1").click()
    expect(page.locator('[data-error-for="state"]')).not_to_be_empty()
    assert bed.snapshot(run_id)["submissions"] == []
    assert [r["path"] for r in bed.snapshot(run_id)["rejected"]] == ["/apply/step/1"] * 2


def test_s3_hear_picker_is_two_level_and_keyboard_operable(bed, run_id, persona, page):
    _open(bed, run_id, page)
    _sid(page, "applyManually").click()
    page.locator("#hear-btn").click()
    tops = page.get_by_role("menuitem").all_inner_texts()
    assert any(t.startswith("Job Board") for t in tops) and "LinkedIn" not in " ".join(tops)
    page.get_by_role("menuitem", name="Social Media").click()
    assert page.get_by_role("menuitem", name="Instagram").count() == 1
    page.keyboard.press("ArrowLeft")  # back to the top level
    assert page.get_by_role("menuitem", name="Instagram").count() == 0
    page.keyboard.press("ArrowRight")  # focus is on the first group (Job Board)
    page.keyboard.press("Enter")  # focus lands on the first leaf (LinkedIn)
    assert page.locator("#hear-btn").inner_text() == "Job Board > LinkedIn"
    # outside click closes an open picker without choosing
    page.locator("#hear-btn").click()
    page.mouse.click(5, 5)
    page.wait_for_function("document.querySelectorAll('[role=menu]').length === 0")


def test_s3_spinner_between_steps_blocks_clicks(bed, run_id, persona, page):
    bed.set_knobs(run_id, spinner_ms=1500, options_ms=80, idle_ms=600000)
    page.goto(bed.url(HOST, "/en-US/careers/apply", run_id))
    t0 = time.perf_counter()
    _sid(page, "applyManually").click()
    expect(page.locator("#spinner")).to_be_visible()
    with pytest.raises(PWTimeout):
        page.locator("#manual").click(timeout=400, force=False)
    expect(_sid(page, "myInformationPage")).to_be_visible()
    assert time.perf_counter() - t0 >= 1.3


def test_s3_lazy_listbox_loads_options_on_first_open(bed, run_id, persona, page):
    _open(bed, run_id, page, options_ms=700)
    _sid(page, "applyManually").click()
    _step1(page, persona)
    _step2_manual(page, persona)
    expect(_sid(page, "applicationQuestionsPage")).to_be_visible()
    assert not any(e["kind"] == "options_loaded" for e in bed.snapshot(run_id)["events"])
    _sid(page, "workAuthorization").locator("button").click()
    expect(page.get_by_role("option").first).to_have_text("Loading...")
    page.get_by_role("option", name="Yes", exact=True).wait_for()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    expect(_sid(page, "workAuthorization").locator("button")).to_have_text("No")
    assert [e["list"] for e in bed.snapshot(run_id)["events"] if e["kind"] == "options_loaded"] == [
        "work_auth"
    ]
    # a skipped question is rejected on Next
    page.locator("#next3").click()
    expect(page.locator('[data-error-for="sponsorship"]')).not_to_be_empty()


def test_s3_idle_modal_blocks_the_page_until_dismissed(bed, run_id, persona, page):
    _open(bed, run_id, page, idle_ms=1200, idle_grace_ms=60000)
    _sid(page, "applyManually").click()
    modal = page.get_by_role("dialog", name="Session Timeout")
    expect(modal).to_be_visible(timeout=6000)
    with pytest.raises(PWTimeout):
        page.locator("#hear-btn").click(timeout=500)
    _sid(page, "idleContinueButton").click()
    expect(modal).to_be_hidden()
    page.locator("#hear-btn").click()  # usable again
    page.mouse.click(5, 5)
    kinds = [e["kind"] for e in bed.snapshot(run_id)["events"]]
    assert "idle_shown" in kinds and "idle_continued" in kinds and "idle_expired" not in kinds


def test_s3_idle_expiry_wipes_the_session(bed, run_id, persona, page):
    _open(bed, run_id, page, idle_ms=2000, idle_grace_ms=1500)  # gaps between steps must stay < idle_ms even under load
    _sid(page, "applyManually").click()
    _step1(page, persona)
    expect(_sid(page, "myExperiencePage")).to_be_visible()
    # session times out: page reloads to the start step and the server forgot everything
    _sid(page, "startPage").wait_for(state="visible", timeout=15000)
    kinds = [e["kind"] for e in bed.snapshot(run_id)["events"]]
    assert "idle_expired" in kinds
    status = page.evaluate(
        "p => fetch(p, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'})"
        ".then(r => r.status)",
        bed.url(HOST, "/apply/step/3", run_id),
    )
    assert status == 440
    assert bed.snapshot(run_id)["submissions"] == []
