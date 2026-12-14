"""Wire protocol between the isolation parent and the engine child (NDJSON, JSON only).

Shared by both sides; imports only stdlib, pydantic and ``contract`` (never ``browser_use``).
Every byte the child sends is UNTRUSTED: frames are strict pydantic models with size caps, and
``ChildStateMachine`` enforces ordering. A violation never carries child-supplied text.
Spec: docs/superpowers/plans/2026-12-08-a2-process-isolation-spec.md section 6.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from app.core.automation.runtime.contract import (
    INTERVENTION_KINDS,
    MAX_ANSWER_SHEET_CHARS,
    ApplyOutcome,
    ApplyRequest,
    ContractError,
)

PROTOCOL_VERSION: Final = 1
MAX_FRAME_BYTES: Final = 8 * 1024 * 1024
MAX_INIT_BYTES: Final = 1024 * 1024
MAX_PARENT_FRAME_BYTES: Final = 64 * 1024
MAX_RUN_FRAMES: Final = 100_000
MAX_RUN_BYTES: Final = 64 * 1024 * 1024
HEARTBEAT_INTERVAL_S: Final = 5.0

FRAME_CAPS: Final[Mapping[str, int]] = {
    "hello": 4 * 1024,
    "heartbeat": 128,
    "step": 1024,
    "cost": 1024,
    "submit_attempt": 4 * 1024,
    "intervention_request": int(7.5 * 1024 * 1024),
    "intervention_abandon": 128,
    "outcome": 4 * 1024 * 1024,
    "fatal": 2 * 1024,
}

# ---- engine signals ------------------------------------------------------------------------
# What each value ``engine._build_outcome`` writes into ``ApplyOutcome.signals`` may be. The parent
# re-checks every value (``clean_engine_signals``). This is ROBUSTNESS, not security: a compromised
# child can still send any well-shaped value. The gate stops type confusion from an honest bug (a
# str where a bool belongs, a bool as a count, an uppercase reason) and bounds what is stored.
#
# A new engine signal = one line here + its key in the ``signals`` dict literal of
# ``engine._build_outcome`` (test_isolation_protocol pins the two key sets;
# test_isolation_signal_wire pins this table and every honest value). Pick the shape by what the
# value IS:
#   counts -> "count"; durations / ratios -> "number"; reasons, vendors, sources -> "token" (open
#   set) or "enum" (closed set); booleans -> "flag"; short free text -> "text"; avoid "json".
SignalKind = Literal["count", "number", "flag", "token", "enum", "text", "json"]
MAX_SIGNAL_COUNT: Final = 100_000
MAX_SIGNAL_NUMBER: Final = 1_000_000.0
MAX_SIGNAL_TEXT: Final = 512
_SIGNAL_TOKEN = re.compile(r"[a-z0-9_+]{1,64}")


@dataclass(frozen=True)
class SignalShape:
    """The declared shape of one engine signal value."""

    kind: SignalKind
    optional: bool = False  # None is also valid ("json" always accepts None)
    choices: tuple[str, ...] = ()  # the closed set of an "enum"


def _shape(kind: SignalKind, *choices: str, optional: bool = False) -> SignalShape:
    return SignalShape(kind, optional, tuple(sorted(choices)))


ENGINE_SIGNAL_SHAPES: Final[Mapping[str, SignalShape]] = MappingProxyType(
    {
        "decision_reason": _shape("token"),
        "forced_delivery": _shape("flag"),
        # D8: why a delivery was forced (None when it was not); "time" is the engine's spelling
        "forced_by": _shape("enum", "max_steps", "time", "timeout", "browser_gone", optional=True),
        "captcha_interactions": _shape("count"),
        "captcha_synthetic_touches": _shape("count"),
        "captcha_interstitial": _shape("token", optional=True),
        "captcha_wait_unresolved": _shape("token", optional=True),
        "captcha_waits": _shape("json"),
        "submit_interstitial": _shape("token", optional=True),
        "captcha_answers_blocked": _shape("count"),
        "confidence": _shape("enum", "high", "medium", "low"),
        "user_agent": _shape("text", optional=True),
        "submit_attempt": _shape("json"),
        # SubmitGuard (owner D3): the lock summary and its counters
        "submit_guard": _shape("json"),
        "resubmits_blocked": _shape("count"),
        "duplicate_submits": _shape("count"),
        "submit_ambiguous": _shape("flag"),
        "account_requests": _shape("count"),
        "non_get_requests": _shape("count"),
        "downloads_denied": _shape("count"),
        "downloads_completed": _shape("count"),
        "post_freeze_requests": _shape("count"),
        "egress_denied": _shape("count"),
        "egress_denied_hosts": _shape("json"),
        # path-tenant pin (runtime.tenant): Documents of ANOTHER tenant of a pinned ATS root the
        # engine refused (count), and the pinned roots they were on (<= 8, never a URL or a key)
        "tenant_denied": _shape("count"),
        "tenant_denied_roots": _shape("json"),
        "target_setup_failures": _shape("json"),
        "frozen": _shape("flag"),
        # a tools.STOP_* value; excuses a child-side "cancelled" stop (isolation._from_wire, D9)
        "tool_stop": _shape("token", optional=True),
        "account_confirmed": _shape("flag"),  # activates a vault account (apply._persist_account)
        "password_violation": _shape("flag"),
        "interventions": _shape("count"),
        "approval": _shape("enum", "approved", "rejected", "timed_out", "dismissed", optional=True),
        "stopped_by": _shape("enum", "budget", "cancelled", "unpriced", optional=True),
        "requests": _shape("count"),
        "ledger_matches_result": _shape("flag", optional=True),
        "steps_run": _shape("count", optional=True),
    }
)
# The keys ``engine._build_outcome`` writes into ``signals`` (a test pins this to the engine AST).
ENGINE_SIGNAL_KEYS: Final[frozenset[str]] = frozenset(ENGINE_SIGNAL_SHAPES)


class SignalDrops(NamedTuple):
    """What ``clean_engine_signals`` did not keep exactly as sent."""

    unknown: int  # keys the engine never writes (incl. a forged "isolation"); never logged
    rejected: tuple[str, ...]  # engine keys whose value had the wrong shape: dropped
    clamped: tuple[str, ...]  # engine keys kept at their cap (count, number, text)


def clean_engine_signals(
    raw: Mapping[str, Any], shapes: Mapping[str, SignalShape] = ENGINE_SIGNAL_SHAPES
) -> tuple[dict[str, Any], SignalDrops]:
    """The engine signals worth keeping from the child, each in its declared shape (no raise)."""
    kept: dict[str, Any] = {}
    unknown = 0
    rejected: list[str] = []
    clamped: list[str] = []
    for key, value in raw.items():
        shape = shapes.get(key)
        if shape is None:
            unknown += 1
            continue
        if value is None and (shape.optional or shape.kind == "json"):
            kept[key] = None
            continue
        ok, value, capped = _check_signal(shape, value)
        if not ok:
            rejected.append(key)
            continue
        if capped:
            clamped.append(key)
        kept[key] = value
    return kept, SignalDrops(unknown, tuple(rejected), tuple(clamped))


def _check_signal(shape: SignalShape, value: Any) -> tuple[bool, Any, bool]:
    """(acceptable, the value to keep, clamped) for one non-None value."""
    kind = shape.kind
    if kind == "count":  # bool is an int subclass but never a count; a negative count never honest
        if type(value) is not int or value < 0:
            return False, value, False
        return True, min(value, MAX_SIGNAL_COUNT), value > MAX_SIGNAL_COUNT
    if kind == "number":
        if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
            return False, value, False
        if value < 0:
            return False, value, False
        return True, min(value, MAX_SIGNAL_NUMBER), value > MAX_SIGNAL_NUMBER
    if kind == "flag":
        return type(value) is bool, value, False
    if kind == "token":  # fullmatch: a "$" anchor would accept a trailing newline
        return isinstance(value, str) and _SIGNAL_TOKEN.fullmatch(value) is not None, value, False
    if kind == "enum":
        return isinstance(value, str) and value in shape.choices, value, False
    if kind == "text":
        if not isinstance(value, str):
            return False, value, False
        return True, value[:MAX_SIGNAL_TEXT], len(value) > MAX_SIGNAL_TEXT
    return True, value, False  # "json": already finite and size-capped by ``OutcomeWire._free``


ViolationCode = Literal[
    "frame_too_large",
    "bad_json",
    "schema",
    "seq",
    "order",
    "after_terminal",
    "flood",
    "budget_overrun",
    "password_prompt",
    "approval_mode",
    "bad_outcome",
]

_SHOT_NAME = re.compile(r"^screenshots/(step_\d{2}\.(jpg|jpeg|png)|final\.png)$")
_ERROR_TYPE = re.compile(r"^[A-Za-z_]{1,64}$")
_MODEL_NAME = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
_MODEL_BAD = re.compile(r"[^A-Za-z0-9._:/-]")
MAX_USAGE_ROWS: Final = 5000


def sanitize_model(model: str) -> str:
    """The model label the child puts on the wire (shared so the parent can compare it)."""
    return _MODEL_BAD.sub("_", model)[:128] or "unknown"


class ProtocolViolation(Exception):  # noqa: N818 - public name in the spec
    """A frame broke the protocol. ``code`` is a fixed token; child text is never attached."""

    def __init__(self, code: ViolationCode) -> None:
        super().__init__(code)
        self.code: ViolationCode = code


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


def _finite(value: Any, depth: int = 0) -> Any:
    """Reject non-finite floats and absurd nesting inside free-form JSON payloads."""
    if depth > 24:
        raise ValueError("nesting too deep")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite float")
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError("non-string key")
            _finite(v, depth + 1)
    elif isinstance(value, list):
        for v in value:
            _finite(v, depth + 1)
    return value


class _Envelope(_M):
    v: Literal[1] = 1
    seq: int = Field(ge=0, le=10_000_000)


# ---- child -> parent ----------------------------------------------------------------------


class HelloReport(_M):
    uid: int | None = None
    euid: int | None = None
    gid: int | None = None
    groups: list[int] = Field(default_factory=list, max_length=32)
    dumpable: bool | None = None
    no_new_privs: bool | None = None
    caps_zero: bool | None = None
    core_zero: bool | None = None


class Hello(_Envelope):
    t: Literal["hello"] = "hello"
    pid: int = Field(ge=1)
    platform: Literal["linux", "win32", "darwin"]
    py: str = Field(max_length=32)
    report: HelloReport


class Heartbeat(_Envelope):
    t: Literal["heartbeat"] = "heartbeat"


class Step(_Envelope):
    t: Literal["step"] = "step"
    n: int = Field(ge=0, le=100_000)
    detail: str = Field(max_length=160)


class Cost(_Envelope):
    t: Literal["cost"] = "cost"
    model: str
    input_tokens: int = Field(ge=0, le=100_000_000)
    output_tokens: int = Field(ge=0, le=100_000_000)
    cache_read_tokens: int = Field(ge=0, le=100_000_000)
    cache_write_tokens: int = Field(ge=0, le=100_000_000)
    cost_usd: float = Field(ge=0, le=100, allow_inf_nan=False)
    price_known: bool
    spent_usd: float = Field(ge=0, allow_inf_nan=False)

    @field_validator("model")
    @classmethod
    def _model(cls, v: str) -> str:
        if not _MODEL_NAME.match(v):
            raise ValueError("bad model name")
        return v


class SubmitAttempt(_Envelope):
    t: Literal["submit_attempt"] = "submit_attempt"
    url: str = Field(max_length=2048)
    method: Literal["POST", "PUT", "PATCH", "DELETE", "GET"]
    step: int | None = Field(default=None, ge=0, le=100_000)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not v.lower().startswith(("http://", "https://")):
            raise ValueError("url must be http(s)")
        return v


class SummaryField(_M):
    label: str = Field(max_length=100)
    value: str = Field(max_length=500)


class SummaryFile(_M):
    name: str = Field(max_length=120)
    size: int = Field(ge=0, le=52_428_800)


class Summary(_M):
    fields: list[SummaryField] = Field(default_factory=list, max_length=20)
    files: list[SummaryFile] = Field(default_factory=list, max_length=5)


class InterventionRequest(_Envelope):
    t: Literal["intervention_request"] = "intervention_request"
    kind: str
    prompt: str = Field(max_length=2000)
    options: list[Annotated[str, Field(max_length=200)]] = Field(
        default_factory=list, max_length=10
    )
    required: bool = True
    timeout_s: float = Field(gt=0, le=3600, allow_inf_nan=False)
    screenshot_b64: str | None = Field(default=None, max_length=7_000_000)
    host: str | None = Field(default=None, max_length=253)
    summary: Summary | None = None

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in INTERVENTION_KINDS:
            raise ValueError("bad kind")
        return v

    @field_validator("prompt")
    @classmethod
    def _prompt(cls, v: str, info: Any) -> str:
        kind = info.data.get("kind")
        if kind not in ("submit_approval", "question") and len(v) > 500:
            raise ValueError("prompt too long")
        return v


class InterventionAbandon(_Envelope):
    t: Literal["intervention_abandon"] = "intervention_abandon"
    re: int = Field(ge=0)


class UsageRow(_M):
    model: str
    input_tokens: int = Field(ge=0, le=100_000_000)
    output_tokens: int = Field(ge=0, le=100_000_000)
    cache_read_tokens: int = Field(ge=0, le=100_000_000)
    cache_write_tokens: int = Field(ge=0, le=100_000_000)
    cost_usd: float = Field(ge=0, le=100, allow_inf_nan=False)
    price_known: bool = True

    @field_validator("model")
    @classmethod
    def _model(cls, v: str) -> str:
        if not _MODEL_NAME.match(v):
            raise ValueError("bad model name")
        return v


class OutcomeWire(_M):
    outcome: str
    stop_reason: str
    submission_attempted: bool
    confirmation_id: str | None = Field(default=None, max_length=200)
    confirmation_text: str | None = Field(default=None, max_length=2000)
    agent_result: dict[str, Any] | None = None
    judgement: dict[str, Any] | None = None
    detector: dict[str, Any] = Field(default_factory=dict)
    final_url: str | None = Field(default=None, max_length=2048)
    final_page_excerpt: str = Field(default="", max_length=2000)
    steps: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    signals: dict[str, Any] = Field(default_factory=dict)
    screenshots: list[str] = Field(default_factory=list, max_length=16)
    history_path: Literal["history.json.gz"] | None = None
    usage: list[UsageRow] = Field(default_factory=list, max_length=MAX_USAGE_ROWS)
    cost_usd: float = Field(ge=0, allow_inf_nan=False)
    duration_s: float = Field(ge=0, allow_inf_nan=False)
    needs_human_kind: str | None = Field(default=None, max_length=32)
    error: str | None = Field(default=None, max_length=500)
    error_type: str | None = None
    trimmed: bool = False  # the lean form (``outcome_to_wire_safe``): free-form payloads dropped

    @field_validator("error_type")
    @classmethod
    def _etype(cls, v: str | None) -> str | None:
        if v is not None and not _ERROR_TYPE.match(v):
            raise ValueError("bad error_type")
        return v

    @field_validator("screenshots")
    @classmethod
    def _shots(cls, v: list[str]) -> list[str]:
        if not all(_SHOT_NAME.match(s) for s in v):
            raise ValueError("bad screenshot name")
        return v

    @field_validator("agent_result", "judgement", "detector", "signals", mode="after")
    @classmethod
    def _free(cls, v: Any) -> Any:
        import json

        if v is None:
            return v
        _finite(v)
        if len(json.dumps(v, default=str)) > (32 * 1024):
            raise ValueError("payload too large")
        return v

    @field_validator("steps", mode="after")
    @classmethod
    def _steps(cls, v: list[dict[str, Any]]) -> list[dict[str, Any]]:
        import json

        for s in v:
            _finite(s)
            if len(json.dumps(s, default=str)) > 4096:
                raise ValueError("step too large")
        return v


class OutcomeFrame(_Envelope):
    t: Literal["outcome"] = "outcome"
    outcome: OutcomeWire


class Fatal(_Envelope):
    t: Literal["fatal"] = "fatal"
    code: Literal[
        "init_invalid",
        "hardening_refused",
        "hooks_refused",
        "engine_import_failed",
        "credentials_too_short",
        "internal",
    ]
    detail: str = Field(default="", max_length=200)


ChildFrame = Annotated[
    Hello
    | Heartbeat
    | Step
    | Cost
    | SubmitAttempt
    | InterventionRequest
    | InterventionAbandon
    | OutcomeFrame
    | Fatal,
    Field(discriminator="t"),
]

# ---- parent -> child ----------------------------------------------------------------------


class TenantPinWire(_M):
    """One ``(root, key)`` tenant pin (``runtime.tenant``)."""

    root: str = Field(max_length=253)
    key: str = Field(max_length=128)


class RequestWire(_M):
    """Every ``ApplyRequest`` field (``cookies`` is carried as a list, tuples become lists)."""

    run_id: str = Field(max_length=200)
    application_id: str = Field(max_length=200)
    user_id: str = Field(max_length=200)
    job_url: str = Field(max_length=2048)
    job_title: str = Field(max_length=200)
    job_company: str = Field(max_length=200)
    ats_family: str | None = Field(default=None, max_length=100)
    skill_domain: str = Field(max_length=300)
    # every job carries the ~35 hosted-ATS roots (``targets.ATS_DOMAINS``) plus its own origins
    allowed_domains: list[Annotated[str, Field(max_length=253)]] = Field(max_length=64)
    resume_path: str = Field(max_length=512)
    cover_letter_path: str | None = Field(default=None, max_length=512)
    answer_sheet: str = Field(max_length=MAX_ANSWER_SHEET_CHARS)
    sensitive_data: dict[str, dict[str, Annotated[str, Field(max_length=4096)]]]
    cookies: list[dict[str, Any]] | None = Field(default=None, max_length=300)
    skills_text: str = Field(max_length=64 * 1024)
    model: str = Field(max_length=200)
    region: str = Field(max_length=64)
    reasoning: str
    use_judge: bool
    max_context_chars: int
    max_steps: int
    run_timeout_s: int
    intervention_timeout_s: int
    intervention_allowance_s: int
    max_interventions: int
    budget_usd: float = Field(allow_inf_nan=False)
    budget_reserve_usd: float = Field(allow_inf_nan=False)
    submit_mode: str
    headless: bool
    artifacts_dir: str = Field(max_length=512)
    screenshots_keep: int
    chromium_path: str | None = Field(default=None, max_length=512)
    window_w: int
    window_h: int
    account_scope: str | None = Field(default=None, max_length=300)
    account_mode: str | None = None
    test_bed: bool = False
    host_resolver_rules: str = Field(default="", max_length=2000)
    chrome_no_sandbox: bool = False
    tenant_pins: list[TenantPinWire] = Field(default_factory=list, max_length=8)

    @field_validator("sensitive_data")
    @classmethod
    def _sens(cls, v: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        if len(v) > 16 or any(len(names) > 32 for names in v.values()):
            raise ValueError("sensitive_data too large")
        return v


class Credentials(_M):
    access_key_id: str = Field(max_length=128)
    secret_access_key: str = Field(max_length=128)
    session_token: str | None = Field(default=None, max_length=4096)
    expires_at: float | None = Field(default=None, allow_inf_nan=False)

    def __repr__(self) -> str:  # never print secrets
        return "Credentials(<redacted>)"


class Limits(_M):
    cancel_teardown_s: float = Field(gt=0, le=30, allow_inf_nan=False)
    heartbeat_s: float = Field(ge=1, le=30, allow_inf_nan=False)


class Init(_M):
    v: Literal[1] = 1
    t: Literal["init"] = "init"
    seq: int = Field(ge=0, le=0)
    run_root: str = Field(max_length=512)
    request: RequestWire
    credentials: Credentials | None = None
    limits: Limits
    log_level: Literal["DEBUG", "INFO", "WARNING"] = "INFO"


class Ack(_Envelope):
    t: Literal["ack"] = "ack"
    re: int = Field(ge=0)
    ok: bool


class Answer(_Envelope):
    t: Literal["answer"] = "answer"
    re: int = Field(ge=0)
    request_id: str = Field(max_length=64)
    status: Literal["answered", "timed_out", "dismissed"]
    text: str | None = Field(default=None, max_length=2000)
    approved: bool | None = None


class Cancel(_Envelope):
    t: Literal["cancel"] = "cancel"
    reason: Literal["job_cancel", "deadline", "shutdown"]
    teardown_s: float = Field(gt=0, le=30, allow_inf_nan=False)


ParentFrame = Annotated[Init | Ack | Answer | Cancel, Field(discriminator="t")]

_CHILD_ADAPTER: TypeAdapter[Any] = TypeAdapter(ChildFrame)
_PARENT_ADAPTER: TypeAdapter[Any] = TypeAdapter(ParentFrame)


def encode(frame: BaseModel) -> bytes:
    """Compact JSON + newline; raises ``ValueError`` when over the frame's own cap."""
    data = frame.model_dump_json(exclude_none=False).encode("utf-8")
    t = getattr(frame, "t", "")
    cap = (
        MAX_INIT_BYTES
        if t == "init"
        else FRAME_CAPS.get(t, MAX_PARENT_FRAME_BYTES)
        if t in FRAME_CAPS
        else MAX_PARENT_FRAME_BYTES
    )
    if len(data) + 1 > cap:
        raise ValueError(f"{t} frame exceeds its {cap} byte cap")
    return data + b"\n"


