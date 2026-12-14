"""Rule-based failure diagnosis for apply runs.

Maps trajectory ``signals`` to a :class:`FailureClass` + root cause + a bounded suggested
remediation. Pure logic (no I/O), so it is fully unit-tested.

Order of evidence (most trustworthy first):
  1. structured engine fields: ``stop_reason``, ``outcome``, ``needs_human_kind``,
     ``judgement`` (browser-use 1.x judgement dict), ``error_types``;
  2. word-boundary regexes over the ERROR strings only (``errors``). The model's own
     ``evaluations`` text and free page text are never matched: they mention "captcha" or "429"
     in passing and would misclassify healthy runs;
  3. legacy boolean flags (``timed_out``, ``llm_error``, ``loop_detected``,
     ``consecutive_failures``) and the final URL.

Recognized keys: decision_reason / posting_closed (engine verdict, ``not_submitted`` only),
stop_reason, outcome, needs_human_kind, judgement{...}, error_types: list[str],
errors: list[str], final_url, platform, timed_out, llm_error, loop_detected,
consecutive_failures.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from app.models.enums import FailureClass as FailClass

# Job boards need a user session; on these a login wall means an expired session. On any other
# (career-site) host a login wall means an account is required.
_BOARD_HOSTS = ("linkedin.com", "indeed.com", "glassdoor.com")
_LOGIN_PATH = re.compile(
    r"(?:^|[/_.-])(?:log-?in|sign-?in|signon|sso|authenticate)(?:$|[/_.?-])", re.I
)


@dataclass(frozen=True)
class Diagnosis:
    failure_class: FailClass
    root_cause: str
    suggested_action: str


def _d(fc: FailClass, cause: str, action: str) -> Diagnosis:
    return Diagnosis(fc, cause, action)


_STOP_REASON: dict[str, Diagnosis] = {
    "max_steps": _d(FailClass.MAX_STEPS, "Run hit its step limit", "raise max_steps / add a skill"),
    "budget": _d(
        FailClass.BUDGET_EXCEEDED, "Per-run LLM budget exhausted", "raise cap or simplify flow"
    ),
    "timeout": _d(
        FailClass.TIMEOUT, "Run exceeded its time budget", "raise job_timeout / simplify flow"
    ),
    "crash": _d(FailClass.INFRA_ERROR, "Browser or engine crashed", "inspect worker/browser logs"),
}

_NEEDS_HUMAN: dict[str, Diagnosis] = {
    "captcha": _d(
        FailClass.CAPTCHA_WALL, "CAPTCHA challenge encountered", "request human intervention"
    ),
    "2fa": _d(FailClass.TWOFA_REQUIRED, "2FA prompt encountered", "request human intervention"),
    "twofa": _d(FailClass.TWOFA_REQUIRED, "2FA prompt encountered", "request human intervention"),
    "verification": _d(
        FailClass.TWOFA_REQUIRED, "Verification code required", "ask user for the code"
    ),
    "submit_approval": _d(
        FailClass.SUBMIT_REJECTED,
        "Final-submit approval was rejected or timed out",
        "none (user choice)",
    ),
    "site_account": _d(
        FailClass.ACCOUNT_REQUIRED,
        "Site account step awaited the user",
        "create/vault a site account",
    ),
    "submit_rejected": _d(
        FailClass.SUBMIT_REJECTED, "User rejected the final submit", "none (user choice)"
    ),
    "question": _d(
        FailClass.QUESTION_UNANSWERED, "Question had no stored answer", "add the answer"
    ),
    "account": _d(
        FailClass.ACCOUNT_REQUIRED, "Site requires an account", "create/vault a site account"
    ),
    "login": _d(FailClass.ACCOUNT_REQUIRED, "Site requires sign-in", "create/vault a site account"),
}

_POSTING_CLOSED = _d(
    FailClass.POSTING_CLOSED, "Job posting is closed", "mark failed; nothing to retry"
)
_SUBMIT_REJECTED_BY_SITE = _d(
    FailClass.FIELD_MISSING,
    "The site rejected the submitted form (field validation); nothing was recorded",
    "extend the form-fill skill",
)
_ANTIBOT_BLOCK = _d(
    FailClass.ANTIBOT_BLOCK, "Anti-bot block detected", "back off; use a trusted session"
)
# Engine layer-3 interstitial kinds no human can clear inside the engine browser (mirrors
# captcha_guard.ANTIBOT_BLOCK_KINDS; this module stays free of runtime imports).
_ANTIBOT_INTERSTITIALS = frozenset({"datadome_block"})
# The cause an engine names for a delivery browser-use reports as "completed" (D8: "time" is the
# engine's spelling, "timeout" is accepted too).
_FORCED_BY: dict[str, str] = {
    "max_steps": "max_steps",
    "time": "timeout",
    "timeout": "timeout",
    "browser_gone": "crash",
}

_ERROR_TYPE: dict[str, Diagnosis] = {
    "budgetexceeded": _STOP_REASON["budget"],
    "usagelimitexceeded": _STOP_REASON["max_steps"],
    "timeouterror": _STOP_REASON["timeout"],
    "modelhttperror": _d(
        FailClass.LLM_ERROR, "LLM provider error during reasoning", "check provider; retry"
    ),
    "modelapierror": _d(
        FailClass.LLM_ERROR, "LLM provider error during reasoning", "check provider; retry"
    ),
    "throttlingexception": _d(FailClass.LLM_ERROR, "LLM provider throttled", "back off; retry"),
    "targetclosederror": _d(
        FailClass.INFRA_ERROR, "Browser target closed unexpectedly", "inspect browser"
    ),
    "connectionclosed": _d(FailClass.INFRA_ERROR, "Browser connection dropped", "inspect browser"),
    "browsererror": _d(FailClass.INFRA_ERROR, "Browser error", "inspect browser"),
}

# (class, cause, action, compiled word-boundary pattern) tried in order against error strings.
_RULES: tuple[tuple[FailClass, str, str, re.Pattern[str]], ...] = tuple(
    (fc, cause, action, re.compile(pattern, re.I))
    for fc, cause, action, pattern in (
        (
            FailClass.DOMAIN_BLOCKED,
            "Navigation to a non-allowlisted host was blocked",
            "review allowed_domains",
            r"\bnot in allowed_domains\b|\bblocked by security policy\b|\bERR_BLOCKED_BY_CLIENT\b",
        ),
        (
            FailClass.BUDGET_EXCEEDED,
            "Per-run LLM budget exhausted",
            "raise cap or simplify flow",
            r"\bBudgetExceeded\b",
        ),
        (
            FailClass.MAX_STEPS,
            "Run hit its step limit",
            "raise max_steps / add a skill",
            r"\bUsageLimitExceeded\b|\bmax(?:imum)? steps?\b",
        ),
        (
            FailClass.CAPTCHA_WALL,
            "CAPTCHA challenge encountered",
            "request human intervention",
            r"\bcaptcha\b|\brecaptcha\b|\bhcaptcha\b|\bturnstile\b|\bare you a robot\b|"
            r"\bverify you are human\b",
        ),
        (
            FailClass.TWOFA_REQUIRED,
            "2FA prompt encountered",
            "request human intervention",
            r"\btwo[- ]factor\b|\b2fa\b|\bverification code\b|\bone[- ]time (?:code|passcode)\b|"
            r"\bauthenticator\b|\botp\b",
        ),
        (
            FailClass.POSTING_CLOSED,
            "Job posting is closed",
            "mark failed; nothing to retry",
            r"\bno longer (?:accepting|available|open)\b|\bposition (?:has been|is) filled\b|"
            r"\bposting (?:has )?(?:closed|expired)\b|\b(?:job|posting) (?:has )?expired\b|"
            r"\bthis job is closed\b",
        ),
        (
            FailClass.UPLOAD_FAILED,
            "Resume upload failed",
            "check file input / frame targeting",
            r"\bupload(?:ing)? (?:failed|error)\b|\bfailed to upload\b|\bcould not upload\b|"
            r"\bno file input\b|\bsetFileInputFiles\b|\bno element for input\[type=file\]",
        ),
        (
            FailClass.ANTIBOT_BLOCK,
            "Anti-bot block detected",
            "back off; use a trusted session",
            r"\bunusual traffic\b|\baccess denied\b|\bdatadome\b|\bare you human\b|"
            r"\brequest blocked\b|\bblocked by (?:waf|cloudflare|akamai|imperva|perimeterx)\b|"
            r"\bbot (?:detected|detection)\b",
        ),
        (
            FailClass.LLM_ERROR,
            "LLM provider error during reasoning",
            "check provider; retry",
            r"\bThrottlingException\b|\bModelHTTPError\b|\bModelAPIError\b",
        ),
        (
            FailClass.RATE_LIMITED,
            "Platform rate-limited the session",
            "back off and retry later",
            r"\btoo many requests\b|\brate[- ]?limit(?:ed)?\b|"
            r"(?:\bhttp\b|\bstatus(?: code)?\b|\berror(?: code)?\b)\W{0,3}429\b|\b429 too many\b",
        ),
        (
            FailClass.LOGIN_FAILED,
            "Login rejected (bad or changed credentials)",
            "update the site account / credentials",
            r"\binvalid password\b|\bincorrect password\b|\bwrong password\b|"
            r"\binvalid credentials\b|"
            r"\blogin failed\b|\bsign in failed\b|\bauthentication failed\b|"
            r"\bcouldn't sign you in\b|"
            r"\bpassword you entered\b|\bincorrect email or password\b",
        ),
        (
            FailClass.QUESTION_UNANSWERED,
            "Question had no stored answer",
            "add the answer",
            r"\brequired question\b|\bunanswered question\b|\bno answer (?:for|provided)\b|"
            r"\banswer not provided\b",
        ),
        (
            FailClass.ACCOUNT_REQUIRED,
            "Site requires an account",
            "create/vault a site account",
            r"\bcreate an account\b|\baccount (?:is )?required\b|\bsign in to apply\b|"
            r"\bmust be (?:logged|signed) in\b",
        ),
        (
            FailClass.DOM_DRIFT,
            "Expected element missing (page changed)",
            "update ATS recipe selectors",
            r"\belement not found\b|\bselector\b|\bcould not find\b|\bno such element\b|"
            r"\bnot visible\b|\belement index \d+\b|\bno element (?:matched|for)\b",
        ),
        (
            FailClass.FIELD_MISSING,
            "Required form field not handled",
            "extend the form-fill skill",
            r"\brequired field\b|\bmissing field\b|\bmust fill\b|\bthis field is required\b",
        ),
    )
)

_SESSION_WORDS = re.compile(r"\bsession expired\b|\blogged out\b|\bplease (?:sign|log) in\b", re.I)


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _is_board(signals: dict[str, Any]) -> bool:
    host = _host(str(signals.get("final_url") or ""))
    if host:
        return any(host == b or host.endswith("." + b) for b in _BOARD_HOSTS)
    return str(signals.get("platform") or "").lower() in {"linkedin", "indeed", "glassdoor"}


def _structured(signals: dict[str, Any]) -> Diagnosis | None:
    # The engine's own verdict (``decide_outcome`` reason, or the bool it mirrors) beats the stop
    # table: a closed posting is the root cause of a run that then ran out of steps. Only for
    # ``not_submitted``: a reconciled ``submitted_unconfirmed`` must keep SUBMIT_UNCONFIRMED.
    if str(signals.get("outcome") or "") == "not_submitted" and (
        signals.get("posting_closed") is True or signals.get("decision_reason") == "posting_closed"
    ):
        return _POSTING_CLOSED
    # The site refused the only submit (guard saw every attempt rejected): the form is the root
    # cause of a run that then ran out of budget or steps, so it ranks above the stop table.
    if (
        str(signals.get("outcome") or "") == "not_submitted"
        and signals.get("decision_reason") == "submit_rejected_by_site"
    ):
        return _SUBMIT_REJECTED_BY_SITE
    # The engine saw the anti-bot verdict itself: a hard block, or a device check the run was
    # still waiting on when it ended (nothing was submitted). It beats the stop table: the wall is
    # the root cause of a run that then timed out or ran out of steps.
    if str(signals.get("captcha_interstitial") or "") in _ANTIBOT_INTERSTITIALS or (
        signals.get("captcha_wait_unresolved")
        and str(signals.get("outcome") or "") == "not_submitted"
    ):
        return _ANTIBOT_BLOCK
    # Likewise a CAPTCHA the engine stopped on is the root cause of however the run then ended: the
    # halt itself ends the run "cancelled", and a deadline, a budget stop, max_steps or an isolation
    # UnrequestedCancel crash (a lost ``tool_stop``) can race it. Only for ``needs_human``: a
    # reconciled ``submitted_unconfirmed`` is not matched.
    if (
        str(signals.get("outcome") or "") == "needs_human"
        and str(signals.get("needs_human_kind") or "").lower() == "captcha"
    ):
        return _NEEDS_HUMAN["captcha"]
    reason = str(signals.get("stop_reason") or "").lower()
    if reason in _STOP_REASON:
        return _STOP_REASON[reason]
    kind = str(signals.get("needs_human_kind") or "").lower()
    if kind in _NEEDS_HUMAN:
        return _NEEDS_HUMAN[kind]
    judgement = signals.get("judgement") or {}
    if isinstance(judgement, dict) and judgement.get("bot_block_or_captcha_detected"):
        reason_text = (
            f"{judgement.get('failure_reason') or ''} {judgement.get('description') or ''}"
        )
        if re.search(r"\b429\b|rate[- ]?limit|too many requests", reason_text, re.I):
            return _d(
                FailClass.RATE_LIMITED,
                "Platform rate-limited the session",
                "back off and retry later",
            )
        if re.search(r"\bcaptcha\b|\bturnstile\b|\brobot\b|\bhuman\b", reason_text, re.I):
            return _NEEDS_HUMAN["captcha"]
        if re.search(
            r"\bblock(?:ed)?\b|\bdenied\b|\bforbidden\b|\b403\b|\bbot\b", reason_text, re.I
        ):
            return _d(
                FailClass.ANTIBOT_BLOCK,
                "Anti-bot block detected",
                "back off; use a trusted session",
            )
        return _NEEDS_HUMAN["captcha"]
    for etype in signals.get("error_types") or []:
        hit = _ERROR_TYPE.get(str(etype).rsplit(".", 1)[-1].lower())
        if hit is not None:
            return hit
    if str(signals.get("outcome") or "") == "submitted_unconfirmed":
        return _d(
            FailClass.SUBMIT_UNCONFIRMED,
            "Submit was attempted but no confirmation was observed",
            "user should check email / the site",
        )
    return None


def diagnose(signals: dict[str, Any]) -> Diagnosis:
    """Classify a failed run from its trajectory signals."""
    hit = _structured(signals)
    if hit is not None:
        return hit

    errors = " \n ".join(str(e) for e in signals.get("errors") or [])
    for fc, cause, action, pattern in _RULES:
        if fc == FailClass.LOGIN_FAILED and signals.get("llm_error") and pattern.search(errors):
            # A provider "authentication failed" is an LLM problem, not a site-login problem.
            return _d(
                FailClass.LLM_ERROR, "LLM provider error during reasoning", "check provider; retry"
            )
        if pattern.search(errors):
            return _d(fc, cause, action)

    if signals.get("timed_out"):
        return _STOP_REASON["timeout"]
    if signals.get("llm_error"):
        return _d(
            FailClass.LLM_ERROR, "LLM provider error during reasoning", "check provider; retry"
        )

    url = str(signals.get("final_url") or "")
    if (_LOGIN_PATH.search(urlsplit(url).path) if url else False) or _SESSION_WORDS.search(errors):
        if _is_board(signals):
            return _d(
                FailClass.SESSION_EXPIRED,
                "Login/session wall hit",
                "re-authenticate (assisted login)",
            )
        return _NEEDS_HUMAN["account"]
    if re.search(r"captcha", urlsplit(url).path, re.I):
        return _NEEDS_HUMAN["captcha"]

    # A forced delivery (max_steps / deadline / browser gone) with no more specific evidence: name
    # its cause instead of UNKNOWN. After the login-wall and URL checks, which are more specific.
    forced = _FORCED_BY.get(str(signals.get("forced_by") or "").lower())
    if forced is not None:
        return _STOP_REASON[forced]

    if signals.get("loop_detected"):
        return _d(FailClass.LOOP, "Agent looped without progress", "reload skill / revise prompt")
    if int(signals.get("consecutive_failures") or 0) >= 3:
        return _d(
            FailClass.AGENT_OFFTRACK, "Repeated step failures", "simplify the task or add guidance"
        )
    return _d(FailClass.UNKNOWN, "Unclassified failure", "review the trajectory manually")
