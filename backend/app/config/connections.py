"""Build DB / Redis connection objects from ``Settings`` (parts first, legacy URL fallback)."""

from urllib.parse import quote

from arq.connections import RedisSettings
from sqlalchemy.engine import URL

from app.config.settings import Settings


def build_database_url(s: Settings) -> URL | str:
    """Return a SQLAlchemy URL built from ``DB__*`` parts, else ``DATABASE_URL`` unchanged.

    ``URL.create`` keeps special characters in the password intact (no manual quoting).
    """
    db = s.db
    if not db.host:
        return s.database_url
    return URL.create(
        "postgresql+asyncpg",
        username=db.username or None,
        password=db.password.get_secret_value() or None,
        host=db.host,
        port=db.port,
        database=db.name,
    )


def build_redis_url(s: Settings) -> str:
    """Return a redis-py URL from ``REDIS__*`` parts (token percent-encoded), else ``REDIS_URL``."""
    r = s.redis
    if not r.host:
        return s.redis_url
    scheme = "rediss" if r.tls else "redis"
    token = r.auth_token.get_secret_value()
    auth = f":{quote(token, safe='')}@" if token else ""
    query = "?ssl_check_hostname=true" if r.tls else ""
    return f"{scheme}://{auth}{r.host}:{r.port}/{r.db}{query}"


def build_redis_settings(s: Settings) -> RedisSettings:
    """arq ``RedisSettings`` from parts.

    arq's ``from_dsn`` does not unquote passwords, so parts are passed explicitly; only the legacy
    ``REDIS_URL`` fallback uses ``from_dsn``.
    """
    r = s.redis
    if not r.host:
        return RedisSettings.from_dsn(s.redis_url)
    return RedisSettings(
        host=r.host,
        port=r.port,
        database=r.db,
        password=r.auth_token.get_secret_value() or None,
        ssl=r.tls,
        ssl_check_hostname=r.tls,
    )


def redact_url(url: str | URL) -> str:
    """Strip the userinfo (password) from a URL for logs."""
    if isinstance(url, URL):
        return url.render_as_string(hide_password=True)
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    authority, slash, tail = rest.partition("/")
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    return f"{scheme}://{authority}{slash}{tail}"
