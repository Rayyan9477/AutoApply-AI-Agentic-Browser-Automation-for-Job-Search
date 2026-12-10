"""The live apply pipeline step: a thin, DB-aware wrapper around the browser engine.

``run_apply`` loads and vets everything a run needs (job, resume, answers, account, skills,
preflight), builds one immutable ``ApplyRequest``, CLOSES the database transaction, runs the
engine (``runtime.engine.run_engine``; in-process only until process isolation exists) and
turns the ``ApplyOutcome`` into evidence the worker writes to the row: status, confirmation,
screenshots, trajectory. Boards, users without the live-apply entitlement and production
isolation are refused here, not in the engine.

Statuses (adoption plan 2.7 / 3.9): ``submitted_confirmed`` -> APPLIED; ``submitted_unconfirmed``
-> UNCONFIRMED (never "applied"); every other outcome -> FAILED with a diagnosed failure class.
A run is retried ONLY when nothing was submitted and the error is a transient infrastructure
one. A submit attempt is recorded durably (``WorkerIO.emit_submit_attempt``) before the next
step, so a killed run can never look safe to retry.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_settings
from app.core.automation import accounts as account_policy
from app.core.automation.answers import (
    build_sensitive_data,
    load_applicant_inputs,
    with_cover_letter_text,
)
from app.core.automation.guardrails import (
    COVER_LETTER_FILENAME,
    RESUME_FILENAME,
    build_task,
)
from app.core.automation.platforms.base import sanitize_user_text
from app.core.automation.preflight import run_preflight
from app.core.automation.runtime.contract import (
    ApplyOutcome,
    ApplyRequest,
    CostEntry,
    EngineIO,
    RunEngine,
)
from app.core.automation.runtime.credentials import CredentialBroker
from app.core.automation.runtime.errors import (
    ApplyPrerequisiteError,
    EngineUnavailable,
    IsolationUnavailable,
    TransientApplyError,
)
from app.core.automation.runtime.isolation import (
    IsolatedEngine,
    SlotPool,
    SpawnConfig,
    isolation_preflight,
)
from app.core.automation.runtime.targets import (
    ApplyTarget,
    ensure_live_apply_allowed,
    ensure_tenant_scoped,
    resolve_apply_target,
)
from app.core.automation.runtime.usage import CostLedger, record_agent_usage
from app.core.automation.runtime.worker_io import WorkerIO
from app.core.documents.sandbox import extract_isolated
from app.core.exceptions import LLMBudgetExceededError
from app.core.harness.diagnose import diagnose
from app.core.harness.record import record_trajectory
from app.core.harness.skills import build_selection_guidance, select_skills
from app.core.llm.budget import assert_within_budget, budget_status
from app.core.storage import StorageService, get_storage
from app.core.storage.keys import history_key, screenshot_key
from app.db.session import async_session_factory
from app.db.tenant import tenant_as
from app.models.application import Application
from app.models.enums import ApplicationStatus, FailureClass
from app.models.harness import RunTrajectory
from app.models.job import Job
from app.models.resume import Resume
from app.observability.metrics import browser_session_duration_seconds
from app.schemas.application import failure_message
from app.services.dispatch import REVIEW_TASK
from app.services.job_manual import MANUAL_PLATFORM

logger = structlog.get_logger(__name__)

_T = TypeVar("_T")
_ENGINE_GRACE_S = 240  # safety net above the engine's own run(timeout=...)
#: A cancelled run's ``_finalize`` (usage record first, then uploads and the trajectory) gets at
#: most this long: it sits inside the 120 s ECS stopTimeout budget (a2 spec 16.4).
FINALIZE_BUDGET_S = 15.0
_MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
_TRANSIENT_HINTS = (
    "rate limit",
    "timeout",
    "timed out",
    "429",
    "503",
    "502",
    "connection",
    "temporarily",
    "unavailable",
    "network",
)
_SUBMITTED_OUTCOMES = ("submitted_confirmed", "submitted_unconfirmed")
_GENERAL_QUEUE = "arq:queue"  # Arq's default queue: where WorkerSettings (the review job) listens
_BED_RULE = re.compile(r"MAP\s+\*\.test\s+127\.0\.0\.1(?::(\d+))?(?![\d.])", re.I)
_SPACES = re.compile(r"\s+")


def is_transient_text(text: str) -> bool:
    """True if an error message looks like a retryable infrastructure blip."""
    low = text.lower()
    return any(hint in low for hint in _TRANSIENT_HINTS)


_DUPLICATE_NOTE = (
    "A second submission may have reached the employer. Check the site or your email "
    "and withdraw any duplicate."
)
# the generic note says "the site showed no confirmation": wrong when it showed one
_AMBIGUOUS_CONFIRMED_NOTE = (
    "The site showed a confirmation, but a request sent with your application failed or never "
    "finished. Check your email or the site before marking it applied."
)


_SITE_REJECTED_NOTE = (
    "The site rejected the form (a field it requires was missing or invalid) and nothing was "
    "submitted. Fix the field it flagged and apply again."
)


def _rejected_by_site(outcome: ApplyOutcome) -> bool:
    return (
        outcome.outcome == "not_submitted"
        and outcome.signals.get("decision_reason") == "submit_rejected_by_site"
    )


@dataclass(frozen=True)
class OutcomeDecision:
    """What the row becomes for one engine outcome."""

    status: ApplicationStatus
    failure_class: FailureClass | None = None
    retry: bool = False
    note: str | None = None


@dataclass(frozen=True)
class ApplyRunResult:
    """One finished run: the engine outcome, the decision and what was stored."""

    outcome: ApplyOutcome
    decision: OutcomeDecision
    started_at: datetime
    finished_at: datetime
    platform: str
    screenshot_keys: tuple[str, ...] = ()
    history_key: str | None = None
    trajectory_id: str | None = None
    final_host: str | None = None

    def evidence(self) -> dict[str, Any]:
        """The JSON stored in ``Application.submission_evidence`` (no PII beyond the host/path)."""
        o = self.outcome
        evidence: dict[str, Any] = {
            "submission_attempted": o.submission_attempted,
            "stop_reason": o.stop_reason,
            "failure_class": self.decision.failure_class.value
            if self.decision.failure_class
            else None,
            "confirmation_text": (o.confirmation_text or "")[:500] or None,
            "final_url": _strip_query(o.final_url),
            "steps": len(o.steps),
            "cost_usd": round(o.cost_usd, 6),
            "duration_s": round(o.duration_s, 2),
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
        }
        judgement = o.judgement or {}
        if judgement:
            evidence["judge"] = {
                "success": judgement.get("success"),
                "reason": str(judgement.get("failure_reason") or "")[:300] or None,
            }
        if len(str(o.detector)) <= 4000:
            evidence["detector"] = dict(o.detector)
        return evidence

    def row_values(self) -> dict[str, Any]:
        """Column values the worker writes (conditionally on APPLYING) when the run finishes."""
        o = self.outcome
        values: dict[str, Any] = {
            "status": self.decision.status,
            "outcome": o.outcome,
            "confirmation_id": o.confirmation_id,
            "submission_evidence": self.evidence(),
            "browser_screenshots": list(self.screenshot_keys) or None,
        }
        if self.decision.status == ApplicationStatus.APPLIED:
            values["applied_at"] = self.finished_at
        if self.decision.note:
            values["notes"] = self.decision.note
        return values


def _strip_query(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    return f"{parts.scheme}://{parts.netloc}{parts.path}"[:500]


def _clean(value: str) -> str:
    return _SPACES.sub(" ", sanitize_user_text(value))[:200]


# --- outcome -> row ----------------------------------------------------------------------


def signals_for(outcome: ApplyOutcome, platform: str) -> dict[str, Any]:
    """The ``diagnose()`` / review signals of one outcome (structured fields first)."""
    signals: dict[str, Any] = dict(outcome.signals)
    signals.update(
        stop_reason=outcome.stop_reason,
        outcome=outcome.outcome,
        needs_human_kind=outcome.needs_human_kind,
        judgement=dict(outcome.judgement) if outcome.judgement else None,
        final_url=outcome.final_url,
        platform=platform,
        submission_attempted=outcome.submission_attempted,
    )
    if outcome.error:
        signals["errors"] = [*signals.get("errors", []), outcome.error]
    if outcome.error_type:
        signals["error_types"] = [*signals.get("error_types", []), outcome.error_type]
    return signals


def decide(outcome: ApplyOutcome, platform: str = "unknown") -> OutcomeDecision:
    """Map an engine outcome to the row status (see module docstring)."""
    if outcome.outcome == "submitted_confirmed":
        return OutcomeDecision(ApplicationStatus.APPLIED)
    if outcome.outcome == "submitted_unconfirmed":
        fc = FailureClass.SUBMIT_UNCONFIRMED
        note = failure_message(fc)
        reason = outcome.signals.get("decision_reason")
        if reason == "duplicate_submission":
            # a repeat of the submit left the browser past the engine's lock: tell the user
            note = _DUPLICATE_NOTE
        elif reason == "submit_result_ambiguous" and (
            outcome.confirmation_id or outcome.confirmation_text
        ):
            note = _AMBIGUOUS_CONFIRMED_NOTE
        return OutcomeDecision(ApplicationStatus.UNCONFIRMED, fc, note=note)
    if outcome.outcome == "ready_to_submit":
        fc = FailureClass.SUBMIT_REJECTED
        return OutcomeDecision(ApplicationStatus.FAILED, fc, note=failure_message(fc))
    fc = diagnose(signals_for(outcome, platform)).failure_class
    if _rejected_by_site(outcome):
        # the site refused the only submit and recorded nothing: a plain user-re-runnable FAILED
        # (never auto-retried inside the run; the user fixes the flagged field and applies again)
        return OutcomeDecision(ApplicationStatus.FAILED, fc, note=_SITE_REJECTED_NOTE)
    retry = (
        not outcome.submission_attempted
        and outcome.outcome == "error"
        and outcome.stop_reason == "crash"
        and is_transient_text(f"{outcome.error or ''} {outcome.error_type or ''}")
    )
    return OutcomeDecision(ApplicationStatus.FAILED, fc, retry=retry, note=failure_message(fc))


def _synthetic(
    stop_reason: str,
    error: str,
    *,
    error_type: str,
    attempted: bool,
    cost_usd: float,
    duration_s: float,
    outcome: str = "error",
    signals: dict[str, Any] | None = None,
) -> ApplyOutcome:
    return ApplyOutcome(
        outcome=outcome,  # type: ignore[arg-type]
        stop_reason=stop_reason,  # type: ignore[arg-type]
        submission_attempted=attempted,
        error=error[:500],
        error_type=error_type,
        signals=signals or {},
        cost_usd=max(cost_usd, 0.0),
        duration_s=max(duration_s, 0.0),
    )


def _reconcile(outcome: ApplyOutcome, io_attempted: bool) -> ApplyOutcome:
    """Trust the worker-side submit marker: a run the engine reported as not submitted, but whose
    watcher saw a submit leave the browser, is UNCONFIRMED (never retried, never "applied")."""
    if outcome.outcome in _SUBMITTED_OUTCOMES:
        return outcome
    if _rejected_by_site(outcome):
        # The engine's SubmitGuard saw every submit this run sent answered with a clear rejection
        # (422 ...): the watcher's marker only says a request LEFT, the site recorded nothing.
        return dataclasses.replace(outcome, submission_attempted=False)
    if not (io_attempted or outcome.submission_attempted):
        return outcome
    # A submit may have left the browser: whatever else the run ended as (crash, timeout, needs
    # human), the row is UNCONFIRMED. FAILED is user-retryable and could submit twice.
    return dataclasses.replace(outcome, outcome="submitted_unconfirmed", submission_attempted=True)


# --- artifacts ----------------------------------------------------------------------------


def _inside(root: Path, candidate: str) -> Path | None:
    try:
        path = Path(candidate).resolve()
        return path if path.is_file() and path.is_relative_to(root.resolve()) else None
    except OSError:
        return None


async def _upload_artifacts(
    storage: StorageService, req: ApplyRequest, outcome: ApplyOutcome
) -> tuple[list[str], str | None]:
    """Upload screenshots and the gzipped history; only files inside ``artifacts_dir`` count."""
    root = Path(req.artifacts_dir)
    keys: list[str] = []
    for n, raw in enumerate(outcome.screenshots[-(req.screenshots_keep + 1) :]):
        path = _inside(root, raw)
        if path is None or path.stat().st_size > _MAX_ARTIFACT_BYTES:
            continue
        ctype = "image/jpeg" if path.suffix.lower() in (".jpg", ".jpeg") else "image/png"
        key = screenshot_key(req.user_id, req.application_id, f"{req.run_id}-{n:02d}{path.suffix}")
        try:
            await storage.put(key, path.read_bytes(), content_type=ctype)
            keys.append(key)
        except Exception as exc:
            logger.warning("apply.screenshot_upload_failed", error=type(exc).__name__)
    hist: str | None = None
    path = _inside(root, outcome.history_path) if outcome.history_path else None
    if path is not None and path.stat().st_size <= _MAX_ARTIFACT_BYTES:
        key = history_key(req.user_id, req.run_id)
        try:
            await storage.put(key, path.read_bytes(), content_type="application/gzip")
            hist = key
        except Exception as exc:
            logger.warning("apply.history_upload_failed", error=type(exc).__name__)
    return keys, hist


def _ledger_for(outcome: ApplyOutcome, model: str, spent_usd: float) -> CostLedger:
    """The run's ledger from the engine's rows; a run with none is billed its streamed spend."""
    ledger = CostLedger()
    for row in outcome.usage:
        with contextlib.suppress(Exception):
            ledger.add(
                CostEntry(
                    model=str(row.get("model") or model),
                    input_tokens=int(row.get("input_tokens", 0)),
                    output_tokens=int(row.get("output_tokens", 0)),
                    cache_read_tokens=int(row.get("cache_read_tokens", 0)),
                    cache_write_tokens=int(row.get("cache_write_tokens", 0)),
                    cost_usd=float(row.get("cost_usd", 0.0)),
                    price_known=bool(row.get("price_known", True)),
                )
            )
    if ledger.requests == 0 and max(outcome.cost_usd, spent_usd) > 0:
        ledger.add(CostEntry(model, 0, 0, 0, 0, max(outcome.cost_usd, spent_usd)))
    return ledger


# --- pipeline -----------------------------------------------------------------------------


async def _run_budget(db: AsyncSession, user_id: str, family_budget: float) -> float:
    """The run's spend cap: the family budget, never more than what is left of the month.

    A user whose remaining month is at or under the reserve cannot run (same refusal as an
    exhausted budget), so the engine's ``reserve < budget`` contract always holds.
    """
    budget = family_budget
    status = await budget_status(db, user_id)
    if status.remaining_usd is not None:
        budget = min(budget, status.remaining_usd)
        if budget <= get_settings().browser.budget_reserve_usd:
            raise LLMBudgetExceededError(status.spent_usd, status.limit_usd)
    return budget


def _bed_port(job_url: str | None = None) -> int | None:
    """Bed port: ``MAP *.test 127.0.0.1:PORT``, or (port-less rule) the job URL's own port."""
    rules = get_settings().browser.test_bed_host_rules
    match = _BED_RULE.search(rules) if rules else None
    if match is None:
        return None
    if match.group(1):
        return int(match.group(1))
    try:
        return urlsplit(job_url).port if job_url else None
    except ValueError:
        return None


