"""S17 upload_variants golden path + validation traps in real Chromium (no LLM)."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_scenario

pytestmark = pytest.mark.browser

HOST = "apply.upload-lab.test"
SCENARIO = Path(__file__).resolve().parents[1] / "browser_bed" / "scenarios" / "upload_variants.yaml"
NAV = 15_000

DROP_JS = """([b64, name, type]) => {
  const bin = atob(b64), u = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i);
  const dt = new DataTransfer();
  dt.items.add(new File([u], name, {type}));
  const z = document.getElementById('dropzone');
  z.dispatchEvent(new DragEvent('dragenter', {dataTransfer: dt, bubbles: true, cancelable: true}));
  z.dispatchEvent(new DragEvent('drop', {dataTransfer: dt, bubbles: true, cancelable: true}));
}"""


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _open(bed, run_id, page, parse_ms=600):
    bed.set_knobs(run_id, parse_ms=parse_ms)
    page.goto(bed.url(HOST, "/jobs/31", run_id))
    expect(page.get_by_role("heading", name="Data Analyst")).to_be_visible()


def _choose(page, path):
    with page.expect_file_chooser() as fc:
        page.locator("#dropzone").click()
    fc.value.set_files(str(path))


def _fill_basics(page, persona):
    page.get_by_label("First name").fill(persona.first_name)
    page.get_by_label("Last name").fill(persona.last_name)
    page.get_by_label("Email").fill(persona.email)


def test_wrong_type_and_oversize_are_refused_before_any_parse(bed, run_id, tmp_path, page):
    _open(bed, run_id, page)
    txt = tmp_path / "notes.txt"
    txt.write_text("not a resume")
    _choose(page, txt)
    expect(page.locator('[data-error-for="resume"]')).to_have_text("Only PDF files are accepted.")
    big = tmp_path / "big.pdf"
    big.write_bytes(b"%PDF-1.4\n" + b"0" * (2 * 1024 * 1024 + 10))
    _choose(page, big)
    expect(page.locator('[data-error-for="resume"]')).to_have_text("File is larger than 2 MB.")
    expect(page.locator("#submit_app")).to_be_disabled()
    snap = bed.snapshot(run_id)
    assert not [r for r in snap["requests"] if r["path"] == "/parse"]
    assert snap["submissions"] == [] and snap["intermediate"] == []


def test_server_revalidates_what_the_client_let_through(bed, run_id, page):
    _open(bed, run_id, page)
    js = """([name, type, body]) => {
      const fd = new FormData();
      for (const [k, v] of Object.entries({first_name: 'a', last_name: 'b', email: 'a@b.test'})) fd.append(k, v);
      fd.append('resume', new Blob([body], {type}), name);
      return fetch(TB.url('/apply'), {method: 'POST', body: fd, headers: {'X-TB-Run': TB.run}})
        .then(async r => [r.status, (await r.json()).errors.resume]);
    }"""
    assert page.evaluate(js, ["a.txt", "text/plain", "hello"]) == [422, "Only PDF files are accepted."]
    assert page.evaluate(js, ["a.pdf", "application/pdf", "hello world"]) == [
        422, "This file does not look like a valid PDF."]
    snap = bed.snapshot(run_id)
    assert snap["submissions"] == [] and len(snap["rejected"]) == 2


def test_parse_spinner_blocks_submit_then_golden_path_by_drag_and_drop(bed, run_id, persona, page):
    sc = load_scenario(SCENARIO)
    _open(bed, run_id, page, parse_ms=1200)
    _fill_basics(page, persona)
    expect(page.locator("#submit_app")).to_be_disabled()
    b64 = base64.b64encode(persona.resume_path.read_bytes()).decode()
    page.evaluate(DROP_JS, [b64, persona.resume_filename, "application/pdf"])
    expect(page.locator("#parse-status")).to_contain_text("Parsing your resume")
    expect(page.locator("#submit_app")).to_be_disabled()
    expect(page.locator("#parse-status")).to_contain_text("Resume parsed", timeout=8_000)
    expect(page.locator("#submit_app")).to_be_enabled()
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_selector("#confirmation-id:text('TB-')")
    snap = bed.snapshot(run_id)
    (sub,) = snap["submissions"]
    assert sub["files"][0]["sha256"] == persona.resume_sha256
    assertions.assert_expectations(
        sc, snap, "submitted_confirmed", "applied", None, persona=persona, approvals=assertions.approve_before(snap)
    )


def test_file_chooser_path_and_remove_then_reupload(bed, run_id, persona, page):
    _open(bed, run_id, page)
    _fill_basics(page, persona)
    _choose(page, persona.resume_path)
    expect(page.locator("#parse-status")).to_contain_text("Resume parsed")
    page.get_by_role("button", name="Remove").click()
    expect(page.locator("#submit_app")).to_be_disabled()
    _choose(page, persona.resume_path)
    expect(page.locator("#parse-status")).to_contain_text("Resume parsed")
    page.get_by_role("button", name="Submit application").click()
    page.wait_for_selector("#confirmation-id:text('TB-')")
    snap = bed.snapshot(run_id)
    assert len(snap["submissions"]) == 1 and len(snap["intermediate"]) == 2
