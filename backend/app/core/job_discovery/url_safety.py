"""URL safety for job links that are rendered as hrefs in the UI."""

from urllib.parse import urlparse

import structlog

logger = structlog.get_logger(__name__)


def safe_http_url(url: str | None, *, context: str = "") -> str | None:
    """Return ``url`` stripped if it is an http(s) URL with a host, else ``None`` (logged)."""
    value = (url or "").strip()
    if not value:
        return None
    try:
        parsed = urlparse(value)
    except ValueError:
        parsed = None
    if parsed is not None and parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return value
    logger.warning("job_url_dropped", context=context, scheme=parsed.scheme if parsed else "")
    return None
