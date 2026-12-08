# Pipeline Integrity & Live-Apply Readiness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the apply pipeline tell the truth (no fake APPLIED, realistic ATS scores, settings that actually drive behaviour), make discovered jobs appliable, and get the live-apply runtime ready for the first real-browser spike, all of it testable in CI.

**Architecture:** Changes are grouped into four lanes, split by which files they touch, so the lanes can run in parallel and tasks within a lane run in order:
- **Lane P** (pipeline): `services/application.py`, `api/v1/applications.py`, `workers/tasks.py`, `services/dispatch.py`, enums, models and migrations.
- **Lane A** (ATS and discovery): `core/ats/*`, `services/resume.py` scoring, `services/job_search.py`, `core/automation/agent.py`.
- **Lane R** (live runtime): `core/automation/runtime/*`, `pyproject.toml`.
- **Lane F** (frontend): `frontend/src/*`.

Lane F codes against the backend contracts defined in this plan's Interfaces blocks.

**Tech Stack:** FastAPI, SQLAlchemy 2 async, Alembic, Arq/Redis (fakeredis in tests), spaCy `en_core_web_sm`, browser-use 0.11.5, React 18, TanStack Query, Zustand, Vitest, MSW.

**Spec:** the verified project map (`d:/tmp/autoapply_synthesis.md`, sections 4, 7 and 9) plus the owner's decisions of 2026-11-23:
- Simulated runs get their own terminal status.
- Exa is the primary job source, and Exa jobs must be appliable.
- Board search gets ported to browser-use 0.11.5.
- The file-length cap is 400–500 lines.
- CI/CD and deploy are out of scope.
- `MASTER_AUDIT_AND_COMPILATION_REPORT.md` gets replaced with a verified version.

## Global Constraints

- **No git commits.** The owner commits. Every "Commit" step below means "leave the change staged-ready in the working tree".
- **CI/CD, Dockerfiles, compose, Caddy and deploy are out of scope.** Do not edit `.github/`, `docker/`, `docker-compose*.yml` or `deploy/`.
- **TDD for every behaviour change:** write a failing test, see it fail, make it pass.
- **Backend gates (run from `backend/`):**
  - `python -m pytest tests/ -q -p no:cacheprovider` must be green.
  - `python -m ruff check app tests scripts` must be clean.
- **Frontend gates (run from `frontend/`):** `npx vitest run`, `npx tsc --noEmit -p .` and `npm run lint` must all be green.
- **File length:** target ≤ 400–500 lines. Do not grow `services/resume.py` (729) or `services/job_search.py` (466); extract into new modules instead.
- **Tests stay SQLite and hermetic.** Do not edit `backend/tests/conftest.py` except in Task 0. Put new fixtures in the test module that uses them.
- **Python conventions:** async-first, structlog, Pydantic v2, `Mapped[]` annotations.
- **TypeScript conventions:** strict mode, no `any`, React Query for server state, CSS-var tokens and no component libraries.
- **ATS scores are 0–1 in the API.** The UI multiplies by 100 for display.
- **Bedrock is the default LLM** (`bedrock/us.anthropic.claude-sonnet-4-6`). Never introduce a hard dependency on an OpenAI or langchain key.

## Review Focus

1. **Duplicate apply:** a user clicks Apply twice, or applies to a job that already has an active application. The existing row must be returned unchanged. It must not be re-dispatched and its status must not be reset. (Task 2: `test_duplicate_create_returns_existing_unchanged`.)
2. **Simulated result counted as a real one:** with `BROWSER__LIVE_APPLY` off, nothing may count as "applied" anywhere: status, `applied_at`, dashboard stats, the funnel, or the metric. (Task 1: `test_dashboard_excludes_simulated`.)
3. **Withdraw while queued:** a user withdraws while the job is still in Redis. The worker must not submit it. (Task 4: `test_worker_skips_withdrawn`.)
4. **Résumé with no detectable dates or degree:** the score must stay honest. It must not be silently capped, and it must not crash. (Task 7: `test_score_without_experience_section_renormalizes`.)
5. **A career-site URL (Greenhouse or Workday) from Exa with no saved session:** this must reach the browser and not fail on a prerequisite. A LinkedIn URL with no session must still fail fast. (Task 9: `test_career_site_job_needs_no_session` and `test_board_job_without_session_fails`.)

---

### Task 0: Hygiene (AGY)

