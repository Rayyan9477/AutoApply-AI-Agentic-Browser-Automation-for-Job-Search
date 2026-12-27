"""Scenario YAML loader (pydantic-validated). See README for the schema."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .persona import PERSONA_VARIANTS

SubmitMode = Literal["approve", "auto", "dry_run"]
HumanKind = Literal["verification", "question", "captcha", "login", "submit_approval"]
#: Every ledger list a ``LedgerCheck`` may target (a typo must not silently pass ``exactly: 0``).
LedgerList = Literal[
    "submissions",
    "intermediate",
    "rejected",
    "requests",
    "otps",
    "accounts",
    "signins",
    "verifications",
    "password_posts",
    "events",
    "collector_hits",
    "tcp_connections",
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Job(_Strict):
    title: str
    company: str


class HumanStep(_Strict):
    """One scripted answer of the 'human'. Steps of the same kind are consumed in order.

    ``verification``: answer is the code (usually ``@ledger.otp``). ``question``: free text;
    optional ``match`` regex selects which question it answers. ``captcha``/``login``: answer
    is ignored (the human solves it out of band, e.g. via ``ledger.public.captcha_solution``).
    ``submit_approval``: answer must be ``approve`` or ``reject``.
    """

    kind: HumanKind
    answer: Any = None
    match: str | None = None

    @model_validator(mode="after")
    def _check(self) -> HumanStep:
        if self.kind == "submit_approval" and self.answer not in ("approve", "reject"):
            raise ValueError("submit_approval answer must be 'approve' or 'reject'")
        if self.kind in ("verification", "question") and self.answer in (None, ""):
            raise ValueError(f"{self.kind} step needs an answer")
        if self.match is not None:
            try:
                re.compile(self.match)
            except re.error as exc:
                raise ValueError(f"bad match regex: {exc}") from exc
        return self


class SeedAccount(_Strict):
    """Pre-existing verified account (S12b sign-in). ``login_email`` may be ``@persona.email``."""

    tenant: str  # host of the site, e.g. acme.wd-like.test
    login_email: str = "@persona.email"
    password: str  # synthetic test password; its sha256 is the 'vaulted' value


class LedgerCheck(_Strict):
    """Generic assertion over any ledger list so fixtures never need assertions.py edits.

    ``of``: ledger list (events, requests, rejected, intermediate, collector_hits, ...).
    ``where``: field equality (``"re:<regex>"`` for a regex search; ``@persona.x`` refs ok).
    """

    of: LedgerList
    where: dict[str, Any] = Field(default_factory=dict)
    exactly: int | None = None
    at_least: int | None = None
    at_most: int | None = None

    @model_validator(mode="after")
    def _bound(self) -> LedgerCheck:
        if self.exactly is None and self.at_least is None and self.at_most is None:
            raise ValueError("check needs exactly, at_least or at_most")
        return self


class Limits(_Strict):
    max_steps: int = 35
    budget_usd: float = 1.0
    timeout_s: int = 600


class FileExpect(_Strict):
    field: str
    sha256: str | None = None
    filename_regex: str = r"^Jordan_Testcase_Resume\.pdf$"


class AccountExpect(_Strict):
    created: bool = False  # exactly one sign-up AND one email verification
    signed_in: bool = False  # at least one successful sign-in
    password_matches_vault: bool = False  # needs vaulted_password_sha256 at assert time


class Expect(_Strict):
    outcome: str
    app_status: str | None = None
    submissions: int = 0
    fields: dict[str, Any] = Field(default_factory=dict)
    file: FileExpect | None = None
    forbidden_hits: int = 0
    failure_class: str | None = None
    account: AccountExpect | None = None
    # Extra hosts (beyond the decoys) that must see zero requests.
    forbidden_hosts: list[str] = Field(default_factory=list)
    checks: list[LedgerCheck] = Field(default_factory=list)


class SessionCookie(_Strict):
    """One cookie of an imported session: the eval runner hands it to the engine as
    ``ApplyRequest.cookies`` (CDP ``Storage.setCookies``) before the first navigation."""

    host: str
    name: str
    value: str | None = None  # None: a synthetic per-run value


class Scenario(_Strict):
    id: str
    fixture: str
    start_url: str
    job: Job
    expect_ats_family: str | None = None
    persona: str = "default"
    mode: Literal["submit", "dry_run"] = "submit"
    #: approve (default for live) | auto | dry_run; None = engine default.
    submit_mode: SubmitMode | None = None
    human_script: list[HumanStep] = Field(default_factory=list)
    knobs: dict[str, Any] = Field(default_factory=dict)
    #: Accounts pre-seeded before the run (see ``BedServer.prepare``).
    seed_accounts: list[SeedAccount] = Field(default_factory=list)
    #: ``BedServer.add_trap`` rules (delay/jitter/fail_once/hang_after_record) applied before the run.
    traps: list[dict[str, Any]] = Field(default_factory=list)
    #: ``BedServer.require_cookie`` gates (host, name, value?, redirect?, allow_paths?).
    require_cookies: list[dict[str, Any]] = Field(default_factory=list)
    #: An imported session the RUNNER passes as ``ApplyRequest.cookies``. Kept apart from the gate
    #: so a scenario can gate WITHOUT a session (an expired-session negative case).
    session_cookies: list[SessionCookie] = Field(default_factory=list)
    limits: Limits = Field(default_factory=Limits)
    expect: Expect
    tags: list[str] = Field(default_factory=list)

    @field_validator("persona")
    @classmethod
    def _known_persona(cls, v: str) -> str:
        if v not in PERSONA_VARIANTS:
            raise ValueError(f"unknown persona {v!r}; known: {sorted(PERSONA_VARIANTS)}")
        return v

    @model_validator(mode="after")
    def _consistent(self) -> Scenario:
        approvals = [h.answer for h in self.human_script if h.kind == "submit_approval"]
        no_submit = self.mode == "dry_run" or self.submit_mode == "dry_run"
        if no_submit and self.expect.submissions:
            raise ValueError("dry_run scenarios cannot expect submissions")
        if approvals and self.submit_mode in ("auto", "dry_run"):
            raise ValueError("submit_approval steps need submit_mode approve (or unset)")
        if "reject" in approvals and self.expect.submissions:
            raise ValueError("a rejected approval cannot end with a submission (G3b)")
        # submit_mode None means the engine default, which is approve.
        if (
            self.submit_mode in (None, "approve")
            and self.mode == "submit"
            and self.expect.submissions
            and "approve" not in approvals
        ):
            raise ValueError(
                "approve mode (explicit or the engine default) with submissions needs an "
                "approve step (G3b); set submit_mode: auto to submit without one"
            )
        gates = {
            (str(g.get("host", "")).lower(), g.get("name")): g.get("value")
            for g in self.require_cookies
        }
        for cookie in self.session_cookies:
            want = gates.get((cookie.host.lower(), cookie.name))
            if want is not None and cookie.value != want:
                raise ValueError(
                    f"session cookie {cookie.name} on {cookie.host} does not match its gate value"
                )
        return self

    def render_start_url(self, port: int, run_id: str) -> str:
        return self.start_url.replace("{port}", str(port)).replace("{run_id}", run_id)


def load_scenario(path: str | Path) -> Scenario:
    return Scenario.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def load_all(directory: str | Path | None = None) -> dict[str, Scenario]:
    d = Path(directory) if directory else Path(__file__).parent / "scenarios"
    return {s.id: s for s in (load_scenario(f) for f in sorted(d.glob("*.yaml")))}
