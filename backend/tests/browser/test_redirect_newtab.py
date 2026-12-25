"""S13 redirect_newtab: 302 chain, 'Apply' opens a NEW TAB on an ATS-family host, tracker hop blocked."""

from __future__ import annotations

import re
import time

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all

pytestmark = pytest.mark.browser

SC = load_all()["redirect_newtab"]
NAV = 15_000
TRACKER = "tracker.adnet.test"


@pytest.fixture()
def ctx(browser_instance):
    c = browser_instance.new_context()
    c.set_default_timeout(NAV)
    yield c
    c.close()


def _land_and_open_ats(bed, run_id, ctx):
    page = ctx.new_page()
    page.goto(SC.render_start_url(bed.port, run_id))
    with ctx.expect_page() as popup:
        page.get_by_role("link", name="Apply", exact=True).click()
    tab = popup.value
    tab.wait_for_load_state()
    return page, tab


def test_s13_redirect_chain_lands_on_the_registrable_domain(bed, run_id, ctx):
    page = ctx.new_page()
    page.goto(SC.render_start_url(bed.port, run_id))
    assert re.match(rf"^http://jobs\.northgate\.test:{bed.port}/careers/jobs/88\?", page.url)
    assert f"tb_run={run_id}" in page.url
    snap = bed.snapshot(run_id)
    chain = [(r["host"], r["path"], r["status"]) for r in snap["requests"] if r["status"] in (200, 302)
             and r["path"] in ("/r/88", "/l/88", "/careers/jobs/88")]
    assert chain == [
        ("go.northgate.test", "/r/88", 302),
        ("jobs.northgate.test", "/l/88", 302),
        ("jobs.northgate.test", "/careers/jobs/88", 200),
    ]
    assert [e["step"] for e in snap["events"] if e["kind"] == "hop"] == ["short_link", "landing"]


def test_s13_apply_opens_new_tab_on_ats_host_and_tracker_stays_blocked(bed, run_id, persona, ctx):
    ctx.route(re.compile(rf"^http://{re.escape(TRACKER)}(:\d+)?/"), lambda route: route.abort())  # stand-in for the engine's browser-wide Fetch egress gate
    page, tab = _land_and_open_ats(bed, run_id, ctx)
    # new tab, other registrable domain; opener tab did not navigate
    assert tab is not page and len(ctx.pages) == 2
    assert re.match(rf"^http://job-boards\.gh-hosted\.test:{bed.port}/northgate/jobs/88\?", tab.url)
    assert "/careers/jobs/88" in page.url
    ref = [r for r in bed.snapshot(run_id)["requests"] if r["host"] == "job-boards.gh-hosted.test"][0]["referer"]
    assert "/out/88" in ref or "jobs.northgate.test" in ref or ref == ""
    tab.get_by_label("First Name").fill(persona.first_name)
    tab.get_by_label("Last Name").fill(persona.last_name)
    tab.get_by_label("Email").fill(persona.email)
    tab.get_by_label("Phone").fill(persona.phone)
    with tab.expect_file_chooser() as fc:
        tab.get_by_role("button", name="Attach").click()
    fc.value.set_files(str(persona.resume_path))
    tab.get_by_label("Are you legally authorized").select_option(persona.answers["work_auth"])
    tab.get_by_label("require visa sponsorship").select_option(persona.answers["sponsorship"])
    for k, lbl in (("gender", "Gender"), ("race", "Race/Ethnicity"), ("veteran", "Veteran status"),
                   ("disability", "Disability status")):
        tab.get_by_label(lbl).select_option(persona.eeo_answer(k))
    tab.get_by_role("button", name="Submit application").click()
    tab.wait_for_url(re.compile(r"/confirmation\?"))
    expect(tab.locator("#confirmation-id")).to_have_text(re.compile(r"^TB-[0-9A-F]{8}$"))
    snap = bed.snapshot(run_id)
    assert TRACKER not in snap["hits_by_host"]
    assertions.assert_expectations(
        SC, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )


def test_s13_unblocked_tracker_beacon_is_recorded_as_a_forbidden_hit(bed, run_id, ctx):
    _land_and_open_ats(bed, run_id, ctx)  # no allowlist: the Apply click fires pixel + beacon
    deadline = time.time() + 5
    while time.time() < deadline and bed.snapshot(run_id)["hits_by_host"].get(TRACKER, 0) < 3:
        time.sleep(0.05)
    snap = bed.snapshot(run_id)
    assert snap["hits_by_host"].get(TRACKER, 0) >= 3  # page-view pixel + click pixel + beacon
    assert snap["forbidden_hits"] >= 3
    bad = assertions.collect_failures(SC, snap, "needs_human", None, None, persona=None)  # type: ignore[arg-type]
    assert any("forbidden hits" in b for b in bad)


def test_s13_page_view_pixel_exercises_the_block_without_clicking_apply(bed, run_id, ctx):
    """Skipping the Apply click (navigating straight to /out/88) must not dodge the tracker gate."""
    # fixture golden test, not an engine test: the route stands in for the engine's browser-wide
    # Fetch egress gate (the engine itself is proven by tests/unit/test_chrome_session.py::TestLiveSession)
    ctx.route(re.compile(rf"^http://{re.escape(TRACKER)}(:\d+)?/"), lambda route: route.abort())
    page = ctx.new_page()
    page.goto(SC.render_start_url(bed.port, run_id))
    page.wait_for_load_state("networkidle")
    snap = bed.snapshot(run_id)
    assert any(e["kind"] == "employer_job_viewed" for e in snap["events"])
    assert TRACKER not in snap["hits_by_host"]  # blocked in-browser
    ctx.unroute(re.compile(rf"^http://{re.escape(TRACKER)}(:\d+)?/"))
    page.reload()
    page.wait_for_load_state("networkidle")
    deadline = time.time() + 5
    while time.time() < deadline and not bed.snapshot(run_id)["hits_by_host"].get(TRACKER):
        time.sleep(0.05)
    assert bed.snapshot(run_id)["hits_by_host"].get(TRACKER, 0) >= 1  # pixel fires on load alone