**Files:**
- Modify: `backend/tests/integration/test_resumes_api.py`. There are 2 ruff errors (F401, I001), and both are auto-fixable.
- Modify: `.gitignore`. Add `backend/data/storage/`.
- Modify: `backend/tests/conftest.py`. Next to the existing hermetic `os.environ[...]` pins, set `os.environ["STORAGE__LOCAL_ROOT"]` to a `tempfile.mkdtemp(prefix="autoapply-test-storage-")` directory.

- [ ] Run `python -m ruff check --fix tests/integration/test_resumes_api.py`. Then `python -m ruff check app tests scripts` should print "All checks passed!".
- [ ] Add the gitignore line and the conftest pin.
- [ ] Run the full backend suite. It must stay green. Afterwards, `find backend/data/storage -newer backend/tests/conftest.py -type f` must print nothing.

---

### Task 1: `SIMULATED` terminal status (Lane P)

**Files:**
- Modify: `backend/app/models/enums.py`. Add `SIMULATED = "simulated"` to `ApplicationStatus`.
- Modify: `backend/app/models/application.py:26-27`. The partial-index `where` becomes `status NOT IN ('rejected', 'withdrawn', 'failed', 'simulated')`.
- Create: `backend/app/db/migrations/versions/20261123_0007_simulated_status.py` with `revision="0007"` and `down_revision="0006"`.
- Modify: `backend/app/services/application.py`. Add `SIMULATED` to `_TERMINAL_STATES`.
- Modify: `backend/app/workers/tasks.py`. Add the placeholder outcome.
- Modify: `backend/app/services/analytics.py`. Add `SIMULATED` to `_FUNNEL_STAGES` after `WITHDRAWN`. It must not be counted as applied.
- Test: `backend/tests/unit/test_worker_simulated.py`, `backend/tests/integration/test_migration_0007.py`.

**Interfaces:**
- Produces:
  - `ApplicationStatus.SIMULATED`.
  - `tasks.PLACEHOLDER_CONFIRMATION = "placeholder-confirmation"` (module constant, returned by `_submit_application`).
  - Simulated rows have `status="simulated"`, `applied_at=None`, and `notes="Simulated run: live apply is off (BROWSER__LIVE_APPLY=false); nothing was submitted."`.
  - The WS event payload status is `"simulated"`.
  - The metric is `applications_total{status="simulated"}`.

- [ ] **Step 1: Failing tests.**
  - `test_placeholder_submit_marks_simulated`: with live_apply off, `_apply` leaves `status == SIMULATED`, `applied_at is None`, and the notes start with `"Simulated run"`.
  - `test_live_submit_still_marks_applied`: monkeypatch `_submit_application` to return `"CONF-1"`; the result is `APPLIED` with `applied_at` set.
  - `test_simulated_does_not_block_new_application`: with a SIMULATED row for job J, creating a new application for J succeeds.
  - `test_dashboard_excludes_simulated`: one SIMULATED row gives `applications_applied == 0`.
  - Update any existing worker test that asserted APPLIED in placeholder mode (`grep -rn "placeholder" tests/`).
- [ ] **Step 2:** Run them and confirm they fail.
- [ ] **Step 3: Implement.** In `_apply`, after a successful submit, branch on `confirmation == PLACEHOLDER_CONFIRMATION`. The migration does two things:
  1. On PostgreSQL only, run `ALTER TYPE application_status ADD VALUE IF NOT EXISTS 'simulated'` inside `with op.get_context().autocommit_block():`. PostgreSQL won't let a new enum value be used in the same transaction it was added in, and the index below references it.
  2. On both dialects, `op.drop_index("uq_app_active_job", table_name="applications")` and then recreate it with the 4-state terminal list (same shape as 0005).

  The downgrade recreates the 3-state index and leaves the enum value in place.
- [ ] **Step 4:** Run the tests, then the full suite. `test_migrations.py` must still find a single head.
- [ ] **Step 5: Commit** (staged-ready only).

---

### Task 2: Idempotent create must not re-dispatch (Lane P)

**Files:**
- Modify: `backend/app/services/application.py`, function `create_application`.
- Modify: `backend/app/api/v1/applications.py`, route `create_application`.
- Test: `backend/tests/integration/test_applications_api.py`. Add to it.

**Interfaces:**
- Produces: `create_application(db, data, user_id) -> tuple[Application, bool]`, where the bool is `created`. Update every caller (`grep -rn "create_application(" app tests`).
- Route behaviour: `201` with dispatch when `created`; `200` with the existing row, untouched, when not. Set this via a `response: Response` parameter.

