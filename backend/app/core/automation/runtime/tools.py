"""Custom browser-use 1.x tools for the apply agent (adoption plan 2.5 rows 3.5 / submit gate).

``build_tools(req, io)`` returns an :class:`ApplyTools` (a ``browser_use.Tools``) with five
blocking async tools that run in the ENGINE process and take only model arguments:

- ``request_human_help(kind, prompt)``: CAPTCHA / 2FA / verification, relayed to the user;
- ``ask_user_question(question, options, required)``: a screening question for the user;
- ``request_submit_approval(summary)``: the submit gate (``approve`` | ``auto`` | ``dry_run``);
- ``use_site_account()``: sign-in / sign-up mode plus the secret NAMES (never values);
- ``confirm_account_created()``: activates the pending vault entry.

Invariants:

- The screenshot and the host shown to the user come from the engine's own CDP connection
  (``io.screenshot_png`` / ``io.current_host``), never from the model.
- Every wait is bounded by ``min(intervention_timeout_s, allowance_left)``; at most
  ``max_interventions`` help / question requests per run (the submit gate is exempt from the
  count but not from the allowance, so it can always be asked while allowance remains).
- Anything but an explicit approval blocks the submit: ``io.freeze()`` runs FIRST (a python cell
  emitted in the same response after the approval call still runs once the tool returns), then the
  tool returns STOP text and sets ``ApplyTools.stop_event`` for the engine to cancel the run.
- Free-text password requests are refused before anything reaches the user; no tool ever returns a
  secret value; a vaulted password is scrubbed from every outgoing text.
- 1.x refuses tool arguments containing ``<secret:...>`` natively; we rely on that.

This module must stay importable in the isolated engine child: no DB / Redis / settings imports at
module level (``activate_in_process`` imports the DB lazily).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import secrets
import time
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import structlog
from browser_use import Tools

from app.core.automation.runtime.contract import (
    ApplyRequest,
    EngineIO,
    InterventionAnswer,
    InterventionKind,
)

logger = structlog.get_logger(__name__)

HELP_ACTION = "request_human_help"
HELP_KINDS: frozenset[str] = frozenset({"captcha", "2fa", "verification"})
LOGIN_REFUSED = (
    "Passwords are never asked from the user. If the site needs an account, call "
    "use_site_account() and type the secrets with type_secret; if no account is configured, "
    "finish with needs_human."
)
NO_RESPONSE_TEXT = "no response: finish with needs_human"
NO_RESPONSE_OPTIONAL_TEXT = (
    "no response: leave the field blank or choose the decline option; if the form requires this "
    "field, finish with submitted=false and say so in notes"
)
LIMIT_TEXT = "intervention limit reached: finish with needs_human"
STOP_TEXT = (
    "STOP: the submission was not approved and the browser is now frozen. Do not click, type or "
    "navigate any more; end the run now."
)
PASSWORD_STOP_TEXT = (
    "STOP: a password field does not hold the account password, so the submission was refused and "
    "the browser is now frozen. End the run now."
)
DRY_RUN_TEXT = (
    "STOP: dry run, nothing is submitted and the browser is now frozen. End the run now with "
    "everything filled in."
)
_PRESS_ONCE_TEXT = (
    "Never click it again: after a network or server error, a timeout, 'please try again' or "
    "nothing after about 30 seconds, finish with submitted=false and quote the site's message. "
    "Only field-level validation messages may be fixed, and then call request_submit_approval "
    "again before submitting."
)
APPROVED_TEXT = (
    "APPROVED: the user approved. Click the final submit button ONCE now, exactly as approved, "
    f"then wait for the page to settle. {_PRESS_ONCE_TEXT}"
)
AUTO_TEXT = (
    "OK: auto mode, no approval needed. Click the final submit button ONCE now, then wait for "
    f"the page to settle. {_PRESS_ONCE_TEXT}"
)

# Secret placeholder names (mirrors core.automation.accounts; asserted equal in tests; duplicated
# so this module never imports the DB-backed accounts layer in the engine child).
SECRET_EMAIL = "x_account_email"
SECRET_PASSWORD = "x_account_password"

STOP_SUBMIT_REJECTED = "submit_rejected"
STOP_DRY_RUN = "dry_run"
STOP_PASSWORD_VIOLATION = "password_violation"
STOP_NO_APPROVAL = "no_approval"
STOP_CAPTCHA = "captcha"
CAPTCHA_STOP_TEXT = (
    "STOP: nobody resolved the CAPTCHA and the browser is now frozen. Do not touch it; end the "
    "run now."
)

_PROMPT_CAP = 500
_QUESTION_PROMPT_CAP = 2000  # ask_user_question batches every missing field into one numbered list
_SUMMARY_CAP = 2000
_OPTION_CAP = 100
_MAX_OPTIONS = 10
_HELP_ANSWER_CAP = 500  # codes / short tokens (request_human_help); the UI caps these at 200
# prose answers (D1); == intervention.MAX_ANSWER == protocol.Answer.text max_length. Duplicated
# on purpose: importing app.core.automation.intervention would pull redis into the engine child.
_QUESTION_ANSWER_CAP = 2000
_FREEZE_BOUND_S = 10.0
_GRACE_S = 5.0  # the io should honour timeout_s itself; this only guards a hung channel


def _norm(text: str) -> str:
    """NFKD, casefold, strip combining marks and format chars (soft hyphen, zero-width joiners):
    applied identically to prompts and stems."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(
        c for c in decomposed if not unicodedata.combining(c) and unicodedata.category(c) != "Cf"
    )


