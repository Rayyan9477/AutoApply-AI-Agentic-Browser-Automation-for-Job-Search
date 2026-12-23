"""Shared test fixtures for the backend test suite.

Multi-tenancy note: every test runs with the ``current_user_id`` ContextVar set to
:data:`TEST_USER_ID` (autouse ``_tenant_context``), so ORM SELECTs are scoped exactly as
in production. ``sample_job_data`` carries ``user_id`` so ``Job(**sample_job_data)`` is
tenant-correct. The ``client`` fixture is authenticated (auth dependencies overridden);
``anon_client`` exercises the real auth stack for register/login/guard tests.
"""

import os
import tempfile

# Hermetic suite: a developer's local backend/.env (a REAL database URL, live Bedrock config)
# must never leak into tests. Env vars take precedence over .env in pydantic-settings, so pin
# the keys .env commonly sets back to the code defaults BEFORE any app import builds settings
# or the module-level engine.
# Opt-in: run the whole suite against a local PostgreSQL (see tests/pg_support.py for the guard,
# validated below once imports are done). DATABASE_URL points at the same DB so out-of-fixture
# sessions (persist_usage_for_user, assert_within_budget(db=None), obs_db) see the same data.
# litellm calls ``load_dotenv()`` at import unless LITELLM_MODE=PRODUCTION; that read pulls the
# developer's backend/.env (LLM__BEDROCK_REGION, LLM__MANTLE_API_BASE, ...) into os.environ in the
# middle of a test, which tests/live's env-leak guard then reports at teardown.
os.environ["LITELLM_MODE"] = "PRODUCTION"
os.environ["DATABASE_URL"] = os.environ.get("AUTOAPPLY_TEST_DATABASE_URL") or "sqlite+aiosqlite://"
os.environ["LLM__PREFERRED_PROVIDER"] = "openai"
os.environ["LLM__DEFAULT_MODEL"] = "gpt-4o"
os.environ["LLM__FALLBACK_PROVIDERS"] = '["groq", "openrouter"]'
os.environ["EMAIL__PROVIDER"] = "log"
for _k in ("DB__HOST", "REDIS__HOST"):
    os.environ[_k] = ""  # connection parts unset: tests use DATABASE_URL / REDIS_URL
os.environ["PROXY__MODE"] = "none"
os.environ["LLM__USER_MONTHLY_BUDGET_USD"] = "0"  # budget enforcement off; tests opt in
os.environ["LLM__PLATFORM_MONTHLY_BUDGET_USD"] = "0"  # platform cap off; tests opt in
os.environ["REGISTRATION_MODE"] = "open"
os.environ["FEATURES__BOARD_SEARCH"] = "true"
os.environ["FEATURES__SESSION_IMPORT"] = "true"
os.environ["AUTH__REQUIRE_EMAIL_VERIFICATION"] = "false"
os.environ["CAPTCHA__SITE_KEY"] = ""
os.environ["CAPTCHA__SECRET_KEY"] = ""
os.environ["CAPTCHA__REQUIRED"] = "false"
os.environ["LOCKOUT__MAX_FAILURES"] = "1000"  # lockout tests override
os.environ["PARSER__ISOLATION"] = "inline"  # sandbox tests override
os.environ["STORAGE__LOCAL_ROOT"] = tempfile.mkdtemp(prefix="autoapply-test-storage-")
# External sources stay off: with the non-Bedrock model above, an exported OPENAI_API_KEY makes
# board search launch real browser-use agents against the live boards, and an EXA_API_KEY makes
# Exa call out. Tests that need a key set one with monkeypatch.
os.environ.pop("OPENAI_API_KEY", None)
os.environ["EXA_API_KEY"] = ""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool, StaticPool

from app.api.deps import get_current_user, get_db, get_tenant_db
from app.db.session import engine_kwargs
from app.db.tenant import current_user_id
from app.models.base import Base
from app.models.user import User
from tests.pg_support import validate_pg_test_url

_PG_URL = os.environ.get("AUTOAPPLY_TEST_DATABASE_URL") or None
if _PG_URL:
    validate_pg_test_url(_PG_URL)

TEST_DATABASE_URL = "sqlite+aiosqlite://"
TEST_USER_ID = "testuser0000000000000000000000aa"


_pg_schema_ready = False


def pytest_configure(config):
    if _PG_URL and config.getini("asyncio_default_test_loop_scope") != "session":
        raise pytest.UsageError(
            "PostgreSQL mode needs one event loop for fixtures and tests: run with "
            "-o asyncio_default_test_loop_scope=session"
        )


