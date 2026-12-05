# AutoApply AI — System Architecture v2.0 (Enterprise MVP)

AutoApply AI is a full-stack, multi-tenant platform for the job search lifecycle: Exa-based discovery, ATS compatibility scoring, LLM tailoring of resumes and cover letters, an application pipeline with a manual apply flow, and a continuous self-evolving evaluation harness. Browser-based submission via `browser-use` and Playwright is built but **off in v1** (`BROWSER__LIVE_APPLY=false`); board search and platform-session import are also disabled server-side (`FEATURES__BOARD_SEARCH`, `FEATURES__SESSION_IMPORT`). The v1 product is an invite-only (`REGISTRATION_MODE=invite`) AI job-search copilot, deployed on AWS (section 9).

---

## Table of Contents
1. [High-Level Architecture](#1-high-level-architecture)
2. [Project Layout](#2-project-layout)
3. [Backend Architecture](#3-backend-architecture)
   - [3.1 Layered Design](#31-layered-design)
   - [3.2 Multi-Tenant Data Isolation](#32-multi-tenant-data-isolation)
   - [3.3 Security, Auth & Envelope Encryption](#33-security-auth--envelope-encryption)
   - [3.4 Asynchronous Concurrency Model](#34-asynchronous-concurrency-model)
4. [Frontend Architecture](#4-frontend-architecture)
   - [4.1 Design-Token UI & Token Architecture](#41-design-token-ui--token-architecture)
   - [4.2 State Management & Client Pipeline](#42-state-management--client-pipeline)
   - [4.3 Real-Time Event System (WebSocket)](#43-real-time-event-system-websocket)
5. [Core Engine Modules](#5-core-engine-modules)
   - [5.1 Multi-Factor ATS Scoring Engine](#51-multi-factor-ats-scoring-engine)
   - [5.2 Document Generation & Parsing Engine](#52-document-generation--parsing-engine)
   - [5.3 LLM Client Layer (AWS Bedrock & BYO Keys)](#53-llm-client-layer-aws-bedrock--byo-keys)
   - [5.4 Browser Automation & Platform Integrations](#54-browser-automation--platform-integrations)
   - [5.5 Self-Evolving Evaluation Harness](#55-self-evolving-evaluation-harness)
6. [Data Flow & Lifecycle Sequences](#6-data-flow--lifecycle-sequences)
   - [6.1 Job Discovery & Scoring Flow](#61-job-discovery--scoring-flow)
   - [6.2 Application Submission Modes (`autonomous`, `review`, `batch`)](#62-application-submission-modes-autonomous-review-batch)
   - [6.3 CAPTCHA/2FA Intervention Rendezvous](#63-captcha2fa-intervention-rendezvous)
   - [6.4 Resume Tailoring & Optimization Flow](#64-resume-tailoring--optimization-flow)
7. [API Surface & Endpoint Contracts](#7-api-surface--endpoint-contracts)
8. [Data Models & Schemas](#8-data-models--schemas)
9. [Infrastructure & Deployment](#9-infrastructure--deployment) (AWS topology, public-launch flows)
10. [Observability & Monitoring](#10-observability--monitoring)
11. [Enterprise MVP Roadmap & Operational Guide](#11-enterprise-mvp-roadmap--operational-guide)

---

## 1. High-Level Architecture

```
┌────────────────────────────────────────────────────────────────────────┐
│                   FRONTEND (React 18 + Vite + TypeScript)              │
│  ┌───────────────┐ ┌────────────────┐ ┌───────────────┐ ┌───────────┐  │
│  │   Dashboard   │ │  Job Discovery │ │   Resumes &   │ │Application│  │
│  │   & Pipeline  │ │  & Job Drawer  │ │ Preview Panel │ │  Tracker  │  │
│  └───────────────┘ └────────────────┘ └───────────────┘ └───────────┘  │
│  ┌──────────────────────────────────────────────────────────────────┐  │
│  │ State: Zustand (Auth, App, UI) + TanStack Query + Custom Tokens  │  │
│  └──────────────────────────────────────────────────────────────────┘  │
│       ▲                                  ▲                             │
│       │ REST (Axios + Cookies)           │ WebSocket (?ticket=...)     │
└───────┼──────────────────────────────────┼─────────────────────────────┘
        │                                  │
┌───────┼──────────────────────────────────┼─────────────────────────────┐
│       ▼                                  ▼                             │
│                    FASTAPI BACKEND (/api/v1)                           │
│  ┌──────────────────────────────────────────────────────────────────┐  │
│  │ Security Headers, CORS, Rate Limiters, Token Family Auth Guard   │  │
│  ├──────────────────────────────────────────────────────────────────┤  │
│  │ Route Handlers: /auth, /jobs, /applications, /resumes,           │  │
│  │                 /analytics, /settings, /platform-sessions, /admin│  │
│  ├──────────────────────────────────────────────────────────────────┤  │
│  │ Multi-Tenant Context Engine (do_orm_execute auto-scoped filter)  │  │
│  └────────────────────────┬─────────────────────────────────────────┘  │
│                           │                                            │
│  ┌────────────────────────▼─────────────────────────────────────────┐  │
│  │                         Service Layer                            │  │
│  │  JobSearchService · ApplicationService · ResumeService           │  │
│  │  AnalyticsService · DispatchService · PlatformSessionService    │  │
│  │  PasswordResetService · Mailer (Log/SMTP) · AccountService (GDPR)│  │
│  └────────────┬───────────┬─────────────┬───────────────────────────┘  │
│               │           │             │                              │
│  ┌────────────▼──┐ ┌──────▼──────┐ ┌────▼────────────────────────┐     │
│  │ Core Modules  │ │  LLM Layer  │ │  Queue & Workers (Arq)      │     │
│  │ ┌───────────┐ │ │ ┌─────────┐ │ │ ┌─────────────────────────┐ │     │
│  │ │ATS Scorer │ │ │ │LiteLLM  │ │ │ │ Arq Redis Pool          │ │     │
│  │ │(NLP/TFIDF)│ │ │ │Unified  │ │ │ │ ┌─────────────────────┐ │ │     │
│  │ ├───────────┤ │ │ ├─────────┤ │ │ │ │apply_to_job         │ │ │     │
│  │ │Documents  │ │ │ │AWS      │ │ │ │ │review_application   │ │ │     │
│  │ │(PDF/DOCX) │ │ │ │Bedrock  │ │ │ │ │monitor_system_health│ │ │     │
│  │ ├───────────┤ │ │ │(Sonnet) │ │ │ │ │purge_deleted_accoun.│ │ │     │
│  │ │browser-use│ │ │ ├─────────┤ │ │ │ └─────────────────────┘ │ │     │
│  │ │Playwright │ │ │ │Bedrock  │ │ │ └────────────┬────────────┘ │     │
│  │ ├───────────┤ │ │ │Mantle   │ │ └──────────────┼──────────────┘     │
│  │ │Harness &  │ │ │ ├─────────┤ │                │                    │
│  │ │Judge      │ │ │ │BYO Keys │ │                ▼                    │
│  │ └───────────┘ │ │ └─────────┘ │         ┌───────────────┐           │
│  └───────────────┘ └─────────────┘         │ Redis Pub/Sub │           │
│                                            │ (ws:user:{id})│           │
│  ┌───────────────────────────────────────┐ └───────┬───────┘           │
│  │              Data Layer               │         │                   │
│  │ ┌───────────┐ ┌───────────┐ ┌───────┐ │         ▼                   │
│  │ │PostgreSQL │ │Credential │ │Tenant │ │ ┌───────────────┐           │
│  │ │/ SQLite   │ │Store (KEK)│ │Storage│ │ │ WS Connection │           │
│  │ │AsyncEngine│ │Fernet/KMS │ │S3/R2/ │ │ │    Manager    │           │
│  │ └───────────┘ └───────────┘ └───────┘ │ └───────────────┘           │
│  └───────────────────────────────────────┘                             │
│  ┌──────────────────────────────────────────────────────────────────┐  │
│  │ Observability: Structlog · Prometheus (/metrics) · Sentry Tracing│  │
│  └──────────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Project Layout

```
AutoApply-AI-Agentic-Browser-Automation-for-Job-Search/
├── backend/
│   ├── app/
│   │   ├── main.py                     # FastAPI factory, lifespan, security headers, health
│   │   ├── config/
│   │   │   ├── settings.py             # Pydantic BaseSettings, nested env configs
│   │   │   └── constants.py            # Platform names, ATS weights, pagination limits
│   │   ├── api/
│   │   │   ├── deps.py                 # Dependency injection: get_tenant_db, get_current_user
│   │   │   ├── v1/
│   │   │   │   ├── router.py           # v1 route aggregator with security guards
│   │   │   │   ├── auth.py             # Register, login, refresh, verify-email, resend-verification, password reset, account delete
│   │   │   │   ├── account.py          # GDPR data export (streamed zip)
│   │   │   │   ├── meta.py             # /meta/features (feature flags, captcha site key, terms version)
│   │   │   │   ├── jobs.py             # Search, manual add, list, detail, match analysis, deletion
│   │   │   │   ├── applications.py     # CRUD, batch create, bulk-approve, cover letter, intervention
│   │   │   │   ├── resumes.py          # Upload, generate, score, optimize, download, profile extract
│   │   │   │   ├── analytics.py        # Dashboard stats, funnel, ATS distribution, spend, timeline
│   │   │   │   ├── settings.py         # User apply preferences, platform toggles, provider status
│   │   │   │   ├── platform_sessions.py# Encrypted browser session import/list/disconnect
│   │   │   │   └── admin.py            # Superuser system health telemetry
│   │   │   └── websocket/
│   │   │       ├── endpoint.py         # Ticket-authenticated /ws route handler
│   │   │       ├── events.py           # ConnectionManager tracking active sockets
│   │   │       ├── bus.py              # Redis pub/sub publisher for cross-process events
│   │   │       └── subscriber.py       # Per-user Redis pub/sub listener task
│   │   ├── core/
│   │   │   ├── exceptions.py           # Domain exception taxonomy (AutoApplyError hierarchy)
│   │   │   ├── security.py             # Argon2id password hashing, PyJWT, token generation
│   │   │   ├── ratelimit.py            # Redis/memory sliding window rate limiters
│   │   │   ├── db_resilience.py        # Error mapping and retry decorators
│   │   │   ├── captcha.py              # Cloudflare Turnstile server-side verification
│   │   │   ├── doc_extract.py          # Hostile-input-safe PDF/DOCX text extraction (child-process entry)
│   │   │   ├── middleware/             # Request body limit, trusted client-IP/proto headers
│   │   │   ├── ats/                    # Multi-factor ATS scoring engine
│   │   │   │   ├── scorer.py           # Composite weighted scoring (Skills, Exp, Edu, Kw)
│   │   │   │   ├── keyword_analyzer.py # TF-IDF + phrase matcher + semantic similarity
│   │   │   │   ├── experience_analyzer.py # Seniority alignment + responsibility extraction
│   │   │   │   ├── skill_matcher.py    # Canonical skill aliases + SequenceMatcher fuzzy search
│   │   │   │   ├── optimizer.py        # Gap identification & prompt construction
│   │   │   │   └── nlp.py              # Process-cached spaCy en_core_web_sm pipeline
│   │   │   ├── documents/              # Document generation & parsing
│   │   │   │   ├── parser.py           # Text & contact extraction facade over the sandbox
│   │   │   │   ├── sandbox.py          # Process-isolated parsing: timeout, kill, concurrency cap
│   │   │   │   ├── generator.py        # Orchestrates LLM tailoring + parallel PDF/DOCX render
│   │   │   │   ├── pdf_renderer.py     # HTML + CSS to PDF via WeasyPrint
│   │   │   │   └── docx_renderer.py    # Word document generator via python-docx
│   │   │   ├── llm/                    # Unified LLM client abstraction
│   │   │   │   ├── client.py           # LiteLLM client with fallback chain & Prometheus tracking
│   │   │   │   ├── factory.py          # Per-user BYO credential resolver & client builder
│   │   │   │   ├── mantle.py           # Bedrock Mantle short-term bearer token cache
│   │   │   │   ├── usage_tracker.py    # Asynchronous token and cost ledger persistence
│   │   │   │   └── prompts/            # Structured output prompts (resume, cover letter, ATS)
│   │   │   ├── automation/             # Browser automation layer
│   │   │   │   ├── agent.py            # browser-use Agent wrapper
│   │   │   │   ├── intervention.py     # Redis BLPOP/RPUSH rendezvous for CAPTCHA/2FA
│   │   │   │   ├── platforms/          # JobPlatform plugin registry (LinkedIn, Indeed, Glassdoor)
│   │   │   │   └── runtime/            # Real-browser apply pipeline, observers, results
│   │   │   ├── harness/                # Self-evolving evaluation harness
│   │   │   │   ├── judge.py            # LLM-as-judge independent run verification
│   │   │   │   ├── diagnose.py         # Rule-based failure classification (13 categories)
│   │   │   │   ├── distil.py           # LLM site-knowledge distillation
│   │   │   │   ├── skills.py           # PII-gated domain skill registry & auto-retirement
│   │   │   │   ├── anomaly.py          # Rolling 6h window anomaly detector
│   │   │   │   └── record.py           # Persistence for trajectories, verdicts, diagnoses
│   │   │   ├── secrets/                # Envelope encryption for user keys & platform cookies
│   │   │   │   ├── credential_store.py # KEK-wrapped storage interface
│   │   │   │   ├── local.py            # Fernet & MultiFernet provider with key rotation
│   │   │   │   └── kms.py              # AWS KMS envelope provider
│   │   │   └── storage/                # Per-tenant file storage abstraction
│   │   │       ├── service.py          # Anti-IDOR prefix-enforcing tenant facade
│   │   │       ├── local.py            # Local filesystem backend with HMAC signed URLs
│   │   │       └── s3.py               # S3/R2/MinIO backend with presigned URLs
│   │   ├── services/                   # Application orchestration services
│   │   │   ├── job_search.py           # Multi-platform & Exa search orchestration
│   │   │   ├── application.py          # Application CRUD, status updates, deduplication
│   │   │   ├── dispatch.py             # ApplyMode dispatching & bulk approvals
│   │   │   ├── resume.py               # Upload, score, optimize, tailored generation
│   │   │   ├── cover_letter.py         # Cover letter generation and persistence
│   │   │   ├── analytics.py            # Funnel, ATS distribution, timeline, usage stats
│   │   │   ├── platform_session.py     # Browser session import, verification, cleanup
│   │   │   ├── password_reset.py       # Enumeration-safe reset workflow (token in URL fragment)
│   │   │   ├── email_verification.py   # Single-use verification tokens
│   │   │   ├── login_lockout.py        # Redis per-email failure counter and lock
│   │   │   ├── invites.py              # Invite-code creation and atomic redemption
│   │   │   ├── job_manual.py           # Manual (pasted) job creation
│   │   │   ├── data_export.py          # GDPR export zip builder
│   │   │   ├── retention.py            # Retention purge (trajectories, screenshots, tokens)
│   │   │   ├── exa_quota.py            # Per-user daily Exa search quota
│   │   │   ├── reaper.py               # Stuck-application reaper
│   │   │   ├── mailer.py               # Pluggable email delivery (log / SMTP / SES)
│   │   │   └── account.py              # GDPR soft-delete and hard purge routines
│   │   ├── models/                     # SQLAlchemy 2.0 ORM models (19 tables)
│   │   ├── schemas/                    # Pydantic v2 validation contracts
│   │   ├── db/                         # Database engine, tenant hooks, Redis & Arq pools
│   │   ├── workers/                    # Arq background worker tasks & cron schedules
│   │   └── observability/              # Structlog logging, Prometheus metrics, Sentry
│   ├── tests/                          # 1901 passed / 7 skipped on SQLite (1908 passed on PostgreSQL 16)
│   ├── alembic.ini                     # Migration configuration
│   └── pyproject.toml                  # Backend dependencies and tool configurations
├── infra/                              # AWS CDK app (TypeScript): lib/ stacks, test/ (jest), scripts/ (manual deploy)
├── frontend/
│   ├── src/
│   │   ├── App.tsx                     # Route definitions with auth guards
│   │   ├── main.tsx                    # React root with QueryClient & AuthProvider
│   │   ├── styles/theme.css            # Custom CSS design tokens (no component library)
│   │   ├── components/                 # Reusable UI components
│   │   │   ├── auth/                   # RequireAuth, RequireSuperuser, PublicOnly, AuthShell
│   │   │   ├── layout/                 # AppLayout, Sidebar, Header
│   │   │   ├── jobs/                   # JobDrawer, filters, score rings
│   │   │   ├── applications/           # RunTimeline, InterventionModal
│   │   │   ├── resumes/                # ResumeCard, ResumePreviewPanel
│   │   │   └── ui/                     # Toaster, OfflineBanner, CommandPalette, Icon
│   │   ├── pages/                      # 17 route-level pages
│   │   ├── hooks/                      # Custom React hooks (server state & WebSockets)
│   │   ├── services/                   # Axios client with single-flight refresh
│   │   ├── store/                      # Zustand state stores (useAuthStore, useAppStore)
│   │   └── types/                      # TypeScript domain definitions
│   └── package.json                    # Frontend dependencies
├── templates/                          # Resume & Cover letter HTML/CSS templates
│   ├── resume/                         # modern, classic, creative, executive, minimal
│   └── cover_letter/                   # standard, technical, creative
├── docker/                             # Dockerfile (single image for api/worker/migrate/dbbootstrap), entrypoint
├── deploy/                             # bootstrap.sh (legacy portable-VPS helper)
└── docs/                               # Operational breadcrumbs, bug logs, design prompts
```

---

## 3. Backend Architecture

### 3.1 Layered Design
The backend follows strict domain-driven, layered boundaries:
- **API Boundary (`app/api/v1/`):** Validates inbound HTTP/WS payloads with Pydantic v2, enforces authentication and rate limits, translates domain exceptions into standard RFC HTTP error structures, and returns typed responses.
- **Service Layer (`app/services/`):** Encapsulates business transactions, handles multi-table state transitions, produces background queue jobs, and coordinates cross-domain operations.
- **Core Domain Modules (`app/core/`):** Pure domain logic independent of HTTP contexts (e.g., scoring algorithms, WeasyPrint renderers, Playwright wrappers, LLM callers, encryption routines).
- **Persistence & Infrastructure (`app/db/`, `app/models/`):** SQLAlchemy 2.0 async engine, Redis connection pools, Arq background workers, and S3-compatible object storage.

### 3.2 Multi-Tenant Data Isolation (Fail-Closed)
To ensure strict enterprise-grade data boundaries and eliminate Insecure Direct Object Reference (IDOR) vulnerabilities:
- **`TenantMixin`:** Abstract model base adding an indexed `user_id` foreign key referencing `users.id` with `ondelete="CASCADE"`.
- **Fail-Closed Ambient SQL Filter Hook (`app/db/tenant.py`):**
  The tenant filter is strictly **fail-closed**:
  - If `current_user_id.get()` is `None` (unscoped ambient context) and an ORM `SELECT`, `UPDATE`, or `DELETE` targets a `TenantMixin` entity, the hook raises `TenantScopeError(RuntimeError)` (mapped to HTTP 500), preventing accidental data leaks or cross-tenant mutations.
  - For scoped user operations, `SELECT` queries automatically inject `WHERE user_id = :current_user_id` via `with_loader_criteria`. Bulk `UPDATE` and `DELETE` queries check that an active tenant context exists (or explicit bypass).
  - Explicit exemptions require either `execution_options={"skip_tenant_filter": True}`, the `@contextmanager def tenant_bypass()` context manager, or running in an explicit user scope via `@contextmanager def tenant_as(user_id: str)`.
- **Tenant-Scoped Object Storage (`StorageService`):** Enforces that any file read, write, or deletion strictly begins with `users/{user_id}/`. Attempting to access keys outside this namespace raises a `PermissionError`.

### 3.3 Security, Auth & Envelope Encryption
- **Password Protection:** Argon2id through `pwdlib.PasswordHash.recommended()`.
- **Session Tokens:**
  - Short-lived Access Tokens (15 minutes).
  - Long-lived rotating Refresh Tokens stored as SHA-256 hashes inside an `httpOnly`, `Secure`, `SameSite=Strict` cookie (`/api/v1/auth`).
  - **Token Reuse Detection:** Every refresh token belongs to a `family_id`. When rotated, the token is marked `used=True`. If an already-used token is presented again (indicating token theft or replay), all tokens in that `family_id` are revoked immediately.
- **Envelope Encryption for BYO Secrets & Platform Cookies:**
  - `CredentialStore` encrypts secrets using Fernet (AES-128-CBC + HMAC-SHA256) or AWS KMS.
  - Encryption context binds `user_id`, `kind`, and `provider` to the ciphertext.
  - Supports zero-downtime key rotation via `rotate_all()`.

### 3.4 Asynchronous Concurrency Model & Persistence Architecture
- **Async Concurrency:** Async-first runtime on Python 3.11+ using `asyncio`. Heavy CPU work (spaCy tokenization, WeasyPrint PDF compilation, pypdf/DOCX parsing) is explicitly offloaded from the main event loop to thread executors via `asyncio.to_thread()`. Background tasks run in dedicated Arq worker processes.
- **Naive-UTC Storage Convention:**
  - All database `DateTime` columns use the custom `UTCDateTime` TypeDecorator (`app.models.base.py`).
  - Datetimes are stored as **naive UTC** in both SQLite and PostgreSQL. Any timezone-aware datetime passed into queries is normalised on bind (`.astimezone(UTC).replace(tzinfo=None)`), guaranteeing cross-dialect consistency. API schemas serialize these values with the `UTCDatetime` type (`schemas/types.py`), which emits an explicit `Z` suffix so browsers parse them as UTC rather than local time.
  - PostgreSQL connections configure asyncpg with `connect_args={"server_settings": {"timezone": "UTC"}}`, ensuring engine/server defaults (`func.now()`) evaluate in UTC.
- **Hermetic PostgreSQL Test Recipe:**
  - The suite supports opt-in verification on live PostgreSQL using `AUTOAPPLY_TEST_DATABASE_URL` (safety guarded: host must be `localhost`/`127.0.0.1` and database name must contain `test`).
  - Uses `NullPool`, session-level `create_all`, and fast per-test `TRUNCATE ... RESTART IDENTITY CASCADE`.
  - Migration tests maintain separate isolated database instances via `TEST_POSTGRES_URL`.

---

## 4. Frontend Architecture

### 4.1 Design-Token UI & Token Architecture
The frontend intentionally does not rely on third-party UI libraries (such as Material-UI or Tailwind CSS). Instead, it uses a bespoke design-token system implemented in `frontend/src/styles/theme.css`:
- **CSS Variables:** Colors (`--bg`, `--surface`, `--accent`, `--border`), typography (`--font`, `--mono`), status colors (`--applied`, `--review`, `--interview`, `--offer`, `--failed`), and animations (`--ease`).
- **Performance:** Near-zero CSS bundle overhead, zero runtime CSS-in-JS style injection cost, and seamless theme switching.

### 4.2 State Management & Client Pipeline
- **Server State (TanStack Query):** Manages all remote API state, background polling, stale-while-revalidate caching, and optimistic updates.
- **UI State (Zustand):**
  - `useAuthStore`: Holds current user metadata, authentication status, and in-memory access token.
  - `useAppStore`: Controls global toast notifications, WebSocket connectivity indicators, and active CAPTCHA/2FA intervention dialogs.
  - `useUiStore`: Manages sidebar collapsed state and command palette visibility.
- **Single-Flight Refresh Guard (`services/api.ts`):** Transparently intercepts `401 Unauthorized` responses on authenticated requests, deduplicates concurrent refresh calls into a single promise, updates the auth store, and replays failed requests.

### 4.3 Real-Time Event System (WebSocket)
- **Handshake:** Authenticated via a short-lived ticket obtained from `GET /api/v1/auth/ws-ticket`, passing `?ticket=...` on connection. Tickets are single use: the endpoint claims the ticket's `jti` in Redis (`SET wsjti:{jti} NX`, TTL `AUTH__WS_TICKET_EXPIRE_SECONDS`); a replay is refused. If Redis is unavailable the guard rejects in production and fails open elsewhere.
- **Cross-Process Pub/Sub Bridge:**
  1. Background Arq workers publish events to Redis channels: `ws:user:{user_id}`.
  2. The API server's WebSocket subscriber receives the event and sends it to the specific client's WebSocket connection.
  3. `useApplicationEvents` hook invalidates relevant React Query caches or raises the `InterventionModal`.

---

## 5. Core Engine Modules

### 5.1 Multi-Factor ATS Scoring Engine
Located in `backend/app/core/ats/`:
- **Scoring Breakdown:**
  $$\text{Composite Score} = 0.4 \times S + 0.3 \times E + 0.2 \times Ed + 0.1 \times K$$
  - **Skills ($S$):** Exact and fuzzy string matching (`SequenceMatcher`) across canonical alias maps (`SKILL_VARIATIONS`).
  - **Experience ($E$):** Regex-based required years extraction, seniority rank alignment (`entry` to `management`), and responsibility phrase matching.
  - **Education ($Ed$):** Degree hierarchy scoring (1: High School, 2: Associate, 3: Bachelor's, 4: Master's, 5: PhD).
  - **Keywords ($K$):** TF-IDF weighted overlap (40%), document semantic similarity (30%), and industry-specific phrase matching (30%).
- **Score Scale:** All scoring modules output a float between `0.0` and `1.0`. The frontend normalizes this to `0 - 100` for display.

### 5.2 Document Generation & Parsing Engine
Located in `backend/app/core/documents/`:
- **Parsing:** `DocumentParser` uses `pypdf>=4.0.0` (modern replacement for deprecated PyPDF2) and `python-docx` to extract structured text, contact information, and bullet points from PDF and DOCX uploads.
- **Generation:** `DocumentGenerator` accepts structured resume data (`TailoredResumeData`), formats it for the requested template, and compiles PDF and DOCX in parallel via WeasyPrint. Cover letters are generated as single-key files with formats inferred from key suffixes.
- **Storage:** Rendered documents are persisted into per-tenant storage keys: `users/{user_id}/generated/resumes/{id}.pdf` and `users/{user_id}/generated/cover_letters/{id}.pdf`.

### 5.3 LLM Client Layer (AWS Bedrock & BYO Keys)
Located in `backend/app/core/llm/`:
- **Provider Router:** Built on LiteLLM.
- **Platform Provider:** AWS Bedrock (`bedrock/us.anthropic.claude-sonnet-4-6`) with fallback to Gemma 3 27B (`bedrock/google.gemma-3-27b-it`).
- **Bedrock Mantle Endpoint:** Exposes wider foundation model catalogs through an OpenAI-compatible interface using cached 12-hour IAM-derived bearer tokens.
- **BYO Key Support:** Users can supply custom OpenAI, Groq, Gemini, or OpenRouter keys encrypted at rest.
- **Structured Output:** Strictly enforced through JSON schema prompts and Pydantic validation via `complete_with_structured_output()`.
- **Per-User Monthly Budget Enforcement:**
  - Configured by `LLM__USER_MONTHLY_BUDGET_USD` (default $5.0; `<= 0` disables).
  - Spend is computed across the calendar month (UTC) covering all resume, cover letter, and agent step tokens (`token_cost_service`).
  - Over-budget calls raise `LLMBudgetExceededError`, mapped to **HTTP 402 Payment Required** (`LLM_BUDGET_EXCEEDED`) with limit, spent, and reset date.
  - Background workers fail over-budget applications terminally (`FAILED`) with an explanatory note, without retry, and skip review jobs quietly.
- **Dependency Version Caps & Rationale:**
  - `litellm>=1.40.0,<1.81`: In litellm >= 1.81, `cost_per_token` returns `(0.0, 0.0)` for unmapped models instead of raising an exception. This defeats the local fallback price table in `runtime/usage.py` and causes over-budget users to get unmetered free LLM usage.
  - `spacy>=3.7.0,<3.8`: In spaCy 3.8 + `en_core_web_sm` 3.8, the NER model tags "Easy Apply" as a `PERSON` entity, producing false-positive PII gate blocks during skill distillation.

### 5.4 Browser Automation & Platform Integrations
Located in `backend/app/core/automation/`:
- **Core Technology:** `browser-use` Agent built on Playwright.
- **Platform Plugins (`JobPlatform` ABC):** Implementations for LinkedIn, Indeed, and Glassdoor (`search`, `scrape_details`, `apply`, `login`).
- **Session Replay:** Browser automation loads an encrypted `storage_state` (cookies and local storage) imported via `/api/v1/platform-sessions`. Validates session domain coverage via `session_covers_domain`.
- **Gating:** Live execution is governed by `BROWSER__LIVE_APPLY`. When false, the worker executes a safe placeholder check.
- **Multilingual Safety:** Tool-level password refusal casefolds and normalizes prompts across 15+ languages while allowing 2FA/verification one-time codes.

### 5.5 Self-Evolving Evaluation Harness
Located in `backend/app/core/harness/`:
- **Judge (`judge.py`):** Uses an LLM auditor to evaluate final screenshots and URLs, returning an independent `RunVerdict` (`success`, `partial`, `failed`).
- **Diagnose (`diagnose.py`):** Maps execution signals to a failure taxonomy of classes (`CAPTCHA_WALL`, `TWOFA_REQUIRED`, `ANTIBOT_BLOCK`, `LOGIN_FAILED`, `DOM_DRIFT`, `FIELD_MISSING`, `SESSION_EXPIRED`, etc.).
- **Per-User Distillation & Skills (`distil.py`, `skills.py`):**
  - `DomainSkill` models inherit `TenantMixin` and are strictly partitioned per user (`user_id`). One user's navigation heuristics or poisoned skills never influence another user's agent runs.
  - `load_skills(db, user_id, domain)` loads only the caller's skills.
  - Feedback updates ignore foreign skill IDs.
  - Skill guidance is capped at 500 characters, stripped of C0/C1 control and Unicode format characters, and enclosed in untrusted fences with nested fence neutralization.
  - Skills falling to $\le -3$ auto-retire.
- **Live Migration Deploy Note (0008):** Migration `0008` adds `user_id` to `domain_skills` and wipes unowned legacy global rows. Before running migration `0008` on live databases (such as Neon PostgreSQL), operators must count and back up `domain_skills` via `SELECT count(*) FROM domain_skills;`.
- **System Monitoring (`anomaly.py`):** Runs periodically to detect anomalous failure rates or queue backlogs, logging them to `system_issues`.

---

## 6. Data Flow & Lifecycle Sequences

### 6.1 Job Discovery & Scoring Flow
```
User Search Query (React UI)
  │
  ├─► POST /api/v1/jobs/search
  │     │
  │     ├─► JobSearchService.search_jobs()
  │     │     ├─► Instant Exa AI Semantic Search (synchronous HTTP return)
  │     │     ├─► Async Platform Search (LinkedIn, Indeed, Glassdoor offloaded to Arq worker search_boards)
  │     │     │     └─► Worker Heartbeat Fallback: checks arq:queue:health-check (60s);
  │     │     │           if worker is offline or enqueue fails, falls back inline bounded
  │     │     ├─► In-flight search deduplication via Redis status hash (search_id)
  │     │     └─► Returns immediate JobSearchResponse (Exa jobs + pending_boards + search_id)
  │     │
  │     ├─► Worker runs platform scrapers concurrently under Semaphore(max_parallel)
  │     │     ├─► Emits "job_search_progress" WebSocket events per board (done|failed|timeout)
  │     │     └─► Emits "job_search_complete" event with total counts and warnings
  │     │
  │     └─► Frontend BoardSearchChips reflect real-time progress and invalidate jobs cache
  │
  └─► User opens JobDrawer -> POST /api/v1/jobs/{id}/analyze
        └─► Runs ResumeScorer against target resume -> returns breakdown
```

### 6.2 Application Submission Modes (`autonomous`, `review`, `batch`)
```
Application Created (POST /api/v1/applications)
  │
  ▼
Check apply_mode setting:
  │
  ├── "autonomous" ──► Status: QUEUED ──► Enqueued immediately to Arq
  ├── "review"     ──► Status: PENDING_REVIEW ──► Staged for single user approval
  └── "batch"      ──► Status: PENDING_REVIEW ──► Staged for bulk approval
                          │
                          ▼
             User clicks "Approve" (or "Bulk Approve")
                          │
                          ▼
                   Status: APPROVED ──► Enqueued to Arq apply_to_job
                          │
                          ▼
                  Arq Worker picks up task:
                    1. Verifies pre-apply ATS threshold (score >= UserSettings.min_ats_score)
                    2. Status: APPLYING (emits WebSocket progress)
                    3. Runs browser apply agent (browser-use + Playwright)
                    4. Status: APPLIED + records timestamp
                    5. Enqueues harness review_application_run job
```

### 6.3 CAPTCHA/2FA Intervention Rendezvous
```
Worker Apply Agent hits challenge (CAPTCHA / 2FA)
  │
  ├─► Publishes "intervention_required" event to Redis pub/sub
  │     └─► WebSocket forwards to Frontend -> Displays InterventionModal
  │
  ├─► Worker executes: BLPOP intervene:{application_id} (timeout 300s)
  │     │
  │     │ (Worker pauses execution, holding browser open)
  │     │
  │     └─► User enters verification code in UI
  │           └─► POST /api/v1/applications/{id}/intervention
  │                 └─► API executes: RPUSH intervene:{application_id}
  │
  └─► Worker unblocks, receives code, injects into browser, and resumes run
```

---

## 7. API Surface & Endpoint Contracts

All routes are mounted under `/api/v1` except for `/health`, `/metrics`, and `/ws`:

| Method | Path | Auth Guard | Description |
|---|---|---|---|
| `POST` | `/api/v1/auth/register` | Rate-limited | Create an account per `REGISTRATION_MODE` (invite code, terms + 18+ attestation, CAPTCHA when enabled); with verification on returns `201 {email_verification_required: true}` and no tokens |
| `POST` | `/api/v1/auth/login` | Rate-limited | OAuth2 password login, returns access token + sets refresh cookie. `403 EMAIL_NOT_VERIFIED`, `429 ACCOUNT_TEMPORARILY_LOCKED` |
| `POST` | `/api/v1/auth/verify-email` | Rate-limited | Redeem a single-use verification token (does not sign in); `400 VERIFICATION_TOKEN_INVALID` |
| `POST` | `/api/v1/auth/resend-verification` | Rate-limited | Always `202 {sent: true}` (no enumeration); CAPTCHA when enabled |
| `POST` | `/api/v1/auth/refresh` | Public (Cookie) | Rotates refresh token and issues new access token |
| `POST` | `/api/v1/auth/logout` | Public (Cookie) | Revokes refresh token family and clears cookie |
| `POST` | `/api/v1/auth/forgot-password`| Rate-limited | Sends password reset email (enumeration-safe) |
| `POST` | `/api/v1/auth/reset-password` | Rate-limited | Redeems single-use token, resets password, revokes sessions |
| `GET`  | `/api/v1/auth/me` | Bearer Token | Returns current authenticated user |
| `PATCH` | `/api/v1/auth/me` | Bearer Token | Update the display name |
| `POST` | `/api/v1/auth/change-password` | Bearer + Rate | Verify the current password (respects lockout), store the new hash, revoke every refresh token, void outstanding reset links, stamp the session epoch, then issue a fresh session |
| `GET`  | `/api/v1/auth/ws-ticket` | Bearer Token | Generates short-lived single-use WebSocket ticket (its `jti` is claimed atomically in Redis on connect) |
| `DELETE`| `/api/v1/auth/account` | Bearer Token | Soft-deletes user account (30-day grace period, then permanent worker purge; typed-email confirm in UI, no restore path) |
| `POST` | `/api/v1/jobs/manual` | Bearer + Rate | Add a job by pasting its posting (`platform='manual'`; the URL is never fetched) |
| `GET`  | `/api/v1/account/export` | Bearer + Rate (3/h) | Stream the GDPR export zip (`data.json` + stored files) |
| `GET`  | `/api/v1/meta/features` | Public | Feature flags, `captcha_site_key`, `email_verification_required`, terms version |
| `POST` | `/api/v1/jobs/search` | Bearer + Rate | Cross-platform and semantic job search (Exa synchronous, boards enqueued) |
| `GET`  | `/api/v1/jobs/search/{search_id}` | Bearer Token | Poll status and board progress of background search |
| `GET`  | `/api/v1/jobs` | Bearer Token | Paginated job listings for tenant (wired to UI Pager) |
| `GET`  | `/api/v1/jobs/{id}` | Bearer Token | Retrieve single job detail |
| `POST` | `/api/v1/jobs/{id}/analyze` | Bearer Token | Multi-factor ATS match analysis against resume |
| `DELETE`| `/api/v1/jobs/{id}` | Bearer Token | Delete job listing and associated applications |
| `POST` | `/api/v1/applications` | Bearer + Rate | Create application and dispatch by apply mode |
| `POST` | `/api/v1/applications/batch` | Bearer + Rate | Batch create applications |
| `GET`  | `/api/v1/applications` | Bearer Token | List applications with pagination and status filters (wired to UI Pager) |
| `POST` | `/api/v1/applications/bulk-approve`| Bearer Token| Approve and enqueue multiple staged applications |
| `GET`  | `/api/v1/applications/{id}` | Bearer Token | Retrieve application detail |
| `PUT`  | `/api/v1/applications/{id}/approve` | Bearer Token| Approve staged application for submission |
| `POST` | `/api/v1/applications/{id}/cover-letter`| Bearer + Rate| Generate tailored cover letter |
| `GET`  | `/api/v1/applications/{id}/cover-letter/download` | Bearer Token | Download tailored cover letter (PDF/DOCX) |
| `POST` | `/api/v1/applications/{id}/intervention`| Bearer Token| Resolve pending CAPTCHA/2FA prompt |
| `PUT`  | `/api/v1/applications/{id}/status` | Bearer Token | Update application status and notes |
| `PATCH` | `/api/v1/applications/{id}/notes` | Bearer Token | Set or clear the user's own notes (`user_notes`); never changes status or the system note |
| `POST` | `/api/v1/resumes/upload` | Bearer Token | Upload PDF/DOCX resume (max 10MB) |
| `GET`  | `/api/v1/resumes` | Bearer Token | List all base and tailored resumes |
| `POST` | `/api/v1/resumes/generate` | Bearer + Rate | Generate tailored resume using LLM |
| `POST` | `/api/v1/resumes/{id}/score` | Bearer + Rate | Compute ATS score against job |
| `POST` | `/api/v1/resumes/{id}/optimize` | Bearer + Rate | LLM rewrite to improve ATS match score |
| `GET`  | `/api/v1/resumes/{id}/download` | Bearer Token | Materialize and stream PDF or DOCX file |
| `GET`  | `/api/v1/resumes/{id}/profile-data`| Bearer Token| Extract structured profile fields from resume |
| `GET`  | `/api/v1/analytics/dashboard` | Bearer Token | Top-level dashboard KPI statistics |
| `GET`  | `/api/v1/analytics/funnel` | Bearer Token | Application stage funnel counts |
| `GET`  | `/api/v1/analytics/ats-scores` | Bearer Token | ATS score distribution histogram |
| `GET`  | `/api/v1/analytics/llm-usage` | Bearer Token | Per-provider/model token and cost tracking |
| `GET`  | `/api/v1/analytics/llm-budget` | Bearer Token | User monthly budget limit, spend, remaining balance, reset timestamp |
| `GET`  | `/api/v1/analytics/timeline` | Bearer Token | 30-day activity timeline |
| `GET`  | `/api/v1/settings` | Bearer Token | Retrieve user settings |
| `PUT`  | `/api/v1/settings` | Bearer Token | Update apply mode, ATS threshold, platform toggles |
| `GET`  | `/api/v1/settings/llm-providers` | Bearer Token| Status of configured LLM providers |
| `POST` | `/api/v1/platform-sessions` | Bearer Token | Import encrypted platform browser storage state |
| `GET`  | `/api/v1/platform-sessions` | Bearer Token | List connected platform sessions (metadata only) |
| `DELETE`| `/api/v1/platform-sessions/{platform}`| Bearer Token| Remove stored session and cookies |
| `GET`  | `/api/v1/admin/system-issues` | Superuser | List harness-detected system issues |
| `WS`   | `/ws?ticket=...` | Ticket Guard | Real-time event and progress stream |
| `GET`  | `/livez`, `/readyz`, `/health` | Public | Liveness / readiness (DB and Redis) probes; `/readyz` backs the ALB target-group check |
| `GET`  | `/metrics` | Public/Bearer | Prometheus metrics (token-protected in production) |

---

## 8. Data Models & Schemas

The database schema comprises 19 SQLAlchemy 2.0 models (tables):

```mermaid
erDiagram
    User ||--o{ RefreshToken : owns
    User ||--o{ PasswordResetToken : owns
    User ||--o{ UserCredential : owns
    User ||--o| UserLLMConfig : owns
    User ||--o| UserSettings : owns
    User ||--o{ PlatformSession : owns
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
1. **`User` (`users`):** Tenant root. Holds email, Argon2id hashed password, active/superuser flags, and `deleted_at`.
2. **`RefreshToken` (`refresh_tokens`):** Stores SHA-256 token hash, `family_id` (UUID), `used` flag, `revoked` flag, and expiry.
3. **`PasswordResetToken` (`password_reset_tokens`):** Stores single-use SHA-256 token hash, `used_at` timestamp, and expiry.
4. **`UserCredential` (`user_credentials`):** Stores envelope-encrypted secrets (`llm_key`, `platform_cookies`) with associated `kek_id`.
5. **`UserLLMConfig` (`user_llm_configs`):** Stores per-user LLM routing preferences (preferred provider, fallback providers, default model).
6. **`UserSettings` (`user_settings`):** Stores user automation preferences (`apply_mode`, `max_parallel`, `min_ats_score`, `platforms_enabled`, `candidate_profile`).
7. **`PlatformSession` (`platform_sessions`):** Browser session verification metadata (`fingerprint_hash`, `last_verified_at`, `expires_at`).
8. **`Job` (`jobs`):** Discovered job listings. Unique on `(user_id, platform, platform_job_id)`.
9. **`Application` (`applications`):** Application submissions. Enforces unique partial index `(user_id, job_id)` for non-terminal states.
10. **`Resume` (`resumes`):** Base and tailored resumes. Stores storage keys for PDF/DOCX, ATS scores, and plain text.
11. **`LLMUsage` (`llm_usage`):** Per-call token counts, cost in USD, latency in milliseconds, and purpose classification.
12. **`RunTrajectory` (`run_trajectories`):** Execution step logs, screenshots, tokens, duration, and list of `skills_used`.
13. **`DomainSkill` (`domain_skills`):** Per-user site navigation and automation heuristics (inherits `TenantMixin` with `user_id` and unique `uq_domain_skill_user_version`).
14. **`RunVerdict`, `RunDiagnosis`, `SkillFeedback`, `SystemIssue`:** Harness evaluation verdicts, failure classifications, skill feedback, and system issues.
15. **`InviteCode` (`invite_codes`):** SHA-256 hashed invite codes with use limits, expiry and optional email binding (migration `0010`).
16. **`EmailVerificationToken` (`email_verification_tokens`):** hashed, single-use, expiring verification tokens; `users.email_verified_at` is backfilled for existing users (migration `0011`).

*Database Migrations:* Managed via Alembic with a single linear head at revision `0012` (`application_user_notes`: `applications.user_notes`, user-authored notes separate from system notes), chaining from `0011` (`email_verification`), `0010` (`beta_gating`), `0009` (`llm_purpose_browser_agent`), `0008` (`domain_skills_per_user`) and `0007` (`simulated_status`). All timestamps use `UTCDateTime` (naive UTC).

---

## 9. Infrastructure & Deployment

### 9.1 AWS Topology (v1 deployment)

The CDK app in `infra/` deploys four stacks in dependency order (`AutoApply-Prod-Base`, `-Data`, `-App`, `-Edge`) to `us-east-1`. Deploys are manual, driven by `infra/scripts/` (`preflight.sh`, `deploy.sh`, `rollback.sh`, `upload-spa.sh`, `create-invites.sh`); there is no CI/CD. Runbook: [docs/DEPLOY_AWS.md](docs/DEPLOY_AWS.md); every environment variable: [docs/ENV_REFERENCE.md](docs/ENV_REFERENCE.md).

```
Browser
  |  HTTPS
  v
CloudFront (+ WAF, CSP/HSTS response headers)
  |-- default behavior ---------> S3 SPA bucket (OAC); extensionless paths rewritten to /index.html
  |-- /api/*, /ws, /livez, /readyz, /health
  |        (no cache; client-IP and proto headers set by CloudFront Functions)
  v  VPC origin
Internal ALB (only CloudFront can reach it; target check /readyz)
  v
ECS Fargate (no NAT; public subnets, no inbound except from the ALB)
  |-- api service    : FastAPI/uvicorn (REST + WebSocket)
  |-- worker service : Arq worker (apply, board search, crons)
  '-- one-off tasks  : migrate (alembic), dbbootstrap (app DB role)
        |                    |                         |
        v                    v                         v
  RDS PostgreSQL 16   ElastiCache Valkey        S3 files bucket (SSE-KMS)
  (single AZ,         (TLS + AUTH: queue,       + Bedrock (task role) + SES
   verify-full TLS)    pub/sub, rate limits,
                       lockout counters)
```

- **Request path:** CloudFront terminates TLS and serves the SPA from S3. `/api`, `/ws` and the probe paths go through a CloudFront VPC origin to an internal ALB that fronts the `api` service. The app trusts the client-IP and proto headers only from VPC-CIDR peers (`PROXY__MODE=cloudfront`), which is how per-IP rate limits see the real client.
- **One image, four commands:** `docker/Dockerfile` with entrypoint commands `api`, `worker`, `migrate`, `dbbootstrap`. The CPU architecture (ARM64 default) comes only from `infra/cdk.json`.
- **Data stores:** RDS PostgreSQL 16 (app role `autoapply_app`; the `migrate`/`dbbootstrap` tasks use the RDS-managed master secret), ElastiCache Valkey for Arq, pub/sub, rate limiting and lockout, and an S3 bucket for files with strict per-tenant key prefixes.
- **Secrets and keys:** Secrets Manager holds app secrets (`autoapply/prod/app`, `db-app`, `redis-auth`, `exa`, `captcha`, `fernet`), injected by ECS at task start. KMS customer-managed keys encrypt RDS, Valkey, S3, logs and secrets, and `SECRETS__PROVIDER=kms` wraps per-user data keys with the data CMK (`core/secrets/kms.py`).
- **LLM and email:** Bedrock is called with the task role (no static keys); the fallback chain is pinned to Gemma because Mantle is denied by IAM. Mail goes through SES (`EMAIL__PROVIDER=ses`) with a configuration set for bounces and complaints.
- **Edge security:** WAF with per-IP rate rules, and the managed rule groups in **count mode** for the first week; CSP allows Turnstile (`challenges.cloudflare.com`) and nothing third-party for fonts (self-hosted). CloudTrail, an AWS Budget, anomaly detection and EventBridge security alerts live in the Base stack.
- **Boot gate:** with `ENVIRONMENT=production` the API and worker refuse to start if `Settings.production_problems()` or the secrets-provider check fails (placeholder hosts, real email provider missing, TLS to DB/Redis, spend ceiling, CAPTCHA pairing, parser isolation, lockout on).
- **Cost:** roughly $90-95 per month; no NAT gateway.

### 9.2 Legacy portable topology

Before the AWS target the project documented a low-cost Docker Compose stack (API and worker containers, Redis, Neon PostgreSQL, Cloudflare R2 and Caddy; `docker-compose.prod.yml`, `deploy/bootstrap.sh`). The code still supports it (`STORAGE__PROVIDER=s3` with an R2 endpoint, `SECRETS__PROVIDER=local`), but the AWS stack is the maintained deployment.

### 9.3 Public-Launch Flows

**Email verification** (`AUTH__REQUIRE_EMAIL_VERIFICATION`, true in AWS). Register returns `201 {email_verification_required: true, email}` and issues no tokens or cookie. A single-use token (stored hashed, 48 h TTL by default) is mailed as `{frontend_base_url}/verify-email#token=...`; the fragment keeps it out of server logs and referrers. `POST /auth/verify-email` redeems it atomically (`400 VERIFICATION_TOKEN_INVALID` for unknown, used or expired) and does not log the user in. Login before verification returns `403 EMAIL_NOT_VERIFIED`. `POST /auth/resend-verification` always answers `202` so it cannot enumerate accounts. Existing users were backfilled as verified by migration `0011`. Password-reset links use the same fragment scheme.

**CAPTCHA** (Cloudflare Turnstile, `CAPTCHA__*`). When a secret is configured, `captcha_token` is required on register, forgot-password and resend-verification; a missing or invalid token gives `400 CAPTCHA_FAILED`. `core/captcha.py` verifies against `siteverify` with a 5 s timeout and fails closed in production on an outage (`CAPTCHA_UNAVAILABLE`) and open elsewhere. `GET /meta/features` exposes the public `captcha_site_key`, and the SPA loads the widget lazily from `challenges.cloudflare.com`.

**Login lockout** (`LOCKOUT__*`: 8 failures in 900 s locks for 900 s). `services/login_lockout.py` counts failures in Redis under a hash of the normalized email whether or not the account exists. While locked, login returns `429 ACCOUNT_TEMPORARILY_LOCKED` even with the right password; a successful login clears the counter. If Redis is unreachable it fails open outside production and closed in production.

**Invite-only registration.** `REGISTRATION_MODE` is `open | invite | closed` (production defaults to `invite`; `open` needs `REGISTRATION_ALLOW_OPEN_IN_PROD=true`). Invite codes are stored as SHA-256 hashes and redeemed atomically (a single winner under concurrency). Registration also records terms acceptance, version and an 18+ attestation.

**GDPR export.** `GET /account/export` (3 per hour per user) builds the zip into a spooled temp file inside the tenant scope (`data.json` with profile, settings, résumés with text, jobs, applications with notes and history, LLM usage and platform-session metadata without cookie values, plus the stored résumé and cover-letter files) and then streams it after the DB session is released. A test fails if a new model is neither exported nor listed in `EXPORT_EXCLUDED`, and secrets and tokens are never exported.

**Retention cron.** `purge_retention` (Arq, daily 04:10 UTC) deletes run trajectories with their verdicts and diagnoses (90 days), screenshot files under the user prefix (30 days) and used or expired reset, verification and refresh tokens (7 / 7 / 30 days). LLM usage is kept for budgets. `purge_deleted_accounts` (03:30) hard-purges accounts past the 30-day deletion grace period. The `reap_stuck_applications` cron runs at minutes 5, 25 and 45.

**Error hygiene.** Domain errors that map to 5xx and are not in the curated code map return a generic message with their `code`; the original text is logged server-side only (`main.py`).

**Registration and résumé input.** Registration validates email syntax (`422` for malformed input). With email verification on, an existing address gets the same `201 {email_verification_required: true}` as a new one, and the owner receives an "account exists" email instead, so the endpoint is not an account-existence oracle. Résumé `template_id` is validated against `RESUME_TEMPLATES` in the request schema.

**Account self-service.** `PATCH /auth/me` edits the display name. `POST /auth/change-password` (`services/account_profile.py`) checks the lockout, verifies the current password (failures count toward lockout), rejects an unchanged password, takes a per-user row lock, then writes the new hash, marks unused reset tokens used, revokes all refresh tokens and stamps `session_epoch` so older access tokens are refused; the handler then issues a fresh session for the calling device.

**Résumé parser sandbox.** `core/documents/sandbox.py` runs `core/doc_extract.py` in a `spawn`-ed child process (Windows-compatible) with a 20 s timeout, kill on overrun, DOCX zip-bomb checks (uncompressed size and member count before parsing), a 40-page PDF cap, a 200,000-character text cap, a POSIX address-space cap (`PARSER__MAX_CHILD_MEMORY_BYTES`) and a concurrency semaphore (1 on the `api` task, 2 on the worker). Every failure maps to `422 RESUME_PARSE_FAILED` with a user-safe message. `PARSER__ISOLATION=inline` exists for tests only and is rejected in production.

**Manual jobs.** `POST /jobs/manual` stores a pasted posting with `platform='manual'`. The optional URL must be http/https and is never fetched server-side (no SSRF). Dispatch and the apply runtime treat manual jobs as manual-only, so they can never reach live apply; the user opens the posting, applies by hand and marks the application applied.

**Spend and abuse controls (v1 posture).** Per-user ($2) and platform ($50, fail-closed) monthly LLM budgets, a per-user daily Exa quota, request body limits (256 KiB general, 10 MiB upload), per-IP rate limits, and the `FEATURES__*` kill switches for board search and session import.


---

## 10. Observability & Monitoring

1. **Structured Logging:** Configured via `structlog`. Outputs JSON in staging/production with request context (`trace_id`, `user_id`, `path`).
2. **Prometheus Metrics (`/metrics`):**
   - In production, protected by constant-time bearer token authorization (`METRICS_TOKEN`).
   - Tracks application volume, browser action durations, queue backlogs, LLM latency histograms, token counters, and USD spend.
3. **Error Monitoring:** Sentry integrated into both FastAPI web handlers and background Arq tasks (activated via `SENTRY_DSN`).
4. **Probes:** `/livez` is a process check; `/readyz` (and the legacy `/health`) verify database connectivity (`SELECT 1`, HTTP 503 if down) and Redis reachability. In AWS, `/readyz` is the ALB target-group health check, and CloudWatch alarms cover unhealthy targets, task counts, RDS, Valkey, CloudFront 5xx, the worker heartbeat (the `monitor_system_health` cron logs every 15 minutes) and the AWS Budget.

---

## 11. Enterprise MVP Roadmap & Operational Guide

### Completed Production Capabilities
- Multi-tenant tenant filtering with automated context injection (`do_orm_execute`).
- Argon2id password authentication, rotating refresh cookies, reuse detection, and enumeration-safe password reset.
- Complete job discovery pipeline with Exa AI semantic search.
- Multi-factor ATS scoring and automated tailored document generation (PDF/DOCX).
- ApplyMode dispatching (`autonomous`, `review`, `batch`) and bulk review operations.
- Real-time WebSocket event streaming and CAPTCHA/2FA intervention handling.
- Self-evolving harness with independent LLM judge, failure diagnosis, and PII-gated skill distillation.
- Automated GDPR account purge, self-serve data export, and a daily retention cron.
- Invite-only registration, email verification, Turnstile CAPTCHA and per-email login lockout (section 9.3).
- Process-isolated resume parsing and manual job entry.
- AWS deployment via CDK (section 9.1).

### Roadmap to Enterprise Release
1. **Live Browser Spike Execution:** Validate real Chromium headful runs using `scripts/spike_apply.py` on an Xvfb-enabled worker host.
2. **Platform Capture UX:** Build a frontend assisted-login flow allowing users to import browser `storage_state` files directly or capture sessions in an embedded browser.
3. **Platform Posture & Rate Pacing:** Configure per-platform delays, human-like typing jitter, and residential proxy rotation before flipping `BROWSER__LIVE_APPLY=true`.
4. **Owner-side launch items:** domain, SES production access, Exa key, legal text and the deploy go-ahead (see `MASTER_AUDIT_AND_COMPILATION_REPORT.md`, audit closure table).
5. **Deferred:** billing (Stripe), live auto-apply and board search.
