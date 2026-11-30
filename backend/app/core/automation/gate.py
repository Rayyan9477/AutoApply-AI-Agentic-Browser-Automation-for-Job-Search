"""Server-side kill switches for the browser-driven surfaces (job boards, session import).

``FeatureDisabledError`` carries code ``FEATURE_DISABLED``. Routes that can raise it use
``FeatureGateRoute`` so the client always gets ``403 {"detail", "code"}`` regardless of the
global exception handler's status mapping.
"""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from app.config.settings import get_settings
from app.core.exceptions import AutoApplyError

FEATURE_DISABLED = "FEATURE_DISABLED"
BOARDS_MESSAGE = "Only the Exa job source is available right now."
SESSIONS_MESSAGE = "Connecting job-site accounts is not available in the beta."


class FeatureDisabledError(AutoApplyError):
    """The requested feature is switched off server-side."""

    def __init__(self, message: str = "This feature is not available in the beta.") -> None:
        super().__init__(message, code=FEATURE_DISABLED)


def boards_enabled() -> bool:
    return bool(get_settings().features.board_search)


def session_import_enabled() -> bool:
    return bool(get_settings().features.session_import)


def require_boards() -> None:
    """Refuse board search / scrape / apply when the board kill switch is off."""
    if not boards_enabled():
        raise FeatureDisabledError(BOARDS_MESSAGE)


def require_platform_sessions_enabled() -> None:
    """Router dependency: every /platform-sessions route is 403 when the switch is off."""
    if not session_import_enabled():
        raise FeatureDisabledError(SESSIONS_MESSAGE)


class FeatureGateRoute(APIRoute):
    """Route class that renders ``FeatureDisabledError`` as ``403 {detail, code}``."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except FeatureDisabledError as exc:
                return JSONResponse(
                    status_code=403, content={"detail": exc.message, "code": exc.code}
                )

        return handler