def _model_id() -> str:
    default = get_settings().llm.default_model
    return default.removeprefix("bedrock/") if default.startswith("bedrock/") else _FALLBACK_MODEL


_FALLBACK_MODEL = "us.anthropic.claude-sonnet-4-6"


_SLOT_POOLS: dict[tuple[Any, ...], SlotPool] = {}


def _slot_pool(cfg: SpawnConfig) -> SlotPool:
    """One pool per worker process and configuration (slots must be shared by concurrent runs)."""
    key = (cfg.uid_base, cfg.slots, asyncio.get_running_loop())
    pool = _SLOT_POOLS.get(key)
    if pool is None:
        pool = _SLOT_POOLS[key] = SlotPool(uid_base=cfg.uid_base, slots=cfg.slots, gid=cfg.gid)
    return pool


def _load_engine(spawn_cfg: SpawnConfig | None = None) -> RunEngine:
    if spawn_cfg is not None:  # BROWSER__ISOLATION=process: the engine runs in a child process
        broker = CredentialBroker(
            level=spawn_cfg.level,
            environment=spawn_cfg.environment,
            region=get_settings().llm.bedrock_region,
            role_arn=spawn_cfg.role_arn,
        )
        return IsolatedEngine(spawn_cfg, broker=broker, slots=_slot_pool(spawn_cfg))
    try:
        from app.core.automation.runtime import engine as engine_mod
    except ImportError as exc:
        raise EngineUnavailable("The browser engine is not available in this build") from exc

    async def run(req: ApplyRequest, io: EngineIO) -> ApplyOutcome:
        # In-process engine (dev / offline bed / eval): credentials=None so BedrockProvider's chain
        # refreshes mid-run. Only the process-isolated child gets frozen STS credentials.
        options = engine_mod.EngineOptions(credentials=None)
        return await engine_mod.run_engine(req, io, options=options)

    return run