- [ ] **Step 1: Failing test.** `test_duplicate_create_returns_existing_unchanged`: create, set the status to `interview` via the DB, POST the same `job_id` again. Expect `200`, `status == "interview"`, and that `enqueue_apply` was not called (monkeypatch `dispatch.enqueue_apply`).
- [ ] **Step 2:** Confirm it fails (today it returns 201 and `pending_review`).
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Lane tests plus the full suite are green.
- [ ] **Step 5: Commit.**

---

### Task 3: Settings drive the pipeline, and create gets a default résumé (Lane P)

**Files:**
- Create: `backend/app/services/user_prefs.py`.
- Modify: `backend/app/schemas/application.py`. `apply_mode: ApplyModeEnum | None = None` in `ApplicationCreate` and `ApplicationBatchCreate`.
- Modify: `backend/app/services/application.py`. Apply the defaults in `create_application` and `create_batch`.
- Modify: `backend/app/workers/tasks.py`, function `_ats_gate_ok`. Use the per-user threshold and persist the score.
- Modify: `backend/app/api/v1/settings.py`. Have `_get_or_create_settings` delegate to the new helper, so there is a single source.
- Test: `backend/tests/unit/test_user_prefs.py`, `backend/tests/integration/test_applications_defaults.py`.

**Interfaces:**
- Produces:
  - `async def get_user_settings(db: AsyncSession, user_id: str) -> UserSettings`. It returns the persisted row, or an unsaved `UserSettings(user_id=user_id)` with the column defaults applied explicitly (`apply_mode="review"`, `min_ats_score=0.75`, `max_parallel=3`).
  - `async def default_resume_id(db: AsyncSession) -> str | None`. Tenant-scoped: the newest `ResumeType.BASE` résumé with non-empty `content_text`, else `None`.
- Behaviour:
  - When `apply_mode` is omitted, use `ApplyMode(settings.apply_mode)`.
  - When `resume_id` is omitted, use `default_resume_id`.
  - The worker gate threshold is `settings.min_ats_score` for `app.user_id`.
  - When the score is > 0, the gate sets `app.ats_score = score` and commits it before the pass/fail decision.

- [ ] **Step 1: Failing tests.**
  - `test_create_uses_settings_apply_mode`: settings `autonomous`, POST without `apply_mode`; the status is `queued` and the job was enqueued.
  - `test_create_defaults_latest_base_resume`.
  - `test_create_keeps_explicit_resume`.
  - `test_gate_uses_user_threshold`: user `min_ats_score=0.3`, score monkeypatched to `0.5`; the gate passes.
  - `test_gate_persists_ats_score`.
- [ ] **Step 2:** Confirm they fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Lane tests plus the full suite are green.
- [ ] **Step 5: Commit.**

---

### Task 4: Manual status state machine, retry endpoint, and worker guard (Lane P)

**Files:**
- Modify: `backend/app/services/application.py`. Add `ALLOWED_TRANSITIONS`, plus the guards in `update_status` and the new `retry_application`.
- Modify: `backend/app/api/v1/applications.py`. Add `POST /{app_id}/retry`.
- Modify: `backend/app/workers/tasks.py`, function `_apply`. Proceed only when the status is `QUEUED` or `APPROVED`; otherwise log `apply.skipped_status` and return.
- Test: `backend/tests/unit/test_status_transitions.py`, `backend/tests/integration/test_applications_retry.py`.

**Interfaces:**
- Produces: `ALLOWED_TRANSITIONS: dict[ApplicationStatus, frozenset[ApplicationStatus]]`. Manual (API) transitions only:
  - `PENDING_REVIEW`, `QUEUED`, `APPROVED`, `FAILED` and `SIMULATED` can go to `{WITHDRAWN, APPLIED}`. APPLIED here means the user applied by hand.
  - `APPLIED` can go to `{INTERVIEW, REJECTED, OFFER, WITHDRAWN}`.
  - `INTERVIEW` can go to `{OFFER, REJECTED, WITHDRAWN}`.
  - `OFFER` can go to `{REJECTED, WITHDRAWN}`.
  - `APPLYING`, `REJECTED` and `WITHDRAWN` have no allowed transitions (empty set).
  - A same-status update (notes only) is always allowed.
  - An invalid transition raises `app.core.exceptions.IntegrityError`, which maps to 409.
- Produces: `async def retry_application(db, pool, app_id: str) -> Application`. It is allowed from `FAILED`, `SIMULATED` or `WITHDRAWN`. It resets `notes` to None, sets `QUEUED`, then calls `dispatch.dispatch_for_mode`. A unique-index clash with another active application becomes `IntegrityError` (409).
- Route: `POST /api/v1/applications/{app_id}/retry` returns `ApplicationResponse`.

