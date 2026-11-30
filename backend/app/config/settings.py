"""Application settings loaded from environment variables."""

from enum import StrEnum
from functools import lru_cache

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
    # Platform-wide cap on the UTC calendar month's LLM spend (USD). ``<= 0`` disables it.
    platform_monthly_budget_usd: float = Field(default=50.0)
    # If the platform-spend lookup fails: True lets the call through, False blocks it.
    # Must stay False in production (enforced by Settings.production_problems).
    platform_budget_fail_open: bool = False

    @field_validator("user_monthly_budget_usd", "platform_monthly_budget_usd")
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
    """Browser automation configuration."""

    model_config = SettingsConfigDict(env_prefix="BROWSER__")

    headless: bool = True
    max_parallel: int = 3
    user_data_dir: str = "./data/sessions/chrome_profile"
    keep_alive: bool = True
    max_steps: int = 50
    max_failures: int = 3
    step_timeout: int = 120
    use_vision: str = "auto"
    # When False (default), the worker uses a placeholder submit so the loop is
    # demoable/CI-safe. Set True (with a real browser + assisted-login session) to drive
    # the live browser-use apply (run_apply).
    live_apply: bool = False
    # How long the apply agent's ``request_human_help`` tool waits for the user to answer a
    # CAPTCHA/2FA prompt before giving up (seconds).
    intervention_timeout_s: int = Field(default=300, gt=0)
    # Per-board cap (seconds) on a job-board search (each drives a real browser); a board that
    # overruns is cut off and reported as a warning instead of hanging the search request.
    search_timeout_s: int = Field(default=90, gt=0)

    @field_validator("max_parallel")
    @classmethod
    def validate_max_parallel(cls, v: int) -> int:
        """Clamp parallelism to 1-5 range."""
        return max(1, min(5, v))


class AuthSettings(BaseSettings):
    """Authentication / JWT configuration."""

    model_config = SettingsConfigDict(env_prefix="AUTH__")

    secret_key: SecretStr = SecretStr("dev-insecure-change-me")
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 30
    ws_ticket_expire_seconds: int = 60


_REAL_EMAIL_PROVIDERS = frozenset({"smtp"})  # extend when an SES mailer lands


class EmailSettings(BaseSettings):
    """Transactional email (password reset). Defaults to the ``log`` provider, which writes the
    would-be email to the logs so the flow is fully functional in dev/CI without a mail server.
    Set ``provider=smtp`` plus the SMTP fields (or point at SES/Mailgun SMTP) for real delivery.
    """

    model_config = SettingsConfigDict(env_prefix="EMAIL__")

    provider: str = "log"  # "log" (dev/CI) | "smtp"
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


class SecretsSettings(BaseSettings):
    """Envelope-encryption configuration for per-user secrets (BYO-key)."""

    model_config = SettingsConfigDict(env_prefix="SECRETS__")

    provider: str = "local"
    # Comma-separated Fernet keys; the first is the current KEK. If empty outside
    # production, an ephemeral dev key is generated at runtime.
    app_keys: str = ""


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
                "EMAIL__PROVIDER must be a real provider (exactly 'smtp') in production"
            )
        if self.registration_mode == RegistrationMode.OPEN and not (
            self.registration_allow_open_in_prod
        ):
            problems.append(
                "REGISTRATION_MODE=open requires REGISTRATION_ALLOW_OPEN_IN_PROD=true in production"
            )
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
        return problems


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Get cached application settings singleton."""
    return Settings()
