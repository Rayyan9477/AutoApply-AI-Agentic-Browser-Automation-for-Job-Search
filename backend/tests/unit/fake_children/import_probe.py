"""Import-graph probes run under ``python -I`` in a scratch cwd (IMP-1, IMP-2).

``child-env``: what importing the engine + browser_use does to ``os.environ`` / ``.env`` loading.
``parent``: what a worker parent (tasks + apply + isolation) must NOT import.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))


def child_env() -> dict:
    before = dict(os.environ)
    import app.core.automation.runtime.engine  # noqa: F401
    from app.observability.browser_env import _FORCED_ENV, prepare_browser_use_env

    prepare_browser_use_env()
    import browser_use.agent  # noqa: F401

    after = dict(os.environ)
    changed = {k: after.get(k) for k in set(before) | set(after) if before.get(k) != after.get(k)}
    settings_mod = sys.modules.get("app.config.settings")
    built = settings_mod.get_settings.cache_info().currsize if settings_mod else 0
    return {"changed": changed, "forced": sorted(_FORCED_ENV), "settings_built": built}


def parent() -> dict:
    import app.core.automation.runtime.apply
    import app.core.automation.runtime.isolation
    import app.workers.tasks  # noqa: F401

    return {
        "browser_use": sorted(
            m for m in sys.modules if m == "browser_use" or m.startswith("browser_use.")
        )
    }


if __name__ == "__main__":
    print("PROBE-JSON " + json.dumps({"child-env": child_env, "parent": parent}[sys.argv[1]]()))