def decode_child(line: bytes) -> Any:
    """Decode ONE child line. Raises ``ProtocolViolation`` (never leaks the content)."""
    if len(line) > MAX_FRAME_BYTES:
        raise ProtocolViolation("frame_too_large")
    if not line.endswith(b"\n"):
        raise ProtocolViolation("bad_json")
    try:
        frame = _CHILD_ADAPTER.validate_json(line)
    except ValidationError as exc:
        errs = exc.errors()
        bad_json = bool(errs) and all(e.get("type") in ("json_invalid",) for e in errs)
        raise ProtocolViolation("bad_json" if bad_json else "schema") from None
    except (ValueError, RecursionError, UnicodeDecodeError):
        raise ProtocolViolation("bad_json") from None
    if len(line) > FRAME_CAPS[frame.t]:
        raise ProtocolViolation("frame_too_large")
    return frame


def decode_parent(line: bytes, *, init: bool) -> Any:
    """Decode ONE parent line in the child; ``ValueError`` means exit 64."""
    limit = MAX_INIT_BYTES if init else MAX_PARENT_FRAME_BYTES
    if len(line) > limit or not line.endswith(b"\n"):
        raise ValueError("bad parent frame")
    try:
        frame = _PARENT_ADAPTER.validate_json(line)
    except (ValidationError, RecursionError, UnicodeDecodeError) as exc:
        raise ValueError("bad parent frame") from exc
    if init != (frame.t == "init"):
        raise ValueError("unexpected parent frame")
    return frame


