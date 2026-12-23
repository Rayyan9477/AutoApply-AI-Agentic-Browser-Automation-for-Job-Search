"""Local spike: drive one live apply through the real pipeline against a throwaway database.

NOT part of CI. It runs ``run_apply`` (preflight, answers, skills, engine, evidence) for ONE job URL
with a synthetic user in a TEMPORARY SQLite database and temp storage. It never reads the
application's database URL, never touches ``backend/.env`` data and spends LLM money only when the
engine really calls the model (Bedrock via the default AWS credential chain).

Safety rules (enforced here, and again by the production settings gate):
* the job host must be a ``*.test`` host of the offline test bed. There is no override: EVERY
  non-``*.test`` host is refused until the A2+G isolation gate exists, because
  the engine runs model-written Python in this process (``BROWSER__ISOLATION=inprocess``) and
  nothing blocks a non-GET submit in dry-run (owner decision: no real-site run before the gate);
* ``--dry-run`` is the default: it relies on the model asking for approval, which is NOT a hard
  block, so it is only trusted on the offline bed. ``--no-dry-run`` submits automatically (bed
  only);
* the effective ``ENVIRONMENT`` (also from ``.env``) is re-checked after the settings
  load and ``production`` is refused;
* boards (LinkedIn/Indeed/Glassdoor) are refused by the pipeline itself.

Usage (from backend/):
    python scripts/spike_apply.py http://jobs.acme.test/careers/42 --bed-port 8765 --headful
    python -m tests.browser_bed.serve --port 8765      # the bed, in another terminal
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

SAFE_SUFFIX = ".test"


def _is_test_host(host: str) -> bool:
    return host == SAFE_SUFFIX[1:] or host.endswith(SAFE_SUFFIX)


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("job_url", help="http(s) URL of the job posting / application page")
    p.add_argument("--bed-port", type=int, help="offline test bed port (maps *.test to 127.0.0.1)")
    p.add_argument("--headful", action="store_true", help="show the browser window")
    p.add_argument(
        "--dry-run",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="stop before the final submit (default); --no-dry-run is test-bed only",
    )
    return p.parse_args(argv)


def check_target(args: argparse.Namespace, environment: str) -> str | None:
    """Why this invocation must be refused, or ``None`` when it is allowed."""
    parts = urlsplit(args.job_url)
    if "\\" in args.job_url or "@" in parts.netloc:
        return "refusing non-test host: backslash or userinfo in URL"
    host = (parts.hostname or "").lower()
    if not host:
        return "job_url has no host"
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*", host) or not _is_test_host(host):
        return f"refusing non-test host {host!r} (use the offline bed)"
    if environment.lower() == "production":
        return "the spike never runs with ENVIRONMENT=production"
    if args.bed_port is None:
        return "a *.test host needs --bed-port (the bed's port) to resolve"
    return None


def check_environment(environment: str) -> str | None:
    """Refusal for the EFFECTIVE environment (settings, which also reads ``.env``)."""
    if str(environment).lower() == "production":
        return "the spike never runs with ENVIRONMENT=production"
    return None


def prepare_environment(args: argparse.Namespace, workdir: Path) -> None:
    """Pin the process environment BEFORE any app/browser_use import (env beats ``.env``)."""
    env = os.environ
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{(workdir / 'spike.db').as_posix()}"
    for key in ("DB__HOST", "REDIS__HOST"):
        env[key] = ""
    env["REDIS_URL"] = ""
    env["STORAGE__PROVIDER"] = "local"
    env["STORAGE__LOCAL_ROOT"] = str(workdir / "storage")
    env["EMAIL__PROVIDER"] = "log"
    env["LLM__USER_MONTHLY_BUDGET_USD"] = "0"
    env["LLM__PLATFORM_MONTHLY_BUDGET_USD"] = "0"
    env["BROWSER__LIVE_APPLY"] = "true"
    env["BROWSER__ISOLATION"] = "inprocess"
    env["BROWSER__HEADLESS"] = "false" if args.headful else "true"
    env["BROWSER__SUBMIT_MODE"] = "dry_run" if args.dry_run else "auto"
    env["BROWSER__PER_HOST_MIN_INTERVAL_S"] = "0"
    if args.bed_port:
        env["BROWSER__TEST_BED_HOST_RULES"] = (
            f"MAP *.test 127.0.0.1:{args.bed_port}, MAP * ~NOTFOUND"
        )
    # Opt-outs and the .env neutralizer must precede the first browser_use import.
    from app.observability.browser_env import prepare_browser_use_env

    prepare_browser_use_env()


async def _seed(workdir: Path, job_url: str) -> str:
    """Create the schema, a synthetic user (live apply on), a resume and one application."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.storage import StorageService, get_storage
    from app.core.storage.keys import resume_key
    from app.db.session import async_session_factory, engine
    from app.models.application import Application
    from app.models.base import Base
    from app.models.enums import ApplicationStatus, ApplyMode
    from app.models.job import Job
    from app.models.resume import Resume
    from app.models.user import User
    from app.models.user_settings import UserSettings

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    db: AsyncSession
    async with async_session_factory() as db:
        user = User(id="spike-user", email="jordan.testcase@example.test", hashed_password="x")
        db.add(user)
        db.add(
            UserSettings(
                user_id=user.id,
                live_apply_enabled=True,
                candidate_profile={
                    "full_name": "Jordan Testcase",
                    "email": "jordan.testcase@example.test",
                    "phone": "+1 555 0100",
                    "location": "Testville, USA",
                },
            )
        )
        host = urlsplit(job_url).hostname or "site.test"
        job = Job(
            user_id=user.id,
            platform="exa",
            platform_job_id="spike-1",
            title="Software Engineer",
            company=host,
            url=job_url,
        )
        db.add(job)
        await db.flush()
        key = resume_key(user.id, "spike", "pdf")
        await StorageService(get_storage(), user.id).put(
            key, b"%PDF-1.4\n% synthetic resume\n", content_type="application/pdf"
        )
        resume = Resume(
            user_id=user.id, name="spike", type="base", template_id="modern", file_path_pdf=key
        )
        db.add(resume)
        await db.flush()
        app = Application(
            user_id=user.id,
            job_id=job.id,
            resume_id=resume.id,
            status=ApplicationStatus.APPLYING,
            apply_mode=ApplyMode.AUTONOMOUS,
        )
        db.add(app)
        await db.commit()
        return app.id


