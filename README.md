# AutoApply AI

AutoApply AI is a multi-tenant AI job-search copilot. It discovers job postings through Exa semantic search or manual entry, scores resumes against postings with an ATS engine, tailors resumes and cover letters using AWS Bedrock, and tracks applications through a state-machine pipeline with live WebSocket updates.

> **Status:** v1 is an invite-only copilot where the user opens each posting and submits the application manually. The live browser-apply engine (`browser-use` 1.0.11) is built and tested against an offline synthetic test bed, but it is OFF in v1 (`BROWSER__LIVE_APPLY=false`) and gated on process isolation plus infrastructure work (Lane G) before any real-site use. Job-board search and platform-session import are disabled server-side (`FEATURES__BOARD_SEARCH=false`, `FEATURES__SESSION_IMPORT=false`).

<p>
  <img src="https://img.shields.io/badge/Python-3.11-3776ab" alt="Python 3.11">
  <img src="https://img.shields.io/badge/FastAPI-009688" alt="FastAPI">
  <img src="https://img.shields.io/badge/React-18-61dafb" alt="React 18">
  <img src="https://img.shields.io/badge/TypeScript-3178c6" alt="TypeScript">
  <img src="https://img.shields.io/badge/AWS%20CDK-ff9900" alt="AWS CDK">
</p>

## Features

### Working in v1

- **Job discovery and manual entry:** Exa semantic search with deduplication and a per-user daily quota (`EXA__DAILY_SEARCHES_PER_USER`, default 25), plus manual job entry where the posting URL is stored and never fetched.
- **ATS resume scoring:** Multi-factor scoring and keyword extraction backed by spaCy (`en_core_web_sm`). Scores are stored on a 0-1 scale in the API and displayed as percentages in the UI.
- **Resume and cover-letter tailoring:** LLM tailoring against a job description, rendered to PDF (WeasyPrint) and DOCX (`python-docx`) from Jinja2 templates in `templates/`, with authenticated downloads.
- **Application pipeline and manual apply:** Enforced status state machine (`queued` / `pending_review` -> `approved` -> `applying` -> `applied` / `unconfirmed` -> `interview` -> `offer` / `rejected`, plus `withdrawn`, `failed`, and `simulated`, which end a run but can be retried with `POST /api/v1/applications/{id}/retry`). Users open the employer posting externally and mark it applied. User notes (`applications.user_notes`) are kept separate from system notes, and a scheduled reaper handles stuck rows.
- **Analytics and real-time updates:** Funnel metrics, ATS score distribution, LLM token usage, and monthly budget tracking, with live progress pushed over WebSockets (`/ws?ticket=...`) backed by Redis pub/sub.
- **LLM spend caps:** Per-user monthly cap (`LLM__USER_MONTHLY_BUDGET_USD`, default $2) and a fail-closed platform cap (`LLM__PLATFORM_MONTHLY_BUDGET_USD`, default $50). Exceeding either returns HTTP 402.
- **Account lifecycle and GDPR:** Invite-only registration (`REGISTRATION_MODE=invite`) with SHA-256 hashed invite codes, terms and 18+ attestation, email verification (`AUTH__REQUIRE_EMAIL_VERIFICATION`), optional Cloudflare Turnstile CAPTCHA, per-account login lockout (8 failures in 15 minutes), profile display-name and password change (revoking other sessions and unused reset links), GDPR data export zip (`GET /api/v1/account/export`, 3 per hour), soft-delete with a 30-day grace period and worker hard purge (`purge_deleted_accounts`), and a daily retention cron (`purge_retention`).
- **Sandboxed document parsing:** PDF and DOCX text extraction runs in a killable child process (`PARSER__ISOLATION=process`) with timeout, page, and zip-bomb caps, plus an address-space (memory) cap on POSIX hosts only.
- **Evaluation harness:** Post-run LLM judge, rule-based failure diagnosis, PII-gated per-user domain skills, and rolling anomaly detection. The judge, diagnosis, and skills steps run only after live engine runs (simulated runs record no trajectory), so in v1 only the anomaly cron is active and the rest is exercised by the test suite.
- **AWS CDK v2 infrastructure:** TypeScript CDK app in `infra/` defining ECS Fargate (`api` and `worker`), internal ALB behind a CloudFront VPC origin with WAF, RDS PostgreSQL 16, ElastiCache Valkey, S3, SES, Secrets Manager, and KMS, with manual deploy scripts in `infra/scripts/`. Verified offline via Jest and `cdk-nag`; nothing has been deployed to AWS yet.