# Password words in many languages, normalised like the prompt. Never relayed to the user.
_PASSWORD_STEMS = (
    r"password|passwd|passphrase|pass[\s_-]*(?:word|wd|phrase)|contrasena|mot de passe|mdp|"
    r"passwort|kennwort|senha|parola d.ordine|wachtwoord|sifre|пароль|كلمة المرور|كلمة السر|"
    "密码|パスワード|暗証|비밀번호|पासवर्ड"
)
_PASSWORD = re.compile(_norm(_PASSWORD_STEMS))

# One-time codes are legitimate 2FA help: stripped before the password check, for the
# 2fa / verification kinds only.
_TWO_FACTOR_PHRASES = re.compile(
    _norm(
        r"(?:one[\s-]*time|temporary|single[\s-]*use|verification|security)\s+"
        r"(?:password|passcode|code)|\b(?:t?otp)\b|mot de passe à usage unique|"
        r"einmalpasswort|contraseña de un solo uso|contraseña temporal"
    )
)


def _mentions_password(kind: str, prompt: str) -> bool:
    text = _norm(prompt)
    if kind in {"2fa", "verification"}:
        text = _TWO_FACTOR_PHRASES.sub(" ", text)
    return _PASSWORD.search(text) is not None


_SECRET_PLACEHOLDER = re.compile(r"<secret:[^>]{0,80}>")


def _clean(text: str, limit: int) -> str:
    """Drop control / format / bidi characters, trim and cap model- or user-written text."""
    kept = "".join(
        c
        for c in text
        if c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Co", "Cn"}
    )
    return kept.strip()[:limit]


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass
class ToolState:
    """What the engine reads after (or during) the run."""

    interventions_used: int = 0
    wait_spent_s: float = 0.0
    stop_reason: str | None = None
    password_violation: bool = False
    pre_submit: bool = False  # auto: marker recorded; approve: the user approved
    submit_approved: bool = False
    needs_human_kind: str | None = None  # set when a required answer never came
    account_confirmed: bool = False

    @property
    def stopped(self) -> bool:
        return self.stop_reason is not None


class ApplyTools(Tools):
    """``browser_use.Tools`` plus the run state the engine inspects.

    ``stop_event`` is set when a tool decided the run must end (submit rejected, dry run, password
    violation); the engine cancels the agent task when it fires. ``state`` carries the details.
    """

    def __init__(self) -> None:
        super().__init__()
        self.state = ToolState()
        self.stop_event = asyncio.Event()
        # engine-side stop without a model call (the CDP CAPTCHA guard, the submit lock):
        # ``halt(reason, kind)``; ``kind`` None leaves ``needs_human_kind`` unset (the submit lock's
        # ambiguous result is ``submitted_unconfirmed``, not a human request).
        # Wired by ``build_tools``; ``None`` on a bare ``ApplyTools``.
        self.halt: Callable[[str, str | None], Awaitable[None]] | None = None

    @property
    def stopped(self) -> bool:
        return self.stop_event.is_set()


