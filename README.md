# AutoApply AI | AI Job-Search Copilot

<p align="center">
  <img src="https://img.shields.io/badge/backend-FastAPI-0f766e" alt="FastAPI">
  <img src="https://img.shields.io/badge/frontend-React%2018%20%2B%20Vite-2563eb" alt="React 18 and Vite">
  <img src="https://img.shields.io/badge/python-3.11+-1d4ed8" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/database-PostgreSQL%2016%20%7C%20SQLite-336791" alt="Database">
  <img src="https://img.shields.io/badge/cloud-AWS%20CDK-ff9900" alt="AWS CDK">
  <img src="https://img.shields.io/badge/v1-invite--only%20beta-f59e0b" alt="Invite-only v1">
</p>

AutoApply AI is a multi-tenant **AI job-search copilot**. It finds real postings (Exa semantic search), scores your resume against them with an ATS engine, tailors resumes and cover letters with an LLM, and tracks every application through a pipeline. In v1 **you submit the application yourself**: the app opens the posting and you mark it applied.

**Honest status of auto-apply.** Browser-driven auto-apply (`browser-use` + Playwright) is built and unit/integration tested, but it has never been run against a live site and is **off in v1** (`BROWSER__LIVE_APPLY=false`). With it off, an automated run ends as `simulated` and is never counted as applied. Job-board scraping (LinkedIn, Indeed, Glassdoor) and platform-session import are built but disabled server-side (`FEATURES__BOARD_SEARCH=false`, `FEATURES__SESSION_IMPORT=false`).