### Built but off in v1

- **Live browser auto-apply engine:** Built under `backend/app/core/automation/runtime/` using `browser-use` 1.0.11 over CDP, with an engine-owned second CDP connection for `SubmitGuard`, `SubmissionWatcher`, egress checks, CAPTCHA guards, an isolated child process (A2), and a Redis human-in-the-loop rendezvous (`intervene:{application_id}`). Disabled via `BROWSER__LIVE_APPLY=false` (production boot rejects `true`); runs record a terminal `simulated` status and submit nothing.
- **Job-board scraping and session import:** LinkedIn, Indeed, and Glassdoor drivers under `backend/app/core/automation/platforms/` and encrypted platform-session storage (`/api/v1/platform-sessions`) are gated off server-side (`FEATURES__BOARD_SEARCH=false`, `FEATURES__SESSION_IMPORT=false`).
- **Per-user BYO LLM key resolution:** Backend factory (`build_llm_client_for_user`) resolves user-stored keys from `CredentialStore`, but no UI or endpoint stores them in v1; all calls run on platform AWS Bedrock credentials.

### Deferred

- **Production live auto-apply:** Blocked on the paused Lane G infrastructure work (Chrome-capable browser worker image, dedicated ECS browser service on queue `arq:browser`, egress security group, Redis AUTH/TLS validation, Linux/root isolation tests, and a production per-ATS egress allowlist).
- **Billing and plans:** Stripe integration and paid tiers.
- **BYO LLM keys in the UI:** User-facing key management.
- **AWS CI/CD:** AWS deployments are manual by design via `infra/scripts/`. `.github/workflows/` holds a GitHub Actions CI workflow and a manually triggered deploy reference for the legacy single-VPS target; neither deploys to AWS.

## Architecture

The backend is a FastAPI (Python 3.11) application with async SQLAlchemy 2.0, Pydantic v2, Alembic migrations (head `0013`), and Arq background workers on Redis. The frontend is a React 18, Vite, and TypeScript single-page application styled with custom CSS design tokens in `frontend/src/styles/theme.css` (no external component library), using TanStack Query for server state and Zustand for client state. The default LLM stack uses AWS Bedrock (`bedrock/us.anthropic.claude-sonnet-4-6`) with an ordered fallback chain (`LLM__FALLBACK_PROVIDERS`, default `mantle/openai.gpt-oss-120b` through the Bedrock Mantle endpoint when `LLM__MANTLE_API_BASE` is set, then `bedrock/google.gemma-3-27b-it`).

```mermaid
flowchart LR
  User["Browser / React 18 SPA"] --> CF["CloudFront + WAF"]
  CF -->|Static assets| S3SPA["S3 (SPA)"]
  CF -->|"/api, /ws, /livez, /readyz"| API["API (FastAPI)"]
  API --> PG["PostgreSQL 16 (RDS / SQLite dev)"]
  API --> Redis["Redis / Valkey"]
  API --> S3["S3 / Local Storage"]
  API -->|"Tailoring, cover letters"| Bedrock["LLM (AWS Bedrock)"]
  API -->|Job search| Exa["Exa search API"]
  Redis --> Worker["Arq Worker"]
  Worker --> PG
  Worker --> S3
  Worker --> Bedrock
  Worker -->|"Off in v1 (BROWSER__LIVE_APPLY=false)"| Engine["Isolated Browser Engine (browser-use 1.0.11 + Chrome)"]
```

