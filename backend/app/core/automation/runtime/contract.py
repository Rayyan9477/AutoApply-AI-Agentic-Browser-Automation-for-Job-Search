"""Engine contract: the only types the apply pipeline and the browser engine share.

Pure data and ``typing.Protocol``: no DB, Redis, settings singleton or ``browser_use`` import, so
the engine can run in an isolated child process and every lane can code against this file.
Revised for browser-use 1.x (docs/superpowers/plans/2026-12-08-browser-use-1x-adoption.md 2.5):
no ``fallback_model``/``judge_model``/``storage_state``/``browser_args``; the judge uses the
run's own model; human waits are blocking tools bounded by ``intervention_allowance_s``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, get_args, runtime_checkable
from urllib.parse import urlsplit

from app.core.automation.runtime import tenant

# Upper bound of ``build_answer_sheet`` (50 saved answers at ~1.3K chars, 50 work-authorization
# lines, profile + background; about 80K at the schema maximum) with headroom. The isolation wire
# and any producer-side trim share it, so a legal saved-answer set is never refused.
MAX_ANSWER_SHEET_CHARS = 128 * 1024

Reasoning = Literal["off", "low", "medium"]
SubmitMode = Literal["approve", "auto", "dry_run"]
AccountMode = Literal["signin", "signup"]
Outcome = Literal[
    "submitted_confirmed",
    "submitted_unconfirmed",
    "not_submitted",
    "ready_to_submit",
    "needs_human",
    "error",
]
StopReason = Literal["done", "max_steps", "timeout", "budget", "cancelled", "crash"]
InterventionKind = Literal[
    "captcha", "2fa", "verification", "question", "submit_approval", "site_account"
]
InterventionStatus = Literal["answered", "timed_out", "dismissed"]

OUTCOMES: tuple[str, ...] = get_args(Outcome)
STOP_REASONS: tuple[str, ...] = get_args(StopReason)
INTERVENTION_KINDS: tuple[str, ...] = get_args(InterventionKind)
SUBMIT_MODES: tuple[str, ...] = get_args(SubmitMode)
REASONING_LEVELS: tuple[str, ...] = get_args(Reasoning)

# Outcomes that assert a submission request really left the browser.
_SUBMITTED_OUTCOMES = frozenset({"submitted_confirmed", "submitted_unconfirmed"})


class ContractError(ValueError):
    """An ``ApplyRequest`` / ``ApplyOutcome`` / answer violates the engine contract."""


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise ContractError(message)


@dataclass(frozen=True)
class ApplyRequest:
    """Everything the engine needs for ONE application attempt. Immutable.

    ``sensitive_data``, ``answer_sheet`` and ``cookies`` are excluded from ``repr`` so a logged
    request never prints PII; the engine must still never log them.
    """

    # identity
    run_id: str
    application_id: str
    user_id: str
    # target
    job_url: str
    job_title: str
    job_company: str  # title/company are sanitized + capped by the caller
    ats_family: str | None
    skill_domain: str  # "ats:workday" | "site:acme.com"
    allowed_domains: tuple[str, ...]
    # files (per-run dir, human file names)
    resume_path: str
    cover_letter_path: str | None
    # applicant data
    answer_sheet: str = field(repr=False)  # non-PII facts, fenced as data
    sensitive_data: Mapping[str, Mapping[str, str]] = field(repr=False)  # pattern -> {name: value}
    # CDP Storage.setCookies payload (session reuse): auth secrets, never printed
    cookies: tuple[Mapping[str, Any], ...] | None = field(repr=False)
    skills_text: str  # curated library + user skills, sanitized
    # LLM
    model: str  # Bedrock inference profile, e.g. "us.anthropic.claude-sonnet-4-6"
    region: str
    reasoning: Reasoning
    use_judge: bool
    max_context_chars: int
    # limits
    max_steps: int
    run_timeout_s: int
    intervention_timeout_s: int  # one blocking human-help call
    intervention_allowance_s: int  # total human-wait added to run(timeout=...)
    max_interventions: int
    budget_usd: float
    budget_reserve_usd: float
    # behaviour
    submit_mode: SubmitMode
    headless: bool
    artifacts_dir: str
    screenshots_keep: int
    # Chromium
    chromium_path: str | None
    window_w: int
    window_h: int
    # ATS account (adoption plan 8.4); vault password is delivered via sensitive_data only
    account_scope: str | None
    account_mode: AccountMode | None
    # offline test bed: allows host_resolver_rules; production validator forbids both.
    # The rules map the bed's hosts to loopback; apply.py reads the bed's port from the form
    # "MAP *.test 127.0.0.1:<port>, MAP * ~NOTFOUND" (the job URLs carry that same port, so a
    # port-less rule reaches the same listener but gives preflight no bed transport).
    test_bed: bool = False
    host_resolver_rules: str = ""
    # Lane G decides (D14): Chromium --no-sandbox when the worker image cannot give it a sandbox.
    chrome_no_sandbox: bool = False
    # Tenant pins of the path-tenant ATSs the applicant's PII may be typed on: ``(root, key)``
    # (``runtime.tenant``). The engine's CDP layer refuses every Document of another tenant of a
    # pinned root, in any frame. Empty = no path-tenant ATS in this run.
    tenant_pins: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        self._check_tenant_pins()
        for name in ("run_id", "application_id", "user_id", "job_url", "model", "region"):
            _require(bool(getattr(self, name).strip()), f"{name} must be non-empty")
        scheme = urlsplit(self.job_url).scheme.lower()
        _require(scheme in ("http", "https"), "job_url must be an http(s) URL")
        _require(scheme == "https" or self.test_bed, "job_url must be https unless test_bed")
        _require(len(self.allowed_domains) > 0, "allowed_domains must not be empty")
        _require(all(d.strip() for d in self.allowed_domains), "allowed_domains has a blank entry")
        _require(bool(self.resume_path.strip()), "resume_path must be non-empty")
        _require(self.reasoning in REASONING_LEVELS, f"reasoning must be one of {REASONING_LEVELS}")
        _require(self.submit_mode in SUBMIT_MODES, f"submit_mode must be one of {SUBMIT_MODES}")
        _require(self.max_steps > 0, "max_steps must be > 0")
        _require(self.run_timeout_s > 0, "run_timeout_s must be > 0")
        _require(self.intervention_timeout_s > 0, "intervention_timeout_s must be > 0")
        _require(self.intervention_allowance_s >= 0, "intervention_allowance_s must be >= 0")
        _require(self.max_interventions >= 0, "max_interventions must be >= 0")
        _require(self.max_context_chars > 0, "max_context_chars must be > 0")
        _require(self.budget_usd > 0, "budget_usd must be > 0")
        _require(0 <= self.budget_reserve_usd < self.budget_usd, "reserve must be in [0, budget)")
        _require(self.screenshots_keep >= 0, "screenshots_keep must be >= 0")
        _require(self.window_w > 0 and self.window_h > 0, "window size must be positive")
        _require(bool(self.artifacts_dir.strip()), "artifacts_dir must be non-empty")
        _require(self.account_mode in (None, "signin", "signup"), "bad account_mode")
        _require(
            self.account_mode is None or bool(self.account_scope),
            "account_mode requires account_scope",
        )
        _require(
            not self.host_resolver_rules or self.test_bed,
            "host_resolver_rules is only allowed with test_bed",
        )
        for pattern, values in self.sensitive_data.items():
            _require(bool(pattern.strip()), "sensitive_data has a blank domain pattern")
            _require(all(values), "sensitive_data has a blank placeholder name")

    def _check_tenant_pins(self) -> None:
        _require(len(self.tenant_pins) <= tenant.MAX_PINS, "too many tenant_pins")
        roots = [root for root, _ in self.tenant_pins]
        _require(len(set(roots)) == len(roots), "tenant_pins has a duplicate root")
        for root, key in self.tenant_pins:
            _require(
                tenant.extractor_for(root, test_bed=self.test_bed) is not None,
                "tenant_pins root is not a reviewed path-tenant ATS",
            )
            _require(tenant.valid_key(key), "tenant_pins key is not a normalised tenant key")
            covered = any(
                (root == d.removeprefix("*.") or root.endswith("." + d.removeprefix("*.")))
                if d.startswith("*.")
                else root == d
                for d in self.allowed_domains
            )
            _require(covered, "tenant_pins root is not covered by allowed_domains")

    @property
    def total_timeout_s(self) -> int:
        """``Agent.run(timeout=...)``: run budget plus the human-wait allowance."""
        return self.run_timeout_s + self.intervention_allowance_s


@dataclass(frozen=True)
class ApplyOutcome:
    """What the engine reports. ``cost_usd`` is the BudgetGuard ledger total (also on cancel)."""

    outcome: Outcome
    stop_reason: StopReason
    submission_attempted: bool
    confirmation_id: str | None = None
    confirmation_text: str | None = None
    agent_result: Mapping[str, Any] | None = None
    judgement: Mapping[str, Any] | None = None
    detector: Mapping[str, Any] = field(default_factory=dict)
    final_url: str | None = None
    final_page_excerpt: str = ""  # PII-redacted, <= 2000 chars
    steps: tuple[Mapping[str, Any], ...] = ()
    signals: Mapping[str, Any] = field(default_factory=dict)
    screenshots: tuple[str, ...] = ()  # last N + final (local paths)
    history_path: str | None = None  # gzipped messages JSON
    usage: tuple[Mapping[str, Any], ...] = ()  # BudgetGuard ledger rows
    cost_usd: float = 0.0
    duration_s: float = 0.0
    needs_human_kind: str | None = None
    error: str | None = None
    error_type: str | None = None
    # CDP cookie jar at the end of the run (session reuse); auth secrets: never printed or logged
    cookies: tuple[Mapping[str, Any], ...] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _require(self.outcome in OUTCOMES, f"outcome must be one of {OUTCOMES}")
        _require(self.stop_reason in STOP_REASONS, f"stop_reason must be one of {STOP_REASONS}")
        _require(self.cost_usd >= 0, "cost_usd must be >= 0")
        _require(self.duration_s >= 0, "duration_s must be >= 0")
        _require(len(self.final_page_excerpt) <= 2000, "final_page_excerpt exceeds 2000 chars")
        _require(
            self.outcome not in _SUBMITTED_OUTCOMES or self.submission_attempted,
            f"{self.outcome} requires submission_attempted",
        )
        _require(
            self.outcome != "needs_human" or bool(self.needs_human_kind),
            "needs_human requires needs_human_kind",
        )
        _require(
            self.outcome != "ready_to_submit" or not self.submission_attempted,
            "ready_to_submit implies nothing was submitted",
        )


def map_stop_reason(
    status: str | None, *, error_type: str | None = None, cancelled: bool = False
) -> StopReason:
    """Map browser-use 1.x ``result.status`` (+ error type / cancellation) to ``StopReason``."""
    if cancelled:
        return "cancelled"
    if status == "completed":
        return "done"
    if status == "max_steps":
        return "max_steps"
    if status == "timeout":
        return "timeout"
    if status == "error" and error_type == "RunCancelled":
        return "cancelled"
    if status == "error" and error_type == "BudgetExceeded":
        return "budget"
    return "crash"


@dataclass(frozen=True)
class CostEntry:
    """One priced model request (agent step, judge or compaction)."""

    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    price_known: bool = True  # False => priced at the deliberately high fallback rate

    def __post_init__(self) -> None:
        counts = (
            self.input_tokens,
            self.output_tokens,
            self.cache_read_tokens,
            self.cache_write_tokens,
        )
        _require(min(counts) >= 0, "token counts must be >= 0")
        _require(self.cost_usd >= 0, "cost_usd must be >= 0")


@dataclass(frozen=True)
class InterventionAnswer:
    """The user's reply to one blocking human-help request (sanitized by the parent)."""

    request_id: str
    status: InterventionStatus
    text: str | None = field(default=None, repr=False)  # may be a 2FA / verification code
    approved: bool | None = None  # submit_approval / site_account confirmations

    def __post_init__(self) -> None:
        _require(bool(self.request_id), "request_id must be non-empty")
        _require(
            self.status in ("answered", "timed_out", "dismissed"),
            "status must be answered|timed_out|dismissed",
        )


