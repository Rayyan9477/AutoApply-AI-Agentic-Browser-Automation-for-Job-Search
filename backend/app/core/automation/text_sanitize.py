"""Light home for ``sanitize_user_text`` (no platform / agent / litellm imports).

The isolated engine child imports ``guardrails``, which needs this helper; living in
``platforms.base`` it dragged ``platforms`` -> ``agent`` -> ``litellm`` into the child.
``platforms.base`` re-exports the names, so existing importers keep working.
"""

from __future__ import annotations

import re

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
MAX_QUERY_CHARS = 200


def sanitize_user_text(text: str) -> str:
    """Strip control characters/newlines and cap length (prompt-injection hygiene)."""
    return _CONTROL_RE.sub(" ", str(text)).strip()[:MAX_QUERY_CHARS]