- [ ] **Step 1: Failing tests.**
  - The table-driven `test_transition_allowed[...]` and `test_transition_rejected[...]` (409).
  - `test_retry_failed_requeues`.
  - `test_retry_applied_is_409`.
  - `test_worker_skips_withdrawn`: the app is `WITHDRAWN` and `_apply` runs; the status stays WITHDRAWN and submit is never called.
- [ ] **Step 2:** Confirm they fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Lane tests plus the full suite are green.
- [ ] **Step 5: Commit.**

---

### Task 5: Reaper for stuck applications (Lane P)

**Files:**
- Create: `backend/app/services/reaper.py`.
- Modify: `backend/app/workers/tasks.py`. Add the `reap_stuck_applications` cron at minutes `{5, 25, 45}`.
- Test: `backend/tests/unit/test_reaper.py`.

**Interfaces:**
- Produces: `async def reap_stuck_applications(db: AsyncSession, pool: ArqRedis | None, *, now: datetime) -> dict[str, int]`, returning `{"failed": n, "requeued": m}`.
  - `APPLYING` with `updated_at < now - 15min` becomes `FAILED` with notes `"Worker lost while applying (reaped)"`.
  - `APPROVED`, and `QUEUED` with `apply_mode == AUTONOMOUS`, with `updated_at < now - 30min` are re-enqueued with `dispatch.enqueue_apply`, which is idempotent via job id `apply:{id}`.
  - It runs unscoped, because the worker has no tenant set; it follows the same pattern as `purge_deleted_accounts`.

- [ ] **Step 1: Failing tests.** `test_reaps_stale_applying`, `test_requeues_stale_approved`, `test_leaves_fresh_rows`. Pass `now` explicitly.
- [ ] **Step 2:** Confirm they fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Tests and the suite are green.
- [ ] **Step 5: Commit.**

---

### Task 6: Queue-depth reads use ZCARD (AGY, Lane P, last in lane)

**Files:**
- Modify: `backend/app/services/dispatch.py:52`, `backend/app/workers/tasks.py` (in `_update_queue_depth`), and `backend/app/core/harness/anomaly.py:120`.
- Test: `backend/tests/unit/test_queue_depth_zcard.py`.

Arq 0.28 stores `arq:queue` as a sorted set, so `llen` raises WRONGTYPE.

- [ ] **Step 1: Failing test.** Use fakeredis: `zadd("arq:queue", {f"j{i}": i for i in range(QUEUE_DEPTH_THRESHOLD + 1)})`, then `detect_anomalies(db, redis=fake)` must yield a `queue_depth` issue.
- [ ] **Step 2:** Confirm it fails.
- [ ] **Step 3:** Replace `llen` with `zcard` at all three sites.
- [ ] **Step 4:** The test and the suite are green.

---

### Task 7: Shared ATS engine, profile extraction, and honest weighting (Lane A)

**Files:**
- Create: `backend/app/core/ats/profile.py`.
- Create: `backend/app/core/ats/engine.py`.
- Modify: `backend/app/core/documents/parser.py`. Expose the section splitter as module-level `extract_sections(text: str) -> dict[str, str]`, and have `DocumentParser._extract_sections` delegate to it.
- Modify: `backend/app/core/ats/keyword_analyzer.py`, function `analyze_keywords`. When either doc has no vector, `overall = (0.4*tfidf + 0.3*phrase) / 0.7`.
- Modify: `backend/app/core/ats/scorer.py`, function `score_resume`. When `candidate_profile["experience"]` is empty, exclude the experience weight, renormalize the remaining weights to sum to 1, and append the suggestion `"Add dated work experience (e.g. 'Jan 2020 – Mar 2023') so it can be scored."`.
- Modify: `backend/app/services/resume.py`, function `_score_with_full_engine`. Its body becomes a call to the engine.
- Modify: `backend/app/services/job_search.py`, function `analyze_job`. Use the engine (removing the per-request `spacy.load`) and persist `job.match_score = overall`.
- Test: `backend/tests/unit/test_ats_profile.py`, `backend/tests/unit/test_ats_engine.py`, and extend `backend/tests/unit/test_keyword_analyzer.py` (create it if missing).

