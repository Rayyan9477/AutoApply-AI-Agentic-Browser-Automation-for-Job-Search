"""Lock down browser-use 1.x's process-wide side effects before it is first imported.

Two entry points, both idempotent:

* ``disable_browser_use_telemetry()`` -- environment only; cheap and import-free, called by the
  API/worker entrypoints at import time.
* ``prepare_browser_use_env()`` -- the above plus neutralising ``browser_use.config.load_env``
  (which would otherwise load the nearest ``.env``, e.g. ``backend/.env``, into ``os.environ``
  when ``browser_use.agent`` / ``browser_use.browser`` are imported). Call it before the first
  ``import browser_use.agent`` (the runtime factory does).

Variable names verified against browser-use 1.0.11 / browser-harness 0.1.14.
"""

from __future__ import annotations

import os

# Forced (not setdefault): a stray inherited value must not turn telemetry or auto-login back on.
_FORCED_ENV: dict[str, str] = {
    "ANONYMIZED_TELEMETRY": "false",  # browser-use AND browser-harness telemetry
    "BH_TELEMETRY": "0",
    "BROWSER_USE_NO_UPDATE_CHECK": "1",
    "BROWSER_USE_AUTO_LOGIN": "false",
    "BROWSER_USE_SETUP_LOGGING": "false",  # our structlog config owns logging
}


def disable_browser_use_telemetry() -> None:
    """Set the browser-use/browser-harness opt-out environment (no browser_use import)."""
    os.environ.update(_FORCED_ENV)


def _noop_load_env() -> None:
    """Replacement for ``browser_use.config.load_env``: never read a ``.env`` into os.environ."""


def prepare_browser_use_env() -> None:
    """Set the opt-out env, then stop browser-use importing ``.env`` files into ``os.environ``."""
    disable_browser_use_telemetry()
    import browser_use.config as bu_config  # first browser_use import; env is already set

    bu_config.load_env = _noop_load_env
