"""Curated, reviewed, PII-free ATS recipes (``library/<family>.md``), injected as a trusted block.

The library solves the cold start: the first run on a Workday tenant already carries the
recipes the test bed taught us. Files are checked into the repo and reviewed like code, so unlike
distilled per-user skills they are NOT treated as untrusted data.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

LIBRARY_DIR = Path(__file__).parent / "library"
FAMILIES = ("greenhouse", "lever", "workday", "ashby", "icims", "smartrecruiters", "generic")
# Raised from 7000 deliberately: workday+generic neared the cap, and a cut would drop the generic
# tail (the final-step / approval rules). Consumers: protocol skills_text max 64 KB (far above);
# tests/unit/test_generic_recipe.py asserts no family is truncated and keeps 500 chars of headroom.
MAX_LIBRARY_CHARS = 9000
_SAFE_FAMILY = re.compile(r"^[a-z0-9_]{1,40}$")


def normalize_family(family: str | None) -> str:
    """Known family name, else ``generic``."""
    value = (family or "").strip().lower()
    return value if value in FAMILIES else "generic"


@lru_cache(maxsize=16)
def _read(family: str) -> str:
    path = LIBRARY_DIR / f"{family}.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def load_library(family: str | None) -> str:
    """Recipe text for ``family`` (the generic recipe is appended for specific families)."""
    fam = normalize_family(family)
    if not _SAFE_FAMILY.match(fam):  # defence in depth: never build a path from raw input
        fam = "generic"
    text = _read(fam)
    if fam != "generic":
        text = f"{text}\n\n{_read('generic')}".strip()
    return text[:MAX_LIBRARY_CHARS]
