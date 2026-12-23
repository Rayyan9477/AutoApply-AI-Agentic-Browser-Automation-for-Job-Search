"""One-off migration entrypoint: ``python -m scripts.migrate`` (``alembic upgrade head``).

The database URL is built from ``DB__*`` parts (or ``DATABASE_URL``) by ``app/db/migrations/env.py``
and handed to the engine as a URL object, so passwords with ``%``, ``@`` or ``:`` are safe.
Migrations must be expand-only so the previous release keeps working while this runs.
"""

import os
import re
import sys
import traceback
from pathlib import Path

from alembic import command
from alembic.config import Config

from app.config.connections import redact_url
from app.observability.redaction import scrub_text

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s'\"<>]+")
# ``key=value`` / ``key: value`` / ``'key': 'value'`` / ``"key":"value"`` and the SQL form
# ``PASSWORD 'value'`` (bare whitespace separator only before a QUOTED value, so prose such as
# "password authentication failed" is left intact).
_KV_SECRET_RE = re.compile(
    r"""(?ix)
    (?<![a-z0-9])
    (?P<q>["']?)
    (?P<key>[a-z0-9_]*(?:password|passwd|pwd|secret|token|_key))
    (?P=q)
    (?:
        (?P<sep>\s*[=:]\s*)(?P<val>'[^']*'|"[^"]*"|[^\s,;)'"}\]]+)
      | (?P<sep2>\s+)(?P<val2>'[^']*'|"[^"]*")
    )
    """
)
_SECRET_ENV = ("DB__PASSWORD", "DATABASE_URL", "REDIS__AUTH_TOKEN", "APP_DB_PASSWORD")


def redact_traceback(text: str) -> str:
    """Strip URL userinfo, ``password=...`` pairs, emails and the raw env secrets from ``text``."""
    for name in _SECRET_ENV:
        val = os.environ.get(name, "")
        if len(val) >= 4:
            text = text.replace(val, "[REDACTED]")
    text = _URL_RE.sub(lambda m: redact_url(m.group(0)), text)
    text = _KV_SECRET_RE.sub(
        lambda m: f"{m['q']}{m['key']}{m['q']}{m['sep'] or m['sep2']}[REDACTED]", text
    )
    return scrub_text(text)


def run(revision: str = "head") -> None:
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_BACKEND_DIR / "app" / "db" / "migrations"))
    command.upgrade(cfg, revision)


def main() -> int:
    try:
        run()
    except Exception as exc:
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        print(f"migrate failed: {type(exc).__name__}\n{redact_traceback(tb)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