class _Runtime:
    def __init__(
        self,
        req: ApplyRequest,
        io: EngineIO,
        tools: ApplyTools,
        *,
        on_stop: Callable[[str], None] | None,
        activate_account: Callable[[str, str], Awaitable[None]] | None,
        clock: Callable[[], float],
    ) -> None:
        self.req = req
        self.io = io
        self.tools = tools
        self.state = tools.state
        self.on_stop = on_stop
        self.activate_account = activate_account
        self.clock = clock
        self._vault_passwords = {
            v
            for values in req.sensitive_data.values()
            for k, v in values.items()
            if k == SECRET_PASSWORD and v
        }

    # -- text hygiene -------------------------------------------------------------------------
    def _scrub(self, text: str) -> str:
        for pw in self._vault_passwords:
            text = text.replace(pw, "[redacted]")
        return _SECRET_PLACEHOLDER.sub("[redacted]", text)

    def _outgoing(self, text: str, limit: int) -> str:
        return self._scrub(_clean(text, limit))

    # -- relay to the user --------------------------------------------------------------------
    def _remaining_wait(self) -> float:
        left = self.req.intervention_allowance_s - self.state.wait_spent_s
        return min(float(self.req.intervention_timeout_s), left)

    async def _ask(
        self,
        kind: InterventionKind,
        prompt: str,
        *,
        options: tuple[str, ...] = (),
        required: bool = True,
        timeout_s: float,
        summary: Mapping[str, Any] | None = None,
    ) -> InterventionAnswer | None:
        """One blocking user request; ``None`` means nobody answered (timeout, dismissal, error)."""
        screenshot_b64: str | None = None
        host: str | None = None
        try:
            png = await self.io.screenshot_png()
            screenshot_b64 = base64.b64encode(png).decode() if png else None
        except Exception as exc:  # no screenshot is not fatal; the user can still answer
            logger.warning("apply.tool_screenshot_failed", error_type=type(exc).__name__)
        try:
            host = self.io.current_host() or None
        except Exception as exc:
            logger.warning("apply.tool_host_failed", error_type=type(exc).__name__)
        started = self.clock()
        answer: InterventionAnswer | None
        try:
            answer = await asyncio.wait_for(
                self.io.request_intervention(
                    kind=kind,
                    prompt=prompt,
                    options=options,
                    required=required,
                    timeout_s=timeout_s,
                    screenshot_b64=screenshot_b64,
                    host=host,
                    summary=summary,
                ),
                timeout=timeout_s + _GRACE_S,
            )
        except Exception as exc:  # a broken channel means no answer, never a crashed step
            logger.warning(
                "apply.tool_intervention_failed", kind=kind, error_type=type(exc).__name__
            )
            answer = None
        self.state.wait_spent_s += max(0.0, self.clock() - started)
        if answer is None or answer.status != "answered":
            logger.info("apply.tool_intervention_unanswered", kind=kind)
            return None
        return answer

    def _answer_text(self, answer: InterventionAnswer, limit: int) -> str:
        return _clean(answer.text or "", limit)

    async def _help_like(
        self,
        kind: InterventionKind,
        prompt: str,
        *,
        options: tuple[str, ...] = (),
        required: bool = True,
    ) -> InterventionAnswer | str:
        """Gate + ask for a counted request. Returns the answer, or the text to hand the model."""
        if self.state.stopped:
            return STOP_TEXT
        if self.state.interventions_used >= self.req.max_interventions:
            if not required:  # optional: decline path, the run goes on
                return NO_RESPONSE_OPTIONAL_TEXT
            self.state.needs_human_kind = self.state.needs_human_kind or str(kind)
            return LIMIT_TEXT
        timeout_s = self._remaining_wait()
        if timeout_s <= 0:
            if not required:
                return NO_RESPONSE_OPTIONAL_TEXT
            self.state.needs_human_kind = self.state.needs_human_kind or str(kind)
            return NO_RESPONSE_TEXT
        self.state.interventions_used += 1
        answer = await self._ask(
            kind, prompt, options=options, required=required, timeout_s=timeout_s
        )
        if answer is None:
            if required:
                self.state.needs_human_kind = str(kind)
                return NO_RESPONSE_TEXT
            return NO_RESPONSE_OPTIONAL_TEXT
        return answer

    # -- tools --------------------------------------------------------------------------------
    async def request_human_help(self, kind: str, prompt: str) -> str:
        kind = _clean(str(kind), 32).lower()
        if kind not in HELP_KINDS or _mentions_password(kind, prompt):
            # Log the kind only: the prompt is model-written text that may quote page content.
            logger.warning("apply.human_help_refused", kind=kind[:32])
            return LOGIN_REFUSED
        text = self._outgoing(prompt, _PROMPT_CAP)
        result = await self._help_like(kind, text)  # type: ignore[arg-type]
        if isinstance(result, str):
            if kind == "captcha" and result in (NO_RESPONSE_TEXT, LIMIT_TEXT):
                # v1: a CAPTCHA nobody resolved ends the run, frozen. Left to the model it would
                # try the challenge itself (the L1 captcha_wall failure).
                self.state.needs_human_kind = "captcha"
                await self._stop(STOP_CAPTCHA, hold=False)
                return CAPTCHA_STOP_TEXT
            return result
        reply = self._answer_text(result, _HELP_ANSWER_CAP)
        return f"user answer: {reply}" if reply else "user reports the request is resolved"

    async def ask_user_question(
        self, question: str, options: list[str] | None = None, required: bool = True
    ) -> str:
        opts = tuple(
            o for o in (_clean(str(o), _OPTION_CAP) for o in (options or [])[:_MAX_OPTIONS]) if o
        )
        if _mentions_password("question", question) or any(
            _mentions_password("question", o) for o in opts
        ):
            logger.warning("apply.question_refused")
            return LOGIN_REFUSED
        cleaned = _clean(question, 10_000)
        if len(cleaned) > _QUESTION_PROMPT_CAP:
            return (
                f"refused: the question is {len(cleaned)} characters; the limit is "
                f"{_QUESTION_PROMPT_CAP}. Split it into two calls."
            )
        text = self._scrub(cleaned)
        if not text:
            return "refused: the question is empty"
        result = await self._help_like(
            "question", text, options=tuple(self._scrub(o) for o in opts), required=required
        )
        if isinstance(result, str):
            return result
        reply = self._answer_text(result, _QUESTION_ANSWER_CAP)
        for option in opts:  # an option picked in the UI comes back canonical
            if reply.casefold() == option.casefold():
                return f"user answer: {option}"
        return f"user answer: {reply}" if reply else "user gave no text"

    async def halt(self, reason: str, needs_human_kind: str | None) -> None:
        """Engine-initiated stop (not a model tool call): freeze, flag, never hold.

        ``needs_human_kind=None`` stops without asking for a human (an ambiguous submit result)."""
        if self.state.stopped:
            return
        if needs_human_kind:
            self.state.needs_human_kind = needs_human_kind
        await self._stop(reason, hold=False)

    async def _arm_submit_guard(self) -> bool:
        """Arm the engine's post-approval submit lock BEFORE the tool tells the model to click.

        Fail closed: if the guard cannot be armed (or hangs), nothing may click the submit button,
        so the browser is frozen and the run stops exactly like an unanswered approval."""
        try:
            await asyncio.wait_for(self.io.arm_submit_guard(), timeout=_FREEZE_BOUND_S)
        except Exception as exc:  # incl. TimeoutError and NotImplementedError (unwired IO)
            logger.error("apply.submit_guard_arm_failed", error_type=type(exc).__name__)
            self.state.needs_human_kind = "submit_approval"
            await self._stop(STOP_NO_APPROVAL)
            return False
        return True

    async def _stop(self, reason: str, *, hold: bool = True) -> None:
        """Freeze the browser FIRST, then flag the stop (see module docstring).

        If the freeze fails or hangs the browser is NOT frozen, so returning would release a
        same-response python cell (the submit click). The stop is still signalled, but with
        ``hold`` the call never returns: the engine cancels the agent task on ``stop_event``.
        ``hold=False`` is for stops that are not guarding a submit click (CAPTCHA, engine halt).
        """
        frozen = True
        try:
            await asyncio.wait_for(self.io.freeze(), timeout=_FREEZE_BOUND_S)
        except Exception as exc:  # incl. TimeoutError; fail closed below
            frozen = False
            logger.error("apply.freeze_failed", error_type=type(exc).__name__)
        self.state.stop_reason = self.state.stop_reason or reason
        self.tools.stop_event.set()
        if self.on_stop is not None:
            try:
                self.on_stop(reason)
            except Exception as exc:
                logger.warning("apply.on_stop_failed", error_type=type(exc).__name__)
        logger.info("apply.submit_blocked", reason=reason, frozen=frozen)
        if not frozen and hold:
            await asyncio.Event().wait()  # hold the barrier until the engine cancels the run

    def _vault_sha(self) -> str | None:
        for pw in sorted(self._vault_passwords):
            return _sha256(pw)
        return None

    async def request_submit_approval(self, summary: str) -> str:
        if self.state.stopped:
            return STOP_TEXT
        mode = self.req.submit_mode
        if mode == "dry_run":
            await self._stop(STOP_DRY_RUN)
            return DRY_RUN_TEXT
        if mode == "auto":
            if not await self._arm_submit_guard():
                return STOP_TEXT
            self.state.pre_submit = True
            return AUTO_TEXT
        # approve: the password check comes BEFORE asking, so the user never approves a bad form.
        # With no vaulted password, compare against a digest nothing can match: any non-empty
        # password input (an invented password) then fails the check.
        sha = self._vault_sha() or _sha256(secrets.token_hex(32))
        try:
            ok = await self.io.password_fields_match(sha)
        except Exception as exc:  # cannot verify -> fail closed
            logger.error("apply.password_check_failed", error_type=type(exc).__name__)
            ok = False
        if not ok:
            self.state.password_violation = True
            await self._stop(STOP_PASSWORD_VIOLATION)
            return PASSWORD_STOP_TEXT
        timeout_s = self._remaining_wait()
        answer: InterventionAnswer | None = None
        if timeout_s > 0:
            answer = await self._ask(
                "submit_approval",
                self._outgoing(summary, _SUMMARY_CAP),
                required=True,
                timeout_s=timeout_s,
                summary=self._approval_summary(),
            )
        if answer is None or answer.approved is not True:
            if answer is None:
                self.state.needs_human_kind = "submit_approval"
            await self._stop(STOP_SUBMIT_REJECTED if answer is not None else STOP_NO_APPROVAL)
            return STOP_TEXT
        # Armed inside the tool: a python cell emitted in the same response runs only after this
        # returns, so the click it carries is already under the submit lock.
        if not await self._arm_submit_guard():
            return STOP_TEXT
        self.state.pre_submit = True
        self.state.submit_approved = True
        return APPROVED_TEXT

    def _approval_summary(self) -> dict[str, Any]:
        """What the submit_approval modal shows besides the prompt: job + files we upload."""
        req = self.req
        fields = [
            {"label": "Job", "value": self._outgoing(f"{req.job_title} at {req.job_company}", 200)}
        ]
        files: list[dict[str, Any]] = []
        for path in (req.resume_path, req.cover_letter_path):
            if not path:
                continue
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            files.append({"name": self._outgoing(os.path.basename(path), 120), "size": size})
        return {"fields": fields, "files": files}

    def _account_secrets_present(self) -> bool:
        return any(
            SECRET_EMAIL in values and SECRET_PASSWORD in values
            for values in self.req.sensitive_data.values()
        )

    async def use_site_account(self) -> str:
        mode = self.req.account_mode
        if mode is None or not self._account_secrets_present():
            return (
                "error: no site account is configured for this run; continue as a guest if the "
                "site allows it, otherwise finish with submitted=false and say why in notes"
            )
        steps = (
            f"type_secret('{SECRET_EMAIL}') into the email / username field and "
            f"type_secret('{SECRET_PASSWORD}') into the password field(s)"
        )
        if mode == "signin":
            return (
                f"mode: signin. Sign in to the existing account: {steps}. Never toggle "
                "show-password and never read the values."
            )
        return (
            f"mode: signup. Create the account: {steps} (type the password again in any confirm "
            "field). Never toggle show-password and never read the values. When the site "
            "confirms the account exists, call confirm_account_created()."
        )

    async def confirm_account_created(self) -> str:
        if self.req.account_mode != "signup" or not self.req.account_scope:
            return "error: there is no pending account to confirm in this run"
        if self.state.account_confirmed:
            return "already confirmed"
        if self.activate_account is not None:
            try:
                await self.activate_account(self.req.user_id, self.req.account_scope)
            except Exception as exc:
                logger.error("apply.account_activation_failed", error_type=type(exc).__name__)
                return "error: could not record the account; continue and report it in your result"
        self.state.account_confirmed = True
        return "account recorded as created"


