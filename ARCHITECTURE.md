# AutoApply AI — System Architecture v2.0

Last reviewed: 2026-12-10

AutoApply AI is a full-stack, multi-tenant platform for the job search lifecycle: Exa-based job discovery, ATS compatibility scoring, LLM tailoring of resumes and cover letters, an application pipeline with a manual apply flow, and a self-evolving evaluation harness. A `browser-use` 1.0.11 live-apply engine with A2 process isolation is built (authoritative reference: [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md)) and wired to a dedicated browser worker queue (`arq:browser`), but live apply remains **off in v1** (`BROWSER__LIVE_APPLY=false`) until the A2+G isolation deployment gate passes. Board search and platform-session import are also disabled server-side (`FEATURES__BOARD_SEARCH`, `FEATURES__SESSION_IMPORT`). The v1 product is an invite-only (`REGISTRATION_MODE=invite`) AI job-search copilot whose deployment target is AWS (CDK app in `infra/`, section 9).

---

## Table of Contents
1. [High-Level Architecture](#1-high-level-architecture)
2. [Project Layout](#2-project-layout)
3. [Backend Architecture](#3-backend-architecture)
   - [3.1 Layered Design](#31-layered-design)
   - [3.2 Multi-Tenant Data Isolation (Fail-Closed)](#32-multi-tenant-data-isolation-fail-closed)
   - [3.3 Security, Auth & Envelope Encryption](#33-security-auth--envelope-encryption)
   - [3.4 Asynchronous Concurrency Model & Persistence Architecture](#34-asynchronous-concurrency-model--persistence-architecture)
4. [Frontend Architecture](#4-frontend-architecture)
   - [4.1 Design-Token UI & Token Architecture](#41-design-token-ui--token-architecture)
   - [4.2 State Management & Client Pipeline](#42-state-management--client-pipeline)
   - [4.3 Real-Time Event System (WebSocket)](#43-real-time-event-system-websocket)
5. [Core Engine Modules](#5-core-engine-modules)
   - [5.1 Multi-Factor ATS Scoring Engine](#51-multi-factor-ats-scoring-engine)
   - [5.2 Document Generation & Parsing Engine](#52-document-generation--parsing-engine)
   - [5.3 LLM Client Layer (AWS Bedrock & BYO Keys)](#53-llm-client-layer-aws-bedrock--byo-keys)
   - [5.4 Live-Apply Engine & Process Isolation](#54-live-apply-engine--process-isolation)
   - [5.5 Self-Evolving Evaluation Harness & ATS Recipe Library](#55-self-evolving-evaluation-harness--ats-recipe-library)
   - [5.6 Offline Browser Test Bed & Live Evaluation](#56-offline-browser-test-bed--live-evaluation)
6. [Data Flow & Lifecycle Sequences](#6-data-flow--lifecycle-sequences)
   - [6.1 Job Discovery & Scoring Flow](#61-job-discovery--scoring-flow)
   - [6.2 Application Submission Modes (`autonomous`, `review`, `batch`)](#62-application-submission-modes-autonomous-review-batch)
   - [6.3 Human-in-the-Loop Intervention Rendezvous](#63-human-in-the-loop-intervention-rendezvous)
7. [API Surface & Endpoint Contracts](#7-api-surface--endpoint-contracts)
8. [Data Models & Schemas](#8-data-models--schemas)
9. [Infrastructure & Deployment](#9-infrastructure--deployment)
   - [9.1 AWS Topology (v1 deployment)](#91-aws-topology-v1-deployment)
   - [9.2 Legacy Portable Topology](#92-legacy-portable-topology)
   - [9.3 Public-Launch Flows](#93-public-launch-flows)
10. [Observability & Monitoring](#10-observability--monitoring)
11. [Current Capabilities & Open Work](#11-current-capabilities--open-work)

---

## 1. High-Level Architecture

```mermaid
flowchart TB
    subgraph FE["Frontend (React 18 + Vite + TypeScript)"]
        UI["Pages & Components (custom CSS design tokens)"]
        State["Zustand (useAuthStore, useAppStore, useUiStore) + TanStack Query"]
    end

    subgraph API["FastAPI Backend (/api/v1, /ws)"]
        MW["Security Headers, Body Limits, Trusted Proxy, Rate Limiters, JWT Guard"]
        Routes["Routers: /auth, /meta, /jobs, /applications, /resumes, /analytics, /settings, /platform-sessions, /account, /admin, /files (signed)"]
        Services["Service Layer (job_search, application, dispatch, resume, cover_letter, analytics, site_accounts, account, reaper, retention)"]
        Core["Core Engines (ATS Scorer, Sandboxed Parser & WeasyPrint/DOCX, LiteLLM + Bedrock/Mantle, Harness)"]
        WS["WebSocket ConnectionManager + Per-User Redis Subscriber"]
    end

    subgraph Redis["Redis / ElastiCache Valkey"]
        QGen["General Queue (arq:queue)"]
        QBrowser["Browser Queue (arq:browser)"]
        PubSub["Pub/Sub (ws:user:{id}) & Interventions (intervene:pending/answer)"]
        Locks["Rate Limits, Lockout, Exa Quota, Pacing Slots (apply:slots / apply:host)"]
    end

    subgraph Workers["Arq Workers"]
        WGen["General Worker (WorkerSettings): review_application_run, search_boards, crons"]
        WBrowser["Browser Worker (BrowserWorkerSettings): apply_to_job"]
        Child["A2 Isolated Child Process (runtime/child.py): browser-use 1.0.11 + Chromium + EngineCdp"]
    end

    subgraph Data["Data & External Services"]
        DB["PostgreSQL 16 / SQLite (20 tables, Alembic 0013, fail-closed TenantMixin)"]
        Creds["CredentialStore (Fernet / AWS KMS envelope encryption)"]
        Store["StorageService (Local / S3 / R2, tenant-prefixed keys)"]
        Bedrock["AWS Bedrock / Mantle / BYO LLMs & Exa AI"]
    end

    UI <-->|"REST (Axios + refresh cookie)"| MW
    UI <-->|"WebSocket (?ticket=...)"| WS
    MW --> Routes --> Services --> Core
    Services --> DB
    Services --> Creds
    Services --> Store
    Core --> Bedrock
    Services --> QGen
    Services --> QBrowser
    Services --> Locks
    QGen --> WGen
    QBrowser --> WBrowser
    WBrowser -->|"NDJSON over private fds"| Child
    Child -->|"Scoped STS Bedrock session"| Bedrock
    WGen --> DB
    WBrowser --> DB
    WBrowser --> Store
    WGen --> PubSub
    WBrowser --> PubSub
    PubSub --> WS
```

---

## 2. Project Layout

```
AutoApply-AI-Agentic-Browser-Automation-for-Job-Search/
├── backend/
│   ├── app/
│   │   ├── main.py                     # FastAPI factory, lifespan, security headers, probes, /metrics
│   │   ├── config/
│   │   │   ├── settings.py             # Pydantic BaseSettings, nested env configs, production_problems()
│   │   │   ├── production.py           # Fail-fast production boot validator and secrets check
│   │   │   └── constants.py            # Platform names, ATS weights, templates, pagination limits
│   │   ├── api/
│   │   │   ├── deps.py                 # Dependency injection: get_tenant_db, get_current_user, require_superuser
│   │   │   ├── v1/
│   │   │   │   ├── router.py           # v1 route aggregator with auth/superuser guards + /files signed route
│   │   │   │   ├── auth.py             # Register, login, verify-email, refresh, password reset/change, accept-terms, ws-ticket, account delete
│   │   │   │   ├── account.py          # GDPR data export (streamed zip)
│   │   │   │   ├── meta.py             # /meta/features (feature flags, captcha site key, terms version)
│   │   │   │   ├── jobs.py             # Search, manual add, search status, list, detail, match analysis, delete
│   │   │   │   ├── applications.py     # CRUD, batch, approve/bulk-approve, retry, cover letter, pending/resolve interventions, run evidence, notes, signed local screenshots
│   │   │   │   ├── resumes.py          # Upload, list, detail, delete, generate, score, optimize, download, profile extract
│   │   │   │   ├── analytics.py        # Dashboard stats, funnel, ATS distribution, LLM usage/budget, timeline
│   │   │   │   ├── settings.py         # User settings, LLM providers, application-answers, EEO (encrypted), site-accounts, admin live-apply toggle
│   │   │   │   ├── platform_sessions.py# Encrypted browser session import/list/disconnect (gated off in v1)
│   │   │   │   └── admin.py            # Superuser system issues and harness trajectories/verdicts/diagnoses/skills review
│   │   │   └── websocket/
│   │   │       ├── endpoint.py         # Single-use ticket-authenticated /ws route handler
│   │   │       ├── events.py           # ConnectionManager tracking active sockets
│   │   │       ├── bus.py              # Redis pub/sub publisher for cross-process events
│   │   │       └── subscriber.py       # Per-user Redis pub/sub listener task
│   │   ├── core/
│   │   │   ├── exceptions.py           # Domain exception taxonomy (AutoApplyError hierarchy)
│   │   │   ├── security.py             # Argon2id password hashing, PyJWT, token generation
│   │   │   ├── ratelimit.py            # Redis fixed-window rate limiter (fail-open in dev, fail-closed in production)
│   │   │   ├── db_resilience.py        # Error mapping and retry decorators
│   │   │   ├── captcha.py              # Cloudflare Turnstile server-side verification
│   │   │   ├── doc_extract.py          # Hostile-input-safe PDF/DOCX text extraction (child-process entry)
│   │   │   ├── middleware/             # Request body limit, trusted client-IP/proto headers
│   │   │   ├── ats/                    # Multi-factor ATS scoring engine (scorer, keyword/experience/skill/optimizer/nlp)
│   │   │   ├── documents/              # Parser facade, sandbox.py (process-isolated parsing), generator, pdf/docx renderers
│   │   │   ├── llm/                    # LiteLLM client, factory, mantle, budget.py, pricing.py, usage_tracker.py, prompts/
│   │   │   ├── automation/             # Browser automation & live-apply engine
│   │   │   │   ├── accounts.py         # ATS site-account policy over services/site_accounts
│   │   │   │   ├── agent.py            # browser-use 1.x wrapper for board search/scraping (off in v1; unused by live apply)
│   │   │   │   ├── answers.py          # Reusable answer sheet & domain-scoped applicant-PII placeholders (paired with engine tenant pins)
│   │   │   │   ├── gate.py             # Server-side kill switches (FEATURES__BOARD_SEARCH, FEATURES__SESSION_IMPORT)
│   │   │   │   ├── guardrails.py       # System prompt extensions and sanitized task builder
│   │   │   │   ├── intervention.py     # Redis rendezvous (intervene:pending:{user_id}, intervene:answer:{request_id})
│   │   │   │   ├── posting_state.py    # Shared closed-posting regex matcher (preflight + detector)
│   │   │   │   ├── preflight.py        # Zero-LLM URL check (SSRF, redirects, closed-posting detection)
│   │   │   │   ├── text_sanitize.py    # Text hygiene helpers
│   │   │   │   ├── platforms/          # Legacy board drivers (LinkedIn, Indeed, Glassdoor; gated off in v1)
│   │   │   │   └── runtime/            # browser-use 1.0.11 live-apply engine & A2 process isolation
│   │   │   │       ├── apply.py        # DB-aware run_apply wrapper, preflight, outcome mapping, _reconcile, artifacts
│   │   │   │       ├── contract.py     # Pure ApplyRequest/ApplyOutcome/EngineIO contract (no DB/browser_use imports)
│   │   │   │       ├── engine.py       # run_engine: Chrome launch, EngineCdp, browser-use Agent, evidence, cleanup
│   │   │   │       ├── cdp.py          # EngineCdp: second CDP connection (egress, SubmitGuard, watcher, CAPTCHA, freeze)
│   │   │   │       ├── chrome.py       # Chrome discovery, launch args, test-bed resolver rules, process-tree kill
│   │   │   │       ├── evidence.py     # ConfirmationDetector, SubmissionWatcher, SubmitGuard, HumanState, decide_outcome
│   │   │   │       ├── egress.py       # Link-local/metadata/private block patterns & test-bed allowlist
│   │   │   │       ├── captcha_guard.py# CAPTCHA touch detection, interstitial classifier, bed answer-endpoint blocks
│   │   │   │       ├── tools.py        # Blocking agent tools (human help, questions, submit approval, site account)
│   │   │   │       ├── targets.py      # ATS family/target resolution, board refusal, allowed_domains
│   │   │   │       ├── worker_io.py    # WorkerIO: WebSocket progress, durable submit marker, Redis interventions
│   │   │   │       ├── budget_guard.py # Per-run USD spend cap wrapper + ledger.py + usage.py + factory.py
│   │   │   │       ├── observe.py      # Step logging and trajectory extraction + errors.py + result.py + textguard.py
│   │   │   │       ├── isolation.py    # A2 parent: IsolatedEngine, SlotPool, isolation_preflight, janitor
│   │   │   │       ├── child.py        # A2 child entrypoint (python -I -B -X utf8 -m ...runtime.child)
│   │   │   │       ├── protocol.py     # Untrusted NDJSON wire framing, Pydantic schemas, ChildStateMachine, signal shapes
│   │   │   │       ├── child_env.py    # Minimal allowlist child environment + assert_env_safe
│   │   │   │       ├── child_hardening.py # Private protocol fds, prctl/rlimit/uid checks (Linux)
│   │   │   │       ├── credentials.py  # CredentialBroker: scoped STS AssumeRole session in init frame only
│   │   │   │       ├── rundir.py       # Per-run directory layout, input staging, verified artifact copy-out
│   │   │   │       └── proctree.py     # Multi-layer process-tree termination (WindowsJob, SIGSTOP/SIGKILL, UID/marker sweep)
│   │   │   ├── harness/                # Self-evolving evaluation harness & ATS recipe library
│   │   │   │   ├── evidence_verdict.py # Engine-evidence verdict & status downgrade rules
│   │   │   │   ├── judge.py            # LLM-as-judge tie-breaker
│   │   │   │   ├── diagnose.py         # Rule-based failure classification (23 FailureClass categories)
│   │   │   │   ├── review.py           # Post-run review orchestration
│   │   │   │   ├── distil.py           # Clean-run site-knowledge distillation + distil_block_reason
│   │   │   │   ├── redact.py           # Fail-closed PII denylist & redaction gate
│   │   │   │   ├── skills.py           # Per-user domain skill registry (CANDIDATE -> ACTIVE -> RETIRED)
│   │   │   │   ├── recipes.py          # Curated ATS recipe loader (MAX_LIBRARY_CHARS = 9000)
│   │   │   │   ├── library/            # Reviewed ATS recipes (ashby, generic, greenhouse, icims, lever, smartrecruiters, workday)
│   │   │   │   ├── anomaly.py          # Rolling-window anomaly detector -> SystemIssue
│   │   │   │   ├── classify.py         # Signal classification helpers
│   │   │   │   ├── metrics.py          # Harness Prometheus counters
│   │   │   │   └── record.py           # Trajectory, verdict, and diagnosis persistence
│   │   │   ├── secrets/                # Envelope encryption (credential_store.py, local.py, kms.py)
│   │   │   └── storage/                # Per-tenant file storage (service.py, local.py, s3.py, keys.py)
│   │   ├── services/                   # Orchestration services (job_search, job_manual, job_persist, application, dispatch, resume, cover_letter, analytics, site_accounts, platform_session, user_prefs, account, account_profile, data_export, email_verification, password_reset, login_lockout, invites, exa_quota, reaper, retention, mailer, session_epoch, queue, queue_backend)
│   │   ├── models/                     # SQLAlchemy 2.0 ORM models (20 tables)
│   │   ├── schemas/                    # Pydantic v2 validation contracts
│   │   ├── db/                         # Async engine, tenant hooks, Redis & Arq pools, migrations/versions/ (0001-0013)
│   │   ├── workers/                    # Arq workers: tasks.py (WorkerSettings, BrowserWorkerSettings), review.py, search.py
│   │   └── observability/              # logging.py, metrics.py, sentry.py, tracing.py, redaction.py, browser_env.py
│   ├── scripts/                        # eval_browser.py (live bed eval), migrate.py, dbbootstrap.py, create_invites.py, rotate_secrets.py, harness_replay.py, spike_apply.py
│   ├── tests/                          # Unit, integration, browser Tier-1 tests, and browser_bed/ (offline synthetic ATS test bed)
│   ├── alembic.ini                     # Migration configuration
│   └── pyproject.toml                  # Backend dependencies and tool configurations
├── infra/                              # AWS CDK app (TypeScript): lib/ stacks, test/ (jest), scripts/ (manual deploy)
├── frontend/
│   ├── src/
│   │   ├── App.tsx                     # Route definitions with auth guards
│   │   ├── main.tsx                    # React root with QueryClient & AuthProvider
│   │   ├── styles/theme.css            # Custom CSS design tokens (no external component library)
│   │   ├── components/                 # auth/, layout/, jobs/, applications/, resumes/, settings/, common/, ui/
│   │   ├── pages/                      # 17 route-level pages
│   │   ├── hooks/                      # Custom React hooks (server state & WebSockets)
│   │   ├── services/                   # Axios client with single-flight refresh
│   │   ├── store/                      # Zustand stores (useAuthStore, useAppStore, useUiStore)
│   │   └── types/                      # TypeScript domain definitions
│   └── package.json                    # Frontend dependencies
├── templates/                          # Resume (modern, classic, creative, executive, minimal) & cover letter (standard, technical, creative) HTML/CSS templates
├── docker/                             # Dockerfile (AWS image: API/worker/migrate/dbbootstrap; no browser), entrypoint.sh (5 modes); Dockerfile.backend/.frontend (local compose), legacy Dockerfile.api/.worker (docker-compose.prod.yml)
├── deploy/                             # bootstrap.sh (legacy portable-VPS helper)
└── docs/                               # BROWSER_AUTOMATION.md, DEPLOY_AWS.md, ENV_REFERENCE.md, superpowers/
```

---

## 3. Backend Architecture

### 3.1 Layered Design
The backend follows layered domain boundaries:
- **API Boundary (`app/api/v1/`):** Validates inbound HTTP/WS payloads with Pydantic v2, enforces authentication and rate limits, translates domain exceptions into standard HTTP error structures, and returns typed responses.
- **Service Layer (`app/services/`):** Encapsulates business transactions, handles multi-table state transitions, enqueues background jobs, and coordinates cross-domain operations.
- **Core Domain Modules (`app/core/`):** Domain logic independent of HTTP contexts (ATS scoring, sandboxed document parsing and WeasyPrint/DOCX rendering, LLM clients, browser-use/CDP live-apply runtime and A2 isolation, harness review, encryption, storage).
- **Persistence & Infrastructure (`app/db/`, `app/models/`, `app/workers/`):** SQLAlchemy 2.0 async engine, Redis connection pools, Arq background workers (`WorkerSettings` and `BrowserWorkerSettings`), and S3-compatible or local object storage.

### 3.2 Multi-Tenant Data Isolation (Fail-Closed)
To enforce tenant boundaries and prevent IDOR bugs:
- **`TenantMixin`:** Abstract model base adding an indexed `user_id` foreign key referencing `users.id` with `ondelete="CASCADE"`.
- **Fail-Closed Ambient SQL Filter Hook (`app/db/tenant.py`):**
  - If `current_user_id.get()` is `None` (unscoped ambient context) and an ORM `SELECT`, `UPDATE`, or `DELETE` targets a `TenantMixin` entity, the hook raises `TenantScopeError(RuntimeError)` (mapped to HTTP 500).
  - For scoped user operations, `SELECT` queries automatically inject `WHERE user_id = :current_user_id` via `with_loader_criteria`. ORM `UPDATE` and `DELETE` statements are only guarded (they fail closed without a tenant context or bypass) and are never rewritten, so callers must add an explicit `user_id` predicate. `INSERT`s are not intercepted, and raw `text()` SQL is not filtered.
  - Explicit exemptions require `execution_options={"skip_tenant_filter": True}`, the `@contextmanager def tenant_bypass()` context manager, or an explicit user scope via `@contextmanager def tenant_as(user_id: str)`.
- **Tenant-Scoped Object Storage (`StorageService`):** Enforces that every file read, write, or deletion key begins with `users/{user_id}/`, raising `PermissionError` otherwise.

### 3.3 Security, Auth & Envelope Encryption
- **Password Protection:** Argon2id through `pwdlib.PasswordHash.recommended()`.
- **Session Tokens:**
  - Short-lived Access Tokens (15 minutes).
  - Long-lived (30-day) rotating Refresh Tokens: the raw token travels in an `httpOnly`, `SameSite=Strict` cookie scoped to `/api/v1/auth` (`Secure` in every environment except development), and the server stores only its SHA-256 hash.
  - **Token Reuse Detection:** Every refresh token belongs to a `family_id`. When rotated, the token is marked `used=True`. Presenting an already-used token revokes the entire `family_id`.
- **Envelope Encryption (`CredentialStore`):**
  - Encrypts per-user secrets across four kinds: `llm_key`, `platform_cookies`, `ats_account`, and `applicant_eeo` (using Fernet/MultiFernet via `core/secrets/local.py` or AWS KMS via `core/secrets/kms.py`).
  - Encryption context binds `user_id`, `kind`, and `provider` to the ciphertext (`SECRETS__REFUSE_LEGACY=true` rejects unbound legacy blobs after migration).
  - Supports zero-downtime key rotation via `rotate_all()`.

### 3.4 Asynchronous Concurrency Model & Persistence Architecture
- **Async Concurrency:** Async-first runtime on Python 3.11+ using `asyncio`. CPU-bound work (spaCy tokenization, WeasyPrint PDF compilation) is offloaded to worker threads via `asyncio.to_thread()`. Hostile-input parsing runs in a `spawn`-ed child process (`core/documents/sandbox.py`), and live browser applies run in an isolated child process (`core/automation/runtime/isolation.py`).
- **Dual Arq Worker Queues:**
  - `WorkerSettings` (`arq:queue`): runs `review_application_run`, `search_boards`, and scheduled crons (`monitor_system_health`, `purge_deleted_accounts`, `purge_retention`, `reap_stuck_applications`); it also still registers `apply_to_job`, but `enqueue_apply` sends every live run to the browser queue. `job_completion_wait = 100` s (below ECS Fargate's 120 s `stopTimeout`).
  - `BrowserWorkerSettings` (`BROWSER__QUEUE_NAME`, default `arq:browser`): runs only `apply_to_job` at `BROWSER__MAX_PARALLEL` concurrency so heavy Chromium runs cannot starve the general queue. `job_completion_wait = 80` s (`BROWSER_JOB_COMPLETION_WAIT_S`), `max_tries = 300` (`PACING_MAX_TRIES`) to accommodate pacing deferrals without burning transient retries (`MAX_TRIES = 3` in Redis counter `apply:transient:{app_id}`).
- **Naive-UTC Storage Convention:**
  - All database `DateTime` columns use the custom `UTCDateTime` TypeDecorator (`app/models/base.py`), storing naive UTC in both SQLite and PostgreSQL. API schemas serialize with `UTCDatetime` (`schemas/types.py`) emitting an explicit `Z` suffix.
  - PostgreSQL asyncpg connections set `server_settings={"timezone": "UTC"}`.
- **Hermetic PostgreSQL Test Recipe:**
  - Opt-in verification on live PostgreSQL uses `AUTOAPPLY_TEST_DATABASE_URL` (guarded to `localhost`/`127.0.0.1` and a database name containing `test`), `NullPool`, session-level `create_all`, and per-test `TRUNCATE ... RESTART IDENTITY CASCADE`. Migration tests use isolated databases via `TEST_POSTGRES_URL`.

---

## 4. Frontend Architecture

### 4.1 Design-Token UI & Token Architecture
The frontend does not use third-party UI component libraries (such as Material-UI or Tailwind CSS). It uses a custom design-token system in `frontend/src/styles/theme.css`:
- **CSS Variables:** Colors (`--bg`, `--surface`, `--accent`, `--border`), typography (`--font`, `--mono`), status colors (`--applied`, `--review`, `--interview`, `--offer`, `--failed`), and animations (`--ease`).

### 4.2 State Management & Client Pipeline
- **Server State (TanStack Query):** Manages remote API state, caching, background invalidation, and mutations.
- **UI State (Zustand):**
  - `useAuthStore`: Holds current user metadata, authentication status, and in-memory access token.
  - `useAppStore`: Controls global toast notifications, WebSocket connectivity indicators, and active human-in-the-loop intervention dialogs.
  - `useUiStore`: Manages theme (light/dark), density, sidebar collapsed state, and command palette visibility.
- **Single-Flight Refresh Guard (`services/api.ts`):** Intercepts `401 Unauthorized` responses on authenticated requests, deduplicates concurrent refresh calls into one promise, updates the auth store, and replays failed requests.

### 4.3 Real-Time Event System (WebSocket)
- **Handshake:** Authenticated via a single-use short-lived ticket from `GET /api/v1/auth/ws-ticket`, passed as `?ticket=...`. On connect, the server atomically claims the ticket's `jti` in Redis (`SET wsjti:{jti} NX`, TTL `AUTH__WS_TICKET_EXPIRE_SECONDS`); replays are refused. If Redis is unavailable, the guard rejects in production and fails open elsewhere.
- **Cross-Process Pub/Sub Bridge:**
  1. Background Arq workers publish `application_progress`, `intervention_required`, `intervention_resolved`, `job_search_progress`, and `job_search_complete` events to Redis channel `ws:user:{user_id}`.
  2. The API server's per-user WebSocket subscriber forwards events to the user's open WebSocket connections.
  3. On page reload or reconnect, the client recovers any open human-in-the-loop prompts via `GET /api/v1/applications/interventions/pending`.

---

## 5. Core Engine Modules

### 5.1 Multi-Factor ATS Scoring Engine
Located in `backend/app/core/ats/` (weights in `backend/app/config/constants.py`):
- **Scoring Breakdown:**
  $$\text{Composite Score} = 0.4 \times S + 0.3 \times E + 0.2 \times Ed + 0.1 \times K$$
  - **Skills ($S$):** Exact and fuzzy string matching (`SequenceMatcher`) across canonical alias maps (`SKILL_VARIATIONS`).
  - **Experience ($E$):** Regex-based required years extraction, seniority rank alignment (`entry` to `management`), and responsibility phrase matching.
  - **Education ($Ed$):** Degree hierarchy scoring (High School through PhD).
  - **Keywords ($K$):** TF-IDF weighted overlap (40%), document semantic similarity (30%), and industry-specific phrase matching (30%).
- **Score Scale:** Outputs a float in `[0.0, 1.0]`, normalized to `0 - 100` in the UI.

### 5.2 Document Generation & Parsing Engine
Located in `backend/app/core/documents/` and `backend/app/core/doc_extract.py`:
- **Parsing:** `DocumentParser` delegates PDF (`pypdf>=4.0.0`) and DOCX (`python-docx`) extraction to `sandbox.py`, which runs `doc_extract.py` in a `spawn`-ed child process with timeout, zip-bomb, page, character, memory, and concurrency caps (section 9.3).
- **Generation:** `DocumentGenerator` formats structured resume data (`TailoredResumeData`) against HTML/CSS templates and renders PDF (WeasyPrint) and DOCX (`python-docx`) in parallel. Cover letters are stored as single-key files with media types derived from their key suffix.
- **Storage:** Persisted by `core/storage/documents.py` under tenant keys `users/{user_id}/resumes/{id}.{ext}` and `users/{user_id}/cover_letters/{id}.{ext}` (`core/storage/keys.py`); uploaded originals go under `users/{user_id}/uploads/`.

### 5.3 LLM Client Layer (AWS Bedrock & BYO Keys)
Located in `backend/app/core/llm/`:
- **Provider Router (`client.py`, `factory.py`):** Built on LiteLLM for resume tailoring, cover letters, ATS optimization, job analysis, and harness judge/distillation.
- **Platform Provider:** AWS Bedrock (`bedrock/us.anthropic.claude-sonnet-4-6`) with fallback providers (`mantle/openai.gpt-oss-120b`, `bedrock/google.gemma-3-27b-it`; the AWS deployment sets `LLM__FALLBACK_PROVIDERS` to Bedrock Gemma only because IAM denies Mantle).
- **Bedrock Mantle (`mantle.py`):** OpenAI-compatible Bedrock endpoint using cached short-term IAM-derived bearer tokens (`aws-bedrock-token-generator`).
- **Live-Apply Model Path:** The `browser-use` 1.0.11 engine uses `pydantic-ai-slim[bedrock]==2.66.0` (`BedrockConverseModel` wrapped by `BudgetGuard` in `core/automation/runtime/factory.py`), separate from LiteLLM.
- **BYO Key Support:** Encrypted user keys (`CredentialStore`, `kind=llm_key`) are supported in the backend (`byo_llm_keys` is currently `false` in `/api/v1/meta/features`).
- **Structured Output:** Enforced via JSON schema prompts and Pydantic validation in `complete_with_structured_output()`.
- **Monthly Budget Enforcement (`core/llm/budget.py`):**
  - Default per-user cap: `LLM__USER_MONTHLY_BUDGET_USD` (default `$2.0`; `<= 0` disables).
  - Live-apply user cap: `LLM__LIVE_APPLY_USER_MONTHLY_BUDGET_USD` (default `$20.0`) for users with admin-set `user_settings.live_apply_enabled`.
  - Platform-wide cap: `LLM__PLATFORM_MONTHLY_BUDGET_USD` (default `$50.0`, fail-closed in production via `LLM__PLATFORM_BUDGET_FAIL_OPEN=false`).
  - Spend is aggregated over the UTC calendar month across `llm_usage`. Over-budget API calls raise `LLMBudgetExceededError` (HTTP 402 `LLM_BUDGET_EXCEEDED`). Background `apply_to_job` runs fail terminally (`FAILED`) without retry; `review_application_run` still runs non-LLM evidence verdict, diagnosis, downgrade, and skill scoring while skipping the LLM judge and distiller.
- **Dependency Version Caps (`backend/pyproject.toml`):**
  - `litellm>=1.80.17,<1.81`: `>=1.80.17` fixes a Python 3.11 shutdown hang; `<1.81` is required because `1.81+` returns `(0.0, 0.0)` for unmapped models instead of raising, which would bypass the fallback price table in `runtime/usage.py`.
  - `spacy>=3.7.0,<3.8`: spaCy 3.8 + `en_core_web_sm` 3.8 tags `"Easy Apply"` as `PERSON`, causing false-positive PII blocks during skill distillation.
  - `fastapi>=0.166.0,<0.167` and `starlette>=1.10.0,<2` (constraints pins `0.166.0` and `1.10.0`): keeps the FastAPI minor capped because `0.x` ships breaking changes in minor releases and `app/core/ratelimit.py` reads FastAPI's internal `effective_route_context` for prefixed route templates; paired with security/compatibility floors `python-multipart>=0.0.31` (`0.0.34`), `anyio>=4.14.2,<5` (`4.16.0`), `jinja2>=3.1.6` (`3.1.6`), and `sentry-sdk>=2.63.0,<3` (`2.78.0`).

### 5.4 Live-Apply Engine & Process Isolation
Authoritative reference: [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md). This section summarizes the architecture and boundaries without duplicating that document.

#### Posture, Queueing & Entitlements
- **v1 posture:** `BROWSER__LIVE_APPLY=false` everywhere. When disabled, `services/dispatch.py` stages all applications as `PENDING_REVIEW` (manual apply), and nothing is enqueued; a worker that still receives `apply_to_job` returns before doing anything (`apply.live_apply_off`), and the reaper parks stale `APPROVED`/`QUEUED` rows back to `PENDING_REVIEW`. The `SIMULATED` placeholder path in `workers/tasks.py` is not reached in normal operation. In `ENVIRONMENT=production`, `Settings.production_problems()` rejects `BROWSER__LIVE_APPLY=true` (until the A2+G gate is lifted), `BROWSER__SUBMIT_MODE=auto`, `BROWSER__ISOLATION!=process`, and any non-empty `BROWSER__TEST_BED_HOST_RULES`.
- **Target & user gating:** Live apply targets career-site ATSs only; job boards (LinkedIn, Indeed, Glassdoor) are refused by `runtime/targets.py` (`ensure_live_apply_allowed`) regardless of feature flags, and manual jobs (`platform='manual'`) are refused. Users require admin-set `user_settings.live_apply_enabled` (`PUT /api/v1/settings/admin/users/{user_id}/live-apply`).
- **Browser worker queue (`arq:browser`):** `services/dispatch.py` (`enqueue_apply`) routes `apply_to_job` to `BROWSER__QUEUE_NAME` (`arq:browser`), consumed by `BrowserWorkerSettings` (`backend/app/workers/tasks.py`). Before claiming a row, the worker enforces per-user concurrency (`BROWSER__PER_USER_CONCURRENCY=1`, Redis zset `apply:slots:{user_id}`) and per-host spacing (`BROWSER__PER_HOST_MIN_INTERVAL_S=600`, Redis key `apply:host:{user_id}:{host}`), deferring via Arq `Retry` without consuming transient failure attempts (`apply:transient:{app_id}`, `MAX_TRIES=3`). At startup (`_browser_on_startup`), `isolation=process` runs `isolation_preflight()` and cleans stale run directories with `janitor()`.

#### Runtime & A2 Child-Process Architecture

```mermaid
flowchart LR
    W["BrowserWorkerSettings (arq:browser, workers/tasks.py)"] --> A["runtime/apply.py: run_apply()"]
    A -->|"commit & close DB txn"| ISO["runtime/isolation.py: IsolatedEngine"]
    ISO -->|"NDJSON over private fds (protocol.py) + init creds (credentials.py)"| CH["runtime/child.py (child_env.py, child_hardening.py)"]
    CH --> ENG["runtime/engine.py: run_engine()"]
    ENG --> BU["browser-use 1.0.11 Agent + REPL (pydantic-ai Bedrock + BudgetGuard)"]
    ENG --> CDP["runtime/cdp.py: EngineCdp (second CDP WebSocket)"]
    BU --> CHR["Chromium (runtime/chrome.py)"]
    CDP <-->|"egress, SubmitGuard, watcher, CAPTCHA, evidence, freeze"| CHR
    ISO <-->|"WorkerIO (worker_io.py)"| WIO["Redis (interventions, ws:user:{id}) & durable submit marker"]
```

- **Pipeline wrapper (`runtime/apply.py`):** Runs entitlement, budget, and zero-LLM preflight checks (`preflight.py`, sharing closed-posting regexes in `posting_state.py` with `ConfirmationDetector`), loads reusable answers (`answers.py`), vaulted ATS site accounts (`accounts.py`), curated recipes and user skills, materializes PII-free upload files (`Resume.pdf`, `Cover_Letter.pdf`), builds an immutable `ApplyRequest` (`runtime/contract.py`), closes the DB transaction before running the engine, maps `ApplyOutcome` to `APPLIED` / `UNCONFIRMED` / `FAILED` (`decide()` + `_reconcile()`), persists artifacts/trajectory, and enqueues `review_application_run` on `arq:queue`.
- **Engine & Chromium (`runtime/engine.py`, `runtime/chrome.py`, `runtime/budget_guard.py`):** Launches engine-owned Chrome with `--remote-debugging-port=0`, wraps Bedrock in `BudgetGuard` (per-run caps: `$1.00` single-page, `$2.50` for `workday`, `icims`, `taleo`, `oracle`, `successfactors`; step caps: `60` default, `80–90` for wizard families; `run_timeout_s=1200`, `intervention_allowance_s=600`), runs `browser-use` 1.0.11 `Agent`, captures screenshots/evidence/history, and terminates the browser process tree on every exit path.
- **Engine-owned CDP safety layers (`runtime/cdp.py`, `evidence.py`, `egress.py`, `captcha_guard.py`, `tools.py`):** Security invariants are enforced over a second engine-owned CDP WebSocket (`EngineCdp`) independent of model-written REPL cells:
  - *Submit approval & tools (`tools.py`):* Five blocking tools (`request_human_help`, `ask_user_question`, `request_submit_approval`, `use_site_account`, `confirm_account_created`). Default `submit_mode=approve` checks every password field against the vaulted password sha256 (`password_fields_match`), requests user approval, arms `SubmitGuard` on approval, or calls `io.freeze()` first on rejection/timeout/dry-run.
  - *SubmitGuard & SubmissionWatcher (`evidence.py`):* `SubmitGuard` blocks repeat submissions after approval (`Fetch` interception on pages, non-vendor iframes, and shared workers), releases the key on 400/401/403/422 or pre-connect failures (requiring a new approval), and marks ambiguous or duplicate submits as `submitted_unconfirmed` (never `APPLIED`). `SubmissionWatcher` independently detects outgoing submit requests and triggers `WorkerIO.emit_submit_attempt` to persist a durable marker before the next step so crashes never auto-retry a possibly-submitted application. Measured residuals on the D3 oracle and strict xfails are tracked in [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md) sections 4.2 and 9.
  - *Egress (`egress.py`):* Blocks link-local/cloud metadata (`169.254.*`, IMDS, ECS credentials, `*.internal`, IPv4-mapped/NAT64/ULA IPv6) and private/loopback addresses across all targets via `Network.setBlockedURLs` + `Fetch` for documents. Test-bed runs add a session-less `Fetch.enable('*')` allowlist; the production per-ATS allowlist is pending.
  - *CAPTCHA guard (`captcha_guard.py`):* Policy forbids solving or touching CAPTCHAs. CDP hook touch detection (`captcha_touch`), interstitial classification (`classify_interstitial`), and test-bed answer-endpoint blocks halt runs as `needs_human(captcha)` / `CAPTCHA_WALL` (or `ANTIBOT_BLOCK` for DataDome).
  - *Applicant PII & credentials:* Applicant-PII scoping uses host-scoped placeholders paired with an engine-level CDP tenant pin (`runtime/tenant.py`, `runtime/cdp.py`) that blocks cross-tenant `Document` navigations and form posts on reviewed path-tenant ATS roots and refuses unverified or unpinnable shared hosts (see [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md) section 4.6). Generated ATS passwords are vaulted encrypted in `CredentialStore` (`kind=ats_account`, metadata in `site_accounts`) and never returned by tools or logged.
- **A2 Process Isolation (`isolation.py`, `child.py`, `protocol.py`, `child_env.py`, `child_hardening.py`, `rundir.py`, `proctree.py`, `credentials.py`):**
  - `IsolatedEngine` implements `contract.RunEngine` (`isolation=process`, required in production; `isolation=inprocess` is for tests, eval runner, and Windows dev only).
  - Spawns `python -I -B -X utf8 -m app.core.automation.runtime.child` from a clean allowlisted environment (`build_child_env`, verified by `assert_env_safe`).
  - `child_hardening.py` moves protocol pipes off stdin/stdout onto private non-inheritable fds (`stdin -> /dev/null`, `stdout -> stderr`) and on Linux enforces `PR_SET_PDEATHSIG`, `PR_SET_NO_NEW_PRIVS`, `PR_SET_DUMPABLE=0`, zero capabilities, core/process rlimits, and dedicated UID slots (`SlotPool`, `uid` level on Linux vs `same_user` in dev).
  - `protocol.py` treats all child NDJSON frames as untrusted: strict Pydantic schemas, per-frame and per-run byte/frame caps, `ChildStateMachine` state ordering, and `ENGINE_SIGNAL_SHAPES` validation.
  - `credentials.py` (`CredentialBroker`) issues STS `AssumeRole` credentials scoped by session policy to a single Bedrock inference profile at `uid` level and passes them only in the `init` frame (never argv, env, or logs).
  - `rundir.py` stages inputs into a per-run directory (`RunDir`) and copies artifacts out only after child exit with symlink/hardlink/size/magic-byte checks. `proctree.py` ensures teardown via Windows Job Objects (`WindowsJob`), `(pid, create_time)` tracking, POSIX `SIGSTOP`+`SIGKILL`, and UID/marker sweeps.
  - Production gate: `BrowserSettings.isolation_gate_problems()` requires Linux, `ISOLATION=process`, `ISOLATION_UID_BASE`/`ISOLATION_GID`, `ISOLATION_UID_SLOTS >= MAX_PARALLEL`, `BEDROCK_ROLE_ARN`, absolute `RUN_ROOT <= 60` bytes, and `RUN_TIMEOUT_S + INTERVENTION_ALLOWANCE_S + 300 <= 3600` s (STS role-chaining cap).
- **Disabled Legacy Board Drivers (`platforms/`, `agent.py`):** LinkedIn, Indeed, and Glassdoor plugins (`JobPlatform` ABC) and `BrowserAgent` are gated off server-side (`FEATURES__BOARD_SEARCH=false`, `FEATURES__SESSION_IMPORT=false`) and are not used by the live-apply engine.

### 5.5 Self-Evolving Evaluation Harness & ATS Recipe Library
Located in `backend/app/core/harness/`:
- **Evidence Verdict & Judge (`evidence_verdict.py`, `judge.py`):** Verdicts are driven primarily by engine evidence; the LLM judge breaks ties only and may downgrade `APPLIED` to `UNCONFIRMED`, never upgrade past missing proof.
- **Diagnosis (`diagnose.py`):** Rule-based classification into 23 `FailureClass` categories (`LOGIN_FAILED`, `SESSION_EXPIRED`, `CAPTCHA_WALL`, `TWOFA_REQUIRED`, `ANTIBOT_BLOCK`, `DOM_DRIFT`, `FIELD_MISSING`, `AGENT_OFFTRACK`, `LOOP`, `LLM_ERROR`, `TIMEOUT`, `RATE_LIMITED`, `MAX_STEPS`, `DOMAIN_BLOCKED`, `POSTING_CLOSED`, `ACCOUNT_REQUIRED`, `UPLOAD_FAILED`, `QUESTION_UNANSWERED`, `BUDGET_EXCEEDED`, `SUBMIT_UNCONFIRMED`, `SUBMIT_REJECTED`, `INFRA_ERROR`, `UNKNOWN`). Evaluates engine verdicts, interstitials, stop reasons, needs-human kinds, judge flags, and error strings only (never model or page text).
- **Curated ATS Recipe Library (`recipes.py`, `library/*.md`):** Checked-in, reviewed, PII-free recipes for `greenhouse`, `lever`, `workday`, `ashby`, `icims`, `smartrecruiters`, plus `generic` (appended to each family; `MAX_LIBRARY_CHARS = 9000`). Injected by `apply.py` via `build_selection_guidance` as a trusted `ATS_RECIPES` block ahead of per-user untrusted skills.
- **Per-User Distillation & Skills (`review.py`, `distil.py`, `redact.py`, `skills.py`):**
  - Distillation runs only on clean successes; `distil_block_reason` blocks runs exhibiting `prompt_injection`, `host_code_signals`, `duplicate_submit`, or `captcha`.
  - Surviving lessons pass a fail-closed PII gate (`redact.py`) and are stored per user (`DomainSkill` inherits `TenantMixin`, keyed by `ats:<family>` or `site:<registrable-domain>`) as `CANDIDATE` skills.
  - `CANDIDATE` skills promote to `ACTIVE` at score `+2` (`PROMOTE_THRESHOLD`) and auto-retire at `-3` (`RETIRE_THRESHOLD`). Runs inject up to 3 family skills, 2 site skills, and 1 candidate inside fenced `SKILL_HINTS` blocks (capped at 500 chars each; C0/C1 control characters and line/paragraph separators flattened to spaces, fence tokens neutralised); at most 10 active skills are kept per `(user, domain)`. Only outcomes a skill could influence (`SCORED_FAILURE_CLASSES`) adjust scores.
- **System Monitoring (`anomaly.py`):** Periodic cron (`monitor_system_health`) detects elevated failure rates or queue backlogs and logs `SystemIssue` rows.

### 5.6 Offline Browser Test Bed & Live Evaluation
- **Offline Test Bed (`backend/tests/browser_bed/`):** Single Starlette application serving 24 synthetic ATS scenarios (`scenarios/*.yaml`, routed by `Host` header over `*.test` domains) with an independent server-side request/submission ledger as the assertion oracle (assertions never trust agent claims). Drives $0 Tier-1 tests (`backend/tests/browser/`) using real Chromium + scripted pydantic-ai `FunctionModel`, and pairs with the 3000-flow seeded `SubmitGuard` D3 oracle (`backend/tests/unit/test_guard_d3_oracle.py`). Details: [backend/tests/browser_bed/README.md](backend/tests/browser_bed/README.md).
- **Live Evaluation Runner (`backend/scripts/eval_browser.py`):** Opt-in CLI (`AUTOAPPLY_LIVE_EVAL=1`) that executes bed scenarios directly through `runtime.engine.run_engine` (no DB, Redis, or Arq; pins app DB to in-memory SQLite) against real Bedrock with an in-process scripted human and evaluates gates G1–G10 against the bed ledger. Enforces a cumulative `$30` hard cap (`HARD_CAMPAIGN_USD`) in a persistent campaign ledger and restricts Python-side egress to the bed plus Bedrock/STS/SSO endpoints via an audit hook (`tests/live/worker_guard`). No real employer sites have been driven. Campaign history and caveats: [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md) sections 7–9.

---

## 6. Data Flow & Lifecycle Sequences

### 6.1 Job Discovery & Scoring Flow

```mermaid
sequenceDiagram
    participant UI as React UI
    participant API as FastAPI (/api/v1/jobs)
    participant Exa as Exa AI API
    participant Redis as Redis (arq:queue)
    participant Worker as WorkerSettings (search_boards)

    UI->>API: POST /api/v1/jobs/search
    API->>Exa: Synchronous semantic search (per-user daily quota)
    Exa-->>API: Exa job listings (persisted to jobs)
    alt FEATURES__BOARD_SEARCH=true (off in v1)
        API->>Redis: Check arq:queue:health-check, queue backlog & in-flight dedup key
        API->>Redis: Enqueue search_boards (inline fallback outside production only)
        API-->>UI: JobSearchResponse (Exa jobs + pending_boards + search_id)
        Worker->>Redis: Pop search_boards, scrape under Semaphore(max_parallel)
        Worker->>Redis: Publish job_search_progress / job_search_complete to ws:user:{id}
        Redis-->>UI: WebSocket events -> refresh jobs cache
    else v1 default (Exa-only)
        API-->>UI: JobSearchResponse (Exa jobs)
    end
    UI->>API: POST /api/v1/jobs/{id}/analyze
    API-->>UI: Multi-factor ATS score breakdown
```

### 6.2 Application Submission Modes (`autonomous`, `review`, `batch`)

```mermaid
flowchart TD
    Create["POST /api/v1/applications/"] --> LiveCheck{"BROWSER__LIVE_APPLY=true AND entitled AND career-site ATS?"}
    LiveCheck -->|"No (v1 default)"| Manual["Status: PENDING_REVIEW (manual apply flow)"]
    LiveCheck -->|"Yes"| Mode{"apply_mode"}
    Mode -->|"autonomous"| Queued["Status: QUEUED -> enqueue_apply() to arq:browser"]
    Mode -->|"review"| Stage1["Status: PENDING_REVIEW -> PUT /{id}/approve -> APPROVED"]
    Mode -->|"batch"| Stage2["Status: PENDING_REVIEW -> POST /bulk-approve -> APPROVED"]
    Stage1 --> Enq["enqueue_apply() to arq:browser"]
    Stage2 --> Enq
    Queued --> Worker
    Enq --> Worker["BrowserWorkerSettings picks up apply_to_job"]
    Worker --> Gate["Status guard + Pre-apply ATS threshold + User/Host pacing (apply:slots, apply:host)"]
    Gate --> Claim["Atomic compare-and-set: Status = APPLYING"]
    Claim --> Run["runtime/apply.py -> IsolatedEngine -> child.py -> run_engine (Chrome + EngineCdp)"]
    Run --> Map{"ApplyOutcome"}
    Map -->|"submitted_confirmed"| Applied["Status: APPLIED + confirmation_id + evidence"]
    Map -->|"submitted_unconfirmed"| Unconf["Status: UNCONFIRMED (active, never auto-retried)"]
    Map -->|"not_submitted / needs_human / error"| Failed["Status: FAILED + failure_class (transient crash w/o submit -> retry)"]
    Applied --> Review["Enqueue review_application_run on arq:queue (WorkerSettings)"]
    Unconf --> Review
    Failed --> Review
```

### 6.3 Human-in-the-Loop Intervention Rendezvous

```mermaid
sequenceDiagram
    participant Child as Isolated Child (runtime/tools.py)
    participant WIO as WorkerIO (BrowserWorkerSettings)
    participant Redis as Redis
    participant API as FastAPI + WebSocket
    participant UI as React UI (InterventionModal)

    Child->>WIO: intervention_request frame, relayed by IsolatedEngine (kind: captcha|2fa|verification|question|submit_approval|site_account + CDP screenshot/host)
    WIO->>Redis: HSET intervene:pending:{user_id} {request_id} -> JSON
    WIO->>Redis: PUBLISH ws:user:{user_id} intervention_required
    Redis-->>API: Forward over WebSocket
    API-->>UI: Display InterventionModal (reload recovery via GET /applications/interventions/pending)
    WIO->>Redis: BLPOP intervene:answer:{request_id} (bounded by intervention_timeout_s & allowance)
    UI->>API: POST /api/v1/applications/{id}/intervention (action: answer|approve|reject|dismiss)
    API->>Redis: HDEL intervene:pending:{user_id} {request_id} (claim, one answer wins), then RPUSH intervene:answer:{request_id}
    Redis-->>WIO: Unblock with InterventionAnswer
    WIO->>Redis: PUBLISH ws:user:{user_id} intervention_resolved
    WIO-->>Child: answer frame (approved -> tools.py arms SubmitGuard, rejected or timed out -> freeze)
```

---

## 7. API Surface & Endpoint Contracts

All routes are mounted under `/api/v1` except `/livez`, `/readyz`, `/health`, `/metrics`, and `/ws`. Slash redirects are disabled (`redirect_slashes=False`), so collection routes need the trailing slash shown below (for example `GET /api/v1/jobs/`; `GET /api/v1/jobs` returns 404):

| Method | Path | Auth Guard | Description |
|---|---|---|---|
| `POST` | `/api/v1/auth/register` | Rate-limited | Create account per `REGISTRATION_MODE` (invite code, terms + 18+ attestation, CAPTCHA when enabled); with verification on returns `201 {email_verification_required: true}` |
| `POST` | `/api/v1/auth/login` | Rate-limited | OAuth2 password login, returns access token + sets refresh cookie (`403 EMAIL_NOT_VERIFIED`, `429 ACCOUNT_TEMPORARILY_LOCKED`) |
| `POST` | `/api/v1/auth/verify-email` | Rate-limited | Redeem single-use verification token (`400 VERIFICATION_TOKEN_INVALID`) |
| `POST` | `/api/v1/auth/resend-verification` | Rate-limited | Always `202 {sent: true}` (enumeration-safe); CAPTCHA when enabled |
| `POST` | `/api/v1/auth/refresh` | Public (Cookie) | Rotate refresh token and issue new access token |
| `POST` | `/api/v1/auth/logout` | Public (Cookie) | Revoke refresh token family and clear cookie |
| `POST` | `/api/v1/auth/forgot-password` | Rate-limited | Send password reset email (enumeration-safe) |
| `POST` | `/api/v1/auth/reset-password` | Rate-limited | Redeem single-use token, reset password, revoke sessions |
| `GET` | `/api/v1/auth/me` | Bearer Token | Return current authenticated user |
| `PATCH` | `/api/v1/auth/me` | Bearer Token | Update display name |
| `POST` | `/api/v1/auth/change-password` | Bearer + Rate | Verify current password, store new hash, revoke refresh tokens, void reset links, stamp `session_epoch`, issue fresh session |
| `POST` | `/api/v1/auth/accept-terms` | Bearer Token | Record acceptance of the current `LEGAL__TERMS_VERSION` |
| `GET` | `/api/v1/auth/ws-ticket` | Bearer Token | Issue short-lived single-use WebSocket ticket (claimed atomically by `jti` in Redis) |
| `DELETE` | `/api/v1/auth/account` | Bearer Token | Soft-delete account (30-day grace period, then worker hard purge) |
| `GET` | `/api/v1/account/export` | Bearer + Rate (3/h) | Stream GDPR export zip (`data.json` + stored files) |
| `GET` | `/api/v1/meta/features` | Public | Feature flags (`registration_mode`, `live_apply`, `board_search`, `session_import`, `byo_llm_keys`), `captcha_site_key`, `email_verification_required`, `terms_version` |
| `POST` | `/api/v1/jobs/search` | Bearer + Rate | Exa semantic job search (plus enqueued board search when `FEATURES__BOARD_SEARCH=true`) |
| `POST` | `/api/v1/jobs/manual` | Bearer + Rate | Add a pasted job posting (`platform='manual'`; URL is never fetched) |
| `GET` | `/api/v1/jobs/search/{search_id}` | Bearer Token | Poll status and board progress of background search |
| `GET` | `/api/v1/jobs/` | Bearer Token | Paginated job listings for tenant |
| `GET` | `/api/v1/jobs/{id}` | Bearer Token | Retrieve single job detail |
| `POST` | `/api/v1/jobs/{id}/analyze` | Bearer Token | Multi-factor ATS match analysis against resume |
| `DELETE` | `/api/v1/jobs/{id}` | Bearer Token | Delete job listing and associated applications |
| `POST` | `/api/v1/applications/` | Bearer + Rate | Create application and dispatch by apply mode |
| `POST` | `/api/v1/applications/batch` | Bearer + Rate | Batch create applications |
| `GET` | `/api/v1/applications/` | Bearer Token | List applications with pagination and status filters |
| `POST` | `/api/v1/applications/bulk-approve` | Bearer Token | Approve and enqueue multiple staged applications (requires live apply enabled) |
| `GET` | `/api/v1/applications/interventions/pending` | Bearer Token | List caller's open human-in-the-loop prompts (reload/reconnect recovery) |
| `GET` | `/api/v1/applications/{id}` | Bearer Token | Retrieve application detail |
| `PUT` | `/api/v1/applications/{id}/approve` | Bearer Token | Approve staged application and enqueue to `arq:browser` (`409` while live apply is off) |
| `POST` | `/api/v1/applications/{id}/retry` | Bearer + Rate | Retry a failed, simulated, or withdrawn application |
| `POST` | `/api/v1/applications/{id}/cover-letter` | Bearer + Rate | Generate tailored cover letter |
| `GET` | `/api/v1/applications/{id}/cover-letter/download` | Bearer Token | Download tailored cover letter (PDF/DOCX) |
| `GET` | `/api/v1/applications/{id}/cover-letter/text` | Bearer + Rate | Extract plain text of stored cover letter via parser sandbox |
| `POST` | `/api/v1/applications/{id}/intervention` | Bearer Token | Answer, approve, reject, or dismiss a pending intervention request |
| `GET` | `/api/v1/applications/{id}/run` | Bearer Token | Latest live-apply run evidence (outcome, stop reason, confirmation, failure class, signed screenshots, cost) |
| `PUT` | `/api/v1/applications/{id}/status` | Bearer Token | Update application status and notes |
| `PATCH` | `/api/v1/applications/{id}/notes` | Bearer Token | Set or clear user-authored notes (`user_notes`) |
| `DELETE` | `/api/v1/applications/{id}` | Bearer Token | Delete application record |
| `GET` | `/api/v1/files/{key}` | HMAC Signature | Serve local-storage screenshots under `users/{id}/screenshots/` (unlisted in OpenAPI) |
| `POST` | `/api/v1/resumes/upload` | Bearer + Rate | Upload PDF/DOCX resume (max 10 MiB, parsed in sandbox) |
| `GET` | `/api/v1/resumes/` | Bearer Token | List base and tailored resumes |
| `GET` | `/api/v1/resumes/{id}` | Bearer Token | Retrieve single resume metadata and extracted text |
| `DELETE` | `/api/v1/resumes/{id}` | Bearer Token | Delete resume record and stored files |
| `POST` | `/api/v1/resumes/generate` | Bearer + Rate | Generate tailored resume using LLM |
| `POST` | `/api/v1/resumes/{id}/score` | Bearer + Rate | Compute ATS score against job |
| `POST` | `/api/v1/resumes/{id}/optimize` | Bearer + Rate | LLM rewrite to improve ATS match score |
| `GET` | `/api/v1/resumes/{id}/download` | Bearer Token | Materialize and stream PDF or DOCX file |
| `GET` | `/api/v1/resumes/{id}/profile-data` | Bearer Token | Extract structured profile fields from resume |
| `GET` | `/api/v1/analytics/dashboard` | Bearer Token | Top-level dashboard KPI statistics |
| `GET` | `/api/v1/analytics/funnel` | Bearer Token | Application stage funnel counts |
| `GET` | `/api/v1/analytics/ats-scores` | Bearer Token | ATS score distribution histogram |
| `GET` | `/api/v1/analytics/llm-usage` | Bearer Token | Per-provider/model token and cost tracking |
| `GET` | `/api/v1/analytics/llm-budget` | Bearer Token | User monthly budget limit, spend, remaining balance, reset timestamp |
| `GET` | `/api/v1/analytics/timeline` | Bearer Token | 30-day activity timeline |
| `GET` | `/api/v1/settings/` | Bearer Token | Retrieve user settings |
| `PUT` | `/api/v1/settings/` | Bearer Token | Update apply mode, ATS threshold, platform toggles |
| `GET` | `/api/v1/settings/llm-providers` | Bearer Token | Status of configured LLM providers |
| `GET` / `PUT` | `/api/v1/settings/application-answers` | Bearer Token | Get or replace reusable non-EEO application answers |
| `GET` / `PUT` | `/api/v1/settings/eeo` | Bearer Token | Get or save envelope-encrypted EEO self-identification answers (`Cache-Control: no-store`) |
| `GET` | `/api/v1/settings/site-accounts` | Bearer Token | List agent-created ATS site accounts (metadata only, no passwords) |
| `POST` | `/api/v1/settings/site-accounts/{scope}/reveal` | Bearer + Rate (5/h) | Reveal a vaulted ATS site-account password after re-verifying AutoApply password (`Cache-Control: no-store`) |
| `DELETE` | `/api/v1/settings/site-accounts/{scope}` | Bearer Token | Forget an ATS site account and delete its vaulted credential |
| `PUT` | `/api/v1/settings/admin/users/{user_id}/live-apply` | Superuser | Enable or disable `live_apply_enabled` (and its monthly budget tier) for a user |
| `POST` / `GET` / `DELETE` | `/api/v1/platform-sessions/` (`DELETE .../{platform}`) | Bearer Token | Encrypted platform session import/list/disconnect (returns `403 FEATURE_DISABLED` in v1) |
| `GET` | `/api/v1/admin/system-issues` | Superuser | List harness-detected system issues |
| `POST` | `/api/v1/admin/system-issues/{issue_id}/resolve` | Superuser | Mark a system issue resolved |
| `GET` | `/api/v1/admin/harness/{trajectories,verdicts,diagnoses,skills}` | Superuser | Cross-tenant summary views of harness runs, verdicts, diagnoses, and skills |
| `POST` | `/api/v1/admin/harness/skills/{skill_id}/{approve,retire}` | Superuser | Manually approve or retire a distilled `DomainSkill` |
| `WS` | `/ws?ticket=...` | Ticket Guard | Real-time event and progress stream |
| `GET` | `/livez`, `/health`, `/readyz` | Public | `/livez` and its alias `/health`: liveness only; `/readyz`: readiness (DB and Redis, 503 when either is down), backs the ALB target-group check |
| `GET` | `/metrics` | Public/Bearer | Prometheus metrics (bearer-token protected in production) |

---

## 8. Data Models & Schemas

The database schema comprises **20** SQLAlchemy 2.0 models (tables):

```mermaid
erDiagram
    User ||--o{ RefreshToken : owns
    User ||--o{ PasswordResetToken : owns
    User ||--o{ EmailVerificationToken : owns
    User ||--o{ UserCredential : owns
    User ||--o| UserLLMConfig : owns
    User ||--o| UserSettings : owns
    User ||--o{ PlatformSession : owns
    User ||--o{ SiteAccount : owns
    User ||--o{ Job : owns
    User ||--o{ Resume : owns
    User ||--o{ Application : owns
    User ||--o{ LLMUsage : owns
    User ||--o{ RunTrajectory : owns
    User ||--o{ DomainSkill : owns
    User ||--o{ SystemIssue : relates

    Job ||--o{ Application : targets
    Resume ||--o{ Application : uses
    Resume ||--o{ Resume : tailored_from
    RunTrajectory ||--o| RunVerdict : receives
    RunTrajectory ||--o| RunDiagnosis : receives
    DomainSkill ||--o{ SkillFeedback : collects
```

### Model Summary
1. **`User` (`users`):** Tenant root. Holds email, Argon2id password hash, active/superuser flags, `email_verified_at`, terms acceptance and 18+ attestation fields, `invited_by_code_id`, and `deleted_at`. There is no `session_epoch` column: the access-token cutoff after a password change or reset is a Redis stamp `pwchg:{user_id}` (`services/session_epoch.py`, fail-open if Redis is down).
2. **`RefreshToken` (`refresh_tokens`):** SHA-256 token hash, `family_id` (UUID), `used`, `revoked`, and expiry.
3. **`PasswordResetToken` (`password_reset_tokens`):** Single-use SHA-256 token hash, `used_at`, and expiry.
4. **`EmailVerificationToken` (`email_verification_tokens`):** Single-use SHA-256 verification token hash, `used_at`, and expiry (migration `0011`).
5. **`InviteCode` (`invite_codes`):** SHA-256 hashed invite codes with use limits, expiry, and optional email binding (migration `0010`).
6. **`UserCredential` (`user_credentials`):** Envelope-encrypted secrets (`llm_key`, `platform_cookies`, `ats_account`, `applicant_eeo`) with `kek_id`, unique per `(user_id, kind, provider)`; that triple is the encryption context bound to each ciphertext (derived from the columns, not stored separately).
7. **`UserLLMConfig` (`user_llm_configs`):** Per-user LLM routing preferences (preferred provider, fallback providers, default model).
8. **`UserSettings` (`user_settings`):** PK-scoped per-user settings (`apply_mode`, `max_parallel`, `min_ats_score`, `platforms_enabled`, `candidate_profile`, `application_answers`, and admin-only `live_apply_enabled`).
9. **`PlatformSession` (`platform_sessions`):** Browser session verification metadata (`fingerprint_hash`, `last_verified_at`, `expires_at`).
10. **`SiteAccount` (`site_accounts`):** Tenant-scoped metadata for agent-created ATS accounts (`scope`, `login_email`, `status` = `pending`/`active`, `credential_kind`, `credential_ref`, `last_used_at`; unique on `(user_id, scope)`). Passwords are stored separately in `user_credentials` (`kind=ats_account`). Added in migration `0013`.
11. **`Job` (`jobs`):** Discovered or manual job listings. Unique on `(user_id, platform, platform_job_id)`.
12. **`Application` (`applications`):** Application submissions. Enforces unique partial index `uq_app_active_job` on `(user_id, job_id)` for non-terminal states (excluding `rejected`, `withdrawn`, `failed`, `simulated`; `unconfirmed` stays active to prevent duplicates). Stores `notes` (system-only), `user_notes` (user-authored), `browser_screenshots`, and live-apply evidence (`confirmation_id`, `outcome`, `submission_evidence`).
13. **`Resume` (`resumes`):** Base, tailored, and optimized resumes with storage keys, ATS scores, and plain text.
14. **`LLMUsage` (`llm_usage`):** Per-call token counts, USD cost, latency in milliseconds, and `LLMPurpose`.
15. **`RunTrajectory` (`run_trajectories`):** Execution step logs, screenshots, tokens, cost, duration, `skills_used`, plus live-apply evidence columns (`signals`, `evidence`, `outcome`, `ats_family`, `host`, `history_key`, `failure_class`, `stop_reason`).
16. **`DomainSkill` (`domain_skills`):** Per-user distilled site/ATS heuristics (`TenantMixin`, unique `uq_domain_skill_user_version`, status `CANDIDATE` | `ACTIVE` | `RETIRED`, `source_run_id`, `scope`).
17. **`RunVerdict` (`run_verdicts`):** Unique `run_id` (one verdict per trajectory), `verdict`, `confidence`, `reason`, `judged_model`, and `source` (`evidence` | `bu_judge` | `llm_judge` as written by `core/harness/review.py`; NULL on legacy rows).
18. **`RunDiagnosis` (`run_diagnoses`):** Unique `run_id` (one diagnosis per trajectory), `failure_class` (23 enum values), `root_cause`, `signals`, `suggested_action`.
19. **`SkillFeedback` (`skill_feedback`):** Scored `+/-` deltas attached to a `DomainSkill`.
20. **`SystemIssue` (`system_issues`):** Global or per-user anomalies detected by the harness.

*Database Migrations:* Managed via Alembic (`backend/app/db/migrations/versions/`) as a **single linear chain** with head at revision **`0013`** (`live_apply_evidence`: adds `unconfirmed` application status, 10 live-apply `failure_class` values, `candidate` skill status, evidence columns on `applications` and `run_trajectories`, `run_verdicts.source`, `domain_skills.source_run_id`/`scope`, `user_settings.application_answers`/`live_apply_enabled`, unique `run_id` constraints on `run_verdicts` and `run_diagnoses`, and the `site_accounts` table), chaining from `0012` (`application_user_notes`), `0011` (`email_verification`), `0010` (`beta_gating`), `0009` (`llm_purpose_browser_agent`), `0008` (`domain_skills_per_user`), `0007` (`simulated_status`), through `0001`. All timestamps use `UTCDateTime` (naive UTC).

---

## 9. Infrastructure & Deployment

### 9.1 AWS Topology (v1 deployment)

The CDK app in `infra/` deploys four stacks in dependency order (`AutoApply-Prod-Base`, `-Data`, `-App`, `-Edge`) to `us-east-1`. Deploys are manual, driven by `infra/scripts/` (`preflight.sh`, `deploy.sh`, `rollback.sh`, `upload-spa.sh`, `create-invites.sh`); there is no deployment pipeline for AWS (`.github/workflows/ci.yml` only lints, tests and builds; `.github/workflows/deploy.yml` is a manual-only reference for the legacy VPS target). Runbook: [docs/DEPLOY_AWS.md](docs/DEPLOY_AWS.md); environment reference: [docs/ENV_REFERENCE.md](docs/ENV_REFERENCE.md).

```mermaid
flowchart TB
    Browser["Browser (HTTPS)"] --> CF["CloudFront + WAF + CSP/HSTS Headers"]
    CF -->|"default behavior (OAC, SPA rewrite)"| SPA["S3 SPA Bucket"]
    CF -->|"/api/*, /ws (VPC origin + client-IP/proto headers), /livez, /readyz, /health (VPC origin)"| ALB["Internal ALB (health check: /readyz)"]
    ALB --> API["ECS Fargate: api service (FastAPI / uvicorn)"]

    subgraph ECS["ECS Fargate (public subnets, no NAT, ALB-only inbound)"]
        API
        Worker["worker service (Arq WorkerSettings: arq:queue, crons)"]
        Tasks["One-off tasks: migrate (Alembic), dbbootstrap (DB role)"]
    end

    API --> RDS["RDS PostgreSQL 16 (single AZ, verify-full TLS)"]
    API --> Valkey["ElastiCache Valkey (TLS + AUTH: queues, pub/sub, rate limits, lockout)"]
    API --> S3["S3 Files Bucket (SSE-KMS, tenant prefixes)"]
    API --> AWS["AWS Bedrock (task role) + SES"]
    Worker --> RDS
    Worker --> Valkey
    Worker --> S3
    Worker --> AWS
    Tasks --> RDS
```

- **Request path:** CloudFront terminates TLS and serves the SPA from S3. `/api`, `/ws`, and probe paths traverse a CloudFront VPC origin to an internal ALB fronting the `api` service. Trusted proxy headers are accepted only from VPC-CIDR peers (`PROXY__MODE=cloudfront`), and uvicorn runs with `--no-proxy-headers`.
- **Container image & entrypoint commands:** `docker/Dockerfile` builds a single Python 3.11 slim image (without Chromium) and `docker/entrypoint.sh` dispatches five modes: `api`, `worker`, `browser-worker`, `migrate`, and `dbbootstrap`. The `browser-worker` entrypoint checks `find_chrome()` and fails fast when run on an image without Chromium; the Chromium-capable browser-worker image and ECS service belong to open Lane G. CPU architecture is the `cpuArchitecture` context key in `infra/cdk.json`, currently `X86_64` (the code default when the key is unset is `ARM64`).
- **Data stores:** RDS PostgreSQL 16 (app role `autoapply_app`; `migrate`/`dbbootstrap` use the RDS master secret), ElastiCache Valkey for Arq queues, pub/sub, rate limiting, and lockout counters, and an S3 bucket with per-tenant key prefixes.
- **Secrets and keys:** Secrets Manager holds app secrets under `autoapply/prod/` (`app`, `db-app`, `redis-auth`, `exa`, `captcha`, `fernet`). ECS injects them at task start except `fernet` (kept for a future Fernet-to-KMS migration, never injected); `captcha` goes only to the api task and only when a site key is configured. KMS customer-managed keys encrypt RDS, Valkey, the files bucket, logs, and secrets (the SPA, access-log and CloudTrail buckets use SSE-S3), and `SECRETS__PROVIDER=kms` wraps per-user data keys with the data CMK (`core/secrets/kms.py`).
- **LLM and email:** Bedrock is called with the task role (no static keys); fallback is pinned to Bedrock Gemma because Mantle is denied by IAM. Mail uses SES (`EMAIL__PROVIDER=ses`) with a configuration set for bounces and complaints.
- **Edge security:** WAF with per-IP rate rules and managed rule groups; CSP allows Turnstile (`challenges.cloudflare.com`) and self-hosted fonts. CloudTrail, an AWS Budget, anomaly detection, and EventBridge security alerts live in the Base stack.
- **Boot gate (`Settings.production_problems()`):** With `ENVIRONMENT=production`, API and workers refuse to start on misconfigurations, including: missing real email provider, placeholder hosts, missing TLS/AUTH for DB or Redis, unset spend ceiling or fail-open platform budget, CAPTCHA key mismatch, `PARSER__ISOLATION!=process`, disabled lockout, `BROWSER__ISOLATION!=process`, `BROWSER__SUBMIT_MODE=auto`, non-empty `BROWSER__TEST_BED_HOST_RULES`, `BROWSER__LIVE_APPLY=true` (blocked until the A2+G gate passes), open registration without `REGISTRATION_ALLOW_OPEN_IN_PROD=true`, a missing `SUPPORT_EMAIL`, `EXA_API_KEY` or `METRICS_TOKEN`, a non-https `EMAIL__FRONTEND_BASE_URL`, `REPLACE_ME` placeholder secrets, and (in `config/production.py`) a weak `AUTH__SECRET_KEY` or `*` in `CORS_ORIGINS`.

### 9.2 Legacy Portable Topology
Before the AWS target, the repository documented a Docker Compose stack (API and worker containers, Redis, Neon PostgreSQL, Cloudflare R2, and Caddy; `docker-compose.prod.yml`, `deploy/bootstrap.sh`). The code still supports it (`STORAGE__PROVIDER=s3` with an R2 endpoint, `SECRETS__PROVIDER=local`), while the AWS CDK stack is the maintained deployment target.

### 9.3 Public-Launch Flows
- **Email verification (`AUTH__REQUIRE_EMAIL_VERIFICATION`):** Register returns `201 {email_verification_required: true, email}` with no tokens. Single-use hashed tokens (48 h TTL) are delivered in the URL fragment (`{frontend_base_url}/verify-email#token=...`) to stay out of server logs and referrers. Login before verification returns `403 EMAIL_NOT_VERIFIED`; `POST /auth/resend-verification` always returns `202`. Password-reset links use the same fragment scheme.
- **CAPTCHA (Cloudflare Turnstile, `CAPTCHA__*`):** Required on register, forgot-password, and resend-verification when configured; verifies against `siteverify` (5 s timeout), failing closed in production (`CAPTCHA_UNAVAILABLE`).
- **Login lockout (`LOCKOUT__*`):** 8 failures in 900 s locks for 900 s in Redis under a hash of the normalized email, returning `429 ACCOUNT_TEMPORARILY_LOCKED`; fails closed in production if Redis is unavailable.
- **Invite-only registration:** `REGISTRATION_MODE` (`open` | `invite` | `closed`; defaults to `invite` in production). Invite codes are SHA-256 hashed and redeemed atomically. Registration records terms acceptance, version, and 18+ attestation.
- **GDPR export:** `GET /api/v1/account/export` (3/h per user) builds a zip in a spooled temp file inside the tenant scope (`data.json` + stored resumes and cover letters; never secrets or tokens) and streams it after closing the DB session.
- **Retention & recovery crons (`workers/tasks.py`, `services/retention.py`, `services/reaper.py`):**
  - `purge_retention` (04:10 UTC daily): deletes expired screenshot files (30 d), gzipped run-history blobs (`history_key`, 90 d default via `RETENTION__HISTORY_DAYS`), run trajectories with their verdicts and diagnoses (90 d), and spent/expired reset, verification, and refresh tokens (7 / 7 / 30 d).
  - `purge_deleted_accounts` (03:30 UTC daily): hard-purges accounts past the 30-day deletion grace period.
  - `reap_stuck_applications` (minutes 5, 25, 45): transitions stale `APPLYING` rows to `UNCONFIRMED` if submission evidence exists (never auto-retried) or `FAILED` otherwise, and re-enqueues stale runnable (`APPROVED` / autonomous `QUEUED`) rows when live apply is on (with it off, parks them as `PENDING_REVIEW`).
- **Error hygiene:** Unmapped 5xx domain errors return a generic message with their `code`; original text is logged server-side only (`main.py`).
- **Account self-service:** `PATCH /auth/me` updates display name; `POST /auth/change-password` (`services/account_profile.py`) verifies current password under lockout, locks the user row, revokes all refresh tokens, voids reset tokens, stamps `session_epoch`, and issues a fresh session.
- **Resume parser sandbox (`core/documents/sandbox.py`):** Runs `core/doc_extract.py` in a `spawn`-ed child process with a 20 s timeout, DOCX zip-bomb checks (50 MiB uncompressed, 2000 members), 40-page PDF cap, 200,000-char text cap, POSIX address-space cap (`PARSER__MAX_CHILD_MEMORY_BYTES`), and concurrency semaphore. All failures map to `422 RESUME_PARSE_FAILED`.
- **Manual jobs:** `POST /api/v1/jobs/manual` stores pasted postings with `platform='manual'`. URLs are validated as http/https and never fetched server-side; manual jobs never enter live apply.
- **Spend and abuse controls (v1 posture):** Per-user (`$2` default, `$20` for live-apply-entitled users) and platform (`$50`, fail-closed) monthly LLM budgets, per-user daily Exa quota (`EXA__DAILY_SEARCHES_PER_USER=25`), request body limits (256 KiB general, 10 MiB upload), per-IP rate limits, and `FEATURES__*` kill switches.

---

## 10. Observability & Monitoring

1. **Structured Logging (`observability/logging.py`, `observability/redaction.py`):** Configured via `structlog`: JSON output in production only (console renderer in every other environment), with shared secret/PII redaction across structlog, stdlib logs, and Sentry events. No middleware binds request context (`trace_id`, `user_id`, `path`) to log lines; each event carries only the fields its call site logs.
2. **Browser Telemetry Lockdown (`observability/browser_env.py`):** Disables `browser-use` / `browser-harness` telemetry, update checks, and `.env` autoloading before lazy import.
3. **Prometheus Metrics (`/metrics`, `observability/metrics.py`):** Protected in production by constant-time bearer token auth (`METRICS_TOKEN`). Tracks application counts, browser action counts and session durations, queue depth and processing duration, LLM latency histograms, token counters, USD spend, and harness skill injections.
4. **Error Monitoring (`observability/sentry.py`):** Sentry integrated in both FastAPI handlers and Arq workers when `SENTRY_DSN` is set.
5. **Probes & Alarms:** `/livez` (and its alias `/health`) is a process-only liveness check; `/readyz` checks DB connectivity (`SELECT 1`) and Redis reachability (HTTP 503 if either is unavailable). In AWS, `/readyz` backs the ALB target-group health check (the container health check and a Route 53 outside-in check use `/livez`). CloudWatch alarms (`infra/lib/app-alarms.ts` and the Edge stack) cover ALB and target 5xx, unhealthy targets, running task counts, RDS CPU/storage/connections, Valkey memory, daily LLM spend, the worker heartbeat (`monitor_system_health` cron every 15 minutes), and the Route 53 `/livez` check. There is no CloudFront 5xx alarm; the AWS Budget and Cost Anomaly Detection notify on their own, outside CloudWatch alarms.

---

## 11. Current Capabilities & Open Work

### Implemented Capabilities
- Fail-closed multi-tenant SQL filtering (`do_orm_execute` + `TenantMixin`) and tenant-prefixed object storage.
- Argon2id authentication, rotating refresh cookies with family reuse revocation, email verification, Turnstile CAPTCHA, per-email login lockout, invite-only registration, and enumeration-safe password reset.
- Envelope-encrypted `CredentialStore` (Fernet/KMS) for LLM keys, platform cookies, ATS site accounts, and EEO answers.
- Exa semantic job search, manual job entry, multi-factor ATS scoring, sandboxed resume parsing, and LLM-tailored PDF/DOCX resume and cover letter generation.
- `browser-use` 1.0.11 live-apply engine (`runtime/`), engine-owned CDP safety layers (`EngineCdp`, `SubmitGuard`, `SubmissionWatcher`, egress denylist, CAPTCHA guard, approval gate), A2 isolated child process (`IsolatedEngine`, `child.py`, `protocol.py`, `CredentialBroker`), and dedicated `arq:browser` queue (`BrowserWorkerSettings`).
- Curated ATS recipe library (`core/harness/library/*.md`), self-evolving evaluation harness (evidence verdict, LLM tie-breaker judge, 23-class diagnosis, fail-closed PII-gated per-user skill distillation), and admin harness review endpoints.
- Offline synthetic ATS test bed (`backend/tests/browser_bed/`, 24 scenarios) and opt-in live evaluation runner (`backend/scripts/eval_browser.py`).
- Real-time WebSocket progress/intervention streaming with reload recovery, GDPR export/purge, retention cron, stuck-application reaper, and AWS CDK deployment stacks (`infra/`).

### Open Work & Deferred Items
1. **Lane G (Live-Apply Deployment Gate):** Build the Chromium-enabled `browser-worker` container image, deploy the ECS browser-worker service, configure egress security groups and Redis AUTH/TLS for the browser worker, and run the Linux/root UID-isolation test suite (`@pytest.mark.linux` / `linux_root`). `BROWSER__LIVE_APPLY` remains `false` until both A2 (built) and Lane G pass.
2. **Live-Apply Hardening Residuals:** Production per-ATS egress allowlist and production WebRTC policy (pending owner), path-tenant ATS residual gaps (Workable `/j/` alias handoffs, unknown multi-tenant vendors, eval-runner preflight stand-ins, and unrun `path_tenant_trap` live eval), `SubmitGuard` D3 oracle residuals and strict xfails (`R4-C`, `R4-D`), and a dedicated `diagnose.py` failure class for `password_violation` (see [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md) section 9).
3. **Container Dependency Pinning:** `docker/Dockerfile`, `docker/Dockerfile.api`, `docker/Dockerfile.worker`, and `docker/Dockerfile.backend` install with `-c constraints.txt` (`backend/constraints.txt`, the tested dependency set; guarded by `backend/tests/unit/test_docker_artifacts.py`, not yet built locally).
4. **Owner-Side v1 Launch Items:** Production domain, SES production access, Exa API key, legal text, and deployment go-ahead.
5. **Deferred:** Billing (Stripe), job-board search (`FEATURES__BOARD_SEARCH`), and browser session import (`FEATURES__SESSION_IMPORT`).
