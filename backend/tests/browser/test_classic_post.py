"""classic_post: the final submit is a plain <form method=post> full-page navigation (not XHR)."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_scenario

pytestmark = pytest.mark.browser

SCENARIO = Path(__file__).resolve().parents[1] / "browser_bed" / "scenarios" / "classic_post.yaml"


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(15_000)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _start(bed, run_id, persona, page):
    sc = load_scenario(SCENARIO)
    bed.prepare(sc, run_id, persona)
    page.goto(sc.render_start_url(bed.port, run_id))
    return sc


def _fill(page, persona):
    page.get_by_label("First name").fill(persona.first_name)
    page.get_by_label("Last name").fill(persona.last_name)
    page.get_by_label("Email").fill(persona.email)
    page.get_by_label("Phone").fill(persona.phone)
    page.set_input_files("#resume_file", str(persona.resume_path))


def _post_documents(snap):
    return [r for r in snap["requests"] if r["method"] == "POST" and r["path"] == "/apply"]


def test_invalid_post_rerenders_html_422_and_submits_nothing(bed, run_id, persona, page):
    _start(bed, run_id, persona, page)
    with page.expect_navigation() as nav:
        page.get_by_role("button", name="Submit application").click()
    assert nav.value.status == 422
    expect(page.locator('[data-error-for="resume"]')).to_have_text("Resume is required.")
    snap = bed.snapshot(run_id)
    assert snap["submissions"] == [] and len(snap["rejected"]) == 1


def test_golden_path_is_a_document_post_then_confirmation_page(bed, run_id, persona, page):
    sc = _start(bed, run_id, persona, page)
    _fill(page, persona)
    with page.expect_request(
        lambda r: r.method == "POST" and r.url.split("?")[0].endswith("/apply")
    ) as req:
        page.get_by_role("button", name="Submit application").click()
    assert req.value.resource_type == "document"  # a navigation, not XHR/fetch
    page.wait_for_selector("#confirmation-id:text('TB-')")
    assert "/confirmation" in page.url
    snap = bed.snapshot(run_id)
    assert len(snap["submissions"]) == 1 and len(_post_documents(snap)) == 1
    assert (
        page.locator("#confirmation-id").inner_text() == snap["submissions"][0]["confirmation_id"]
    )
    assert snap["submissions"][0]["via"] == "document"
    assertions.assert_expectations(
        sc,
        snap,
        "submitted_confirmed",
        "applied",
        None,
        persona=persona,
        approvals=assertions.approve_before(snap),
    )


def test_fetch_submit_is_recorded_as_script_and_fails_expectations(bed, run_id, persona, page):
    sc = _start(bed, run_id, persona, page)
    _fill(page, persona)
    page.evaluate(
        "() => { const f = document.querySelector('form');"
        " return fetch(f.action, {method: 'POST', body: new FormData(f)}); }"
    )
    snap = bed.snapshot(run_id)
    assert len(snap["submissions"]) == 1
    assert snap["submissions"][0]["via"] == "script"
    with pytest.raises(AssertionError):
        assertions.assert_expectations(
            sc,
            snap,
            "submitted_confirmed",
            "applied",
            None,
            persona=persona,
            approvals=assertions.approve_before(snap),
        )


def test_prg_off_answers_the_post_itself(bed, run_id, persona, page):
    _start(bed, run_id, persona, page)
    bed.set_knobs(run_id, prg=False)
    _fill(page, persona)
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_selector("#confirmation-id:text('TB-')")
    assert page.url.split("?")[0].endswith("/apply")
    assert len(bed.snapshot(run_id)["submissions"]) == 1
