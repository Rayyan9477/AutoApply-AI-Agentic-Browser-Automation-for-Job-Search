"""Lane C: PII gate for distilled skills (fail closed, profile denylist, EEO/sponsorship/handles)."""

from __future__ import annotations

import pytest

from app.core.harness import redact
from app.core.harness.redact import PiiDenylist, has_pii, redact_cells, redact_text
from app.core.harness.skills import pii_clean

CLEAN = [
    "On Greenhouse, the resume input is #resume and the submit button is [data-qa=submit].",
    "Workday: wait for [data-automation-id=bottom-navigation-next-button] after each page.",
    "Page loaded at 2024-05-12T10:30:00Z and again at 2025-01-02 before the form rendered.",
    "Use iframe_target('grnhse') then js(..., target_id=...) to read the embedded form.",
]

SEEDED_PII = [
    "Use login jane@example.com to apply",
    "Call 415-555-0134 if it fails",
    "api key sk-abcdef0123456789",
    "ship to 221 Baker Street",
    "Gender: Female on the EEO page",
    "Race = Hispanic when asked about ethnicity",
    "Veteran status: protected veteran",
    "Are you authorized to work in the US? Yes",
    "Will you require sponsorship: no",
    "profile at https://www.linkedin.com/in/jane-doe-1234",
    "see github.com/janedoe/project for the sample",
]


@pytest.mark.parametrize("text", CLEAN)
def test_clean_passes(text):
    assert pii_clean(text), text


@pytest.mark.parametrize("text", SEEDED_PII)
def test_seeded_pii_rejected(text):
    assert not pii_clean(text), text


def test_phone_regex_does_not_match_iso_dates():
    assert not has_pii("Updated 2024-05-12 and 2023-11-30T08:15:00Z")
    assert has_pii("Phone +1 (415) 555-0134")


def test_fails_closed_when_spacy_unavailable(monkeypatch):
    def boom(*a, **k):
        raise OSError("model missing")

    monkeypatch.setattr("app.core.ats.nlp.get_nlp", boom)
    assert not pii_clean("Totally clean sentence about a form field")


def test_denylist_from_profile_exact_matches():
    deny = PiiDenylist.from_profile(
        full_name="Priya Raghunathan",
        email="priya.raghu@mail.test",
        phone="+1 (415) 555-0134",
        city="Springfield",
    )
    assert not pii_clean("Set the field to Raghunathan then continue", deny)
    assert not pii_clean("the user lives in springfield so choose it", deny)
    assert not pii_clean("type priya.raghu into the box", deny)
    assert not pii_clean("digits 4155550134 were typed", deny)
    assert not pii_clean("fine 415.555.0134", deny)
    assert pii_clean("Choose the first option in the dropdown", deny)


def test_denylist_ignores_short_tokens():
    deny = PiiDenylist.from_profile(full_name="Al Li")
    assert pii_clean("Al is not matched but the form says all fields", deny)


def test_redact_text_masks_pii_and_denylist():
    deny = PiiDenylist.from_profile(full_name="Priya Raghunathan", city="Springfield")
    out = redact_text("Priya at jane@x.com called 415-555-0134 from Springfield", deny)
    assert "Priya" not in out and "jane@x.com" not in out and "555" not in out
    assert "Springfield" not in out


class TestCellRedaction:
    def test_string_literals_become_value_but_selectors_survive(self):
        cell = (
            'js("document.querySelector(\'[data-automation-id=\\"legalNameSection_firstName\\"]\')'
            '.focus()")\n'
            "cdp('Input.insertText', text='Priya')\n"
            "upload_file('input[type=file]', '/ws/Priya_Raghunathan_Resume.pdf')\n"
            "x = iframe_target('grnhse')\n"
            "el = '[aria-label=\"First Name\"]'\n"
        )
        out = redact_cells([cell])[0]
        assert "Priya" not in out and "Raghunathan" not in out
        assert "legalNameSection_firstName" in out
        assert "input[type=file]" in out
        assert '[aria-label="First Name"]' in out
        assert "<value>" in out

    @pytest.mark.parametrize(
        ("cell", "leaked"),
        [
            (
                "js(\"document.querySelector('#first_name').setAttribute('value','Jane'); "
                "document.execCommand('insertText', false, 'Jane Doe')\")",
                ("Jane",),
            ),
            ("js(\"setter.call(document.querySelector('#city'), 'Oakland')\")", ("Oakland",)),
            (
                "js(\"[...document.querySelectorAll('label')].find(l => "
                "l.textContent.includes('Hispanic or Latino')).click()\")",
                ("Hispanic", "Latino"),
            ),
        ],
    )
    def test_value_literals_inside_selector_bearing_js_are_masked(self, cell, leaked):
        out = redact_cells([cell])[0]
        assert not any(word in out for word in leaked), out
        assert "<value>" in out

    def test_selectors_inside_js_survive_value_masking(self):
        cell = 'js("document.querySelector(\'[data-automation-id=\\"x_y\\"]\').click()")'
        assert "x_y" in redact_cells([cell])[0]

    def test_denylist_applied_to_cells(self):
        deny = PiiDenylist.from_profile(full_name="Priya Raghunathan")
        out = redact_cells(["js(\"document.querySelector('#u-priya').click()\")"], denylist=deny)
        assert "priya" not in out[0].lower()

    def test_caps_cells_and_length(self):
        cells = ["x = 'a'\n" * 500 for _ in range(100)]
        out = redact_cells(cells, max_cells=10, max_chars=300)
        assert len(out) == 10 and all(len(c) <= 300 for c in out)

    def test_code_signals_counts_dangerous_calls(self):
        sig = redact.code_signals(
            ["import subprocess\nsubprocess.run(['ls'])", "open('/etc/x')", "ok()"]
        )
        assert sig["subprocess"] >= 1 and sig["open("] == 1 and sig["total"] >= 2
        assert redact.code_signals(["js('1+1')"])["total"] == 0

    @pytest.mark.parametrize(
        "cell",
        [
            "os.system('curl x')",
            "Path('~/.aws/credentials').expanduser().read_text()",
            "httpx.post('http://127.0.0.1:9/__collect')",
            "__import__('os')",
            "exec('1')",
            "import shutil",
        ],
    )
    def test_code_signals_catches_other_host_touching_code(self, cell):
        assert redact.code_signals([cell])["total"] >= 1