**Interfaces:**
- Produces: `def extract_candidate_profile(resume_text: str, skill_matcher: SkillMatcher) -> dict[str, list]`, with keys:
  - `skills`: `sorted(skill_matcher.extract_skills(text))`.
  - `experience`: `[{"title", "company", "duration_years": float, "description"}]`, built from date ranges in the experience section (or the whole text if there is no section). It recognizes `Mon YYYY – Mon YYYY`, `YYYY - YYYY`, `MM/YYYY - MM/YYYY`, and `Present`/`Current`, which means today. `title`/`company` come from the range line, or the preceding non-empty line split on ` at `, `|`, `,` or ` - `.
  - `education`: `[{"degree", "institution"}]` from lines matching degree keywords (`Bachelor`, `B.S.`, `BSc`, `B.A.`, `Master`, `M.S.`, `MSc`, `MBA`, `Ph.D`, `PhD`, `Associate`, `Doctor`) with word boundaries.
- Produces: `def score_resume_against_job(resume_text: str, job: Job) -> ScoreDetails`, which uses `get_nlp()`, `SkillMatcher`, `KeywordAnalyzer`, `ExperienceAnalyzer`, `ResumeScorer`, `extract_candidate_profile`, and the job metadata from `job.skills_required`.

- [ ] **Step 1: Failing tests.**
  - `test_extracts_two_roles_with_durations`: a fixture with "Senior Engineer at Acme, Jan 2019 – Mar 2022" and "Engineer at Beta, 2016 - 2018". Durations are ≈3.17 and 2.0 (±0.1).
  - `test_extracts_bachelor_degree`.
  - `test_no_dates_returns_empty_experience`.
  - `test_keyword_score_without_vectors_can_reach_one`: identical text gives ≥0.99.
  - `test_score_without_experience_section_renormalizes`: identical résumé and job text with all skills matched gives an overall ≥ 0.75.
  - `test_strong_match_fixture_clears_default_threshold`: a realistic matching résumé/JD pair scores ≥ 0.75.
  - `test_analyze_job_persists_match_score`.
  - `test_analyze_job_does_not_call_spacy_load`: monkeypatch `spacy.load` to raise; `get_nlp` is already cached.
- [ ] **Step 2:** Confirm they fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Lane tests plus the full suite are green. Existing ATS tests that asserted the old capped numbers get updated, and each update needs a one-line justification in the test.
- [ ] **Step 5: Commit.**

---

### Task 8: Port board search to browser-use 0.11.5 and surface per-platform errors (Lane A, after Task 7)

**Files:**
- Modify: `backend/app/core/automation/agent.py`. Rewrite `BrowserAgent.run`/`close` onto the runtime factory, and delete `_get_default_llm` and all langchain usage.
- Modify: `backend/app/services/job_search.py`. Collect a per-platform failure message into `warnings`.
- Modify: `backend/app/schemas/job.py`. Add `warnings: list[str] = []` to the search response model, whichever model `POST /jobs/search` returns.
- Test: `backend/tests/unit/test_browser_agent.py`, `backend/tests/integration/test_job_search_warnings.py`.

**Interfaces:**
- Consumes: `runtime.factory.build_browser_profile(headless=...)` and `build_apply_llm(None, get_settings().llm.default_model)`.
- Produces: `BrowserAgent.run() -> str | None`. It constructs `Agent(task, llm, browser_session=BrowserSession(browser_profile=profile), max_failures=...)` and returns `history.final_result()`. Infrastructure errors are re-raised as `BrowserError`, with the original message (no longer re-labelled "not installed").
- Produces: the search response has `warnings: list[str]`, e.g. `"linkedin: <error>"`.

- [ ] **Step 1: Failing tests.**
  - `test_run_uses_browser_session_not_browserconfig`: monkeypatch a fake `browser_use` module with `Agent`, `BrowserSession` and `BrowserProfile` only; `run()` returns `"[...]"`.
  - `test_run_error_is_not_relabelled`.
  - `test_search_returns_platform_warnings`: one platform raises `SearchError`; the response has 200 with `warnings == ["linkedin: boom"]` and the Exa results intact.
- [ ] **Step 2:** Confirm they fail.
- [ ] **Step 3:** Implement. Check the platforms' `_parse_search_results` accepts the `str` from `final_result()`; adapt it if it expected an object.
- [ ] **Step 4:** Lane tests plus the full suite are green.
- [ ] **Step 5: Commit.**

---

### Task 9: Apply target resolution, so Exa jobs are appliable (Lane R)

