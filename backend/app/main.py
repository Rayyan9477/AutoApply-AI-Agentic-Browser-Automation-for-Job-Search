"""FastAPI application factory and lifespan management."""

import asyncio
import hmac
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.api.deps import NotAuthenticatedError
from app.api.v1.router import v1_router
from app.api.websocket.endpoint import router as ws_router
from app.config.connections import build_redis_url
from app.config.constants import API_V1_PREFIX, APP_TITLE, APP_VERSION
from app.config.production import ensure_secrets_provider, validate_production_settings
from app.config.settings import Environment, get_settings
from app.core.exceptions import AutoApplyError, RecordNotFoundError
from app.core.middleware.body_limit import BodySizeLimitMiddleware
from app.core.middleware.client_ip import ClientIPMiddleware
from app.db import tenant as _tenant_filter  # noqa: F401  # registers do_orm_execute
from app.db.arq import close_arq_pool, init_arq_pool
from app.db.redis import close_redis_pool, init_redis_pool
from app.db.schema_check import assert_schema_at_head
from app.db.session import engine
from app.observability.browser_env import disable_browser_use_telemetry
from app.observability.logging import configure_logging

# browser_use is only imported lazily (inside functions), so this precedes its first import.
disable_browser_use_telemetry()

logger = structlog.get_logger(__name__)
settings = get_settings()

PROBE_TIMEOUT_SECONDS = 2.0


def _friendly_msg(msg: object) -> object:
    """Drop pydantic's "Value error, " prefix so validator copy reads as written."""
    if isinstance(msg, str) and msg.startswith("Value error, "):
        return msg[len("Value error, ") :]
    return msg


PLATFORM_SESSIONS_BODY_BYTES = 300 * 1024


