# Changelog

All notable changes to this project are documented in this file.

The format is based on Keep a Changelog. This repository is pre-release (no tagged semantic releases yet); milestone entries below are dated from the repository's design documents, migrations, and git history.

## [Unreleased]

- Security: upgraded FastAPI 0.166 / Starlette 1.10 and python-multipart, anyio, jinja2, sentry-sdk to fix 17 published advisories (GHSA-f56c-v883-vx8r, GHSA-86qp-5c8j-p5mr, GHSA-x746-7m8f-x49c, GHSA-wqp7-x3pw-xc5r, GHSA-jp82-jpqv-5vv3, GHSA-82w8-qh3p-5jfq, GHSA-wp53-j4wj-2cfg, GHSA-mj87, GHSA-pp6c, GHSA-vffw, GHSA-6jv3, GHSA-5rvq, GHSA-v9pg, GHSA-82r6-8w77-94w6, GHSA-5p39-cfhj-2xmp, GHSA-3w57-8xmc-8v26, GHSA-cpwx-vrp4-4pq7).
- Sentry: integrations limited to the ones the app uses (no AI-library auto-instrumentation).
- Applicant PII pinned to the target employer on shared ATS hosts.
- Docker images install with backend/constraints.txt (tested dependency set).
- Pre-release development on `main` (v1 posture: invite-only AI job-search copilot with `BROWSER__LIVE_APPLY=false` pending Lane G deployment isolation).
- Added repository community and governance documentation (`CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`).

## [2026-12-09] - Submit Lock, CAPTCHA Guard Research, and Live Bed Campaign

Sources: `docs/BROWSER_AUTOMATION.md`, `docs/superpowers/research/2026-12-09-captcha-vendor-url-patterns.md`, git history (`8c1801d`, `20c383a`).

### Added
- `SubmitGuard` (D3 network submit lock) on the engine-owned CDP connection with round-4 ambiguity/rejection rules, measured by a D3 oracle replay test that still reports residual misses (`backend/app/core/automation/runtime/evidence.py`, `cdp.py`).
- Multi-layer CAPTCHA detection (out-of-process/in-process touch detection, anti-bot interstitial classification, and test-bed answer-endpoint blocking) backed by vendor URL pattern research (`backend/app/core/automation/runtime/captcha_guard.py`).
- Live-apply guardrails, the zero-LLM preflight URL check, the engine-owned CDP connection (`runtime/cdp.py`), `runtime/budget_guard.py` and a text sanitization helper (`20c383a`), and environment configuration for live-apply and isolation settings (`8c1801d`).
- Ran the offline test-bed live evaluation campaign (stages L0.5 through L3 confirm) on AWS Bedrock Claude Sonnet 4.6 under the $30 cumulative campaign ledger cap (`backend/scripts/eval_browser.py`). All runs were in-process on Windows against the synthetic bed; no real employer site has been driven.

## [2026-12-08] - browser-use 1.x Adoption, A2 Process Isolation, and E2E Suite

Sources: `docs/superpowers/plans/2026-12-08-browser-use-1x-adoption.md`, `docs/superpowers/plans/2026-12-08-a2-process-isolation-spec.md`, `frontend/e2e/README.md`, git history (`78bef0e`, `f9b1d79`).

### Added
- Adopted `browser-use` 1.x (pinned `1.0.11` archive) with `pydantic-ai` `BedrockConverseModel` and `BudgetGuard` spend enforcement (`backend/pyproject.toml`, `runtime/factory.py`, `runtime/budget_guard.py`).
- Implemented Lane A2 child-process isolation for the apply engine (`runtime/isolation.py`, `child.py`, `protocol.py`, `child_env.py`, `child_hardening.py`, `credentials.py`, `proctree.py`, `rundir.py`), communicating via NDJSON over private file descriptors with untrusted-frame validation.
- Added Playwright local E2E test suite (`frontend/e2e/local/`) covering authentication, email verification, password reset, account lockout, product workflows, and responsive layouts (`f9b1d79`).
- Enhanced rate limiting with user identification and IP masking (`78bef0e`).

## [2026-12-07] - Live Browser Automation Plan, Offline Test Bed, and Evidence Schema

Sources: `docs/superpowers/plans/2026-12-07-live-browser-automation.md`, `backend/tests/browser_bed/README.md`, migration `20261207_0013_live_apply_evidence.py`.

### Added
- Built the offline complex-site test bed (`backend/tests/browser_bed/`) serving synthetic ATS fixtures over `*.test` hosts with ledger-based oracle assertions, forbidden-hit collectors, and per-run server trap knobs.
- Added Alembic migration `0013` (`20261207_0013_live_apply_evidence.py`) for live-apply evidence and site account support.