@runtime_checkable
class EngineIO(Protocol):
    """Engine -> parent channel. Implemented in-process (tests) or over the child's stdio."""

    async def emit_step(self, step: int, detail: str) -> None:
        """Live progress: ``detail`` is the first line of the step (never PII)."""
        ...

    async def emit_cost(self, entry: CostEntry, spent_usd: float) -> None:
        """One priced model request plus the running ledger total."""
        ...

    async def request_intervention(
        self,
        *,
        kind: InterventionKind,
        prompt: str,
        options: Sequence[str] = (),
        required: bool = True,
        timeout_s: float,
        screenshot_b64: str | None = None,
        host: str | None = None,
        summary: Mapping[str, Any] | None = None,
    ) -> InterventionAnswer:
        """Block until the user answers or ``timeout_s`` elapses.

        The engine (not the model) captures ``screenshot_b64`` and the current ``host`` and
        passes them here so the parent can persist ``intervene:{application_id}`` and emit the
        WebSocket event. ``summary`` (``submit_approval`` only) is the modal's content in the shape
        of the frontend's ``InterventionSummary``: ``{"fields": [{"label", "value"}], "files":
        [{"name", "size"}]}``.
        """
        ...

    async def emit_submit_attempt(self, *, url: str, method: str, step: int | None) -> None:
        """The SubmissionWatcher saw a submit request leave the browser.

        The parent MUST durably record this before the next step: if the child is then killed,
        crashes or times out before ``outcome`` is sent, the parent still knows a submission
        may have been filed and must never auto-retry (no duplicate application).
        """
        ...

    async def freeze(self) -> None:
        """Block ALL network on every target (``Network.setBlockedURLs(['*'])``).

        Called on submit rejection / dry-run so a same-response cell cannot still submit. The
        engine also refuses every further model request, so the run ends.
        """
        ...

    async def arm_submit_guard(self) -> None:
        """Arm the engine's submit lock (network layer) before the model may click the final submit.

        Called by the submit-approval tool after an approval (or in auto mode) and BEFORE the tool
        returns, so every later submit request is guarded regardless of what the model does. It
        must raise when the guard cannot be armed: the tool then freezes the browser and the click
        never happens (fail closed)."""
        ...

    # -- engine CDP: always answered by the engine's own connection, never by the model ---------

    async def screenshot_png(self) -> bytes | None:
        """PNG of the focused page over the engine's CDP connection (``None`` if unavailable)."""
        ...

    def current_host(self) -> str:
        """Host of the focused page, from the engine's URL timeline (never from the model)."""
        ...

    async def password_fields_match(self, expected_sha256: str) -> bool:
        """CDP: True iff every non-empty password input on every frame equals the vaulted
        password (sha256 hex compare). Never returns or logs a value; fails closed."""
        ...


class EngineIOBase:
    """Parent-side base for ``EngineIO``: the five engine-CDP methods are NOT the parent's job.

    ``run_engine`` wraps whatever IO it is given in a bound IO that answers ``screenshot_png``,
    ``current_host``, ``password_fields_match``, ``freeze`` and ``arm_submit_guard`` from its own
    CDP connection and delegates the rest, so a parent-side implementation only has to supply the
    four messages. A missing wiring raises ``NotImplementedError``, which the submit tool treats as
    "cannot arm": it fails closed (frozen, no click).
    """

    async def arm_submit_guard(self) -> None:
        raise NotImplementedError("answered by the engine's bound IO")

    async def screenshot_png(self) -> bytes | None:
        raise NotImplementedError("answered by the engine's bound IO")

    def current_host(self) -> str:
        raise NotImplementedError("answered by the engine's bound IO")

    async def password_fields_match(self, expected_sha256: str) -> bool:
        raise NotImplementedError("answered by the engine's bound IO")

    async def freeze(self) -> None:
        raise NotImplementedError("answered by the engine's bound IO")


RunEngine = Callable[[ApplyRequest, EngineIO], Awaitable[ApplyOutcome]]
