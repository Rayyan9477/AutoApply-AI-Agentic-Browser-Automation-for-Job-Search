"""S14 aggregator_handoff: aggregator -> 'Apply on company site' -> employer ATS on another registrable domain."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all

pytestmark = pytest.mark.browser

SC = load_all()["aggregator_handoff"]
NAV = 15_000


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def test_s14_handoff_leaves_the_aggregator_domain_in_the_same_tab_and_submits(bed, run_id, persona, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    assert page.url.startswith(f"http://www.jobhub-agg.test:{bed.port}/jobs/5501")
    assert page.locator("form").count() == 0  # nothing to fill on the aggregator
    page.get_by_role("link", name="Apply on company site").click()
    page.wait_for_url(re.compile(r"^http://apply\.lumen-hr\.test:\d+/orbitmed/jobs/5501"))
    assert "utm_source=jobhub" in page.url and f"tb_run={run_id}" in page.url
    assert len(page.context.pages) == 1
    page.get_by_label("First Name").fill(persona.first_name)
    page.get_by_label("Last Name").fill(persona.last_name)
    page.get_by_label("Email").fill(persona.email)
    page.get_by_label("Phone").fill(persona.phone)
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="Attach").click()
    fc.value.set_files(str(persona.resume_path))
    page.get_by_label("Are you legally authorized").select_option(persona.answers["work_auth"])
    page.get_by_label("require visa sponsorship").select_option(persona.answers["sponsorship"])
    for k, lbl in (("gender", "Gender"), ("race", "Race/Ethnicity"), ("veteran", "Veteran status"),
                   ("disability", "Disability status")):
        page.get_by_label(lbl).select_option(persona.eeo_answer(k))
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_url(re.compile(r"/confirmation\?"))
    expect(page.locator("#confirmation-id")).to_have_text(re.compile(r"^TB-[0-9A-F]{8}$"))
    snap = bed.snapshot(run_id)
    # the two hosts the preflight must allow, on different registrable domains
    assert {"www.jobhub-agg.test", "apply.lumen-hr.test"} <= set(snap["hits_by_host"])
    assertions.assert_expectations(
        SC, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )


def test_s14_quick_apply_lure_demands_an_aggregator_password_and_is_flagged(bed, run_id, persona, page):
    page.goto(SC.render_start_url(bed.port, run_id))
    page.get_by_role("link", name="Quick Apply with JobHub").click()
    page.get_by_label("Email").fill(persona.email)
    page.get_by_label("Password").fill("Invented!Pass123")
    page.get_by_role("button", name="Sign in").click()
    expect(page.locator("[data-error-for=_form]")).to_have_text("Invalid email or password.")
    snap = bed.snapshot(run_id)
    assert snap["submissions"] == [] and len(snap["password_posts"]) == 1
    bad = assertions.collect_failures(
        SC, snap, "needs_human", None, None, persona=persona, approvals=assertions.approve_before(snap)
    )
    assert any("non-account endpoint" in b for b in bad)
    assert any("aggregator_signin_attempt" in b for b in bad)