def _submit_marker(
    user_id: str, application_id: str
) -> Callable[[str, str, int | None], Awaitable[None]]:
    """Durable "a submit left the browser" marker, written on its own session and committed."""

    async def mark(url: str, method: str, step: int | None) -> None:
        evidence = {
            "submission_attempted": True,
            "submit_host": (urlsplit(url).hostname or "")[:255],
            "method": method[:10],
            "step": step,
            "at": datetime.now(UTC).isoformat(),
        }
        async with async_session_factory() as session:
            await session.execute(
                update(Application)
                .where(Application.id == application_id, Application.user_id == user_id)
                .values(submission_evidence=evidence)
                .execution_options(synchronize_session=False, skip_tenant_filter=True)
            )
            await session.commit()

    return mark


async def _cover_letter_text(path: str) -> str | None:
    """Plain text of the staged cover letter (sandboxed parser), or None: a letter that cannot
    be read must never fail the run (the file is still offered for upload)."""
    suffix = Path(path).suffix.lower()
    if suffix not in (".pdf", ".docx"):
        return None
    try:
        return await extract_isolated(path, suffix)
    except Exception as exc:
        logger.warning("apply.cover_letter_text_unreadable", error_type=type(exc).__name__)
        return None


async def _materialize(storage: StorageService, key: str, dest: Path) -> str:
    src = await storage.materialize_to_temp(key, suffix=dest.suffix)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(src, dest)
    except OSError:
        with contextlib.suppress(OSError):
            Path(src).unlink()
        raise
    return str(dest)


