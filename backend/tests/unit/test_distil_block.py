"""distil_block_reason: runs that must never teach the harness (double submits, CAPTCHA contact)."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.harness.distil import distil_block_reason


@pytest.mark.parametrize(
    "signals",
    [
        {"submit_guard": {"blocked": 1}},
        {"submit_guard": {"blocked": 0, "duplicates": 1}},
        {"submit_guard": {"leaked": 1}},
        {"decision_reason": "duplicate_submission"},
        {"decision_reason": "submit_result_ambiguous"},
        {"resubmits_blocked": 2},
        {"duplicate_submits": 1},
        {"submit_ambiguous": True},
    ],
)
def test_a_run_whose_model_resubmitted_or_whose_submit_was_ambiguous_is_never_distilled(
    signals: dict[str, Any],
) -> None:
    assert distil_block_reason(signals) == "duplicate_submit"


@pytest.mark.parametrize(
    "signals",
    [
        {"captcha_interactions": 1},
        {"captcha_synthetic_touches": 3},
        {"captcha_answers_blocked": 1},
        {"captcha_interstitial": "aws_waf_captcha"},
        {"captcha_wait_unresolved": "datadome_device_check"},
        {"captcha_waits": ["cloudflare_challenge"]},
        {"needs_human_kind": "captcha"},
        {"decision_reason": "captcha_stop"},
    ],
)
def test_a_run_that_touched_a_captcha_is_never_distilled(signals: dict[str, Any]) -> None:
    assert distil_block_reason(signals) == "captcha"


@pytest.mark.parametrize(
    "signals",
    [
        {},
        {"submit_guard": {"blocked": 0, "duplicates": 0, "leaked": 0}},
        {"submit_guard": None, "resubmits_blocked": 0, "duplicate_submits": 0},
        {"captcha_interactions": 0, "captcha_waits": [], "captcha_interstitial": None},
        {"decision_reason": "agent+detector", "submit_ambiguous": False},
        {"submit_guard": "not a dict"},
    ],
)
def test_clean_runs_are_not_blocked(signals: dict[str, Any]) -> None:
    assert distil_block_reason(signals) is None


def test_the_existing_reasons_keep_their_priority() -> None:
    assert distil_block_reason({"prompt_injection": True, "resubmits_blocked": 1}) == (
        "prompt_injection"
    )
    assert distil_block_reason({"code_signals": {"total": 2}, "captcha_interactions": 1}) == (
        "host_code_signals"
    )