@pytest.fixture
async def async_engine():
    """Async engine for testing: in-memory SQLite by default, local PostgreSQL when opted in."""
    global _pg_schema_ready
    if _PG_URL:
        engine = create_async_engine(_PG_URL, poolclass=NullPool, **engine_kwargs(_PG_URL))
        async with engine.begin() as conn:
            if not _pg_schema_ready:
                await conn.run_sync(Base.metadata.drop_all)
                await conn.run_sync(Base.metadata.create_all)
                _pg_schema_ready = True
            # A failed test can leak an open transaction that would block TRUNCATE forever.
            await conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                )
            )
            names = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
            await conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
            # SQLite never enforces FKs; PostgreSQL does. Most tests assume the canonical
            # tenant exists, so seed it (tests that create it explicitly use merge()).
            await conn.execute(
                User.__table__.insert().values(
                    id=TEST_USER_ID, email="seed-tenant@pg-test.invalid", hashed_password="x"
                )
            )
        yield engine
        await engine.dispose()
        return

    engine = create_async_engine(
        TEST_DATABASE_URL,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    yield engine

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)

    await engine.dispose()


@pytest.fixture
async def db_session(async_engine) -> AsyncGenerator[AsyncSession, None]:
    """Provide a transactional async database session for testing."""
    session_factory = async_sessionmaker(
        bind=async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async with session_factory() as session:
        yield session
        await session.rollback()


async def ensure_users(db: AsyncSession, *user_ids: str) -> None:
    """Persist bare users for the given ids (idempotent). SQLite ignores the FK to ``users``;
    PostgreSQL enforces it, so a test that writes rows for another tenant must create it."""
    for uid in user_ids:
        await db.merge(User(id=uid, email=f"{uid}@pg-test.invalid", hashed_password="x"))
    await db.flush()


@pytest.fixture(autouse=True)
def _tenant_context():
    """Scope all ORM SELECTs to the canonical test user for each test."""
    token = current_user_id.set(TEST_USER_ID)
    yield
    current_user_id.reset(token)


@pytest.fixture
async def current_user(db_session) -> User:
    """Persist and return the canonical authenticated test user."""
    # merge(): on PostgreSQL the canonical tenant is pre-seeded by ``async_engine``.
    user = await db_session.merge(
        User(id=TEST_USER_ID, email="test@example.com", hashed_password="x", is_active=True)
    )
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest.fixture
def sample_job_data() -> dict:
    """Sample job listing data for tests (carries the tenant ``user_id``)."""
    return {
        "user_id": TEST_USER_ID,
        "platform": "linkedin",
        "platform_job_id": "job-12345",
        "title": "Senior Python Developer",
        "company": "TechCorp Inc.",
        "location": "Remote",
        "url": "https://linkedin.com/jobs/view/12345",
        "description": "We are looking for a Senior Python Developer...",
        "job_type": "full-time",
        "remote": True,
        "match_score": 0.85,
        "skills_required": {"required": ["python", "fastapi", "postgresql"], "preferred": []},
        "status": "new",
    }


def _build_test_app(db_session: AsyncSession, *, authenticated: bool):
    """Build a FastAPI app wired to the test session, optionally pre-authenticated."""
    from app.main import create_app

    @asynccontextmanager
    async def _noop_lifespan(app):
        yield

    app = create_app()
    app.router.lifespan_context = _noop_lifespan

    async def override_get_db():
        yield db_session

    async def override_get_tenant_db():
        token = current_user_id.set(TEST_USER_ID)
        try:
            yield db_session
        finally:
            current_user_id.reset(token)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_tenant_db] = override_get_tenant_db

    if authenticated:

        async def override_get_current_user():
            return User(id=TEST_USER_ID, email="test@example.com", is_active=True)

        app.dependency_overrides[get_current_user] = override_get_current_user

    return app


@pytest.fixture
async def client(db_session):
    """Authenticated HTTP test client (auth dependencies overridden)."""
    app = _build_test_app(db_session, authenticated=True)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def anon_client(db_session):
    """HTTP client that exercises the REAL auth stack (no current-user override)."""
    app = _build_test_app(db_session, authenticated=False)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
def sample_candidate_profile() -> dict:
    """Sample candidate profile for tests."""
    return {
        "full_name": "Jane Doe",
        "email": "jane@example.com",
        "phone": "+1-555-0100",
        "summary": "Experienced Python developer with 5+ years...",
        "skills": ["python", "fastapi", "react", "postgresql", "docker"],
        "experience": [
            {
                "title": "Senior Developer",
                "company": "TechCo",
                "dates": "Jan 2020 - Present",
                "description": "Led backend development...",
            },
        ],
        "education": [
            {
                "degree": "BS Computer Science",
                "university": "MIT",
                "year": "2019",
            },
        ],
    }


@pytest.fixture(autouse=True)
def _no_mail_recipient_cap(monkeypatch):
    """Keep the per-recipient mail cap hermetic: leaked Redis state must not skip test mails."""
    import structlog

    from app.services import mailer

    monkeypatch.setattr(mailer, "get_redis", lambda: None)
    # A logger first used after configure_logging(cache_logger_on_first_use=True) is frozen to
    # the app processors and invisible to structlog.testing.capture_logs; use a fresh one.
    monkeypatch.setattr(mailer, "logger", structlog.get_logger(mailer.__name__))