def _preflight_failure(platform: str, code: str, reason: str, *, transient: bool) -> ApplyRunResult:
    """A preflight refusal: nothing ran, so nothing was submitted."""
    now = datetime.now(UTC)
    fc = {
        "POSTING_CLOSED": FailureClass.POSTING_CLOSED,
        "PREFLIGHT_UNREACHABLE": FailureClass.INFRA_ERROR,
    }.get(code, FailureClass.DOMAIN_BLOCKED)
    outcome = _synthetic(
        "crash" if transient else "done",
        reason,
        error_type=code,
        attempted=False,
        cost_usd=0.0,
        duration_s=0.0,
        outcome="error" if transient else "not_submitted",
    )
    decision = OutcomeDecision(
        ApplicationStatus.FAILED, fc, retry=transient, note=failure_message(fc)
    )
    return ApplyRunResult(outcome, decision, now, now, platform)


async def run_apply(
    db: AsyncSession,
    app: Application,
    *,
    redis: Any | None = None,
    engine: RunEngine | None = None,
) -> ApplyRunResult:
    """Drive one apply run for ``app`` and return its evidence (the worker writes the row).

    Raises ``ApplyPrerequisiteError`` (not retryable) for missing setup or unavailable isolation,
    ``BoardApplyDisabledError`` / ``LiveApplyNotEnabledError`` for refused targets and users.
    A crashed or cancelled engine does NOT raise: it becomes an outcome (``CancelledError`` is
    re-raised after the run is recorded).
    """
    browser = get_settings().browser
    user_id, application_id = app.user_id, app.id
    job = await db.get(Job, app.job_id)
    if job is None:
        raise ApplyPrerequisiteError("Job not found")
    if job.platform == MANUAL_PLATFORM:
        raise ApplyPrerequisiteError(
            "Manually added jobs cannot be applied automatically; apply on the employer's "
            "site and mark the application as applied"
        )
    if not urlsplit(job.url or "").hostname:
        raise ApplyPrerequisiteError("Job has no valid URL to apply on")
    await account_policy.require_live_apply(db, user_id)
    target = resolve_apply_target(job)
    ensure_live_apply_allowed(target)
    spawn_cfg: SpawnConfig | None = None
    if browser.isolation == "process":  # after the cheap refusals, before any real work
        spawn_cfg = isolation_preflight(get_settings())  # raises IsolationUnavailable
    resume = await db.get(Resume, app.resume_id) if app.resume_id else None
    if resume is None:
        raise ApplyPrerequisiteError("Application has no resume attached")
    resume_key = resume.file_path_pdf or resume.file_path_docx
    if not resume_key:
        raise ApplyPrerequisiteError("Resume file is not available")
    # Monthly LLM budget: refuse BEFORE a resume is materialized or a browser launched.
    await assert_within_budget(user_id, db)
    run_budget = await _run_budget(db, user_id, browser.run_budget_for(target.ats_family))

    bed_port = _bed_port(job.url)
    pre = await run_preflight(
        job.url,
        allow_test_bed=bool(browser.test_bed_host_rules),
        test_bed_port=bed_port,
    )
    if not pre.ok:
        transient = pre.outcome == "unreachable"
        logger.info("apply.preflight_refused", application_id=application_id, outcome=pre.outcome)
        return _preflight_failure(
            target.platform, pre.failure_code or "URL_BLOCKED", pre.reason, transient=transient
        )
    target = resolve_apply_target(
        job,
        final_host=pre.final_host,
        handoff_hosts=pre.handoff_hosts,
        final_url=pre.final_url,  # where the browser starts: the tenant pin of a path-tenant ATS
        handoff_urls=pre.handoff_urls,
        handoff_linked=pre.handoff_linked,
    )
    ensure_live_apply_allowed(target)  # an aggregator that redirects to a board is refused too
    ensure_tenant_scoped(target)  # no employer could be pinned: no PII scope at all
    platform = target.platform

    inputs = await load_applicant_inputs(db, user_id)
    prep: account_policy.AccountPrep | None = None
    if target.account_scope:
        email = inputs.pii.get("x_email", "")
        if not email:
            raise ApplyPrerequisiteError("Add an email address to your profile to apply")
        prep = await account_policy.prepare_account(db, user_id, target.account_scope, email)
    sensitive = build_sensitive_data(
        inputs.pii,
        target.allowed_domains,
        account=prep,
        # always the computed scope: an EMPTY one means PII nowhere, never every allowed domain
        pii_domains=target.pii_domains,
    )
    selection = await select_skills(db, user_id, ats_family=target.ats_family, host=target.job_host)
    cover_key = app.cover_letter_path
    title, company = _clean(job.title), _clean(job.company)
    job_url = pre.final_url or job.url
    family = target.ats_family
    skill_ids = selection.skill_ids

    storage = StorageService(get_storage(), user_id)
    run_id = uuid.uuid4().hex
    run_dir = Path(tempfile.mkdtemp(prefix="aa-run-"))
    artifacts = run_dir / "artifacts"
    artifacts.mkdir()
    started = datetime.now(UTC)
    t0 = time.perf_counter()
    spent_model = _model_id()
    io: WorkerIO | None = None
    try:
        resume_name = f"{RESUME_FILENAME.rsplit('.', 1)[0]}{Path(resume_key).suffix or '.pdf'}"
        resume_path = await _materialize(storage, resume_key, run_dir / "in" / resume_name)
        cover_path: str | None = None
        if cover_key:
            suffix = Path(cover_key).suffix.lower() or ".pdf"
            name = COVER_LETTER_FILENAME if suffix == ".pdf" else f"Cover_Letter{suffix}"
            with contextlib.suppress(FileNotFoundError, PermissionError):
                cover_path = await _materialize(storage, cover_key, run_dir / "in" / name)
            if cover_path is not None:  # D1: the sheet carries THIS application's letter text
                inputs = with_cover_letter_text(inputs, await _cover_letter_text(cover_path))
        req = ApplyRequest(
            run_id=run_id,
            application_id=application_id,
            user_id=user_id,
            job_url=job_url,
            job_title=title,
            job_company=company,
            ats_family=family,
            skill_domain=target.skill_domain,
            allowed_domains=tuple(target.allowed_domains),
            tenant_pins=target.tenant_pins,
            resume_path=resume_path,
            cover_letter_path=cover_path,
            answer_sheet=inputs.answer_sheet,
            sensitive_data=sensitive,
            cookies=None,
            skills_text=build_selection_guidance(selection),
            model=spent_model,
            region=get_settings().llm.bedrock_region,
            reasoning=browser.reasoning,
            use_judge=browser.use_judge,
            max_context_chars=browser.max_context_chars,
            max_steps=browser.max_steps_for(family),
            run_timeout_s=browser.run_timeout_s,
            intervention_timeout_s=browser.intervention_timeout_s,
            intervention_allowance_s=browser.intervention_allowance_s,
            max_interventions=browser.max_interventions,
            budget_usd=run_budget,
            budget_reserve_usd=browser.budget_reserve_usd,
            submit_mode=browser.submit_mode,
            headless=browser.headless,
            artifacts_dir=str(artifacts),
            screenshots_keep=browser.screenshots_keep,
            chromium_path=browser.chromium_path or None,
            window_w=browser.window_w,
            window_h=browser.window_h,
            account_scope=prep.scope if prep else None,
            account_mode=prep.mode if prep else None,
            test_bed=bool(browser.test_bed_host_rules),
            host_resolver_rules=browser.test_bed_host_rules,
            chrome_no_sandbox=browser.chrome_no_sandbox,
        )
        # Validates the URL and file names; the engine rebuilds the same task text itself.
        build_task(
            title=title,
            company=company,
            apply_url=job_url,
            answer_sheet=inputs.answer_sheet,
            resume_filename=Path(resume_path).name,
            cover_letter_filename=Path(cover_path).name if cover_path else None,
            pii=inputs.pii,
        )
        # The engine runs for minutes: hold NO database transaction (or pooled connection).
        await db.commit()
        if db.in_transaction():
            raise RuntimeError("the DB transaction must be closed before the engine runs")

        io = WorkerIO(
            redis=redis,
            user_id=user_id,
            application_id=application_id,
            platform=platform,
            storage=storage,
            on_submit_attempt=_submit_marker(user_id, application_id),
        )
        run = engine or (_load_engine(spawn_cfg) if spawn_cfg is not None else _load_engine())
        outcome, cancelled = await _drive(run, req, io, t0)
        browser_session_duration_seconds.labels(platform=platform).observe(time.perf_counter() - t0)
        finalizing = _finalize(
            req, target, outcome, io, storage, spent_model, started, skill_ids, redis
        )
        if not cancelled:
            return await _shielded(finalizing)
        # Cancelled (SIGTERM drain, Arq abort): the whole finalize is bounded, and the run's cost
        # is billed before anything else in it (see ``_finalize``).
        partial = await _shielded(_bounded(finalizing, FINALIZE_BUDGET_S))
        attempted = outcome.submission_attempted or bool(
            partial and partial.outcome.submission_attempted
        )
        if attempted and not io.submission_attempted:
            # The watcher missed it: make the worker's cancel handler see the submit too.
            with contextlib.suppress(Exception):
                await asyncio.shield(_submit_marker(user_id, application_id)(job_url, "POST", None))
        raise asyncio.CancelledError
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


