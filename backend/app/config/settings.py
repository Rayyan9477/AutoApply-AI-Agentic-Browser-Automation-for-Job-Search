"""Application settings loaded from environment variables."""

import os
from enum import StrEnum
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ApplyMode(StrEnum):
    """Job application submission mode."""

    AUTONOMOUS = "autonomous"
    REVIEW = "review"
    BATCH = "batch"


class Environment(StrEnum):
    """Application environment."""

    DEVELOPMENT = "development"
    STAGING = "staging"
    PRODUCTION = "production"


class RegistrationMode(StrEnum):
    """Who may create an account."""

    OPEN = "open"
    INVITE = "invite"
    CLOSED = "closed"


class LLMSettings(BaseSettings):
    """LLM provider configuration."""

    model_config = SettingsConfigDict(env_prefix="LLM__")

    portkey_api_key: SecretStr = SecretStr("")
    openai_api_key: SecretStr = SecretStr("")
    groq_api_key: SecretStr = SecretStr("")
    gemini_api_key: SecretStr = SecretStr("")
    openrouter_api_key: SecretStr = SecretStr("")
    github_token: SecretStr = SecretStr("")
    preferred_provider: str = "bedrock"
    fallback_providers: list[str] = [
        "mantle/openai.gpt-oss-120b",
        "bedrock/google.gemma-3-27b-it",
    ]
    default_model: str = "bedrock/us.anthropic.claude-sonnet-4-6"
    temperature: float = 0.7
    max_tokens: int = 4096
    # AWS Bedrock: platform-authenticated via the standard AWS credential chain (env vars,
    # ~/.aws, or an instance/role) — no per-user key. Use a ``bedrock/<model-id>`` default_model
    # (e.g. ``bedrock/us.anthropic.claude-sonnet-4-6``) to route through Bedrock Converse.
    bedrock_region: str = "us-east-1"
    # Bedrock Mantle — the OpenAI-compatible Bedrock endpoint exposing the wider model catalog
    # (gpt-oss, DeepSeek, Qwen, GLM, Kimi, …). Set to e.g.
    # ``https://bedrock-mantle.us-east-1.api.aws/v1`` to enable ``mantle/<model-id>`` models;
    # auth is a short-term bearer token derived from the same AWS credential chain.
    mantle_api_base: str = ""
    # Per-user cap on the UTC calendar month's LLM spend (USD). ``<= 0`` disables enforcement.
    # Soft cap: one in-flight call or run may overshoot it.
    user_monthly_budget_usd: float = Field(default=2.0)
    # Per-user cap for users with ``user_settings.live_apply_enabled`` (admin-set): live browser
    # applies cost far more than drafting. ``<= 0`` disables enforcement for those users.
    live_apply_user_monthly_budget_usd: float = Field(default=20.0)
    # Platform-wide cap on the UTC calendar month's LLM spend (USD). ``<= 0`` disables it.
    platform_monthly_budget_usd: float = Field(default=50.0)
    # If the platform-spend lookup fails: True lets the call through, False blocks it.
    # Must stay False in production (enforced by Settings.production_problems).
    platform_budget_fail_open: bool = False

    @field_validator(
        "user_monthly_budget_usd",
        "live_apply_user_monthly_budget_usd",
        "platform_monthly_budget_usd",
    )
    @classmethod
    def validate_budget(cls, v: float) -> float:
        """Clamp a negative budget to 0 (disabled)."""
        return max(0.0, v)

    @field_validator("temperature")
    @classmethod
    def validate_temperature(cls, v: float) -> float:
        """Clamp temperature to valid range."""
        return max(0.0, min(2.0, v))

    @field_validator("max_tokens")
    @classmethod
    def validate_max_tokens(cls, v: int) -> int:
        """Ensure max_tokens is positive."""
        return max(1, v)