_HELP_TOOL_DESCRIPTION = (
    "REQUIRED for every CAPTCHA or human-verification check (image grid, 'I'm not a robot' "
    "checkbox, puzzle, audio): you must never solve or click one yourself; call this with "
    "kind='captcha' as soon as you see it, alone in its step. Also for a 2FA / verification "
    "code (kind '2fa' or 'verification'); prompt tells the user exactly what you need (e.g. "
    "'Enter the 6-digit code sent to your phone'). Never use this to request a password or other "
    "login credentials. Blocks until the user answers; returns their answer, or a STOP / "
    "no-response notice (then end the run)."
)
_QUESTION_DESCRIPTION = (
    "Ask the user for facts only they can answer (never a password or credential), and for a "
    "required prose field (cover letter, 'why us') with no matching saved answers entry or cover "
    "letter text on the sheet; never write prose yourself. Put every missing required field in "
    "ONE call as a numbered list (at most 2000 characters; calls are limited per run) without "
    "options; with a single "
    "field give options when the form "
    "offers a fixed set. required=true (the default) whenever the form marks the field required "
    "(*); required=false ONLY for a field the form marks optional, which may then be left blank. "
    "Blocks until the user answers."
)
_APPROVAL_DESCRIPTION = (
    "Ask the user to approve the final submit. Call it ALONE as its own step, only when every "
    "field is filled and the next click would submit; act only on its answer. summary lists what "
    "will be submitted (field names and values you entered, files attached). If the result "
    "starts with STOP, do nothing more and end the run."
)
_SITE_ACCOUNT_DESCRIPTION = (
    "Get the account mode for this career site (signin or signup) and the secret names to type "
    "with type_secret. Returns names only, never values."
)
_CONFIRM_ACCOUNT_DESCRIPTION = (
    "Call after the site confirms the new account was created (signup mode only), so it is saved "
    "as usable."
)