async def run(args: argparse.Namespace, workdir: Path) -> int:
    from app.config.settings import get_settings
    from app.core.automation.runtime.apply import ApplyPrerequisiteError, run_apply
    from app.db.session import async_session_factory, engine
    from app.db.tenant import tenant_as
    from app.models.application import Application

    try:
        refusal = check_environment(get_settings().environment.value)
        if refusal:
            print(f"REFUSED: {refusal}")
            return 1
        app_id = await _seed(workdir, args.job_url)
        async with async_session_factory() as db:
            app = await db.get(Application, app_id)
            assert app is not None
            try:
                with tenant_as(app.user_id):
                    result = await run_apply(db, app)
            except ApplyPrerequisiteError as exc:
                print(f"PREREQUISITE MISSING: {exc}")
                return 2
        o, d = result.outcome, result.decision
        print(f"outcome={o.outcome} stop_reason={o.stop_reason} status={d.status.value}")
        print(f"failure_class={d.failure_class.value if d.failure_class else None} retry={d.retry}")
        print(f"submission_attempted={o.submission_attempted} confirmation_id={o.confirmation_id}")
        print(f"cost_usd={o.cost_usd:.4f} duration_s={o.duration_s:.1f} steps={len(o.steps)}")
        hist = "yes" if result.history_key else "no"
        print(f"screenshots={len(result.screenshot_keys)} history={hist}")
        return 0
    finally:
        await engine.dispose()  # Windows cannot delete spike.db while the pool holds it open


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    refusal = check_target(args, os.environ.get("ENVIRONMENT", ""))
    if refusal:
        print(f"REFUSED: {refusal}")
        return 1
    with tempfile.TemporaryDirectory(prefix="aa-spike-", ignore_cleanup_errors=True) as tmp:
        workdir = Path(tmp)
        prepare_environment(args, workdir)
        return asyncio.run(run(args, workdir))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
