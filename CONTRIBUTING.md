# Contributing to AutoApply AI

This guide covers local setup, quality gates, coding conventions, database migrations, and safety rules for the live-apply browser engine.

## Development Environment

### Backend (Python 3.11+)

Create and use a Python 3.11 virtual environment in `backend/.venv`:

```bash
cd backend
python3.11 -m venv .venv    # Windows PowerShell: py -3.11 -m venv .venv
```

Activate the environment and install dependencies (including dev tools):

```bash
# POSIX
source .venv/bin/activate
pip install -e ".[dev]"

# Windows PowerShell
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

Then download the spaCy model used by ATS scoring with `python -m spacy download en_core_web_sm`. For the `.env` file and the first `alembic upgrade head` against local SQLite, follow the Local Development steps in [README.md](README.md#local-development).

Optional dependency extras in `backend/pyproject.toml`:
- `postgres`: `asyncpg` and `psycopg2-binary` (required for PostgreSQL runs and migrations)
- `aws`: `aiobotocore`

Run the development API server:

```bash
cd backend
uvicorn app.main:app --reload
```

### Frontend (Node.js 20+)

```bash
cd frontend
npm install
npm run dev
```

### Infrastructure (AWS CDK, Optional)

```bash
cd infra
npm ci
```

### Full Stack via Docker Compose

```bash
docker compose up --build
docker compose -f docker-compose.yml -f docker-compose.dev.yml up  # backend hot reload; the frontend is still the built nginx image
```

The containers do not run migrations. Create the schema once with `docker compose -f docker-compose.yml -f docker-compose.dev.yml run --rm backend alembic upgrade head` (the dev override mounts `./backend`, which holds `alembic.ini`).

Never commit or read production or personal `.env` files (`.env`, `.env.prod`, `backend/.env`, `deploy/CREDENTIALS.md`). Use `.env.example` and `.env.prod.example` as templates.

## Testing and Quality Gates

### Backend

Run all backend checks from `backend/` using the `backend/.venv` environment:

```bash
ruff check app/
ruff format --check app/
mypy app/
pytest tests/ -v
```

Use `ruff format app/` to apply formatting. `mypy` runs in strict mode (`backend/pyproject.toml`).

The default `pytest` run pins the settings a developer's `backend/.env` commonly sets before any app import (`backend/tests/conftest.py`): `DATABASE_URL` to in-memory SQLite, a keyless non-Bedrock LLM provider, an empty `EXA_API_KEY`, and empty `DB__HOST` / `REDIS__HOST`. Keys it does not pin are still read from `backend/.env`.

### Backend Opt-In PostgreSQL 16 Run

To run the backend suite against a local PostgreSQL 16 instance:

1. Ensure the `postgres` extra is installed (`pip install -e ".[dev,postgres]"`).
2. Point `AUTOAPPLY_TEST_DATABASE_URL` at a local throwaway database whose host is `localhost` or `127.0.0.1` and whose database name contains `test` (`backend/tests/pg_support.py` refuses any other host or name because the suite executes `drop_all` and `TRUNCATE`).
3. Run with a session-scoped asyncio test loop:

```bash
AUTOAPPLY_TEST_DATABASE_URL="postgresql+asyncpg://user:pass@localhost:5432/autoapply_test" \
pytest tests/ -v -o asyncio_default_test_loop_scope=session
```

### Frontend

Run from `frontend/`:

```bash
npm run test:run    # single Vitest run (or `npm test` for watch mode)
npm run lint        # ESLint with --max-warnings 0
npm run typecheck   # tsc --noEmit
npm run build       # tsc && vite build
```

### Playwright End-to-End Tests

Playwright tests are separate from `npm test` and lint. See `frontend/e2e/README.md` for full prerequisites.

```bash
cd frontend
npx playwright install chromium                        # one time
E2E_MAIL_LOG=/path/to/dev-api.log npm run e2e:local    # against a running local stack
npx tsc --noEmit -p tsconfig.e2e.json                  # type-check E2E specs
```

Do not start the local E2E API from `backend/` with a `.env` file pointing at a real database; use an explicit disposable local database and Redis instance with `EMAIL__PROVIDER=log`, `AUTH__REQUIRE_EMAIL_VERIFICATION=true`, open registration, and Cloudflare Turnstile test keys.

For a deployed staging or throwaway environment:

```bash
SMOKE_BASE_URL=https://staging.example.com SMOKE_INVITE_CODE=<code> npm run smoke
```

### Infrastructure (CDK)

Run from `infra/`:

```bash
npm run build
npm test
npm run synth
```

## Coding Standards

### Python (`backend/app/`)

- **Async-first**: Use `async`/`await` for I/O, SQLAlchemy 2.0 async sessions, and Arq workers.
- **Typing and validation**: Pydantic v2 schemas, SQLAlchemy 2.0 `Mapped[]` annotations, `mypy` strict mode, and `ruff` line length 100.
- **Logging**: Use `structlog`. Never log raw secrets, passwords, or tokens.
- **Multi-tenancy**: All tenant-scoped models must inherit `TenantMixin` (`backend/app/models/base.py`), and API routes must use `get_tenant_db` (`backend/app/api/deps.py`). The `do_orm_execute` listener in `backend/app/db/tenant.py` raises `TenantScopeError` when an ORM SELECT, UPDATE or DELETE on a tenant entity runs without a tenant context or explicit opt-out. Only SELECTs get `WHERE user_id = :uid` injected: UPDATE and DELETE statements must add `.where(Model.user_id == uid)` themselves, and INSERTs are not intercepted, so `create_*` services must set `user_id` explicitly.
- **Credentials**: Store and read user secrets exclusively through `CredentialStore` (`backend/app/core/secrets/credential_store.py`).
- **Naming**: `snake_case` for modules, functions, and variables.

### TypeScript and React (`frontend/src/`)

- **Types and state**: TypeScript strict mode, zero `any`, TanStack Query for server state caching, Zustand for UI state.
- **Styling**: Use CSS custom property design tokens (`var(--...)`) defined in `frontend/src/styles/theme.css` with inline styles. Do not install or introduce external UI component libraries (such as Tailwind or MUI).
- **Naming**: `PascalCase` for components, `camelCase` for hooks and utilities.

### File Length

Target a maximum of 400-500 lines per file for focused services. Split files only when responsibilities naturally bifurcate.

## Adding a New Platform or Resume Template

### Adding a Job Platform

1. Create `backend/app/core/automation/platforms/{name}.py`.
2. Implement the `JobPlatform` ABC (`login`, `search`, `scrape_details`, `apply`).
3. Register the class in `backend/app/core/automation/platforms/__init__.py` via `platform_registry.register("name", NamePlatform)`.

Note: Job board automation under `platforms/` is disabled server-side in v1 via `FEATURES__*` and is not used by the live-apply engine.

### Adding a Resume Template

1. Create `templates/resume/{name}/template.html` and `templates/resume/{name}/style.css`.
2. Add the template name to `RESUME_TEMPLATES` in `backend/app/config/constants.py`.

## Database Migrations (Alembic)

- Migrations live in `backend/app/db/migrations/versions/` (`script_location = app/db/migrations` in `backend/alembic.ini`).
- Maintain a **single linear chain**. Current head is `0013` (`20261207_0013_live_apply_evidence.py`).
- Write **expand-only** migrations (backward-compatible with currently running API and worker tasks during rolling deployments; see `docs/DEPLOY_AWS.md`).
- **Never run Alembic against a real or production database by accident.** Always verify the target database URL before running `alembic` commands, and do not run Alembic from `backend/` when `backend/.env` points at a shared or remote database. Test migrations through the integration test suite or against a disposable local PostgreSQL instance.

## Live-Apply Engine Rules

Full engine architecture, safety layers, and test details are documented in `docs/BROWSER_AUTOMATION.md` and `backend/tests/browser_bed/README.md`.

### Tier-1 Tests ($0, No LLM, No AWS)

Tier-1 tests run `run_engine` with real Chromium and a scripted `FunctionModel` against the offline test bed (`*.test` hosts):

```bash
cd backend
python -m pytest -q tests/browser
python -m pytest -q tests/browser -m browser
python -m pytest -q tests/unit -k "guard or evidence or captcha or egress or cdp or engine or apply or tools"
```

Keep the `browser_instance` pytest fixture module-scoped (see `backend/tests/browser_bed/README.md`).

### SubmitGuard Changes (D3 Oracle)

Any change to `SubmitGuard` (`backend/app/core/automation/runtime/evidence.py`) must be verified before and after against the D3 oracle:

```bash
cd backend
python -m pytest -q tests/unit/test_guard_d3_oracle.py tests/unit/test_submit_guard_round4.py
```

Never raise a ratchet ceiling to make a change pass. Add a seeded reproducer when fixing a miss.

### Live Eval Runner (Spends Money)

`backend/scripts/eval_browser.py` calls AWS Bedrock and incurs real API charges:

- Runs **only** against the offline test bed (`*.test` hosts), never against real employer sites.
- Requires `AUTOAPPLY_LIVE_EVAL=1` (exits with code 2 otherwise, including for `--list`).
- Enforces a cumulative **$30 campaign cap** (`HARD_CAMPAIGN_USD`) tracked in `d:/tmp/autoapply-eval/campaign_ledger.json` (override only via an absolute `AUTOAPPLY_EVAL_LEDGER` path). Always inspect remaining budget and run `--list` first:

```bash
cd backend
AUTOAPPLY_LIVE_EVAL=1 python scripts/eval_browser.py --tags smoke --list
```

### Production Live-Apply Gate

No real-site or production live apply is permitted until the isolation gate passes: A2 isolated child process (built) plus the paused Lane G deployment work (worker image, ECS service, egress security group, Redis AUTH/TLS, and Linux/root tests). `BrowserSettings.isolation_gate_problems()` checks only the settings-level rules (Linux worker, `BROWSER__ISOLATION=process`, UID base/GID and slots, Bedrock role ARN, run root, and the timeout cap); the infrastructure items are not verified in code. The production validator in `backend/app/config/settings.py` rejects `BROWSER__LIVE_APPLY=true` outright until the gate is lifted there, and `BROWSER__LIVE_APPLY` remains `false` in v1.

## Commit Message Style

Use Conventional Commits for new commits (most existing history uses free-form subjects):

```text
<type>(<optional-scope>): <short imperative summary>
```

Common types: `feat`, `fix`, `refactor`, `docs`, `test`, `chore`.

## Pull Request Checklist

- [ ] Backend checks pass: `ruff check app/`, `ruff format --check app/`, `mypy app/`, `pytest tests/ -v`.
- [ ] Frontend checks pass: `npm run lint`, `npm run typecheck`, `npm run test:run`, `npm run build`.
- [ ] Any schema change adds a single linear, expand-only Alembic migration and passes migration tests.
- [ ] Tenant-scoped models inherit `TenantMixin` and routes use `get_tenant_db`.
- [ ] No raw secrets, tokens, or `.env` files are logged or committed.
- [ ] Live-apply engine or `SubmitGuard` changes pass tier-1 tests and the D3 oracle without raising ceilings.
- [ ] Relevant documentation (`CLAUDE.md`, `docs/`) is updated for behavior, configuration, or command changes.