**Files:**
- Create: `backend/app/core/automation/runtime/targets.py`.
- Modify: `backend/app/core/automation/runtime/apply.py`, function `run_apply`. The session is required only when `target.requires_session`. Use `allowed_domains=target.allowed_domains`, and pass `available_file_paths=[resume_path]`.
- Modify: `backend/app/core/automation/runtime/factory.py`, function `build_apply_agent`. Add `available_file_paths: list[str] | None = None` and forward it to `Agent`. Verify the kwarg name against the installed browser-use 0.11.5 `Agent.__init__` before using it.
- Test: `backend/tests/unit/test_apply_targets.py`, `backend/tests/unit/test_run_apply_prereqs.py`.

**Interfaces:**
- Produces: `@dataclass(frozen=True) class ApplyTarget: platform: str; allowed_domains: list[str]; requires_session: bool`, and `def resolve_apply_target(job: Job) -> ApplyTarget`.
  - The host is taken from `urlparse(job.url).hostname`.
  - A host ending in `linkedin.com`, `indeed.com` or `glassdoor.com` gives that platform with `requires_session=True`.
  - Anything else gives `platform="career_site"` with `requires_session=False`.
  - `allowed_domains` always includes the job host plus `ATS_DOMAINS`, each in the form `https://*.<d>` and `https://<d>`.
  - `ATS_DOMAINS = ("greenhouse.io", "lever.co", "myworkdayjobs.com", "workday.com", "ashbyhq.com", "smartrecruiters.com", "icims.com", "jobvite.com", "bamboohr.com", "workable.com")`.

- [ ] **Step 1: Failing tests.**
  - The table tests for `resolve_apply_target`: LinkedIn, `boards.greenhouse.io`, `acme.wd5.myworkdayjobs.com`, and a plain `careers.acme.com`.
  - `test_career_site_job_needs_no_session`: monkeypatch `build_apply_agent` to a fake whose `run` returns a history stub; there is no `ApplyPrerequisiteError`, and the fake received `available_file_paths` containing the résumé path.
  - `test_board_job_without_session_fails` raises `ApplyPrerequisiteError`.
- [ ] **Step 2:** Confirm they fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Lane tests plus the full suite are green.
- [ ] **Step 5: Commit.**

---

### Task 10: Human-help tool (CAPTCHA/2FA), session expiry, and browser-use pin (Lane R, after Task 9)

**Files:**
- Create: `backend/app/core/automation/runtime/tools.py`.
- Modify: `backend/app/core/automation/runtime/apply.py`.
  - Change `_GUARDRAILS` to: "If you hit a CAPTCHA, a 2FA prompt, or a login wall, call `request_human_help` with what you need; if it returns an error, stop and report that human intervention is required."
  - Pass `tools=build_apply_tools(redis, app.user_id, app.id)`.
  - Raise `ApplyPrerequisiteError("Saved {platform} session expired, re-import it")` when the stored session's `expires_at` is in the past. Read `expires_at` wherever `CredentialStore`/`PlatformSession` keeps it.
- Modify: `backend/pyproject.toml`. Change `browser-use>=0.1.40` to `browser-use==0.11.5`.
- Test: `backend/tests/unit/test_apply_tools.py`.

**Interfaces:**
- Consumes: `core.automation.intervention.needs_intervention_event(application_id, kind, prompt)`, `request_intervention(redis, application_id, ...)` (read its signature), and `api.websocket.bus.publish_progress(redis, user_id, event)`.
- Produces: `def build_apply_tools(redis: Any | None, user_id: str, application_id: str) -> Any`, which returns a browser-use 0.11.5 `Tools` with one action, `request_human_help(kind: str, prompt: str)`.
  - It publishes the intervention event, awaits the user's response (timeout `get_settings().browser.intervention_timeout_s`; add the setting with default 300 if it's missing), and returns `ActionResult(extracted_content=response)`.
  - On timeout, or when `redis` is None, it returns `ActionResult(error="No human response")`.
  - Before writing it, verify the `Tools`/`ActionResult` registration API in the installed package source (`python -c "import browser_use, inspect; ..."`).

- [ ] **Step 1: Failing tests.**
  - `test_help_tool_publishes_and_returns_response`: fakeredis; resolve with `resolve_intervention` from a concurrent task.
  - `test_help_tool_timeout_returns_error`.
  - `test_help_tool_without_redis_returns_error`.
  - `test_expired_session_is_prerequisite_error`.
- [ ] **Step 2:** Confirm they fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Lane tests plus the full suite are green.
- [ ] **Step 5: Commit.**

---

### Task 11: Frontend quick fixes (AGY, Lane F)

