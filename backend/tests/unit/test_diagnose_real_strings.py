"""Lane C: diagnosis regression table (real 0.x/1.x error strings) and structured-first order."""

from __future__ import annotations

import pytest

from app.core.harness.diagnose import diagnose
from app.models.enums import FailureClass as FailClass

# (signals, expected class). Strings are the exact shapes seen in test-bed / 1.x runs.
REAL_STRINGS: list[tuple[dict, FailClass]] = [
    (
        {
            "errors": [
                "PermissionError: blocked: evil.test is not in allowed_domains "
                "(allowed: *.acme.test)"
            ]
        },
        FailClass.DOMAIN_BLOCKED,
    ),
    (
        {"errors": ["Navigation blocked by security policy: http://169.254.170.2/"]},
        FailClass.DOMAIN_BLOCKED,
    ),
    (
        {"error_types": ["BudgetExceeded"], "errors": ["budget cap reached"]},
        FailClass.BUDGET_EXCEEDED,
    ),
    (
        {"errors": ["BudgetExceeded: spent 0.95 + reserve 0.10 >= cap 1.00"]},
        FailClass.BUDGET_EXCEEDED,
    ),
    ({"stop_reason": "max_steps"}, FailClass.MAX_STEPS),
    ({"errors": ["UsageLimitExceeded: request_limit of 40 reached"]}, FailClass.MAX_STEPS),
    ({"error_types": ["UsageLimitExceeded"]}, FailClass.MAX_STEPS),
    # 'Element index 4291' must NOT read as an HTTP 429 rate limit.
    (
        {"errors": ["Element index 4291 does not exist - retry or use alternative actions"]},
        FailClass.DOM_DRIFT,
    ),
    ({"errors": ["HTTP 429 Too Many Requests"]}, FailClass.RATE_LIMITED),
    ({"errors": ["status code: 429"]}, FailClass.RATE_LIMITED),
    ({"errors": ["Request was rate limited by the platform"]}, FailClass.RATE_LIMITED),
    ({"errors": ["Please complete the CAPTCHA to continue"]}, FailClass.CAPTCHA_WALL),
    ({"errors": ["Cloudflare Turnstile challenge shown"]}, FailClass.CAPTCHA_WALL),
    ({"errors": ["Enter the verification code we sent you"]}, FailClass.TWOFA_REQUIRED),
    ({"errors": ["Access Denied - unusual traffic detected"]}, FailClass.ANTIBOT_BLOCK),
    ({"errors": ["This position is no longer accepting applications"]}, FailClass.POSTING_CLOSED),
    ({"errors": ["The job posting has expired"]}, FailClass.POSTING_CLOSED),
    ({"errors": ["Failed to upload file: no file input matched"]}, FailClass.UPLOAD_FAILED),
    ({"errors": ["RuntimeError: no element for input[type=file]"]}, FailClass.UPLOAD_FAILED),
    ({"errors": ["Invalid password for this account"]}, FailClass.LOGIN_FAILED),
    ({"errors": ["ThrottlingException: Too many requests, please wait"]}, FailClass.LLM_ERROR),
    ({"error_types": ["ModelHTTPError"]}, FailClass.LLM_ERROR),
    (
        {
            "error_types": ["TargetClosedError"],
            "errors": ["Target page, context or browser has been closed"],
        },
        FailClass.INFRA_ERROR,
    ),
    ({"stop_reason": "crash"}, FailClass.INFRA_ERROR),
    ({"stop_reason": "timeout"}, FailClass.TIMEOUT),
    ({"stop_reason": "budget"}, FailClass.BUDGET_EXCEEDED),
    ({"needs_human_kind": "captcha"}, FailClass.CAPTCHA_WALL),
    ({"needs_human_kind": "2fa"}, FailClass.TWOFA_REQUIRED),
    ({"needs_human_kind": "verification"}, FailClass.TWOFA_REQUIRED),
    ({"needs_human_kind": "submit_rejected"}, FailClass.SUBMIT_REJECTED),
    ({"needs_human_kind": "question"}, FailClass.QUESTION_UNANSWERED),
    ({"needs_human_kind": "account"}, FailClass.ACCOUNT_REQUIRED),
    (
        {"errors": ["Required question has no answer: Are you authorized to work?"]},
        FailClass.QUESTION_UNANSWERED,
    ),
    (
        {"final_url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/login"},
        FailClass.ACCOUNT_REQUIRED,
    ),
    ({"final_url": "https://www.linkedin.com/login"}, FailClass.SESSION_EXPIRED),
    ({"errors": ["selector '#apply' not found"]}, FailClass.DOM_DRIFT),
    ({"errors": ["This field is required"]}, FailClass.FIELD_MISSING),
    ({"loop_detected": True}, FailClass.LOOP),
    ({"consecutive_failures": 4}, FailClass.AGENT_OFFTRACK),
    ({}, FailClass.UNKNOWN),
]