**v1 posture.** Invite-only registration (`REGISTRATION_MODE=invite`), Exa-only search, manual apply flow, per-user $2 and platform $50 monthly LLM budgets, deployed on AWS (see [Deploying to AWS](#deploying-to-aws)).

## What It Does

### Working in v1

- **Job discovery (Exa):** semantic search for real postings with deduplication and a per-user daily quota. **Add a job manually** by pasting a posting (the URL is stored, never fetched).
- **ATS resume scoring:** multi-factor evaluation (keyword overlap, experience depth, education). Scores are 0-1 in the API and shown as percentages.
- **Resume and cover-letter tailoring:** LLM tailoring against a job description, rendered to PDF and DOCX from templates, with an in-app preview of the tailored text and authenticated download.
- **Application pipeline:** `pending_review`/`queued` -> `approved` -> `applying` -> `applied` -> `interview` -> `offer`/`rejected`, plus terminal `withdrawn`, `failed` and `simulated`, behind an enforced transition state machine. Tabs for every status, a notes editor, retry for failed or simulated runs, and a reaper cron for stuck rows.
- **Manual apply flow:** open the posting, apply on the employer's site, mark the application applied.
- **Analytics:** funnel, ATS score distribution, token usage and monthly budget progress, with live updates over WebSockets.
- **LLM budgets:** per-user monthly cap (`LLM__USER_MONTHLY_BUDGET_USD`, default $2) and a fail-closed platform cap (`LLM__PLATFORM_MONTHLY_BUDGET_USD`, default $50). Exceeding either returns HTTP 402.
- **Self-evolving evaluation harness:** post-run LLM judge, rule-based diagnosis, PII-scrubbed per-user skills and rolling anomaly detection (exercised by simulated runs until live apply is enabled).

### Public-launch features

- **Invite-only registration** with hashed invite codes with use limits and expiry (`REGISTRATION_MODE`), terms acceptance and an 18+ attestation.
- **Email verification:** unverified users cannot sign in; links use URL fragments (`/verify-email#token=...`); resend never reveals whether an account exists.
- **CAPTCHA:** Cloudflare Turnstile on register, forgot-password and resend-verification when a site key and secret are configured.
- **Login lockout:** 8 failures in 15 minutes locks the email for 15 minutes (Redis), whether or not the account exists.
- **GDPR:** self-serve data export (zip of `data.json` plus stored files, 3 per hour), account deletion with a 30-day grace period and permanent purge, and a daily retention cron (trajectories 90 days, screenshots 30 days, expired tokens).
- **Sandboxed resume parsing:** PDF/DOCX are parsed in a killable child process with timeout, page, zip-bomb and memory limits.
- **Responsive, accessible UI:** off-canvas sidebar and card tables on narrow screens, visible focus rings, WCAG AA text contrast, focus-trapping modals, per-route titles and SEO meta tags.
- **Security basics:** Argon2id passwords, rotating refresh-token families with reuse revocation, fail-closed row-level tenancy, envelope encryption (Fernet or AWS KMS), request body limits, per-IP rate limits and security headers/CSP at the edge.

### Built but off in v1

- Browser auto-apply and human-in-the-loop CAPTCHA/2FA intervention (`request_human_help` tool and Redis rendezvous), pending a live-browser validation spike.
- Multi-board discovery (LinkedIn, Indeed, Glassdoor) via Arq workers, and platform-session import (assisted login).

### Not built (deferred)

- Billing and plans (Stripe), live auto-apply at scale, and bring-your-own LLM keys in the UI.

## Architecture

```
Frontend (React 18 + Vite + TypeScript)
  |  Custom Design Tokens (CSS Variables) + TanStack Query + Zustand
  |
  +-- REST API (JWT Bearer Auth) --------------------------------+
  |                                                              |
  +-- WebSocket (/ws?ticket=...) <----------------------------+  |
                                                              |  |
Backend (FastAPI + Async SQLAlchemy 2.0)                      |  |
  |- API Layer (/api/v1) -- Auth, Jobs, Resumes, Applications |  |
  |- Ambient Multi-Tenancy (TenantMixin + do_orm_execute)     |  |
  |- Service Layer -- Orchestration, ATS scoring, Tailoring   |  |
  |- Storage Layer -- Isolated Local / Cloudflare R2 / S3     |  |
  |- Secrets Layer -- Envelope encryption (Fernet / KMS)      |  |
  |- Harness Layer -- LLM Judge, Failure Diagnosis, Skills    |  |
  |                                                           |  |
  v Enqueue                                                   |  |
Redis Cluster                                                 |  |
  |- Arq Job Queue (run_apply, purge_deleted_accounts)        |  |
  |- Pub/Sub Event Bridge (ws:user:{id}) ---------------------+  |
  '- Intervention Rendezvous (intervene:{application_id})        |
                                                                 |
Workers (Arq Tasks + browser-use + Playwright)                   |
  |- Browser Session Controller                                  |
  |- Evaluation Harness Runner ----------------------------------+
  v
Platform LLM (AWS Bedrock: Claude Sonnet 4.6 / Gemma 3 / Bedrock Mantle)
```

- **Backend:** FastAPI, SQLAlchemy 2.0 async, Pydantic v2, Redis, structlog, Prometheus
- **Frontend:** React 18, TypeScript, Vite — custom design-token UI (CSS variables + inline styles, zero heavyweight UI library dependencies), TanStack Query, Zustand, Recharts
- **Automation:** browser-use + Playwright for platform workflows
- **AI Engine:** AWS Bedrock via LiteLLM (default `bedrock/us.anthropic.claude-sonnet-4-6`), Bedrock Mantle OpenAI-compatible endpoint, and Gemma 3 (`bedrock/google.gemma-3-27b-it`) fallback chain. Everyone runs on the platform Bedrock credentials (the task role in AWS): the backend can resolve a per-user BYO key (`build_llm_client_for_user`), but no API endpoint stores one yet
- **Persistence:** PostgreSQL 16 (RDS in AWS; Alembic head `0012`) or SQLite (local development), Redis/Valkey for queue, pub/sub, rate limits and lockout

For a detailed breakdown, see [ARCHITECTURE.md](ARCHITECTURE.md).

## Quick Start

### Docker Compose (Recommended)

```bash
cp .env.example .env         # Configure AWS Bedrock or LLM keys
docker compose up --build
```

Development mode with hot reloading:

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

### Local Development

#### Backend

```bash
cd backend
python -m venv .venv
.venv\Scripts\activate       # Windows
# source .venv/bin/activate  # macOS/Linux
pip install -e ".[dev]"
uvicorn app.main:app --reload
```

#### Frontend

```bash
cd frontend
npm install
npm run dev
```

#### Worker (Separate Terminal)

```bash
cd backend
arq app.workers.tasks.WorkerSettings
```

### Default Endpoints

| Service | URL | Notes |
|---|---|---|
| Frontend SPA | `http://localhost:3000` | Vite Dev Server |
| Backend API | `http://localhost:8000` | FastAPI Root |
| API Interactive Docs | `http://localhost:8000/docs` | OpenAPI / Swagger UI |
| Health Check | `http://localhost:8000/health` | Readiness probe (DB + Redis check) |
| Prometheus Metrics | `http://localhost:8000/metrics` | Bearer token authenticated |
| Redis Server | `localhost:6379` | Queue, Pub/Sub, Rendezvous |

## Configuration

Copy `.env.example` to `.env`. The default platform LLM is AWS Bedrock, authenticated via the standard AWS credential chain (environment variables, `~/.aws`, or an IAM instance role) — no API key is stored per user.

The frontend SPA communicates with the backend via `VITE_API_BASE_URL` (defaults to `/api/v1` through the local Vite proxy, or set e.g. `http://localhost:8000/api/v1`).

```env
# Database
DATABASE_URL=sqlite+aiosqlite:///data/db/autoapply.db
# DATABASE_URL=postgresql+asyncpg://user:pass@host/autoapply?ssl=require
REDIS_URL=redis://localhost:6379/0

# LLM — AWS Bedrock & Bedrock Mantle
LLM__PREFERRED_PROVIDER=bedrock
LLM__DEFAULT_MODEL=bedrock/us.anthropic.claude-sonnet-4-6
LLM__BEDROCK_REGION=us-east-1
LLM__MANTLE_API_BASE=https://bedrock-mantle.us-east-1.api.aws/v1
LLM__FALLBACK_PROVIDERS=["mantle/openai.gpt-oss-120b","bedrock/google.gemma-3-27b-it"]
LLM__USER_MONTHLY_BUDGET_USD=2.0 # Per-user monthly cap in USD (UTC calendar month; <=0 disables)
LLM__PLATFORM_MONTHLY_BUDGET_USD=50.0 # Platform-wide cap (fail-closed in production)
AWS_ACCESS_KEY_ID=            # or leave blank to use ~/.aws / instance role
AWS_SECRET_ACCESS_KEY=

# Storage & Encryption
STORAGE__PROVIDER=local       # 'local' or 's3' (Cloudflare R2 / AWS S3)
SECRETS__PROVIDER=local       # 'local' (Fernet) or 'aws_kms'
SECRETS__APP_KEYS=            # Comma-separated Fernet keys for local provider

# Application Policy
APPLY_MODE=review              # autonomous | review | batch
# ATS threshold is configured per-user (UserSettings.min_ats_score)
ENVIRONMENT=development

# Browser Automation
BROWSER__HEADLESS=true
BROWSER__MAX_PARALLEL=3
BROWSER__LIVE_APPLY=false     # Toggle for live automated submissions
```

### Apply Modes

| Mode | Behavior |
|---|---|
| `review` | Applications are created as `pending_review`; user approves before submission |
| `autonomous` | Applications are enqueued immediately for automated submission |
| `batch` | Applications are queued in bulk; user reviews and approves the batch |

## API Surface

All routes are mounted under `/api/v1` (authentication routes are public; other endpoints require JWT Bearer authorization):

### Authentication & Sessions
```http
POST   /api/v1/auth/register             # Create account (invite code, terms, CAPTCHA when enabled)
POST   /api/v1/auth/verify-email         # Redeem single-use verification token
POST   /api/v1/auth/resend-verification  # Always 202 (no enumeration)
POST   /api/v1/auth/login                # OAuth2 password login -> access token + httpOnly refresh cookie
POST   /api/v1/auth/refresh              # Rotate refresh token family
POST   /api/v1/auth/logout               # Revoke current refresh token family
POST   /api/v1/auth/forgot-password      # Request password-reset link (no account enumeration)
POST   /api/v1/auth/reset-password       # Redeem single-use token, set new password
GET    /api/v1/auth/me                   # Get authenticated user profile
PATCH  /api/v1/auth/me                   # Update the display name
POST   /api/v1/auth/change-password      # Verify current password, revoke other sessions, return a fresh session
GET    /api/v1/auth/ws-ticket            # Generate a single-use, short-lived ticket for WebSocket auth
DELETE /api/v1/auth/account              # Soft-delete account (30-day grace, permanent worker purge; typed confirm, no restore)
```

### Jobs & Discovery
```http
POST   /api/v1/jobs/search               # Search Exa (sync); boards only when FEATURES__BOARD_SEARCH is on
POST   /api/v1/jobs/manual               # Add a job by pasting a posting
GET    /api/v1/jobs/search/{search_id}   # Poll status and board progress of background discovery
GET    /api/v1/jobs                      # List discovered jobs (paginated with Pager, filtered)
GET    /api/v1/jobs/{id}                 # Get job details and analysis
POST   /api/v1/jobs/{id}/analyze         # Trigger ATS match analysis against user resume
DELETE /api/v1/jobs/{id}                 # Delete job record
```

### Application Pipeline
```http
POST   /api/v1/applications              # Create application for job
POST   /api/v1/applications/batch        # Batch create applications
GET    /api/v1/applications              # List applications (paginated with Pager, filterable)
GET    /api/v1/applications/{id}         # Get application details with timeline
PUT    /api/v1/applications/{id}/approve  # Approve application for submission
POST   /api/v1/applications/bulk-approve  # Bulk approve pending applications
PUT    /api/v1/applications/{id}/status   # Manually update lifecycle status
PATCH  /api/v1/applications/{id}/notes    # Set or clear the user's own notes (never touches status or system notes)
POST   /api/v1/applications/{id}/cover-letter  # Generate tailored cover letter
GET    /api/v1/applications/{id}/cover-letter/download # Download cover letter (PDF/DOCX)
POST   /api/v1/applications/{id}/intervention  # Submit response to CAPTCHA/2FA prompt
DELETE /api/v1/applications/{id}         # Delete application record
```

### Resumes & Documents
```http
POST   /api/v1/resumes/upload            # Upload resume file (PDF, DOCX via pypdf)
GET    /api/v1/resumes                   # List uploaded/tailored resumes
GET    /api/v1/resumes/{id}              # Get resume metadata and parsed structure
GET    /api/v1/resumes/{id}/profile-data # Extracted structured profile data
POST   /api/v1/resumes/generate          # Generate tailored resume for job
POST   /api/v1/resumes/{id}/score        # Calculate ATS score breakdown
POST   /api/v1/resumes/{id}/optimize     # Optimize content for target keywords
GET    /api/v1/resumes/{id}/download     # Download formatted PDF or DOCX
DELETE /api/v1/resumes/{id}              # Delete resume record
```

### Account & Meta
```http
GET    /api/v1/account/export            # Stream the GDPR export zip (3/hour)
GET    /api/v1/meta/features             # Feature flags, captcha_site_key, email_verification_required
```

### Analytics & Reporting
```http
GET    /api/v1/analytics/dashboard       # High-level aggregate metrics
GET    /api/v1/analytics/funnel          # Lifecycle stage conversion funnel
GET    /api/v1/analytics/ats-scores      # ATS match score histogram
GET    /api/v1/analytics/llm-usage       # Token usage and estimated cost tracking
GET    /api/v1/analytics/llm-budget      # Monthly LLM budget limit, spend, remaining, reset date
GET    /api/v1/analytics/timeline        # Daily activity and submission timeline
```

### User Settings & Preferences
```http
GET    /api/v1/settings                  # Retrieve user preferences
PUT    /api/v1/settings                  # Update preferences (apply mode, min score)
GET    /api/v1/settings/llm-providers    # Provider availability and active defaults
```

### Platform Sessions (Assisted Login)
```http
POST   /api/v1/platform-sessions         # Store encrypted browser storage state
GET    /api/v1/platform-sessions         # List active connected platform sessions
DELETE /api/v1/platform-sessions/{platform}  # Disconnect and revoke session
```

### System Administration & Harness
```http
GET    /api/v1/admin/system-issues       # List detected harness issues (superuser)
POST   /api/v1/admin/system-issues/{id}/resolve  # Mark system issue resolved
```

### Real-Time & Monitoring
```http
WS     /ws?ticket=...                    # WebSocket live updates and intervention prompts
GET    /livez | /readyz | /health        # Liveness and readiness probes (DB + Redis checks)
GET    /metrics                          # Prometheus metrics (Bearer token auth)
```

## Repository Layout

```
backend/app/
  api/            # FastAPI route definitions (v1) + WebSocket endpoint
  config/         # Pydantic BaseSettings, constants, and logging configuration
  core/           # Domain logic engines:
    ats/          # Multi-factor ATS scoring engine and keyword extraction
    automation/   # browser-use and Playwright automation drivers and platforms
    documents/    # PDF/DOCX parsing (process sandbox), Jinja2 rendering, WeasyPrint generation
    captcha.py    # Turnstile verification
    doc_extract.py# Hostile-input-safe text extraction
    harness/      # Evaluation harness: LLM judge, diagnostic engine, skills, issues
    job_discovery/# Multi-platform scrapers (LinkedIn, Indeed, Glassdoor) + Exa AI
    llm/          # Bedrock, Mantle, and LiteLLM abstraction layer
    matching/     # Candidate-to-job matching algorithms and embeddings
    secrets/      # Key encryption providers (Fernet, KMS) and credential store
    storage/      # Storage abstraction layer (Local filesystem, Cloudflare R2 / S3)
  db/             # Session factories, Redis pool, base models, tenant filtering
  models/         # 19 SQLAlchemy models (User, tokens, InviteCode, UserSettings,
                  # UserCredential, PlatformSession, Job, Application, Resume, LLMUsage,
                  # and the harness tables)
  schemas/        # Pydantic request and response schemas
  services/       # Business orchestration services
  workers/        # Arq background worker tasks and queue settings

frontend/src/
  components/     # Modular UI components (Layout, Jobs, Applications, Resumes, Common)
  hooks/          # Custom React hooks (useJobs, useApplications, useWebSocket, etc.)
  pages/          # Application views (Dashboard, Jobs, Applications, Resumes, Settings, etc.)
  services/       # Axios API client with automatic token refresh interceptor
  store/          # Zustand state stores (useAuthStore, useAppStore, useUiStore)
  styles/         # Design token CSS definitions (theme.css)
  types/          # TypeScript interface definitions

templates/        # HTML/CSS Jinja2 templates for resume and cover letter compilation
infra/            # AWS CDK app (TypeScript) + manual deploy scripts in infra/scripts
deploy/           # Legacy portable-VPS bootstrap script
docs/             # Operational breadcrumbs, architectural notes, design decisions
docker/           # Production and development Docker configurations
```

## Development Commands

```bash
# Backend Testing & Code Quality
cd backend
pytest tests/ -q                    # Complete suite: 1901 passed, 7 skipped (SQLite default)
# Opt-in full suite on PostgreSQL 16 (1908 passed, verified 2026-11-30):
# AUTOAPPLY_TEST_DATABASE_URL=postgresql+asyncpg://postgres:t@localhost:55432/autoapply_test pytest tests/ -q -o asyncio_default_test_loop_scope=session
ruff check app tests scripts        # Lint Python codebase
ruff format app tests scripts       # Format Python codebase
mypy app                            # Static type validation (clean, 192 files)

# Frontend Testing & Code Quality
cd frontend
npm test                            # Vitest component & hook suite (698 tests across 84 files)
npx tsc --noEmit                    # Type check

# Infrastructure (CDK)
cd infra
npm test                            # Jest (113 tests)
npx cdk synth --quiet               # Offline synth with cdk-nag, clean
npm run lint                        # ESLint validation
npm run build                       # Production Vite build

# Browser end-to-end (Playwright; needs a running local stack, see frontend/e2e/README.md)
cd frontend
E2E_MAIL_LOG=<dev api log> npm run e2e:local   # 28 tests: auth, product, responsive
```

## Status & Roadmap

### Shipped
- Multi-tenant authentication: Argon2id, rotating refresh families, password reset, email verification, CAPTCHA, login lockout and invite-only registration.
- Fail-closed row-level multi-tenancy (`TenantMixin` + `TenantScopeError`), per-user domain skills, and envelope-encrypted credentials.
- Exa job discovery with quotas, manual job entry, ATS scoring, resume/cover-letter tailoring and export.
- Application pipeline with a state machine, manual apply flow, user notes kept separate from system notes (`applications.user_notes`), retry and a stuck-row reaper.
- Account self-service: profile (display name) and change-password (revokes other sessions and outstanding reset links), in Settings.
- Committed Playwright e2e suite for a local stack (`frontend/e2e/local`, 28 tests) plus a deployed-stack smoke project.
- Per-user and platform LLM budgets, AWS Bedrock with a fallback chain.
- GDPR export, account deletion and a retention cron; process-sandboxed resume parsing.
- Responsive, WCAG-aware UI shell with SEO metadata.
- AWS CDK deployment (ECS Fargate, RDS, Valkey, S3, SES, CloudFront/WAF, KMS, CloudTrail, Budgets), reviewed offline (jest + cdk-nag).

### Owner-pending before launch
Domain, SES production access, Exa API key, legal text (terms, privacy, AUP, subprocessors), brand name, an AWS deploy profile and go-ahead, and committing the working tree. See the audit closure table in [MASTER_AUDIT_AND_COMPILATION_REPORT.md](MASTER_AUDIT_AND_COMPILATION_REPORT.md).

### Deferred
- Stripe billing, live browser auto-apply (needs the real-browser spike, a headful host and a browser-isolated worker image), and job-board search.
- CI/CD (deploys are manual by decision). Nothing has been deployed to AWS yet; the CDK app is verified offline only.

## Responsible Use

This software automates hiring workflows, handles sensitive personal data, and interacts with third-party web platforms.

- Always review AI-generated resumes and cover letters prior to final submission.
- Comply with all platform terms of service, rate limits, and automation policies.
- Safeguard your stored credentials, session tokens, and personal profile information.
- Maintain human-in-the-loop review mode unless you have fully validated your automation pipelines.

## Documentation Index

- [ARCHITECTURE.md](ARCHITECTURE.md) — Comprehensive technical architecture, data flows, and schema definitions.
- [docs/SETUP_AND_BREADCRUMBS.md](docs/SETUP_AND_BREADCRUMBS.md) — Operational setup checklist and engineering breadcrumbs.
- [docs/DEPLOY_AWS.md](docs/DEPLOY_AWS.md) — Owner-run AWS deployment runbook.
- [docs/ENV_REFERENCE.md](docs/ENV_REFERENCE.md) — Every environment variable, with production checks and AWS values.
- [infra/README.md](infra/README.md) — CDK app rules and the `cdk.json` context table.
- [MASTER_AUDIT_AND_COMPILATION_REPORT.md](MASTER_AUDIT_AND_COMPILATION_REPORT.md) — Audit closure and open items.
- [docs/BUG_LOG.md](docs/BUG_LOG.md) — Bugs found and fixed.

## Deploying to AWS

The production target is a CDK app in `infra/`: CloudFront (with WAF) serves the SPA from S3 and reaches the API through a VPC origin and an internal ALB; ECS Fargate runs `api` and `worker` from one image (plus `migrate` and `dbbootstrap` one-off tasks); data lives in RDS PostgreSQL 16 and ElastiCache Valkey (TLS + AUTH) with S3 for files; secrets are in Secrets Manager with KMS customer-managed keys; Bedrock is used through the task role and SES sends mail. There is no NAT gateway; the estimated cost is about $90-95 per month.

Deploys are done by hand with the scripts in `infra/scripts/` (`preflight.sh`, `deploy.sh`, `rollback.sh`, `upload-spa.sh`, `create-invites.sh`); there is no CI/CD. See [docs/DEPLOY_AWS.md](docs/DEPLOY_AWS.md) for the runbook (including CAPTCHA and email-verification setup), [docs/ENV_REFERENCE.md](docs/ENV_REFERENCE.md) for every environment variable, and [ARCHITECTURE.md](ARCHITECTURE.md#9-infrastructure--deployment) for the topology.