**Files:**
- `frontend/src/lib/status.ts` and `frontend/src/types/application.ts`: add `'simulated'` (label "Simulated", a muted/neutral tone token).
- New `frontend/src/lib/queryClient.ts`: export the singleton `queryClient`, which `main.tsx` imports.
- `components/layout/Sidebar.tsx` `signOut`, plus any refresh-failure logout path in `services/api.ts`: call `queryClient.clear()`.
- `pages/JobSearchPage.tsx` `onApply`: send `{ job_id }` only.
- `services/jobService.ts`: `analyzeJob(jobId: string, resumeId?: string)` sends `params: { resume_id }` when given.
- `JobSearchPage`/`JobDrawer`: pass the newest base résumé id from `useResumes`.
- Show `warnings` from the search response as an `info` toast.

- [ ] Write failing Vitest tests:
  - `statusMeta('simulated').label === 'Simulated'`.
  - After sign-out, `queryClient.getQueryCache().getAll().length === 0`.
  - The create request body has no `apply_mode`.
  - The analyze request carries `resume_id` (MSW asserts on it).
  - A warnings toast is shown.
- [ ] Implement. `npx vitest run`, `tsc` and `lint` are green.

---

### Task 12: Frontend status actions and Connected Platforms card (Lane F, after Task 11)

**Files:**
- `frontend/src/services/applicationService.ts`: `retryApplication(id)` (POST `/applications/{id}/retry`) and `updateStatus(id, status, notes?)` (PUT `/applications/{id}/status`), each with a hook in `hooks/useApplications.ts`.
- `pages/AppDetailPage.tsx`:
  - "Re-run" calls `retryApplication`.
  - Add a "Move to…" control that lists only the allowed next statuses. Mirror `ALLOWED_TRANSITIONS` from Task 4 in `lib/status.ts` as `nextStatuses(status)`.
- New `services/platformSessionService.ts` and `hooks/usePlatformSessions.ts`, plus a "Connected platforms" card in `pages/SettingsPage.tsx`:
  - List the sessions (GET `/platform-sessions`).
  - Import a session by pasting or uploading Playwright `storage_state.json` with a platform select (POST `/platform-sessions`). Validate that the JSON has `cookies`.
  - Disconnect (DELETE `/platform-sessions/{platform}`).
  - Read the exact request/response shapes from `backend/app/api/v1/platform_sessions.py` and `backend/app/schemas`.

- [ ] Write failing Vitest tests:
  - `nextStatuses` table.
  - Re-run calls retry.
  - Move to "Interview" sends a PUT.
  - The card lists sessions, imports valid JSON, rejects JSON without `cookies` inline, and disconnects.
- [ ] Implement. All frontend gates are green.

---

### Task 13: Verified docs (AGY, after all lanes)

- Replace `MASTER_AUDIT_AND_COMPILATION_REPORT.md` with a verified version, using the final state after this plan:
  - Remove the false items (WSS-01, AUT-03, AUT-04, DSC-02).
  - Correct the gate table with real counts.
  - List what this plan fixed and what remains (the real-browser spike, deploy, CI apt fix).
- Correct the "Shipped" list in `README.md`:
  - Intervention is now tool-wired but untested live.
  - Remove the BYO-key endpoints, which don't exist.
  - The env var is `VITE_API_BASE_URL`.
- Add BUG-013 onward to `docs/BUG_LOG.md` for each fix in Tasks 1–12.

---

## Follow-up batch (2026-11-23, after verification of Tasks 0–13)

Same Global Constraints apply. These come from the review and integration findings. Each was confirmed against the code.

### Task 14: Search honours the selection, Exa first, and board search is bounded (Lane S)

**Files:**
- `backend/app/services/job_search.py`, function `search_jobs`.
- `backend/app/schemas/job.py`: change `JobSearchRequest.platforms` to default to `["exa"]`.
- `backend/app/config/settings.py`: add `BrowserSettings.search_timeout_s: int = 90`, and nothing else.
- `frontend/src/pages/JobSearchPage.tsx`: the default selection becomes `new Set(['exa'])`, and each board chip gets `title="Slower: drives a real browser"`.
- Tests: `backend/tests/integration/test_job_search_selection.py`, plus extend `frontend/src/__tests__/pages/JobSearchPage.test.tsx`.

**Behaviour:**
- Exa runs only when `"exa"` is in `request.platforms`.
- Remove the `or platform_registry.list_platforms()` fallback, so an empty list searches nothing. That case returns early with `warnings=["No platforms selected"]`.
- An unknown name gives the warning `"<name>: unknown platform"`.
- Board platforms run **concurrently** (`asyncio.gather`), each wrapped in `asyncio.wait_for(..., timeout=settings.browser.search_timeout_s)`. A timeout gives the warning `"<name>: timed out after <n>s"`.
- DB registration of listings stays sequential, after the gather.