For full system details, data flows, and schemas, see [ARCHITECTURE.md](ARCHITECTURE.md). For the live-apply engine, safety layers, outcome matrix, and test-bed campaign notes, see [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md). For AWS deployment topology and manual release scripts, see [docs/DEPLOY_AWS.md](docs/DEPLOY_AWS.md) and [infra/README.md](infra/README.md).

## Quick Start

### Docker Compose

Copy the example environment file and fill in your AWS Bedrock credentials (`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`; the Compose services do not mount `~/.aws`, so the containers cannot fall back to it) and optional `EXA_API_KEY`.

macOS / Linux:

```bash
cp .env.example .env
docker compose up --build
```

Windows PowerShell:

```powershell
Copy-Item .env.example .env
docker compose up --build
```

The containers do not run database migrations, and the runtime image ships without `alembic.ini`. Create the SQLite schema once before first use with the dev override, which mounts `./backend` (the database file lands in the shared `./data/db/`):

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml run --rm backend alembic upgrade head
```

Development mode with backend hot reload (`uvicorn --reload` and mounted `./backend`):

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

### Local Development

Prerequisites: Python 3.11 (the version the Docker images and CI use), the Pango system libraries WeasyPrint needs for PDF rendering (see the WeasyPrint installation guide for your OS), Node.js 20+, and a running Redis instance on `localhost:6379` (for example `docker compose up -d redis`).

On 64-bit Windows, install [MSYS2](https://www.msys2.org/) and run `pacman -S mingw-w64-ucrt-x86_64-pango` in its UCRT64 shell. If PDF rendering reports a missing `libgobject-2.0-0`, set `$env:WEASYPRINT_DLL_DIRECTORIES = 'C:\msys64\ucrt64\bin'` in the PowerShell session that starts the backend. Adjust the path for your installation. After installing the Python dependencies, run `python -m weasyprint --info` to verify the [native dependencies](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html#windows).

1. **Backend API** (start from the repository root; the commands `cd` into `backend/`):

   macOS / Linux:

   ```bash
   cp .env.example backend/.env
   cd backend
   python3.11 -m venv .venv
   source .venv/bin/activate
   pip install -e ".[dev]"
   python -m spacy download en_core_web_sm
   mkdir -p data/db
   alembic upgrade head
   uvicorn app.main:app --reload
   ```

   Windows PowerShell:

   ```powershell
   Copy-Item .env.example backend\.env
   cd backend
   py -3.11 -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -e ".[dev]"
   python -m spacy download en_core_web_sm
   New-Item -ItemType Directory -Force data\db | Out-Null
   alembic upgrade head
   uvicorn app.main:app --reload
   ```

2. **Background Worker** (separate terminal, from `backend/` with the virtual environment activated):

   ```bash
   arq app.workers.tasks.WorkerSettings
   ```

3. **Frontend SPA** (separate terminal, from `frontend/`):

   ```bash
   cd frontend
   npm install
   npm run dev
   ```

### Default Local Endpoints

| Service | URL | Notes |
| --- | --- | --- |
| Frontend SPA | `http://localhost:3000` | Vite dev server (proxies `/api`, `/health`, `/ws` to `:8000`) or nginx in Docker Compose |
| Backend API | `http://localhost:8000` | FastAPI application root (`/api/v1/*`) |
| OpenAPI Docs | `http://localhost:8000/docs` | Swagger UI (disabled when `ENVIRONMENT=production`) |
| Liveness Probe | `http://localhost:8000/livez` | Process liveness (alias `/health`; checks no dependencies) |
| Readiness Probe | `http://localhost:8000/readyz` | Checks database `SELECT 1` and Redis `PING` |
| Prometheus Metrics | `http://localhost:8000/metrics` | Open in dev; requires `Authorization: Bearer <METRICS_TOKEN>` in production |
| Redis | `localhost:6379` | Arq job queue, WebSocket pub/sub, rate limits, lockout |