## [2026-12-06] - Email Verification and v1 Launch Documentation

Sources: git history (`2da89e8`, `dad07e5`), migrations `20261201_0011_email_verification.py`, `20261201_0012_application_user_notes.py`.

### Added
- User email verification flow and verification tokens (`0011`, `2da89e8`).
- Application user notes (`0012`).
- Updated project architecture and launch documentation for v1 (`dad07e5`).

## [2026-11-30] - Release Readiness Audit, AWS CDK Infrastructure, and Beta Gating

Sources: `docs/superpowers/specs/2026-11-30-release-readiness-audit.md`, `docs/superpowers/specs/2026-11-30-aws-release-design-and-scouts.md`, `docs/superpowers/plans/2026-11-30-aws-release-engineering.md`, `docs/superpowers/plans/2026-11-30-public-launch-engineering.md`, `docs/DEPLOY_AWS.md`, migration `20261130_0010_beta_gating.py`, git history (`c3e09f5`, `591220f`).

### Added
- Six-lens release readiness audit covering security, product, deploy/ops, legal/trust, cost/business, and UX.
- AWS CDK TypeScript infrastructure (`infra/`: Base, Data, App, and Edge stacks for ECS Fargate api and worker, CloudFront VPC origin + WAF, internal ALB, RDS PostgreSQL, ElastiCache Valkey, S3 SSE-KMS, SES, and Secrets Manager/KMS) plus manual deployment scripts (`infra/scripts/`).
- Invite-only beta gating (`0010`), server-side feature gates disabling job board search and session import (`FEATURES__*`), and public meta endpoints (`c3e09f5`).
- Cloudflare Turnstile verification (`backend/app/core/captcha.py`) and process-isolated PDF/DOCX parsing sandbox (`backend/app/core/documents/sandbox.py`, `doc_extract.py`).

## [2026-11-23 to 2026-11-29] - Pipeline Integrity, Hardening, and Product Batch

Sources: `docs/superpowers/plans/2026-11-23-pipeline-integrity-and-live-readiness.md`, `docs/superpowers/plans/2026-11-23-hardening-and-product-batch.md`, `docs/superpowers/specs/2026-11-23-hardening-scout-findings.md`, migrations `0007`–`0009`, git history (`d8e6e3f` through `c16cedc`).

### Changed & Hardened
- Made row-level tenant isolation fail closed (`TenantScopeError` on unscoped tenant ORM statements in `backend/app/db/tenant.py`).
- Scoped learned `domain_skills` per user (`0008`), added `SIMULATED` application status (`0007`), and added `browser_agent` LLM usage purpose (`0009`).
- Enforced per-user and platform monthly LLM budgets, added budget status endpoints, refactored models to `UTCDateTime`, and added opt-in local PostgreSQL 16 test support (`backend/tests/pg_support.py`).
- Updated the apply pipeline with target resolution, session management, and intervention tools (`e556e64`, `8627910`).

## [2026-06-02 to 2026-08-04] - Multi-Tenant SaaS Foundation, Apply Loop, and Harness

Sources: `docs/superpowers/specs/2026-06-02-autoapply-multitenant-saas-architecture-design.md`, migrations `0001`–`0006`, git history (`656d48c` through `bca4766`).

### Added
- Multi-tenant SaaS architecture (`0001` initial tenant schema): Argon2id password hashing, rotating refresh tokens with reuse revocation, Redis-backed rate limiting, and `CredentialStore` envelope encryption (`656d48c`, `a911533`, `87d8c79`).
- Apply loop and self-evolving evaluation harness (`0002`–`0005`): `browser-use` runtime factory, WebSocket progress event bus, Redis intervention rendezvous, tenant-scoped local and S3 storage, cover letter generation, LLM usage tracking, run review/judge/diagnosis/skills, and application deduplication (`abb3bf1` through `960ddc3`).
- Password reset flow with email notifications (`0006`, `47513b3`, `3e086d0`).
- React 18 + TypeScript SPA with custom CSS design tokens (`frontend/src/styles/theme.css`), authentication route guards, intervention modal, resume preview, analytics, and Vitest test suite (`8d96879` through `bca4766`).

## [2025-04-14 to 2026-03-22] - Initial Prototype and Core Backend/Frontend Foundations

Sources: git history (`39c8af6` through `f1a1190`).

### Added
- Initial job application automation prototype, ATS scoring, FAISS vector search, and LinkedIn automation experiments (`39c8af6` through `7b3059c`).
- Codebase restructuring, FastAPI/SQLAlchemy/Arq backend foundation, resume optimization and document generation orchestrator, and initial frontend views (`0332648` through `f1a1190`).