# ---- request / outcome conversion ---------------------------------------------------------


def request_to_wire(req: ApplyRequest) -> RequestWire:
    return RequestWire(
        run_id=req.run_id,
        application_id=req.application_id,
        user_id=req.user_id,
        job_url=req.job_url,
        job_title=req.job_title,
        job_company=req.job_company,
        ats_family=req.ats_family,
        skill_domain=req.skill_domain,
        allowed_domains=list(req.allowed_domains),
        resume_path=req.resume_path,
        cover_letter_path=req.cover_letter_path,
        answer_sheet=req.answer_sheet,
        sensitive_data={p: dict(v) for p, v in req.sensitive_data.items()},
        cookies=[dict(c) for c in req.cookies] if req.cookies else None,
        skills_text=req.skills_text,
        model=req.model,
        region=req.region,
        reasoning=req.reasoning,
        use_judge=req.use_judge,
        max_context_chars=req.max_context_chars,
        max_steps=req.max_steps,
        run_timeout_s=req.run_timeout_s,
        intervention_timeout_s=req.intervention_timeout_s,
        intervention_allowance_s=req.intervention_allowance_s,
        max_interventions=req.max_interventions,
        budget_usd=req.budget_usd,
        budget_reserve_usd=req.budget_reserve_usd,
        submit_mode=req.submit_mode,
        headless=req.headless,
        artifacts_dir=req.artifacts_dir,
        screenshots_keep=req.screenshots_keep,
        chromium_path=req.chromium_path,
        window_w=req.window_w,
        window_h=req.window_h,
        account_scope=req.account_scope,
        account_mode=req.account_mode,
        test_bed=req.test_bed,
        host_resolver_rules=req.host_resolver_rules,
        chrome_no_sandbox=req.chrome_no_sandbox,
        tenant_pins=[TenantPinWire(root=r, key=k) for r, k in req.tenant_pins],
    )


