"""Shared schema field types."""

from datetime import UTC, datetime
from typing import Annotated

from pydantic import PlainSerializer


def _utc_iso(value: datetime) -> str:
    """Naive datetimes are stored UTC; emit an explicit offset so browsers parse them as UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


UTCDatetime = Annotated[datetime, PlainSerializer(_utc_iso, return_type=str, when_used="json")]