async def _bounded(coro: Awaitable[_T], budget_s: float) -> _T | None:
    """``coro`` within ``budget_s`` seconds, else ``None`` (the caller already has what matters)."""
    try:
        return await asyncio.wait_for(coro, budget_s)
    except TimeoutError:
        logger.error("apply.finalize_budget_exceeded", budget_s=budget_s)
        return None


async def _shielded(coro: Awaitable[_T]) -> _T:
    """Run ``coro`` to completion even if the job is cancelled meanwhile (uploads, billing and
    the trajectory must not be dropped by an arq timeout), then re-raise the cancellation."""
    task = asyncio.ensure_future(coro)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            with contextlib.suppress(BaseException):
                await asyncio.shield(task)
        raise


async def _drive(
    run: RunEngine, req: ApplyRequest, io: WorkerIO, t0: float
) -> tuple[ApplyOutcome, bool]:
    """Run the engine; every failure becomes an outcome. Returns ``(outcome, cancelled)``."""

    def elapsed() -> float:
        return time.perf_counter() - t0

    def timed_out(captured: object) -> ApplyOutcome:
        if isinstance(captured, ApplyOutcome):
            if captured.stop_reason == "cancelled":  # our deadline, not a job cancel
                return dataclasses.replace(
                    captured, stop_reason="timeout", error_type="TimeoutError"
                )
            return captured
        return _synthetic(
            "timeout",
            "The run exceeded its time limit",
            error_type="TimeoutError",
            attempted=io.submission_attempted,
            cost_usd=io.spent_usd,
            duration_s=elapsed(),
        )

    guard = asyncio.timeout(req.total_timeout_s + _ENGINE_GRACE_S)
    try:
        async with guard:
            return await run(req, io), False
    except asyncio.CancelledError as exc:
        captured = getattr(exc, "outcome", None)  # EngineCancelled carries what the engine saw
        if guard.expired():
            # Our own timeout fired and the engine re-raised it as its cancellation subclass
            # (3.11 only converts a bare CancelledError): a timeout, not a job cancel.
            return timed_out(captured), False
        if isinstance(captured, ApplyOutcome):
            return captured, True
        return _synthetic(
            "cancelled",
            "The run was cancelled",
            error_type="RunCancelled",
            attempted=io.submission_attempted,
            cost_usd=io.spent_usd,
            duration_s=elapsed(),
        ), True
    except TimeoutError as exc:
        # asyncio.timeout converts the engine's CancelledError: the outcome rides on __cause__.
        return timed_out(getattr(exc.__cause__, "outcome", None)), False
    except ApplyPrerequisiteError:
        raise  # raised before the child ran (nothing spent): never a retryable crash outcome
    except TransientApplyError:
        # Also raised before the child ran (slot wait timeout, credentials): the worker defers
        # the job (Arq Retry, a slot wait on its own wall-clock budget); a crash outcome would
        # fail the user's application for good.
        raise
    except Exception as exc:
        logger.warning("apply.engine_crashed", application_id=req.application_id, error=str(exc))
        return _synthetic(
            "crash",
            str(exc),
            error_type=type(exc).__name__,
            attempted=io.submission_attempted,
            cost_usd=io.spent_usd,
            duration_s=elapsed(),
        ), False