class BrowserSettings(BaseSettings):
    """Browser automation configuration (browser-use 1.x engine; see docs plan 2026-12-08)."""

    # extra="ignore": retired 0.x variables (KEEP_ALIVE, USE_VISION, USER_DATA_DIR, MAX_FAILURES,
    # STEP_TIMEOUT) may still sit in a deployed .env and must not crash startup.
    model_config = SettingsConfigDict(env_prefix="BROWSER__", extra="ignore")

    headless: bool = True
    max_parallel: int = 3
    # When False (default), the worker uses a placeholder submit so the loop is
    # demoable/CI-safe. Set True (with a real browser + assisted-login session) to drive
    # the live browser-use apply (run_apply).
    live_apply: bool = False
    # How long one blocking human-help tool call (CAPTCHA/2FA/approval) waits for the user (s).
    intervention_timeout_s: int = Field(default=300, gt=0)
    # Per-board cap (seconds) on a job-board search (each drives a real browser); a board that
    # overruns is cut off and reported as a warning instead of hanging the search request.
    search_timeout_s: int = Field(default=90, gt=0)

    # --- LLM behaviour inside the agent -------------------------------------------------
    # Extended thinking effort passed to Agent(reasoning=...). "off" disables it.
    reasoning: Literal["off", "low", "medium"] = "low"
    # Compaction threshold (the library default of window*4 would only compact at ~3M chars).
    max_context_chars: int = Field(default=400_000, gt=0)
    use_judge: bool = True
    # Hard per-run cap. Spend stops before the next request once spent + reserve >= cap.
    run_budget_usd: float = Field(default=2.0, gt=0)
    budget_reserve_usd: float = Field(default=0.10, ge=0)
    # Binding plan 8.1 caps: $1.00 single-page forms, $2.50 wizards / long forms. Use
    # ``run_budget_for(ats_family)`` to build ``ApplyRequest.budget_usd``.
    run_budget_single_page_usd: float = Field(default=1.0, gt=0)
    run_budget_usd_by_family: dict[str, float] = Field(
        default_factory=lambda: {
            "workday": 2.5,
            "icims": 2.5,
            "taleo": 2.5,
            "oracle": 2.5,
            "successfactors": 2.5,
        }
    )

    # --- Run limits -----------------------------------------------------------------------
    max_steps: int = Field(default=60, gt=0)
    max_steps_by_family: dict[str, int] = Field(
        default_factory=lambda: {
            "workday": 90,
            "icims": 80,
            "taleo": 90,
            "oracle": 80,
            "successfactors": 80,
        }
    )
    run_timeout_s: int = Field(default=1200, gt=0)
    # Extra wall-clock added to run(timeout=...) so human waits do not eat the agent's budget.
    intervention_allowance_s: int = Field(default=600, ge=0)
    max_interventions: int = Field(default=3, ge=0)

    # --- Chromium launch ------------------------------------------------------------------
    chromium_path: str = ""  # empty = discover (Playwright cache / system Chrome)
    window_w: int = Field(default=1400, gt=0)
    window_h: int = Field(default=850, gt=0)
    screenshots_keep: int = Field(default=8, ge=0)

    # --- Pacing / queueing ----------------------------------------------------------------
    per_user_concurrency: int = Field(default=1, ge=1)
    per_host_min_interval_s: int = Field(default=600, ge=0)
    queue_name: str = "arq:browser"

    # --- Safety ---------------------------------------------------------------------------
    # approve = ask the user before the final submit (default); auto = admin/test only;
    # dry_run = never submit.
    submit_mode: Literal["approve", "auto", "dry_run"] = "approve"
    # process = engine runs in an isolated child process (required in production);
    # inprocess = tests / eval runner / Windows dev only.
    isolation: Literal["process", "inprocess"] = "process"
    # --- process isolation (docs/superpowers/plans/2026-12-08-a2-process-isolation-spec.md) ---
    isolation_uid_base: int | None = Field(default=None, ge=1000)  # Linux: slot k = base + k
    isolation_gid: int | None = Field(default=None, ge=1000)
    isolation_uid_slots: int = Field(default=1, ge=1, le=16)
    run_root: str = ""  # "" = <tempdir>/aa-runs; the resolved path must be <= 60 bytes
    child_start_timeout_s: int = Field(default=60, ge=10, le=300)
    child_cancel_grace_s: int = Field(default=10, ge=5, le=12)
    child_heartbeat_timeout_s: int = Field(default=60, ge=15, le=600)
    child_max_procs: int = Field(default=4096, ge=512, le=16384)  # RLIMIT_NPROC, uid level only
    bedrock_role_arn: str = ""  # required at uid level
    chrome_no_sandbox: bool = False  # Lane G decides (D14)
    # Chromium --host-resolver-rules for the offline test bed. Test only; production rejects it.
    test_bed_host_rules: str = ""

    @field_validator("max_parallel")
    @classmethod
    def validate_max_parallel(cls, v: int) -> int:
        """Clamp parallelism to 1-5 range."""
        return max(1, min(5, v))

    def max_steps_for(self, ats_family: str | None) -> int:
        """Per-family step budget, falling back to ``max_steps``."""
        if ats_family:
            return self.max_steps_by_family.get(ats_family.lower(), self.max_steps)
        return self.max_steps

    def isolation_gate_problems(self, *, platform: str | None = None) -> list[str]:
        """Rules a live-apply deployment must meet before the A2+G gate can be lifted (16.2)."""
        import re
        import sys

        plat = platform or sys.platform
        problems: list[str] = []
        if not plat.startswith("linux"):
            problems.append("live apply needs a Linux worker (dedicated UID isolation)")
        if self.isolation != "process":
            problems.append("BROWSER__ISOLATION must be 'process' when BROWSER__LIVE_APPLY is true")
        if self.isolation_uid_base is None or self.isolation_gid is None:
            problems.append(
                "BROWSER__ISOLATION_UID_BASE and BROWSER__ISOLATION_GID must be set for live apply"
            )
        if self.isolation_uid_slots < self.max_parallel:
            problems.append("BROWSER__ISOLATION_UID_SLOTS must be >= BROWSER__MAX_PARALLEL")
        if not re.match(r"^arn:aws:iam::\d{12}:role/[\w+=,.@/-]+$", self.bedrock_role_arn):
            problems.append("BROWSER__BEDROCK_ROLE_ARN must be an IAM role ARN for live apply")
        if self.run_timeout_s + self.intervention_allowance_s + 300 > 3600:
            problems.append(
                "BROWSER__RUN_TIMEOUT_S + INTERVENTION_ALLOWANCE_S + 300 must be <= 3600 "
                "(STS role-chaining cap)"
            )
        root = self.run_root
        if not root or not os.path.isabs(root) or len(root.encode()) > 60:
            problems.append("BROWSER__RUN_ROOT must be an absolute path of at most 60 bytes")
        return problems

    def run_budget_for(self, ats_family: str | None) -> float:
        """Per-run USD cap: wizard families get the larger cap, everything else single-page."""
        if ats_family:
            return self.run_budget_usd_by_family.get(
                ats_family.lower(), self.run_budget_single_page_usd
            )
        return self.run_budget_single_page_usd