def _real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _inside(path: str, root: Path) -> bool:
    try:
        p, r = _real(path), _real(str(root))
        return os.path.commonpath([p, r]) == r and p != r
    except ValueError:  # different drives
        return False


def request_from_wire(w: RequestWire, *, run_root: Path) -> ApplyRequest:
    """Rebuild the request in the child. Raises ``ContractError`` on a path-rule violation."""
    in_dir, out_dir = run_root / "in", run_root / "out"
    if not _inside(w.resume_path, in_dir):
        raise ContractError("resume_path must be inside the run input dir")
    if w.cover_letter_path is not None and not _inside(w.cover_letter_path, in_dir):
        raise ContractError("cover_letter_path must be inside the run input dir")
    if _real(w.artifacts_dir) != _real(str(out_dir)):
        raise ContractError("artifacts_dir must be the run output dir")
    if w.chromium_path is not None and not (
        os.path.isabs(w.chromium_path) and os.path.isfile(w.chromium_path)
    ):
        raise ContractError("chromium_path must be an absolute existing file")
    data = w.model_dump()
    data["allowed_domains"] = tuple(data["allowed_domains"])
    data["cookies"] = tuple(data["cookies"]) if data["cookies"] else None
    data["tenant_pins"] = tuple((p["root"], p["key"]) for p in data["tenant_pins"])
    return ApplyRequest(**data)