def metrics_authorized(cfg: object, authorization: str | None) -> bool:
    """Open in non-production; in production require a matching bearer token (fail-closed)."""
    if cfg.environment != Environment.PRODUCTION:  # type: ignore[attr-defined]
        return True
    token = cfg.metrics_token.get_secret_value()  # type: ignore[attr-defined]
    # Constant-time compare — the token is the only thing guarding /metrics in prod.
    return bool(token) and hmac.compare_digest(authorization or "", f"Bearer {token}")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application startup and shutdown lifecycle."""
    # Startup
    configure_logging(settings.log_level, settings.environment.value)
    validate_production_settings(settings)  # fail fast on insecure prod config
    ensure_secrets_provider(settings)  # a malformed secrets key must fail boot, not 500 later
    logger.info(
        "app_starting",
        version=APP_VERSION,
        environment=settings.environment.value,
    )

    # Schema is owned by Alembic; production refuses to boot when the DB is not at head.
    await assert_schema_at_head(engine)
    logger.info("database_ready")

    await init_redis_pool(build_redis_url(settings))
    await init_arq_pool()

    yield

    # Shutdown
    await close_arq_pool()
    await close_redis_pool()
    await engine.dispose()
    logger.info("app_stopped")


# Returned instead of the raw message for uncurated 5xx domain errors (the message is logged).
_GENERIC_5XX_DETAIL = "Something went wrong on our side. Please try again in a moment."

# Stable API error codes -> HTTP status (checked before the suffix rules in the handler).
_CODE_STATUS: dict[str, int] = {
    "PLATFORM_BUDGET_EXCEEDED": 402,
    "BUDGET_CHECK_UNAVAILABLE": 503,
    "EXA_DAILY_LIMIT": 429,
    "EXA_QUOTA_UNAVAILABLE": 503,
    "FEATURE_DISABLED": 403,
    "INVITE_REQUIRED": 403,
    "INVITE_INVALID": 403,
    "REGISTRATION_CLOSED": 403,
    "LIVE_APPLY_DISABLED": 409,
    "RESUME_LIMIT": 409,
    "COVER_LETTER_PRECONDITION": 409,
    "MANUAL_JOB_LIMIT": 409,
    "UNSUPPORTED_FILE": 415,
    "PAYLOAD_TOO_LARGE": 413,
    "RESUME_PARSE_FAILED": 422,
    "TERMS_NOT_ACCEPTED": 422,
    "VALIDATION_ERROR": 422,
    "EMAIL_NOT_VERIFIED": 403,
    "ACCOUNT_TEMPORARILY_LOCKED": 429,
    "CAPTCHA_FAILED": 400,
    "CAPTCHA_UNAVAILABLE": 503,
    "VERIFICATION_TOKEN_INVALID": 400,
    "LOCKOUT_UNAVAILABLE": 503,
    "CURRENT_PASSWORD_INVALID": 400,
    "PASSWORD_UNCHANGED": 400,
}


async def _probe_db(engine: Any, text: Callable[[str], Any]) -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    from app.observability.sentry import init_sentry

    init_sentry("api")  # no-op unless SENTRY_DSN is set

    app = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        lifespan=lifespan,
        redirect_slashes=False,  # slash redirects would leak the internal scheme/host
        docs_url="/docs" if settings.environment != Environment.PRODUCTION else None,
        redoc_url="/redoc" if settings.environment != Environment.PRODUCTION else None,
        openapi_url="/openapi.json" if settings.environment != Environment.PRODUCTION else None,
    )

    # Security headers (defense-in-depth, independent of the reverse proxy).
    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if settings.environment == Environment.PRODUCTION:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=63072000; includeSubDomains"
            )
        return response

    # CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Prometheus metrics: open in non-prod; in production require a bearer token
    # (fail-closed if METRICS_TOKEN is unset) so it isn't a public data leak.
    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request) -> Response:
        if not metrics_authorized(settings, request.headers.get("authorization")):
            return Response(status_code=401)
        await _refresh_queue_depth()
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    async def _refresh_queue_depth() -> None:
        """Publish arq backlogs (this API process is the only one scraped). Best-effort, bounded."""
        from app.db.arq import get_arq_pool
        from app.observability.metrics import queue_depth

        pool = get_arq_pool()
        if pool is None:
            return
        names = tuple(dict.fromkeys(("arq:queue", get_settings().browser.queue_name)))

        async def _one(name: str) -> None:
            try:
                depth = await asyncio.wait_for(pool.zcard(name), timeout=1.0)
                queue_depth.labels(queue_name=name).set(depth)
            except Exception as exc:  # a metric read must never fail /metrics
                # Unknown beats stale: NaN stops a frozen pre-outage backlog reading as current.
                queue_depth.labels(queue_name=name).set(float("nan"))
                logger.warning("metrics.queue_depth_failed", queue=name, error=repr(exc))

        await asyncio.gather(*(_one(n) for n in names))

    # Exception handlers
    @app.exception_handler(AutoApplyError)
    async def autoapply_error_handler(
        request: Request,
        exc: AutoApplyError,
    ) -> JSONResponse:
        """Convert domain exceptions to JSON error responses."""
        status_code = 500
        explicit = getattr(exc, "status_code", None)
        if exc.code in _CODE_STATUS:
            status_code = _CODE_STATUS[exc.code]
        elif isinstance(explicit, int) and 400 <= explicit < 600:
            status_code = explicit
        elif isinstance(exc, RecordNotFoundError):
            status_code = 404
        elif exc.code.endswith("AUTH_ERROR"):
            status_code = 401
        elif exc.code.endswith("FORBIDDEN_ERROR"):
            status_code = 403
        elif exc.code.endswith("RATE_LIMIT"):
            status_code = 429
        elif exc.code.endswith("BUDGET_EXCEEDED"):
            status_code = 402
        elif exc.code.endswith("INTEGRITY_ERROR"):
            status_code = 409

        logger.warning(
            "domain_error",
            error_code=exc.code,
            message=exc.message,
            path=request.url.path,
        )

        # Uncurated server-side failures (5xx, e.g. LLM_* / generation errors) can carry provider or
        # internal text: log it, never echo it. Curated codes in _CODE_STATUS keep their user copy.
        curated = exc.code in _CODE_STATUS
        detail = exc.message if status_code < 500 or curated else _GENERIC_5XX_DETAIL
        return JSONResponse(
            status_code=status_code,
            content={"detail": detail, "code": exc.code},
        )

    @app.exception_handler(NotAuthenticatedError)
    async def not_authenticated_handler(
        request: Request, exc: NotAuthenticatedError
    ) -> JSONResponse:
        """One identical 401 for every authentication failure; the reason is logged only."""
        return JSONResponse(
            status_code=401,
            content={"detail": "Not authenticated", "code": "NOT_AUTHENTICATED"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """422 with FastAPI's detail array plus code; raw input/ctx are never echoed."""
        detail = [
            {
                "type": e.get("type"),
                "loc": list(e.get("loc", ())),
                "msg": _friendly_msg(e.get("msg")),
            }
            for e in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": detail, "code": "VALIDATION_ERROR"})

    # Body size limit: registered LAST so it is the outermost user middleware and
    # rejects oversize bodies before CORS/headers/parsing see them.
    limits = settings.limits
    app.add_middleware(
        BodySizeLimitMiddleware,
        default_limit=limits.max_body_bytes,
        overrides={
            f"{API_V1_PREFIX}/resumes/upload": limits.max_upload_bytes + 524288,
            # storage_state is capped at 256 KiB serialized; allow 300 KiB for the envelope.
            f"{API_V1_PREFIX}/platform-sessions": PLATFORM_SESSIONS_BODY_BYTES,
            f"{API_V1_PREFIX}/platform-sessions/": PLATFORM_SESSIONS_BODY_BYTES,
        },
    )

    # Trusted-proxy client IP: registered after the body limit, so it sits OUTSIDE it.
    # Order (outermost first): ClientIP -> BodySizeLimit -> security headers/CORS -> routes
    # (rate limiting is a route dependency, so it sees the resolved client IP).
    # ClientIP only rewrites scope client/scheme and never reads the body, so the body
    # limit still rejects oversize bodies before any parsing. Do NOT run uvicorn with
    # --proxy-headers / --forwarded-allow-ips='*'.
    app.add_middleware(ClientIPMiddleware, proxy=settings.proxy)

    # Routes
    app.include_router(v1_router, prefix=API_V1_PREFIX)
    app.include_router(ws_router)

    @app.get("/livez", include_in_schema=False)
    @app.get("/health", include_in_schema=False)
    async def liveness() -> dict[str, object]:
        """Liveness probe (and /health alias): process is up. Touches no dependencies."""
        return {"status": "ok", "version": APP_VERSION}

    @app.get("/readyz", include_in_schema=False)
    async def readiness(response: Response) -> dict[str, object]:
        """Readiness probe: DB `SELECT 1` and Redis PING must both pass, else 503."""
        from sqlalchemy import text

        from app.db import redis as redis_module
        from app.db import session as session_module

        db_ok = True
        try:
            await asyncio.wait_for(_probe_db(session_module.engine, text), PROBE_TIMEOUT_SECONDS)
        except Exception as exc:
            db_ok = False
            logger.error("readyz_db_unavailable", error_type=type(exc).__name__)
        try:
            redis_ok = await asyncio.wait_for(
                redis_module.is_redis_available(), PROBE_TIMEOUT_SECONDS
            )
        except Exception as exc:
            redis_ok = False
            logger.error("readyz_redis_unavailable", error_type=type(exc).__name__)

        ready = db_ok and redis_ok
        if not ready:
            response.status_code = 503
        return {
            "status": "ok" if ready else "unavailable",
            "version": APP_VERSION,
            "db": db_ok,
            "redis": redis_ok,
        }

    return app


app = create_app()