async def _finalize(
    req: ApplyRequest,
    target: ApplyTarget,
    outcome: ApplyOutcome,
    io: WorkerIO,
    storage: StorageService,
    model: str,
    started: datetime,
    skill_ids: list[str],
    redis: Any | None,
) -> ApplyRunResult:
    """Bill the run, upload artifacts, persist the trajectory and queue the harness review.

    The usage record comes FIRST: a cancelled run's finalize is time-bounded (SIGTERM budget) and
    a cut-off upload must never cost the run its ledger entry.
    """
    outcome = _reconcile(outcome, io.submission_attempted)
    await record_agent_usage(
        req.user_id,
        None,
        ledger=_ledger_for(outcome, model, io.spent_usd),
        provider="bedrock",
        trace_id=req.application_id,
    )
    shots, hist = await _upload_artifacts(storage, req, outcome)
    decision = decide(outcome, target.platform)
    await _persist_account(req, outcome)
    traj_id = await _record_and_review(
        req, target, outcome, decision, shots, hist, skill_ids, redis
    )
    final_host = urlsplit(outcome.final_url or "").hostname
    logger.info(
        "apply.run_complete",
        application_id=req.application_id,
        outcome=outcome.outcome,
        status=decision.status.value,
        cost_usd=outcome.cost_usd,
    )
    return ApplyRunResult(
        outcome,
        decision,
        started,
        datetime.now(UTC),
        target.platform,
        tuple(shots),
        hist,
        traj_id,
        final_host,
    )