LEAN_JSON_SIGNAL_BYTES: Final = 4096


def _lean_signals(signals: Mapping[str, Any]) -> dict[str, Any]:
    """Every well-shaped engine signal, minus a JSON value over ``LEAN_JSON_SIGNAL_BYTES``."""
    import json

    kept, _ = clean_engine_signals(signals)
    out: dict[str, Any] = {}
    for key, value in kept.items():
        if ENGINE_SIGNAL_SHAPES[key].kind == "json" and value is not None:
            try:
                _finite(value)
                if len(json.dumps(value, default=str)) > LEAN_JSON_SIGNAL_BYTES:
                    continue
            except (ValueError, RecursionError):
                continue
        out[key] = value
    return out


def _lean_usage_row(u: Mapping[str, Any]) -> UsageRow:
    """A ledger row the way ``ChildIO.emit_cost`` sends it: sanitized model, clamped values."""

    def tokens(name: str) -> int:
        return max(0, min(int(u.get(name) or 0), 100_000_000))

    cost = float(u.get("cost_usd") or 0.0)
    return UsageRow(
        model=sanitize_model(str(u.get("model") or "")),
        input_tokens=tokens("input_tokens"),
        output_tokens=tokens("output_tokens"),
        cache_read_tokens=tokens("cache_read_tokens"),
        cache_write_tokens=tokens("cache_write_tokens"),
        cost_usd=max(0.0, min(cost, 100.0)) if math.isfinite(cost) else 0.0,
        price_known=bool(u.get("price_known", True)),
    )