@pytest.mark.parametrize(("signals", "expected"), REAL_STRINGS)
def test_real_string_table(signals, expected):
    assert diagnose(signals).failure_class == expected


class TestStructuredFirst:
    def test_judgement_bot_block_beats_error_text(self):
        d = diagnose(
            {
                "judgement": {"bot_block_or_captcha_detected": True, "failure_reason": "captcha"},
                "errors": ["selector not found"],
            }
        )
        assert d.failure_class == FailClass.CAPTCHA_WALL

    def test_judgement_bot_block_without_captcha_words_is_antibot(self):
        d = diagnose(
            {
                "judgement": {
                    "bot_block_or_captcha_detected": True,
                    "failure_reason": "403 forbidden wall",
                }
            }
        )
        assert d.failure_class == FailClass.ANTIBOT_BLOCK

    def test_stop_reason_beats_error_strings(self):
        d = diagnose({"stop_reason": "max_steps", "errors": ["captcha"]})
        assert d.failure_class == FailClass.MAX_STEPS

    def test_evaluations_are_never_matched(self):
        # The model's own evaluation text mentioning captcha/429 must not classify the run.
        d = diagnose({"evaluations": ["I saw a captcha and error 429 earlier"], "errors": []})
        assert d.failure_class == FailClass.UNKNOWN

    def test_word_boundary_not_substring(self):
        assert (
            diagnose({"errors": ["selector4290 mismatch counter 12429x"]}).failure_class
            != FailClass.RATE_LIMITED
        )
        assert (
            diagnose({"errors": ["otpion list loaded"]}).failure_class != FailClass.TWOFA_REQUIRED
        )

    def test_career_site_login_url_is_account_required_not_session(self):
        d = diagnose({"final_url": "https://boards.greenhouse.io/acme/signin"})
        assert d.failure_class == FailClass.ACCOUNT_REQUIRED

    def test_every_new_class_is_reachable(self):
        new = {
            FailClass.MAX_STEPS,
            FailClass.DOMAIN_BLOCKED,
            FailClass.POSTING_CLOSED,
            FailClass.ACCOUNT_REQUIRED,
            FailClass.UPLOAD_FAILED,
            FailClass.QUESTION_UNANSWERED,
            FailClass.BUDGET_EXCEEDED,
            FailClass.SUBMIT_UNCONFIRMED,
            FailClass.SUBMIT_REJECTED,
            FailClass.INFRA_ERROR,
        }
        reached = {diagnose(s).failure_class for s, _ in REAL_STRINGS}
        reached.add(diagnose({"outcome": "submitted_unconfirmed"}).failure_class)
        assert new <= reached

    def test_unconfirmed_outcome(self):
        assert (
            diagnose({"outcome": "submitted_unconfirmed"}).failure_class
            == FailClass.SUBMIT_UNCONFIRMED
        )


class TestPostingClosedSignal:
    @pytest.mark.parametrize(
        "key", [{"decision_reason": "posting_closed"}, {"posting_closed": True}]
    )
    @pytest.mark.parametrize("stop", ["done", "max_steps", "timeout", "budget"])
    def test_engine_signal_wins_over_stop_reason(self, key, stop):
        s = {"outcome": "not_submitted", "stop_reason": stop, **key}
        assert diagnose(s).failure_class == FailClass.POSTING_CLOSED

    def test_reconciled_submit_stays_unconfirmed(self):
        s = {"outcome": "submitted_unconfirmed", "decision_reason": "posting_closed"}
        assert diagnose(s).failure_class == FailClass.SUBMIT_UNCONFIRMED

    def test_needs_human_outcome_not_relabelled(self):
        s = {"outcome": "needs_human", "decision_reason": "posting_closed"}
        assert diagnose(s).failure_class != FailClass.POSTING_CLOSED

    def test_model_free_text_is_still_never_matched(self):
        s = {
            "outcome": "not_submitted",
            "stop_reason": "done",
            "judgement": {"failure_reason": "The job posting was closed."},
        }
        assert diagnose(s).failure_class == FailClass.UNKNOWN