## Testing

### Backend

Run from `backend/` with the backend virtual environment active:

```bash
cd backend
pytest tests/ -q
ruff check app tests scripts
ruff format --check app tests scripts
mypy app
```

To run the backend suite against a disposable local PostgreSQL 16 database (install the `postgres` extra first with `pip install -e ".[dev,postgres]"`; the host must be `localhost` or `127.0.0.1` and the database name must contain `test`):

macOS / Linux:

```bash
AUTOAPPLY_TEST_DATABASE_URL=postgresql+asyncpg://postgres:t@localhost:55432/autoapply_test \
  pytest tests/ -q -o asyncio_default_test_loop_scope=session
```

Windows PowerShell:

```powershell
$env:AUTOAPPLY_TEST_DATABASE_URL='postgresql+asyncpg://postgres:t@localhost:55432/autoapply_test'
pytest tests/ -q -o asyncio_default_test_loop_scope=session
```

### Frontend

Run from `frontend/`:

```bash
cd frontend
npm run test:run          # Vitest single run (or `npm test` for watch mode)
npm run typecheck         # tsc --noEmit
npm run lint              # ESLint with --max-warnings 0
npm run build             # tsc && vite build
```

### Infrastructure (AWS CDK)

Run from `infra/` (offline synthesis and unit tests, no AWS calls):

```bash
cd infra
npm ci
npx tsc --noEmit
npm test
npx cdk synth --quiet
```

### Playwright End-to-End

Requires a running local stack (Vite + API with `EMAIL__PROVIDER=log` against a disposable local database and Redis). Install Chromium once with `npx playwright install chromium`. See [frontend/e2e/README.md](frontend/e2e/README.md) for stack prerequisites and the deployed `smoke` project.

macOS / Linux:

```bash
cd frontend
E2E_MAIL_LOG=/path/to/api.log npm run e2e:local
```

Windows PowerShell:

```powershell
cd frontend
$env:E2E_MAIL_LOG='C:\path\to\api.log'
npm run e2e:local
```

### Tier-1 Browser Engine Tests ($0, Real Chrome, Scripted Model)

Drives real Chromium and the `browser-use` loop against the offline synthetic test bed (`backend/tests/browser_bed/`) using a scripted pydantic-ai `FunctionModel`. Makes no LLM or AWS calls; browser tests skip if no Chrome, Chromium, or Edge binary is installed.

```bash
cd backend
python -m pytest -q tests/browser
python -m pytest -q tests/browser -m browser
python -m pytest -q tests/unit -k "guard or evidence or captcha or egress or cdp or engine or apply or tools"
```

### D3 SubmitGuard Oracle Test

Replays seeded request flows through `SubmitGuard` and checks hard-zero invariants and ratchet ceilings against an independent oracle derived from decision D3.

```bash
cd backend
python -m pytest -q tests/unit/test_guard_d3_oracle.py tests/unit/test_submit_guard_round4.py
```

### Live Browser Eval Runner (Opt-In, Spends Money, Offline Bed Only)

`backend/scripts/eval_browser.py` drives `run_engine` against the offline `*.test` test bed using real AWS Bedrock calls and judges runs against the bed ledger. It requires `AUTOAPPLY_LIVE_EVAL=1` (exits 2 otherwise), enforces a cumulative $30 campaign ledger cap (`d:/tmp/autoapply-eval/campaign_ledger.json`), and never targets real employer websites. Always inspect caps with `--list` first. See [backend/tests/browser_bed/README.md](backend/tests/browser_bed/README.md) and [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md).

macOS / Linux:

```bash
cd backend
AUTOAPPLY_LIVE_EVAL=1 python scripts/eval_browser.py --tags smoke --list
AUTOAPPLY_LIVE_EVAL=1 python scripts/eval_browser.py --tags smoke --budget-usd 6 --reasoning low --skills none --out /tmp/autoapply-eval/smoke-run-1
```