def build_tools(
    req: ApplyRequest,
    io: EngineIO,
    *,
    on_stop: Callable[[str], None] | None = None,
    activate_account: Callable[[str, str], Awaitable[None]] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> ApplyTools:
    """The apply agent's tools for ONE run.

    ``on_stop(reason)`` is called after the freeze when a tool ends the run (the engine can also
    wait on ``tools.stop_event``). ``activate_account(user_id, scope)`` persists a confirmed
    sign-up; when ``None`` the tool only sets ``state.account_confirmed`` for the engine to
    forward to the parent (the isolated child has no DB).
    """
    tools = ApplyTools()
    rt = _Runtime(req, io, tools, on_stop=on_stop, activate_account=activate_account, clock=clock)

    tools.halt = rt.halt

    @tools.action(_HELP_TOOL_DESCRIPTION)
    async def request_human_help(
        kind: Literal["captcha", "2fa", "verification"], prompt: str
    ) -> str:
        return await rt.request_human_help(kind, prompt)

    @tools.action(_QUESTION_DESCRIPTION)
    async def ask_user_question(
        question: str, options: list[str] | None = None, required: bool = True
    ) -> str:
        return await rt.ask_user_question(question, options, required)

    @tools.action(_APPROVAL_DESCRIPTION)
    async def request_submit_approval(summary: str) -> str:
        return await rt.request_submit_approval(summary)

    @tools.action(_SITE_ACCOUNT_DESCRIPTION)
    async def use_site_account() -> str:
        return await rt.use_site_account()

    @tools.action(_CONFIRM_ACCOUNT_DESCRIPTION)
    async def confirm_account_created() -> str:
        return await rt.confirm_account_created()

    return tools


async def activate_in_process(user_id: str, scope: str) -> None:
    """``activate_account`` for an in-process engine (tests, spikes): flips the vault entry."""
    from app.core.automation import accounts
    from app.db.session import async_session_factory

    async with async_session_factory() as db:
        await accounts.activate_account(db, user_id, scope)