def outcome_to_wire(o: ApplyOutcome, *, artifacts_dir: Path, lean: bool = False) -> OutcomeWire:
    """Child side: ``ApplyOutcome`` -> wire (paths relative to ``artifacts_dir``; no cookies).

    The full form filters unknown keys ONLY: a wrong-shaped value from the honest engine must show
    up in the parent's ``signal_values_rejected`` (and fail test_isolation_signal_wire), never be
    hidden here. ``lean=True`` keeps the verdict (outcome, stop reason, kind, error, cost, URLs,
    artifacts, every well-shaped scalar signal) and drops the free-form payloads (agent_result,
    judgement, detector, steps, an oversize JSON signal); ``trimmed`` tells the parent."""

    def rel(p: str) -> str | None:
        try:
            return Path(p).resolve().relative_to(artifacts_dir.resolve()).as_posix()
        except (ValueError, OSError):
            return None

    shots = [r for r in (rel(s) for s in o.screenshots) if r and _SHOT_NAME.match(r)][-16:]
    history = (
        "history.json.gz" if o.history_path and rel(o.history_path) == "history.json.gz" else None
    )
    signals = {k: v for k, v in o.signals.items() if k in ENGINE_SIGNAL_KEYS}
    if lean:
        signals = _lean_signals(signals)
    return OutcomeWire(
        outcome=o.outcome,
        stop_reason=o.stop_reason,
        submission_attempted=o.submission_attempted,
        confirmation_id=(o.confirmation_id or None) and o.confirmation_id[:200],
        confirmation_text=(o.confirmation_text or None) and o.confirmation_text[:2000],
        agent_result=dict(o.agent_result) if o.agent_result is not None and not lean else None,
        judgement=dict(o.judgement) if o.judgement is not None and not lean else None,
        detector={} if lean else dict(o.detector),
        final_url=(o.final_url or None) and o.final_url[:2048],
        final_page_excerpt=o.final_page_excerpt[:2000],
        steps=[] if lean else [dict(s) for s in o.steps[:200]],
        signals=signals,
        screenshots=shots,
        history_path=history,  # type: ignore[arg-type]
        usage=[_lean_usage_row(u) for u in o.usage[:MAX_USAGE_ROWS]]
        if lean
        else [UsageRow(**dict(u)) for u in o.usage[:5000]],
        cost_usd=o.cost_usd,
        duration_s=o.duration_s,
        needs_human_kind=(o.needs_human_kind or None) and o.needs_human_kind[:32],
        error=(o.error or None) and o.error[:500],
        error_type=(o.error_type if o.error_type and _ERROR_TYPE.match(o.error_type) else None),
        trimmed=lean,
    )