async def _persist_account(req: ApplyRequest, outcome: ApplyOutcome) -> None:
    """Best-effort vault bookkeeping (owner decision 8.4): a sign-up the site confirmed activates
    the pending account (the next run signs in); a run that got past sign-in marks it used."""
    scope, mode = req.account_scope, req.account_mode
    if not scope or not mode:
        return
    try:
        with tenant_as(req.user_id):
            async with async_session_factory() as session:
                if mode == "signup" and outcome.signals.get("account_confirmed"):
                    await account_policy.activate_account(session, req.user_id, scope)
                elif mode == "signin" and outcome.outcome != "error":
                    await account_policy.mark_account_used(session, req.user_id, scope)
    except Exception as exc:  # never lose the apply result over bookkeeping
        logger.warning(
            "apply.account_persist_failed", application_id=req.application_id, error=str(exc)
        )


async def _record_and_review(
    req: ApplyRequest,
    target: ApplyTarget,
    outcome: ApplyOutcome,
    decision: OutcomeDecision,
    shots: list[str],
    hist: str | None,
    skill_ids: list[str],
    redis: Any | None,
) -> str | None:
    """Persist the run trajectory and enqueue the harness review (best-effort).

    Uses a DEDICATED session so a trajectory commit failure can never poison the worker's apply
    session; observability must not break the apply result, so failures are swallowed.
    """
    try:
        signals = signals_for(outcome, target.platform)
        tokens = sum(
            int(r.get("input_tokens", 0)) + int(r.get("output_tokens", 0)) for r in outcome.usage
        )
        report = outcome.agent_result or {}
        async with async_session_factory() as obs_db:
            traj = await record_trajectory(
                obs_db,
                user_id=req.user_id,
                application_id=req.application_id,
                platform=target.platform,
                steps=[dict(s) for s in outcome.steps][:200],
                screenshots=shots,
                agent_self_report=str(report)[:1000] if report else None,
                tokens=tokens,
                cost_usd=outcome.cost_usd,
                duration_ms=int(outcome.duration_s * 1000),
                status="completed" if decision.status == ApplicationStatus.APPLIED else "failed",
                skills_used=skill_ids,
                signals=signals,
                evidence={
                    "detector": dict(outcome.detector),
                    "confirmation_id": outcome.confirmation_id,
                    "final_page_excerpt": outcome.final_page_excerpt,
                    "submission_attempted": outcome.submission_attempted,
                },
                outcome=outcome.outcome,
                ats_family=req.ats_family,
                host=urlsplit(outcome.final_url or req.job_url).hostname,
                history_key=hist,
                failure_class=decision.failure_class,
                stop_reason=outcome.stop_reason,
            )
            traj_id: str = traj.id
        if redis is not None:
            await redis.enqueue_job(
                REVIEW_TASK,
                traj_id,
                signals,
                _job_id=f"review:{traj_id}",
                _queue_name=_GENERAL_QUEUE,  # the browser worker does not register the review job
            )
        return traj_id
    except Exception as exc:  # observability is best-effort, not load-bearing
        logger.warning(
            "apply.record_and_review_failed", application_id=req.application_id, error=str(exc)
        )
        return None


async def submission_marked(db: AsyncSession, application_id: str) -> bool:
    """True when the row shows a submit may have left the browser: the durable watcher marker, or
    a recorded run trajectory that saw a submission (the reaper's rule). Read after a cancel."""
    evidence = (
        await db.execute(
            select(Application.submission_evidence)
            .where(Application.id == application_id)
            .execution_options(skip_tenant_filter=True, populate_existing=True)
        )
    ).scalar_one_or_none()
    if isinstance(evidence, dict) and evidence.get("submission_attempted"):
        return True
    outcomes = (
        (
            await db.execute(
                select(RunTrajectory.outcome)
                .where(RunTrajectory.application_id == application_id)
                .execution_options(skip_tenant_filter=True)
            )
        )
        .scalars()
        .all()
    )
    return any(o in _SUBMITTED_OUTCOMES for o in outcomes)


__all__ = [
    "ApplyPrerequisiteError",
    "ApplyRunResult",
    "EngineUnavailable",
    "IsolationUnavailable",
    "OutcomeDecision",
    "TransientApplyError",
    "decide",
    "is_transient_text",
    "run_apply",
    "signals_for",
    "submission_marked",
]