Windows PowerShell:

```powershell
cd backend
$env:AUTOAPPLY_LIVE_EVAL='1'
.\.venv\Scripts\python.exe scripts/eval_browser.py --tags smoke --list
.\.venv\Scripts\python.exe scripts/eval_browser.py --tags smoke --budget-usd 6 --reasoning low --skills none --out d:/tmp/autoapply-eval/smoke-run-1
```

Offline tests for the runner logic (no LLM, no AWS):

```bash
cd backend
python -m pytest -q tests/live/test_eval_runner_logic.py
```

## Configuration

Copy [.env.example](.env.example) to `.env` for local development. Every backend setting, default value, production boot check, and AWS ECS mapping is documented in [docs/ENV_REFERENCE.md](docs/ENV_REFERENCE.md). Nested settings use a double underscore (`GROUP__FIELD`).

| Variable | Default | Purpose |
| --- | --- | --- |
| `ENVIRONMENT` | `development` | `development`, `staging`, or `production` (enables fail-closed boot checks) |
| `DATABASE_URL` | `sqlite+aiosqlite:///data/db/autoapply.db` | Async database URL; production builds Postgres URL from `DB__*` parts |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection URL; production uses `REDIS__*` with TLS and AUTH |
| `LLM__DEFAULT_MODEL` | `bedrock/us.anthropic.claude-sonnet-4-6` | Primary LiteLLM / Bedrock model identifier |
| `LLM__BEDROCK_REGION` | `us-east-1` | AWS region for Bedrock |
| `LLM__USER_MONTHLY_BUDGET_USD` | `2.0` | Per-user monthly LLM cap in USD (UTC calendar month) |
| `LLM__PLATFORM_MONTHLY_BUDGET_USD` | `50.0` | Platform-wide monthly LLM cap in USD (must be > 0 and fail-closed in production) |
| `EXA_API_KEY` | empty | Exa AI API key for job search (required in production) |
| `REGISTRATION_MODE` | `open` (`invite` in prod) | `open`, `invite`, or `closed` sign-up gating |
| `AUTH__SECRET_KEY` | `dev-insecure-change-me` | JWT signing secret (must be >= 16 non-default characters in production) |
| `BROWSER__LIVE_APPLY` | `false` | Live browser submission gate (must stay `false` in production) |
| `BROWSER__SUBMIT_MODE` | `approve` | `approve`, `dry_run`, or `auto` (`auto` is rejected in production) |
| `BROWSER__ISOLATION` | `process` | `process` (required in production) or `inprocess` (tests/eval/Windows dev) |
| `FEATURES__BOARD_SEARCH` | `false` | Server-side kill switch for job-board scraping |
| `FEATURES__SESSION_IMPORT` | `false` | Server-side kill switch for platform-session import |
| `SECRETS__PROVIDER` | `local` | Envelope encryption provider: `local` (Fernet) or `kms` (AWS KMS) |
| `STORAGE__PROVIDER` | `local` | File storage backend: `local` disk or `s3` (AWS S3 / Cloudflare R2) |
| `EMAIL__PROVIDER` | `log` | `log` (dev), `smtp`, or `ses` (`log` is rejected in production) |
| `VITE_API_BASE_URL` | `/api/v1` | Frontend API base URL (same-origin `/api/v1` in production and Vite dev proxy) |

## Security and Responsible Use

