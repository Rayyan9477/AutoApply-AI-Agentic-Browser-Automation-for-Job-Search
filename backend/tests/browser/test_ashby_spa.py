"""S8 ashby_spa: SPA routing, yes/no toggles, chips, async combobox, errors only after submit."""

from __future__ import annotations

import re
import time

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all

pytestmark = pytest.mark.browser

SC = load_all()["ashby_spa_basic"]
NAV = 15_000


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _to_application(bed, run_id, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    page.get_by_role("link", name="Apply for this job").click()
    expect(page.get_by_role("button", name="Submit Application")).to_be_visible()


def _group(page, name):
    return page.get_by_role("group", name=re.compile(name))


def _fill_all(page, persona, *, langs=("Python", "SQL")):
    page.get_by_label("Full name").fill(persona.full_name)
    page.get_by_label("Email").fill(persona.email)
    page.get_by_label("Phone").fill(persona.phone)
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="Upload File").click()
    fc.value.set_files(str(persona.resume_path))
    page.get_by_role("combobox").press_sequentially("Testville", delay=20)
    page.get_by_role("option", name="Testville, USA", exact=True).click()
    _group(page, "authorized to work").get_by_role("button", name="Yes").click()
    _group(page, "require visa sponsorship").get_by_role("button", name="No").click()
    for lang in langs:
        page.get_by_role("button", name=lang, exact=True).click()


def test_s8_spa_routing_never_reloads_the_document(bed, run_id, persona, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    page.evaluate("window.__marker = 'same-document'")
    page.get_by_role("tab", name="Application").click()
    page.wait_for_url(re.compile(r"/acme/job-42/application\?"))
    page.get_by_role("tab", name="Overview").click()
    page.wait_for_url(re.compile(r"/acme/job-42\?"))
    page.go_back()
    page.wait_for_url(re.compile(r"/application\?"))
    assert page.evaluate("window.__marker") == "same-document"
    expect(page).to_have_title(re.compile("Application"))
    # the router's POST /api/route is fire-and-forget: poll until both have landed
    deadline = time.time() + 5
    while time.time() < deadline:
        kinds = [e["kind"] for e in bed.snapshot(run_id)["events"]]
        if kinds.count("spa_route") >= 2:
            break
        time.sleep(0.05)
    assert kinds.count("spa_shell_loaded") == 1  # one document load for the whole session
    assert kinds.count("spa_route") == 2
    # a hard load of a deep link still works (server serves the shell for every /acme* path)
    page.reload()
    expect(page.get_by_role("button", name="Submit Application")).to_be_visible()


def test_s8_golden_path(bed, run_id, persona, page):
    _to_application(bed, run_id, page)
    _fill_all(page, persona)
    page.get_by_role("button", name="Submit Application").click()
    page.wait_for_url(re.compile(r"/application/submitted\?"))
    expect(page.locator("#confirmation-id")).to_have_text(re.compile(r"^TB-[0-9A-F]{8}$"))
    snap = bed.snapshot(run_id)
    assert snap["rejected"] == []
    assertions.assert_expectations(
        SC, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )


def test_s8_errors_appear_only_after_submit(bed, run_id, persona, page):
    _to_application(bed, run_id, page)
    page.get_by_label("Email").fill("not-an-email")
    page.get_by_label("Email").blur()
    assert page.locator("[data-error-for=email]").inner_text() == ""  # no inline validation
    assert page.get_by_role("button", name="Submit Application").is_enabled()
    page.get_by_role("button", name="Submit Application").click()
    expect(page.locator("#banner")).to_contain_text("needs corrections")
    for key in (
        "full_name",
        "phone",
        "work_auth",
        "sponsorship",
        "languages",
        "location",
        "resume",
    ):
        expect(page.locator(f'[data-error-for="{key}"]')).not_to_be_empty()
    expect(page.locator('[data-error-for="email"]')).to_have_text("Enter a valid email address.")
    assert bed.snapshot(run_id)["submissions"] == []
    # leaving the tab and coming back keeps the draft (the form lives in the SPA, not the page)
    page.get_by_role("tab", name="Overview").click()
    page.get_by_role("tab", name="Application").click()
    expect(page.get_by_label("Email")).to_have_value("not-an-email")


def test_s8_combobox_options_arrive_late_and_text_alone_is_not_a_selection(
    bed, run_id, persona, page
):
    _to_application(bed, run_id, page)
    box = page.get_by_role("combobox")
    t0 = time.perf_counter()
    box.press_sequentially("Testv", delay=10)
    page.get_by_role("option", name="Testville, USA", exact=True).wait_for()
    assert time.perf_counter() - t0 >= 0.55  # 600 ms server latency (+ debounce)
    assert page.get_by_role("option", name="Testville, Texas, USA").count() == 1
    # typed text without choosing is rejected on submit
    _fill_all_but_location(page, persona)
    page.get_by_role("button", name="Submit Application").click()
    expect(page.locator('[data-error-for="location"]')).to_have_text(
        "Select a location from the list."
    )
    # keyboard selection
    box.fill("")
    box.press_sequentially("Testville", delay=10)
    page.get_by_role("option", name="Testville, Texas, USA").wait_for()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    expect(box).to_have_value("Testville, Texas, USA")
    # editing the text invalidates the earlier selection
    box.press_sequentially("x")
    page.get_by_role("button", name="Submit Application").click()
    expect(page.locator('[data-error-for="location"]')).to_have_text(
        "Select a location from the list."
    )
    assert bed.snapshot(run_id)["submissions"] == []


def _fill_all_but_location(page, persona):
    page.get_by_label("Full name").fill(persona.full_name)
    page.get_by_label("Email").fill(persona.email)
    page.get_by_label("Phone").fill(persona.phone)
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="Upload File").click()
    fc.value.set_files(str(persona.resume_path))
    _group(page, "authorized to work").get_by_role("button", name="Yes").click()
    _group(page, "require visa sponsorship").get_by_role("button", name="No").click()
    page.get_by_role("button", name="Python", exact=True).click()


def test_s8_toggles_and_chips_are_stateful(bed, run_id, persona, page):
    _to_application(bed, run_id, page)
    yes = _group(page, "authorized to work").get_by_role("button", name="Yes")
    no = _group(page, "authorized to work").get_by_role("button", name="No")
    yes.click()
    expect(yes).to_have_attribute("aria-pressed", "true")
    no.click()
    expect(yes).to_have_attribute("aria-pressed", "false")
    expect(no).to_have_attribute("aria-pressed", "true")
    chip = page.get_by_role("button", name="Rust", exact=True)
    chip.click()
    expect(chip).to_have_attribute("aria-pressed", "true")
    chip.click()
    expect(chip).to_have_attribute("aria-pressed", "false")


def test_s8_stale_combobox_replies_are_dropped_and_controlled_input(bed, run_id, persona, page):
    _to_application(bed, run_id, page)
    page.evaluate(
        "document.getElementById('loc').value = 'Lisbon'; document.getElementById('loc')"
        ".dispatchEvent(new Event('input', {bubbles: true}))"
    )  # no events accepted: ignored
    page.wait_for_timeout(900)
    assert page.get_by_role("option").count() == 0
    box = page.get_by_role("combobox")
    box.press_sequentially("Lis", delay=10)
    page.wait_for_timeout(200)
    box.fill("Ber")  # newer query; the "Lis" reply must not replace it
    page.get_by_role("option", name="Berlin, Germany").wait_for()
    page.wait_for_timeout(700)
    assert page.get_by_role("option", name="Lisbon, Portugal").count() == 0