class AuthSettings(BaseSettings):
    """Authentication / JWT configuration."""

    model_config = SettingsConfigDict(env_prefix="AUTH__")

    secret_key: SecretStr = SecretStr("dev-insecure-change-me")
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 30
    ws_ticket_expire_seconds: int = 60
    # Public launch: when True, login is refused until the email is verified.
    require_email_verification: bool = False
    verification_token_ttl_hours: int = Field(default=48, ge=1, le=168)


class CaptchaSettings(BaseSettings):
    """CAPTCHA (Cloudflare Turnstile) verification for public signup/reset endpoints."""

    model_config = SettingsConfigDict(env_prefix="CAPTCHA__")

    site_key: str = ""
    secret_key: SecretStr = SecretStr("")
    required: bool = False
    verify_url: str = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    timeout_s: float = 5.0

    @property
    def enabled(self) -> bool:
        """CAPTCHA is enforced only when a secret is configured."""
        return bool(self.secret_key.get_secret_value())


class LockoutSettings(BaseSettings):
    """Per-account/IP login lockout after repeated failures."""

    model_config = SettingsConfigDict(env_prefix="LOCKOUT__")

    enabled: bool = True
    max_failures: int = 8
    window_s: int = 900
    lock_s: int = 900


class RetentionSettings(BaseSettings):
    """Data-retention windows (days) for the purge job."""

    model_config = SettingsConfigDict(env_prefix="RETENTION__")

    trajectory_days: int = 90
    # Gzipped model-message history of each browser run (runs/<app>/<traj>/history.json.gz)
    history_days: int = 90
    screenshot_days: int = 30
    verification_token_days: int = 7
    refresh_token_days: int = 30


class ParserSettings(BaseSettings):
    """Resume parser sandbox limits."""

    model_config = SettingsConfigDict(env_prefix="PARSER__")

    isolation: Literal["process", "inline"] = "process"
    timeout_s: float = 20
    max_pages: int = 40
    max_uncompressed_bytes: int = 52428800
    max_zip_members: int = 2000
    max_concurrency: int = 2
    max_child_memory_bytes: int = 536870912


_REAL_EMAIL_PROVIDERS = frozenset({"smtp", "ses"})


