# Security Policy

## Supported Versions

AutoApply AI is pre-release software. Only the `main` branch is supported with security fixes.

## Reporting a Vulnerability

Do not open public GitHub issues for suspected security vulnerabilities.

Report vulnerabilities privately using **GitHub Private Vulnerability Reporting** (the **Security** tab -> **Advisories** -> **Report a vulnerability** on this repository). If that button is not shown, open a public issue that only asks the maintainer for a private contact channel, and put no vulnerability details in it.

Please include:
- A description of the vulnerability and its potential impact.
- Step-by-step reproduction instructions or a minimal proof of concept.
- Affected files, endpoints, or configuration settings.
- Any suggested fix or mitigation, if known.

## Scope

### In Scope

- Backend API and Arq background worker (`backend/app/`)
- Authentication, password reset, email verification, invite gating, rate limiting, and CAPTCHA verification
- Multi-tenant row-level isolation and tenant-prefixed object storage
- Envelope encryption and `CredentialStore` (`backend/app/core/secrets/`)
- Process-isolated PDF/DOCX parser (`backend/app/core/documents/sandbox.py`, `backend/app/core/doc_extract.py`)
- Live-apply browser automation engine, safety gates, and A2 child-process isolation (`backend/app/core/automation/`)
- Frontend SPA (`frontend/src/`)
- AWS CDK infrastructure definitions and deployment scripts (`infra/`)

### Out of Scope / Known Pre-Release Constraints

- Production live-apply against real employer sites is disabled in v1 (`BROWSER__LIVE_APPLY=false`). Lane G deployment isolation (worker image, ECS service, egress security group, Redis AUTH/TLS, and Linux/root isolation tests) is not yet complete; see `docs/BROWSER_AUTOMATION.md`.
- Job board scraping/automation under `backend/app/core/automation/platforms/` and session import are disabled server-side in v1 (`FEATURES__*`).
- Known `SubmitGuard` D3 oracle residuals and deferred items are tracked in `docs/BROWSER_AUTOMATION.md` (Section 9).

### Known accepted advisories

- **`anyio` `GHSA-g36m-r6gw-cj73`** (High; affects `anyio>=4.5.0,<=4.16.0`, no fixed release as of 2026-12-10; GitHub repo advisory): `run_process`/`open_process` given a single `os.PathLike` command executes it through the shell. Unreachable here because the app never calls `anyio.run_process` or `anyio.open_process`, guarded by `backend/tests/unit/test_dependency_baseline.py::test_no_app_code_runs_anyio_subprocesses`.

## Security Model

The following controls are implemented in the codebase:

- **Invite-only registration**: Controlled by `REGISTRATION_MODE` (`open`, `invite`, `closed`; production v1 runs in `invite` mode). Invite codes are stored as SHA-256 hashes and consumed atomically during registration (`backend/app/api/v1/auth.py`, `backend/app/services/invites.py`, `backend/app/models/invite_code.py`).
- **Argon2id password hashing**: Passwords are hashed with Argon2id via `pwdlib` (`PasswordHash.recommended()`), with timing-safe dummy-hash verification when an account does not exist (`backend/app/core/security.py`).
- **Rotating refresh tokens with reuse revocation**: Opaque refresh tokens are stored as SHA-256 hashes, grouped by `family_id`, and rotated on each refresh. Presenting an already-used (rotated) token triggers reuse detection and revokes the entire token family; a token already revoked by logout, password change or a family revoke is simply refused (`backend/app/api/v1/auth.py`, `backend/app/models/refresh_token.py`). JWT verification pins the allowed signing algorithm from settings (`AUTH__ALGORITHM`, default `HS256`) and never reads it from the token header (RFC 8725) (`backend/app/core/security.py`).
- **Envelope encryption via `CredentialStore`**: User credentials (BYO LLM keys, ATS site accounts, platform cookies, EEO answers) are encrypted with per-secret 256-bit AES-GCM data keys bound to `(user_id, kind, provider)` as AAD (`backend/app/core/secrets/credential_store.py`). Data keys are wrapped with AWS KMS in production (`SECRETS__PROVIDER=kms`, with `EncryptionContext={"user_id": ...}`, `backend/app/core/secrets/kms.py`) or `MultiFernet` locally (`backend/app/core/secrets/local.py`). Legacy `envelope-fernet-v1` blobs (no user/kind binding) still decrypt unless `SECRETS__REFUSE_LEGACY=true`.
- **Row-level tenant isolation**: Tenant-scoped models inherit `TenantMixin` (`backend/app/models/base.py`). Request routes use `get_tenant_db` to bind `current_user_id`. A SQLAlchemy `do_orm_execute` listener (`backend/app/db/tenant.py`) injects `user_id == uid` into ORM `SELECT` statements and fails closed with `TenantScopeError` if any tenant ORM `SELECT`, `UPDATE`, or `DELETE` runs without a tenant context or explicit opt-out. ORM `UPDATE`/`DELETE` statements are guarded but not auto-scoped (callers add the `user_id` filter), and `INSERT`s are not intercepted. Object storage enforces tenant key prefixing (`backend/app/core/storage/`).
- **Cloudflare Turnstile**: Optional server-side Turnstile verification protects registration, password-reset request, and verification-resend endpoints (`backend/app/core/captcha.py`, `backend/app/api/v1/auth.py`). In production, upstream verification outages fail closed.
- **Applicant PII kept out of LLM prompts**: Personal data and site-account credentials are not placed in prompts; the model sees host-scoped placeholder names (`x_first_name`, `x_email`, `x_account_password`, etc.) and types them via browser-use `type_secret`. Free-text answer sheets are scrubbed of email/phone patterns and PII values, and secret patterns are checked against `allowed_domains` with path, query, and fragment patterns rejected (`backend/app/core/automation/answers.py`). On reviewed shared path-tenant ATS hosts, applicant PII is pinned to the target employer at the engine CDP layer (`backend/app/core/automation/runtime/tenant.py`, `cdp.py`), blocking cross-tenant `Document` navigations and form posts, non-GET tenant-less writes from the pinned frame (unless at a reviewed submit path; none in production), and non-GET `XHR`/`Fetch`/`Ping` requests addressed to another tenant, treating path-confusion segments as invalid, and halting on cross-tenant writes or commits (`tenant_violation`), while unverified shared/path-tenant hosts (including Taleo Business Edition) and origins on host-tenant ATS hosts with no tenant label (`ATS_TENANT_UNVERIFIED`) as well as unpinnable targets (`ATS_TENANT_UNPINNABLE`) are refused (`targets.py`). Model-written Python in the REPL can still read secret values from memory (so `type_secret` scoping alone is not a boundary against injected code; the engine-level CDP pin and isolated child process are the real controls), and these protections are design targets measured by tests, not proofs (residual gaps are tracked in `docs/BROWSER_AUTOMATION.md`, sections 4.6 and 9).
- **Approve-before-final-submit**: `submit_mode=approve` is the default (`auto` is rejected by production settings validation). `request_submit_approval` verifies page password inputs against vaulted password hashes and requires explicit user approval before arming submission; rejection, timeout, or dismissal freezes the browser first (`backend/app/core/automation/runtime/tools.py`).
- **Network submit lock (`SubmitGuard`)**: Enforced on an engine-owned CDP connection (`backend/app/core/automation/runtime/evidence.py`, `cdp.py`). Its design target is to block a repeat of the approved submit and to report ambiguous outcomes as unconfirmed rather than confirmed. This is not a proven property: the D3 oracle replay still measures residual misses (`docs/BROWSER_AUTOMATION.md`, sections 4.2 and 9). Paired with an independent `SubmissionWatcher` and durable worker-side submit marker (`WorkerIO.emit_submit_attempt`).
- **Egress controls and test-bed allowlist**: Link-local, cloud metadata (`169.254.*`, IMDS, ECS credentials), and private/loopback hosts are blocked across attached browser targets via CDP `Network.setBlockedURLs` and `Fetch` (`backend/app/core/automation/runtime/egress.py`, `cdp.py`). On the offline test bed, `Fetch.enable('*')` and narrowed Chromium `--host-resolver-rules` enforce a strict host allowlist, and off-list WebSockets halt the run. These are browser-level (CDP) controls: production keeps only the denylist (no per-ATS allowlist yet), and the network-level egress security group belongs to the paused Lane G.
- **Process-isolated document parser and browser engine**:
  - PDF/DOCX text extraction runs in a `spawn`-ed child process (`PARSER__ISOLATION=process`) with hard timeouts, page/size/zip-member limits, concurrency caps, and POSIX address-space limits (`backend/app/core/documents/sandbox.py`, `backend/app/core/doc_extract.py`).
  - The live-apply browser engine runs in an isolated child process (`BROWSER__ISOLATION=process`, `backend/app/core/automation/runtime/isolation.py`, `child.py`, `child_hardening.py`) communicating over NDJSON on private file descriptors; the parent treats every child frame as untrusted, and Bedrock credentials are sent only in the `init` message (never via argv, environment variables, or logs). Dedicated-UID isolation needs a Linux worker and is part of the isolation gate; so far the child process has run only in tests with a scripted model, and the live test-bed runs used `isolation=inprocess`.