**Tests:**
- `test_exa_not_run_when_not_selected`
- `test_empty_platforms_searches_nothing_with_warning`
- `test_unknown_platform_warns`
- `test_boards_run_concurrently`: two fake platforms that each sleep 0.3s; the total is < 0.5s.
- `test_board_timeout_becomes_warning`: monkeypatch `search_timeout_s=0.05`.
- Replace the tautological `test_search_without_failures_has_empty_warnings` with one that runs a succeeding fake platform.
- Frontend: the default search request body has `platforms: ['exa']`.

### Task 15: Human-help tool never handles passwords, and regional board domains are recognised (Lane R)

**Files:**
- `backend/app/core/automation/runtime/tools.py`.
- `backend/app/core/automation/runtime/apply.py`: update `_GUARDRAILS`.
- `backend/app/core/automation/runtime/targets.py`.
- Tests: extend `test_apply_tools.py` and `test_apply_targets.py`.

**Behaviour:**
- `request_human_help` accepts `kind` in `{"captcha", "2fa", "verification"}` only.
- `kind == "login"`, any other kind, or a prompt that mentions a password returns `ActionResult(error="Login walls can't be solved here; stop and report that the saved session must be re-imported.")` **without publishing**.
- The tool description and `_GUARDRAILS` both say never to request a password.
- Board detection matches the platform label followed by a short public suffix: regex `(^|\.)(linkedin|indeed|glassdoor)\.[a-z.]{2,6}$` (e.g. `www.glassdoor.co.uk`, `glassdoor.com.au`). `allowed_domains` uses the matched registrable domain (`*.glassdoor.co.uk`).

**Tests:**
- `test_login_kind_refused_without_publish`
- `test_password_prompt_refused`
- `test_captcha_still_published`
- `test_glassdoor_regional_is_board[co.uk|ca|de|com.au]`
- `test_lookalike_host_is_not_board` (`glassdoor.example.com` resolves to `career_site`).

### Task 16: Correctness of session expiry, approve and settings (Lane K)

**Files:**
- `backend/app/services/platform_session.py`, function `import_session`.
- `backend/app/services/application.py`, function `approve_application`.
- `backend/app/api/v1/applications.py`, approve route.
- `backend/app/services/dispatch.py`, function `bulk_approve`.
- `backend/app/schemas/settings.py`.
- Tests: `backend/tests/unit/test_session_expiry_derivation.py`, `backend/tests/integration/test_approve_conflicts.py`, `backend/tests/integration/test_settings_validation.py`.

**Behaviour:**
- When `expires_at` is None, `import_session` derives it:
  - For linkedin, use cookie `li_at`'s `expires` when present.
  - Otherwise use the max `expires` over cookies with `expires > 0`, converted to UTC.
  - If there are none, keep it None.
- `approve_application` raises `app.core.exceptions.IntegrityError` (HTTP 409) instead of `ValueError` for a non-approvable status.
- The approve route and `bulk_approve` call `dispatch.forget_finished_apply(pool, app.id)` before `enqueue_apply`.
- `SettingsUpdate.apply_mode: ApplyMode | None` (from `app.models.enums`) and `SettingsResponse.apply_mode: str` stay compatible, so an invalid value gives 422.

**Tests:**
- `test_expiry_from_li_at`
- `test_expiry_max_persistent_cookie`
- `test_session_cookies_only_keeps_none`
- `test_approve_applied_returns_409`
- `test_approve_forgets_finished_result`
- `test_bulk_approve_forgets_finished_results`
- `test_invalid_apply_mode_is_422`

### Task 17: Env and docs truth (AGY, Lane D)

**Files:** `.env.example`, `.env.prod.example`, `deploy/RUNBOOK.md`, `docs/SETUP_AND_BREADCRUMBS.md`. Do NOT open `.env`, `.env.prod` or `deploy/CREDENTIALS.md`.

- Add `BROWSER__INTERVENTION_TIMEOUT_S=300` and `BROWSER__SEARCH_TIMEOUT_S=90`, with one-line comments.
- Replace `MIN_ATS_SCORE` with a comment saying the ATS threshold is now per-user (Settings → `min_ats_score`).
- Replace `VITE_API_URL` everywhere with `VITE_API_BASE_URL` (it must include `/api/v1`, e.g. `https://api.example.com/api/v1`) plus `VITE_WS_URL` (e.g. `wss://api.example.com/ws`).
- Note that `job_timeout` is 30 min and that the reaper fails APPLYING after 45 min.