class EmailSettings(BaseSettings):
    """Transactional email (password reset). Defaults to the ``log`` provider, which writes the
    would-be email to the logs so the flow is fully functional in dev/CI without a mail server.
    Set ``provider=smtp`` plus the SMTP fields (or point at SES/Mailgun SMTP) for real delivery.
    """

    model_config = SettingsConfigDict(env_prefix="EMAIL__")

    provider: str = "log"  # "log" (dev/CI) | "smtp" | "ses"
    from_address: str = "no-reply@autoapply.ai"
    from_name: str = "AutoApply AI"
    # Frontend origin used to build the reset link the user clicks.
    frontend_base_url: str = "http://localhost:3000"
    reset_token_expire_minutes: int = 30

    # SMTP transport (used when provider == "smtp").
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_starttls: bool = True

    # SES transport (used when provider == "ses"; credentials come from the task role).
    ses_region: str = "us-east-1"
    ses_configuration_set: str = ""


class SecretsSettings(BaseSettings):
    """Envelope-encryption configuration for per-user secrets (BYO-key)."""

    model_config = SettingsConfigDict(env_prefix="SECRETS__")

    provider: str = "local"
    # Comma-separated Fernet keys; the first is the current KEK. If empty outside
    # production, an ephemeral dev key is generated at runtime.
    app_keys: str = ""
    # AWS KMS envelope provider (provider == "kms").
    kms_key_id: str = ""
    kms_region: str = "us-east-1"
    dek_cache_ttl_s: int = 300
    dek_cache_max: int = 256
    # Refuse legacy ``envelope-fernet-v1`` blobs (no user/kind binding), which a copied row would
    # otherwise decrypt for a different owner. Default off so existing rows still read; enable
    # ONLY after ``CredentialStore.rotate_all`` has re-bound every row:
    # deploy, rotate_all, then set SECRETS__REFUSE_LEGACY=true.
    refuse_legacy: bool = False


class StorageSettings(BaseSettings):
    """File storage configuration (local FS or any S3-compatible store: AWS S3, R2, B2, MinIO)."""

    model_config = SettingsConfigDict(env_prefix="STORAGE__")

    provider: str = "local"
    local_root: str = "./data/storage"
    url_signing_secret: SecretStr = SecretStr("dev-insecure-change-me")
    url_default_expiry: int = 300

    # S3-compatible settings (used when provider == "s3").
    bucket: str = ""
    region: str = ""
    endpoint_url: str = ""  # e.g. https://<account>.r2.cloudflarestorage.com for Cloudflare R2
    access_key_id: SecretStr = SecretStr("")
    secret_access_key: SecretStr = SecretStr("")

    # Server-side encryption on put_object ('' | 'aws:kms' | 'AES256').
    kms_key_id: str = ""
    sse: str = ""


class DatabaseSettings(BaseSettings):
    """Database connection from parts (``DB__*``); ``DATABASE_URL`` is used when host is unset."""

    model_config = SettingsConfigDict(env_prefix="DB__")

    host: str = ""
    port: int = 5432
    name: str = "autoapply"
    username: str = ""
    password: SecretStr = SecretStr("")
    ssl_mode: Literal["disable", "require", "verify-full"] = "disable"
    ssl_ca_file: str = ""  # e.g. /etc/ssl/rds/global-bundle.pem
    pool_size: int = 5
    max_overflow: int = 5
    pool_recycle_s: int = 1800


class RedisConnSettings(BaseSettings):
    """Redis connection from parts (``REDIS__*``). When ``host`` is unset, ``REDIS_URL`` is used."""

    model_config = SettingsConfigDict(env_prefix="REDIS__")

    host: str = ""
    port: int = 6379
    db: int = 0
    auth_token: SecretStr = SecretStr("")
    tls: bool = False


class ProxySettings(BaseSettings):
    """Trusted reverse-proxy (CloudFront) header handling (``PROXY__*``)."""

    model_config = SettingsConfigDict(env_prefix="PROXY__")

    mode: Literal["none", "cloudfront"] = "none"
    client_ip_header: str = "x-autoapply-client-ip"
    proto_header: str = "x-forwarded-proto"
    trusted_cidrs: list[str] = ["10.0.0.0/8"]


class ExaSettings(BaseSettings):
    """Exa job-search quotas (the API key itself is ``Settings.exa_api_key``)."""

    model_config = SettingsConfigDict(env_prefix="EXA__")

    daily_searches_per_user: int = 25