- **Invite-only access and account protection:** Production defaults to `REGISTRATION_MODE=invite` with SHA-256 hashed invite codes, Argon2id password hashing, rotating refresh-token families with reuse revocation, email verification, per-account login lockout, optional Cloudflare Turnstile CAPTCHA, and fail-closed row-level multi-tenancy (`TenantMixin` + `do_orm_execute`).
- **Envelope-encrypted secrets:** Stored credentials, ATS site-account passwords, and EEO answers are encrypted through `CredentialStore` (`backend/app/core/secrets/`) using per-record envelope encryption backed by Fernet (`SECRETS__PROVIDER=local`) or AWS KMS (`SECRETS__PROVIDER=kms`). Raw secrets are never logged or returned by tools.
- **Applicant PII kept out of prompts:** In the browser-apply runtime (`backend/app/core/automation/answers.py`), personal data and credentials never enter the LLM prompt. The model sees only host-scoped placeholder names (`x_first_name`, `x_email`, `x_account_password`, and related keys) typed via `browser-use` `type_secret`, and staged resume files use PII-free filenames. On reviewed shared path-tenant ATS hosts, the engine pins `Document` traffic to the target employer at the CDP layer (`runtime/tenant.py`, `runtime/cdp.py`) and refuses unverified or unpinnable shared hosts (see [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md) section 4.6).
- **Approve before final submit:** `BROWSER__SUBMIT_MODE=approve` is the default (`auto` is rejected in production). `request_submit_approval` verifies password fields against the vaulted password hash and requires explicit user approval before arming `SubmitGuard`.
- **Isolation gate before real-site apply:** `BROWSER__LIVE_APPLY=false` is enforced by production startup validation until both the A2 isolated child process and Lane G infrastructure isolation work are complete. No real employer site has been driven by the engine.
- **Sandboxed document parsing:** Uploaded PDFs and DOCX files are extracted in a resource-bounded child process (`PARSER__ISOLATION=process`).

Review AI-generated resumes and cover letters before submitting them, and comply with employer and platform terms of service. For vulnerability reporting and security policy details, see [SECURITY.md](SECURITY.md).

## Repository Layout

```text
backend/
  app/
    api/                 FastAPI v1 routes and WebSocket endpoint
    config/              Settings, production validators, constants
    core/
      ats/               Multi-factor ATS scoring and NLP keyword extraction
      automation/        Live-apply runtime (runtime/), guardrails, answers, platforms/
      documents/         Sandboxed PDF/DOCX extraction and WeasyPrint/DOCX rendering
      harness/           Post-run judge, diagnosis, per-user skills, ATS recipes
      job_discovery/     Exa semantic search and URL safety checks
      llm/               AWS Bedrock, Mantle, LiteLLM client, and budget tracking
      middleware/        Request body-size limit and trusted-proxy client IP
      secrets/           CredentialStore and Fernet/KMS envelope encryption
      storage/           Tenant-prefixed local and S3/R2 storage
    db/                  Async SQLAlchemy sessions, Redis/Arq pools, tenant filter, Alembic migrations
    models/              SQLAlchemy models (TenantMixin for row-level isolation)
    observability/       Structured logging, redaction, Prometheus metrics, Sentry hooks
    schemas/             Pydantic v2 request and response schemas
    services/            Domain orchestration services
    workers/             Arq worker definitions (WorkerSettings, BrowserWorkerSettings)
  scripts/               Operational scripts (eval_browser.py, create_invites.py, dbbootstrap.py, migrate.py, rotate_secrets.py)
  tests/                 Unit, integration, e2e, live-runner, browser tier-1 tests, and offline browser_bed/
frontend/
  src/                   React 18 + Vite + TypeScript SPA (components, hooks, pages, services, store, styles)
  e2e/                   Playwright local and deployed smoke suites
infra/                   AWS CDK v2 TypeScript app (lib/, bin/, test/, scripts/, cdk.json)
docker/                  Dockerfiles, nginx config, and entrypoint script
templates/               Jinja2 HTML/CSS templates for resumes and cover letters
deploy/                  Legacy single-VPS bootstrap script
docs/                    Current technical references and dated design/audit records
```

## Documentation and Contributing

- Full documentation index: [docs/README.md](docs/README.md)
- Contribution guidelines: [CONTRIBUTING.md](CONTRIBUTING.md)

## License

This repository does not include a license file yet.
