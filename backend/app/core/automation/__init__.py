"""Browser automation: AI-driven agents and platform integrations.

Platform session persistence lives in the encrypted CredentialStore
(``app/core/secrets/credential_store.py``) via the platform-sessions API.

``BrowserAgent`` is exported lazily (PEP 562): importing ``app.core.automation.runtime.*`` in the
isolated engine child must not pull litellm / sqlalchemy / redis / ``app.models`` through the
agent module.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.core.automation.agent import BrowserAgent

__all__ = ["BrowserAgent"]


def __getattr__(name: str) -> Any:
    if name == "BrowserAgent":
        from app.core.automation.agent import BrowserAgent

        return BrowserAgent
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