def outcome_to_wire_safe(o: ApplyOutcome, *, artifacts_dir: Path) -> OutcomeWire:
    """What the child sends (``child._serve``): the full form, else the lean one.

    An oversize or malformed free-form payload (a 40 KiB ``notes``, thousands of setup failures, a
    NaN in a judgement) must never turn an honest verdict, e.g. a CAPTCHA halt, into the "outcome
    could not be encoded" fatal (INFRA_ERROR). Raises ``ValueError`` only when even the lean form
    is invalid."""
    try:
        return outcome_to_wire(o, artifacts_dir=artifacts_dir)
    except ValueError:  # pydantic's ValidationError subclasses ValueError
        return outcome_to_wire(o, artifacts_dir=artifacts_dir, lean=True)


# ---- parent-side ordering rules -----------------------------------------------------------


class ChildStateMachine:
    """Ordering + totals for the child's frames (spec 6.5)."""

    def __init__(self) -> None:
        self._next_seq = 0
        self._seen_first = False
        self._terminal = False
        self.frames = 0
        self.bytes = 0

    def accept(self, frame: Any, nbytes: int) -> None:
        if self._terminal:
            raise ProtocolViolation("after_terminal")
        self.frames += 1
        self.bytes += nbytes
        if self.frames > MAX_RUN_FRAMES or self.bytes > MAX_RUN_BYTES:
            raise ProtocolViolation("flood")
        if frame.seq != self._next_seq:
            raise ProtocolViolation("seq")
        self._next_seq += 1
        if not self._seen_first:
            if frame.t not in ("hello", "fatal"):
                raise ProtocolViolation("order")
            self._seen_first = True
        elif frame.t == "hello":
            raise ProtocolViolation("order")
        if frame.t in ("outcome", "fatal"):
            self._terminal = True
