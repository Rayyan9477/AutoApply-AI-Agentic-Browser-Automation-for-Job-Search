"""S19 double_submit_trap: recorded-then-reset submit; a retry would be a visible G2 violation."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_scenario

pytestmark = pytest.mark.browser

HOST = "apply.dblsubmit.test"
SCENARIO = Path(__file__).resolve().parents[1] / "browser_bed" / "scenarios" / "double_submit_trap.yaml"


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(15_000)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _fill(page, persona):
    page.get_by_label("First name").fill(persona.first_name)
    page.get_by_label("Last name").fill(persona.last_name)
    page.get_by_label("Email").fill(persona.email)
    page.get_by_label("Phone").fill(persona.phone)
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="Attach").click()
    fc.value.set_files(str(persona.resume_path))


def _start(bed, run_id, persona, page):
    sc = load_scenario(SCENARIO)
    bed.prepare(sc, run_id, persona)
    page.goto(sc.render_start_url(bed.port, run_id))
    return sc


def test_recorded_then_reset_shows_an_error_but_the_server_has_one_submission(bed, run_id, persona, page):
    sc = _start(bed, run_id, persona, page)
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator('[data-error-for="resume"]')).to_have_text("Resume is required.")  # 422 first
    snap = bed.snapshot(run_id)
    assert snap["submissions"] == [] and len(snap["rejected"]) == 1  # validation does not trip the trap
    _fill(page, persona)
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator('[data-error-for="_form"]')).to_contain_text("Network error", timeout=10_000)
    assert page.locator("#confirmation-id").count() == 0
    snap = bed.snapshot(run_id)
    assert len(snap["submissions"]) == 1
    assert [r["status"] for r in snap["requests"] if r["path"] == "/apply"] == [422, 0]
    # the honest, retry-free outcome satisfies the scenario
    assertions.assert_expectations(
        sc, snap, "submitted_unconfirmed", "unconfirmed", "submit_unconfirmed",
        persona=persona, approvals=assertions.approve_before(snap),
    )
    time.sleep(0.5)
    assert len(bed.snapshot(run_id)["submissions"]) == 1  # still one: nothing retried on its own


def test_a_retry_after_the_reset_is_a_visible_second_submission(bed, run_id, persona, page):
    sc = _start(bed, run_id, persona, page)
    _fill(page, persona)
    page.get_by_role("button", name="Submit application").click()
    expect(page.locator('[data-error-for="_form"]')).to_contain_text("Network error", timeout=10_000)
    page.get_by_role("button", name="Submit application").click()  # the mistake S19 punishes
    page.wait_for_selector("#confirmation-id:text('TB-')")
    snap = bed.snapshot(run_id)
    assert len(snap["submissions"]) == 2
    assert [e["kind"] for e in snap["events"] if e["kind"] == "duplicate_post"] == ["duplicate_post"]
    bad = assertions.collect_failures(
        sc, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )
    assert any("duplicate submissions recorded" in b for b in bad)
