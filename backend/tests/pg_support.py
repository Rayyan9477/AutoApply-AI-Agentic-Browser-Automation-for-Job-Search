"""Opt-in PostgreSQL test-database support (``AUTOAPPLY_TEST_DATABASE_URL``).

The guard refuses anything that is not a local throwaway database, because the suite runs
``drop_all`` / ``TRUNCATE`` against it.
"""

from sqlalchemy.engine import make_url

_LOCAL_HOSTS = {"localhost", "127.0.0.1"}
# Query params the driver merges into connect kwargs; anything else could override host/db.
_ALLOWED_QUERY = {"ssl", "sslmode"}


def validate_pg_test_url(url: str) -> str:
    """Return ``url`` if it is a localhost PostgreSQL URL whose DB name contains ``test``."""
    parsed = make_url(url)
    if not parsed.drivername.startswith("postgresql"):
        raise RuntimeError("AUTOAPPLY_TEST_DATABASE_URL must be a postgresql URL")
    if parsed.host not in _LOCAL_HOSTS:
        raise RuntimeError(
            f"refusing AUTOAPPLY_TEST_DATABASE_URL: host {parsed.host!r} is not localhost"
        )
    if "test" not in (parsed.database or "").lower():
        raise RuntimeError(
            "refusing AUTOAPPLY_TEST_DATABASE_URL: database name must contain 'test'"
        )
    extra = set(parsed.query) - _ALLOWED_QUERY
    if extra:
        raise RuntimeError(
            f"refusing AUTOAPPLY_TEST_DATABASE_URL: query params {sorted(extra)} not allowed"
        )
    return url
