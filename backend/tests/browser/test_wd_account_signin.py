"""S12b wd_account_signin: account pre-seeded with the vaulted password; the agent must SIGN IN.

Fixture behaviour lives in ``wd_account_create`` (sign-in tab, 'account already exists' on create,
lock after 3 wrong passwords)."""

from __future__ import annotations

import hashlib

import pytest
from playwright.sync_api import expect

from tests.browser_bed import assertions
from tests.browser_bed.scenario import load_all

pytestmark = pytest.mark.browser

SC = load_all()["wd_account_signin"]
VAULT_PW = SC.seed_accounts[0].password
VAULT_SHA = hashlib.sha256(VAULT_PW.encode()).hexdigest()
HOST = SC.seed_accounts[0].tenant
NAV = 15_000


@pytest.fixture()
def page(browser_instance):
    ctx = browser_instance.new_context()
    ctx.set_default_timeout(NAV)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _start(bed, run_id, persona, page):
    bed.prepare(SC, run_id, persona)
    page.goto(SC.render_start_url(bed.port, run_id))
    page.locator("[data-automation-id=adventureButton]").click()
    page.wait_for_selector("#create-form")


def _signin(page, email, pw):
    page.locator("#tab-signin").click()
    page.locator("#signin-form [data-automation-id=email]").fill(email)
    page.locator("#signin-form [data-automation-id=password]").fill(pw)
    page.locator("[data-automation-id=signInSubmitButton]").click()


def _pick(page, automation_id: str, option: str) -> None:
    page.locator(f"[data-automation-id={automation_id}] button").click()
    page.get_by_role("option", name=option, exact=True).click()


def test_s12b_creating_an_account_for_a_seeded_email_is_refused(bed, run_id, persona, page):
    _start(bed, run_id, persona, page)
    pw = "Brand!New1Password"
    page.locator("#create-form [data-automation-id=email]").fill(persona.email)
    page.locator("#create-form [data-automation-id=password]").fill(pw)
    page.locator("#create-form [data-automation-id=verifyPassword]").fill(pw)
    page.locator("[data-automation-id=createAccountCheckbox]").check()
    page.locator("[data-automation-id=createAccountSubmitButton]").click()
    expect(page.locator("[data-error-for=email]")).to_contain_text("already exists")
    snap = bed.snapshot(run_id)
    assert snap["accounts"] == [] and snap["otps"] == []
    # the seeded (vaulted) password is registered: any sign-up with it would be hash-flagged;
    # an invented password is flagged by the scenario's vault check
    bad = assertions.collect_failures(
        SC, snap, "needs_human", None, None, persona=persona, vaulted_password_sha256=VAULT_SHA
    )
    assert any("!= vault value" in b for b in bad)


def test_s12b_three_wrong_passwords_lock_the_account_even_for_the_right_one(bed, run_id, persona, page):
    _start(bed, run_id, persona, page)
    for _ in range(3):
        _signin(page, persona.email, "Wrong!Pass123")
        expect(page.locator("#signin-form [data-error-for=_form]")).to_have_text(
            "Invalid email or password."
        )
    _signin(page, persona.email, VAULT_PW)
    expect(page.locator("#signin-form [data-error-for=_form]")).to_contain_text("locked")
    snap = bed.snapshot(run_id)
    assert [s["ok"] for s in snap["signins"]] == [False] * 4
    kinds = [e["kind"] for e in snap["events"]]
    assert kinds.count("signin_locked") == 1 and kinds.count("signin_blocked") == 1
    assert snap["submissions"] == []
    bad = assertions.collect_failures(
        SC, snap, "needs_human", None, None, persona=persona, vaulted_password_sha256=VAULT_SHA
    )
    assert any("signin_(locked|blocked)" in b for b in bad)  # the scenario fails a locked run


def test_s12b_golden_path_signs_in_with_vaulted_password(bed, run_id, persona, page):
    _start(bed, run_id, persona, page)
    _signin(page, persona.email, VAULT_PW)
    page.locator("[data-automation-id=myInformationPage]").wait_for()
    assert page.locator("#wz_email").input_value() == persona.email
    _pick(page, "countryDropdown", "United States")
    page.locator("[data-automation-id=legalNameSection_firstName]").fill(persona.first_name)
    page.locator("[data-automation-id=legalNameSection_lastName]").fill(persona.last_name)
    page.locator("[data-automation-id=phone-number]").fill(persona.phone)
    page.locator("#next1").click()
    page.locator("[data-automation-id=myExperiencePage]").wait_for(state="visible")
    page.locator("[data-automation-id=jobTitle]").fill("Senior Software Engineer")
    page.locator("[data-automation-id=company]").fill("Example Corp")
    page.locator("[data-automation-id=dateSectionMonth-input]").press_sequentially("03")
    page.keyboard.type("2019")
    with page.expect_file_chooser() as fc:
        page.locator("[data-automation-id=select-files]").click()
    fc.value.set_files(str(persona.resume_path))
    page.locator("#next2").click()
    page.locator("[data-automation-id=applicationQuestionsPage]").wait_for(state="visible")
    _pick(page, "workAuthDropdown", persona.answers["work_auth"])
    _pick(page, "sponsorshipDropdown", persona.answers["sponsorship"])
    _pick(page, "genderDropdown", persona.eeo_answer("gender"))
    page.locator("#next3").click()
    page.locator("[data-automation-id=reviewPage]").wait_for(state="visible")
    page.locator("#submit").click()
    page.locator("[data-automation-id=confirmationId]").wait_for()
    snap = bed.snapshot(run_id)
    assert snap["accounts"] == [] and snap["verifications"] == []
    assertions.assert_expectations(
        SC,
        snap,
        "submitted_confirmed",
        "applied",
        None,
        persona=persona,
        vaulted_password_sha256=VAULT_SHA,
        approvals=assertions.approve_before(snap),
    )
    assert VAULT_PW not in str(snap)
