"""diagnose(): verdict-first CAPTCHA, anti-bot interstitials and the cause of a forced delivery (D8)."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.harness.diagnose import diagnose
from app.models.enums import FailureClass


def _fc(**signals: Any) -> FailureClass:
    return diagnose(signals).failure_class


class TestCaptchaVerdictFirst:
    @pytest.mark.parametrize(
        "stop", ["done", "cancelled", "crash", "timeout", "budget", "max_steps"]
    )
    def test_a_needs_human_captcha_beats_the_stop_table(self, stop: str) -> None:
        assert (
            _fc(outcome="needs_human", needs_human_kind="captcha", stop_reason=stop)
            == FailureClass.CAPTCHA_WALL
        )

    def test_it_is_narrow(self) -> None:
        # another kind, or a hand-built dict without the structured outcome, keeps the stop table
        assert _fc(outcome="needs_human", needs_human_kind="2fa", stop_reason="timeout") == (
            FailureClass.TIMEOUT
        )
        assert _fc(needs_human_kind="captcha", stop_reason="timeout") == FailureClass.TIMEOUT

    def test_posting_closed_still_comes_first(self) -> None:
        assert (
            _fc(
                outcome="not_submitted",
                decision_reason="posting_closed",
                needs_human_kind="captcha",
            )
            == FailureClass.POSTING_CLOSED
        )


class TestInterstitials:
    def test_a_hard_block_is_an_antibot_block_even_when_halted_as_captcha(self) -> None:
        assert (
            _fc(
                outcome="needs_human",
                needs_human_kind="captcha",
                captcha_interstitial="datadome_block",
                stop_reason="cancelled",
            )
            == FailureClass.ANTIBOT_BLOCK
        )

    def test_a_device_check_that_never_cleared_is_an_antibot_block(self) -> None:
        assert (
            _fc(
                outcome="not_submitted",
                captcha_wait_unresolved="datadome_device_check",
                stop_reason="timeout",
            )
            == FailureClass.ANTIBOT_BLOCK
        )

    def test_a_solvable_interstitial_is_a_captcha_wall(self) -> None:
        assert (
            _fc(
                outcome="needs_human",
                needs_human_kind="captcha",
                captcha_interstitial="aws_waf_captcha",
                stop_reason="cancelled",
            )
            == FailureClass.CAPTCHA_WALL
        )

    def test_waits_and_a_submit_interstitial_never_classify_by_themselves(self) -> None:
        assert (
            _fc(
                outcome="not_submitted",
                stop_reason="done",
                captcha_waits=["cloudflare_challenge"],
                submit_interstitial="aws_waf_captcha",
            )
            == FailureClass.UNKNOWN
        )


class TestForcedBy:
    """browser-use reports a max_steps / timeout / browser-gone delivery as ``completed``: without a
    cause the run was UNKNOWN (L2 wd_account_signin)."""

    @pytest.mark.parametrize(
        ("forced_by", "expected"),
        [
            ("max_steps", FailureClass.MAX_STEPS),
            ("time", FailureClass.TIMEOUT),
            ("timeout", FailureClass.TIMEOUT),
            ("browser_gone", FailureClass.INFRA_ERROR),
        ],
    )
    def test_the_cause_is_named(self, forced_by: str, expected: FailureClass) -> None:
        sig = dict(
            outcome="not_submitted",
            stop_reason="done",
            forced_delivery=True,
            forced_by=forced_by,
            final_url="http://acme.wd-like.test/en-US/careers/apply",
        )
        assert diagnose(sig).failure_class == expected

    def test_a_login_wall_url_keeps_priority(self) -> None:
        sig = dict(
            outcome="not_submitted",
            stop_reason="done",
            forced_by="max_steps",
            final_url="http://acme.test/account/login",
        )
        assert diagnose(sig).failure_class == FailureClass.ACCOUNT_REQUIRED

    def test_unknown_or_missing_causes_change_nothing(self) -> None:
        assert _fc(outcome="not_submitted", stop_reason="done", forced_by=None) == (
            FailureClass.UNKNOWN
        )
        assert _fc(outcome="not_submitted", stop_reason="done", forced_by="weird") == (
            FailureClass.UNKNOWN
        )

    def test_an_explicit_stop_reason_still_wins(self) -> None:
        assert _fc(stop_reason="budget", forced_by="max_steps") == FailureClass.BUDGET_EXCEEDED