class FeaturesSettings(BaseSettings):
    """Server-side kill switches for risky features (off unless explicitly enabled)."""

    model_config = SettingsConfigDict(env_prefix="FEATURES__")

    board_search: bool = False
    session_import: bool = False


class LimitsSettings(BaseSettings):
    """Request/upload/quota limits."""

    model_config = SettingsConfigDict(env_prefix="LIMITS__")

    max_body_bytes: int = 262144
    max_upload_bytes: int = 10485760
    max_resumes_per_user: int = 20


class LegalSettings(BaseSettings):
    """Legal document versions."""

    model_config = SettingsConfigDict(env_prefix="LEGAL__")

    terms_version: str = "2026-11-30"


class Settings(BaseSettings):
    """Root application settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        case_sensitive=False,
        extra="ignore",
    )

    # Database
    database_url: str = "sqlite+aiosqlite:///data/db/autoapply.db"
    redis_url: str = "redis://localhost:6379/0"

    # Application behavior
    apply_mode: ApplyMode = ApplyMode.REVIEW
    environment: Environment = Environment.DEVELOPMENT
    log_level: str = "INFO"
    # Bearer token required to scrape /metrics in production (fail-closed if unset there).
    metrics_token: SecretStr = SecretStr("")
    # Optional error tracking. When set, Sentry captures unhandled API + worker exceptions.
    sentry_dsn: SecretStr = SecretStr("")

    # Nested settings
    llm: LLMSettings = LLMSettings()
    browser: BrowserSettings = BrowserSettings()
    auth: AuthSettings = AuthSettings()
    secrets: SecretsSettings = SecretsSettings()
    storage: StorageSettings = StorageSettings()
    email: EmailSettings = EmailSettings()
    exa: ExaSettings = ExaSettings()
    features: FeaturesSettings = FeaturesSettings()
    limits: LimitsSettings = LimitsSettings()
    legal: LegalSettings = LegalSettings()
    db: DatabaseSettings = DatabaseSettings()
    redis: RedisConnSettings = RedisConnSettings()
    proxy: ProxySettings = ProxySettings()
    captcha: CaptchaSettings = CaptchaSettings()
    lockout: LockoutSettings = LockoutSettings()
    retention: RetentionSettings = RetentionSettings()
    parser: ParserSettings = ParserSettings()

    # Sign-up gating: defaults to ``invite`` in production unless set explicitly.
    registration_mode: RegistrationMode = RegistrationMode.OPEN
    registration_allow_open_in_prod: bool = False
    support_email: str = ""

    # Job discovery
    exa_api_key: SecretStr = SecretStr("")

    # Server (bind host/port live in the uvicorn CMD, not here)
    cors_origins: list[str] = ["http://localhost:3000", "http://localhost:5173"]

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """Normalize log level to uppercase."""
        return v.upper()

    @model_validator(mode="after")
    def _default_registration_mode(self) -> "Settings":
        """Production defaults to invite-only unless REGISTRATION_MODE was set explicitly."""
        if (
            self.environment == Environment.PRODUCTION
            and "registration_mode" not in self.model_fields_set
        ):
            self.registration_mode = RegistrationMode.INVITE
        return self

    def production_problems(self) -> list[str]:
        """Release-hardening misconfigurations that must block a production boot."""
        if self.environment != Environment.PRODUCTION:
            return []
        problems: list[str] = []
        # Fail closed: the mailer only sends real mail for exactly "smtp"; every other value
        # falls back to the log provider, which writes the reset link into the logs.
        if self.email.provider not in _REAL_EMAIL_PROVIDERS:
            problems.append(
                "EMAIL__PROVIDER must be a real provider ('smtp' or 'ses') in production"
            )
        if self.registration_mode == RegistrationMode.OPEN and not (
            self.registration_allow_open_in_prod
        ):
            problems.append(
                "REGISTRATION_MODE=open requires REGISTRATION_ALLOW_OPEN_IN_PROD=true in production"
            )
        if not self.support_email.strip():
            problems.append("SUPPORT_EMAIL must be set in production (shown to users, Reply-To)")
        if self.llm.platform_budget_fail_open:
            problems.append("LLM__PLATFORM_BUDGET_FAIL_OPEN must be false in production")
        if self.llm.platform_monthly_budget_usd <= 0:
            problems.append(
                "LLM__PLATFORM_MONTHLY_BUDGET_USD must be > 0 in production (spend ceiling)"
            )
        # Exa is the only job-search source in production; without a key search is dead.
        if not self.exa_api_key.get_secret_value().strip():
            problems.append("EXA_API_KEY must be set in production (Exa is the only search source)")
        if not self.metrics_token.get_secret_value().strip():
            problems.append("METRICS_TOKEN must be set in production")
        if not self.email.frontend_base_url.strip().lower().startswith("https://"):
            problems.append("EMAIL__FRONTEND_BASE_URL must be an https:// URL in production")
        if _is_placeholder_host(self.email.frontend_base_url):
            problems.append(
                "EMAIL__FRONTEND_BASE_URL has a placeholder '.invalid' host "
                "(deploy Edge first and pass -c cloudfrontDomain=<DistributionDomain>)"
            )
        if any(_is_placeholder_host(o) for o in self.cors_origins):
            problems.append(
                "CORS_ORIGINS has a placeholder '.invalid' host "
                "(deploy Edge first and pass -c cloudfrontDomain=<DistributionDomain>)"
            )
        for name, value in (
            ("AUTH__SECRET_KEY", self.auth.secret_key.get_secret_value()),
            ("EXA_API_KEY", self.exa_api_key.get_secret_value()),
            ("METRICS_TOKEN", self.metrics_token.get_secret_value()),
        ):
            if value.strip().startswith("REPLACE_ME"):
                problems.append(f"{name} is still the REPLACE_ME placeholder; set the real secret")
        if self.db.host:
            if self.db.ssl_mode != "verify-full":
                problems.append("DB__SSL_MODE must be 'verify-full' when DB__HOST is set")
            if not self.db.ssl_ca_file or not os.path.isfile(self.db.ssl_ca_file):
                problems.append(
                    "DB__SSL_CA_FILE must point to an existing file when DB__HOST is set"
                )
        if self.redis.host:
            if not self.redis.tls:
                problems.append("REDIS__TLS must be true when REDIS__HOST is set")
            if not self.redis.auth_token.get_secret_value():
                problems.append("REDIS__AUTH_TOKEN must be set when REDIS__HOST is set")
        if self.proxy.mode == "cloudfront" and not self.proxy.trusted_cidrs:
            problems.append("PROXY__TRUSTED_CIDRS must be non-empty when PROXY__MODE=cloudfront")
        captcha_secret = self.captcha.secret_key.get_secret_value().strip()
        if self.captcha.required and not captcha_secret:
            problems.append("CAPTCHA__SECRET_KEY must be set when CAPTCHA__REQUIRED=true")
        elif self.captcha.site_key.strip() and not captcha_secret:
            problems.append("CAPTCHA__SECRET_KEY must be set when CAPTCHA__SITE_KEY is set")
        elif captcha_secret and not self.captcha.site_key.strip():
            problems.append("CAPTCHA__SITE_KEY must be set when CAPTCHA__SECRET_KEY is set")
        if "REPLACE_ME" in captcha_secret or "REPLACE_ME" in self.captcha.site_key:
            problems.append(
                "CAPTCHA__SECRET_KEY is still the REPLACE_ME placeholder; set the real secret"
            )
        if self.parser.isolation != "process":
            problems.append("PARSER__ISOLATION must be 'process' in production")
        if not self.lockout.enabled:
            problems.append("LOCKOUT__ENABLED must be true in production")
        if self.browser.isolation != "process":
            problems.append("BROWSER__ISOLATION must be 'process' in production")
        if self.browser.test_bed_host_rules.strip():
            problems.append("BROWSER__TEST_BED_HOST_RULES must be empty in production")
        if self.browser.submit_mode == "auto":
            problems.append("BROWSER__SUBMIT_MODE must not be 'auto' in production")
        if self.browser.live_apply:
            problems.extend(self.browser.isolation_gate_problems())
            if not self.redis.host:
                problems.append("REDIS__HOST must be set when BROWSER__LIVE_APPLY is true")
            # Remove once the A2+G isolation gate has passed (plan section 9.4).
            problems.append(
                "BROWSER__LIVE_APPLY must stay false in production until the A2+G isolation "
                "gate passes"
            )
        return problems


def _is_placeholder_host(url: str) -> bool:
    """True when the URL's host is under the reserved '.invalid' TLD (CDK placeholder domain)."""
    host = (urlsplit(url.strip()).hostname or "").lower()
    return host == "invalid" or host.endswith(".invalid")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Get cached application settings singleton."""
    return Settings()
