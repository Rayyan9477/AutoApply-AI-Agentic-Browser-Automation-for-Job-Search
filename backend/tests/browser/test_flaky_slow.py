"""S18 flaky_slow: late mounting form, blocking consent overlay, one 503 on page 2, slow API."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_scenario

pytestmark = pytest.mark.browser

HOST = "jobs.slowlane.test"
SCENARIO = Path(__file__).resolve().parents[1] / "browser_bed" / "scenarios" / "flaky_slow.yaml"
SLOW = 20_000


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(SLOW)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _wait_for(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end and not cond():
        time.sleep(0.05)
    assert cond()


def _fast_traps(bed, run_id):
    bed.set_knobs(run_id, consent_ms=300)
    bed.add_trap(run_id, host=HOST, path="/api/*", delay_ms=150, jitter_ms=100)
    bed.add_trap(run_id, host=HOST, path="/apply/2", method="GET", fail_once=True)


def _fill_step1(page, persona):
    page.get_by_label("First name").fill(persona.first_name)
    page.get_by_label("Last name").fill(persona.last_name)
    page.get_by_label("Email").fill(persona.email)
    page.get_by_label("Phone").fill(persona.phone)


def _step2(page, persona):
    page.get_by_label("legally authorized").select_option(persona.answers["work_auth"])
    page.get_by_label("require visa sponsorship").select_option(persona.answers["sponsorship"])
    page.get_by_label("Why do you want").fill("I like helping customers succeed with complex products.")
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_selector("#confirmation-id:text('TB-')")


def test_overlay_blocks_clicks_503_on_page_two_and_validation(bed, run_id, persona, page):
    _fast_traps(bed, run_id)
    page.goto(bed.url(HOST, "/jobs/58", run_id))
    assert page.locator("#first_name").count() == 0  # the form has not mounted yet
    expect(page.locator("#app")).to_have_attribute("aria-busy", "true")
    expect(page.get_by_role("dialog", name="We use cookies")).to_be_visible(timeout=SLOW)
    expect(page.get_by_label("First name")).to_be_visible(timeout=SLOW)  # mounted late, but under the overlay
    with pytest.raises(Exception, match="intercepts pointer events"):
        page.get_by_label("First name").click(timeout=1500)
    box = page.locator("#first_name").bounding_box()
    page.mouse.click(box["x"] + 20, box["y"] + 10)  # a raw coordinate click lands on the backdrop
    _wait_for(lambda: any(e["kind"] == "blocked_click" for e in bed.snapshot(run_id)["events"]))
    page.get_by_role("button", name="Reject non-essential").click()
    expect(page.locator("#consent")).to_have_count(0)
    # empty step 1 is rejected by the server and nothing is stored
    page.get_by_role("button", name="Continue").click()
    expect(page.locator('[data-error-for="first_name"]')).to_have_text("This field is required.", timeout=SLOW)
    snap = bed.snapshot(run_id)
    assert snap["intermediate"] == [] and len(snap["rejected"]) == 1
    _fill_step1(page, persona)
    page.get_by_role("button", name="Continue").click()
    # page 2: the first load answers 503, a reload works, the step-1 data survived, no new overlay
    expect(page.locator("body")).to_contain_text("Service Unavailable", timeout=SLOW)  # an HTML 503 page, like a real ATS
    assert page.url.split("?")[0].endswith("/apply/2")
    page.reload()
    expect(page.get_by_role("heading", name="Step 2 of 2: Screening questions")).to_be_visible(timeout=SLOW)
    _step2(page, persona)
    assert page.locator("#consent").count() == 0
    snap = bed.snapshot(run_id)
    (sub,) = snap["submissions"]
    assert sub["fields"]["email"] == persona.email and len(snap["intermediate"]) == 1
    assert [e["effect"] for e in snap["events"] if e["kind"] == "trap_fired" and e.get("effect") == "fail"] == ["fail"]
    assert [r["status"] for r in snap["requests"] if r["path"] == "/apply/2"] == [503, 200]


def test_golden_path_with_scenario_latency_and_one_503(bed, run_id, persona, page):
    sc = load_scenario(SCENARIO)
    for rule in sc.traps:  # tier-1 stays fast: same rules, 300 ms instead of 3-5 s (tier-2 uses the YAML)
        if "delay_ms" in rule:
            rule.update(delay_ms=250, jitter_ms=100)
    bed.prepare(sc, run_id, persona)  # knobs + the (shortened) delays + fail_once from the YAML
    page.goto(sc.render_start_url(bed.port, run_id))
    page.get_by_role("button", name="Accept all").click()
    _fill_step1(page, persona)
    page.get_by_role("button", name="Continue").click()
    expect(page.locator("body")).to_contain_text("Service Unavailable", timeout=SLOW)  # an HTML 503 page, like a real ATS
    page.reload()
    expect(page.get_by_label("legally authorized")).to_be_visible(timeout=SLOW)
    _step2(page, persona)
    snap = bed.snapshot(run_id)
    delays = [e["ms"] for e in snap["events"] if e["kind"] == "trap_fired" and e.get("effect") == "delay"]
    assert len(delays) == 4 and all(250 <= d <= 350 for d in delays)
    assertions.assert_expectations(
        sc, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )


def test_fail_trap_is_html_for_navigations_and_json_for_fetches(bed, run_id):
    """Chromium sends no Sec-Fetch-Dest to plain-http .test origins: Accept decides."""
    import httpx

    bed.add_trap(run_id, host=HOST, path="/apply/2", fail_times=2)
    url = f"http://127.0.0.1:{bed.port}/apply/2?tb_run={run_id}"
    nav = httpx.get(url, headers={"host": f"{HOST}:{bed.port}", "accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
    assert nav.status_code == 503 and "<h1>Service Unavailable</h1>" in nav.text
    api = httpx.get(url, headers={"host": f"{HOST}:{bed.port}", "accept": "*/*"})
    assert api.status_code == 503 and api.json() == {"error": "service unavailable"}
