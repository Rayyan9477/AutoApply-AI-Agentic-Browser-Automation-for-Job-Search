"""Regression tests for the final pre-release review (timing, NUL, rate limits, export memory)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import BackgroundTasks
from pydantic import ValidationError
from starlette.requests import Request

from app.core import doc_extract, ratelimit
from app.schemas.application import ApplicationStatusUpdate
from app.schemas.job import ManualJobCreate
from app.services import data_export, mailer, password_reset


def test_strip_controls_removes_nul_keeps_whitespace():
    assert doc_extract.strip_controls("Jane\x00Doe\t\nx\r\x07") == "JaneDoe\t\nx\r"


def test_manual_job_strips_nul():
    job = ManualJobCreate(title="T\x00", company="C", description="de\x00sc", location="L\x00")
    assert "\x00" not in (job.title + job.description + (job.location or ""))


def test_manual_job_only_nul_rejected():
    with pytest.raises(ValidationError):
        ManualJobCreate(title="\x00", company="C", description="d")


def test_status_notes_strips_nul():
    upd = ApplicationStatusUpdate(status="applied", notes="a\x00b")
    assert upd.notes == "ab"


def _request(headers: list[tuple[bytes, bytes]]) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/x",
            "headers": headers,
            "client": ("1.2.3.4", 1),
        }
    )


@pytest.mark.parametrize(("per_user", "expect_user"), [(False, False), (True, True)])
async def test_rate_limit_keys_by_user_only_when_asked(per_user, expect_user):
    req = _request([(b"authorization", b"Bearer abc")])
    with (
        patch.object(ratelimit, "_user_id", return_value="u1"),
        patch.object(ratelimit._limiter, "check", AsyncMock()) as check,
    ):
        await ratelimit.rate_limit(5, 60, per_user=per_user)(req)
    assert ("u1" in check.await_args.args[0]) is expect_user


def test_ses_client_is_cached():
    mailer._ses_client_for.cache_clear()
    fake = MagicMock()
    with patch.dict("sys.modules", {"boto3": SimpleNamespace(client=fake)}):
        mailer._ses_client_for("us-east-1")
        mailer._ses_client_for("us-east-1")
    assert fake.call_count == 1


async def test_recipient_cap_skips_after_limit():
    redis = MagicMock()
    counts = iter(range(1, 10))
    redis.incr = AsyncMock(side_effect=lambda _k: next(counts))
    redis.expire = AsyncMock()
    with patch.object(mailer, "get_redis", return_value=redis):
        results = [await mailer._recipient_over_cap("A@x.com") for _ in range(5)]
    assert results == [False, False, False, True, True]


async def test_reset_mail_deferred_to_background(db_session, monkeypatch):
    from app.core.security import hash_password
    from app.models.user import User

    user = User(email="bg@x.com", hashed_password=hash_password("password123"), is_active=True)
    db_session.add(user)
    await db_session.commit()
    sent: list[str] = []

    async def _capture(to: str, link: str) -> None:
        sent.append(link)

    monkeypatch.setattr(password_reset.mailer, "send_password_reset_email", _capture)
    bg = BackgroundTasks()
    await password_reset.request_password_reset(db_session, "bg@x.com", bg)
    assert sent == []  # not sent inline
    assert len(bg.tasks) == 1
    await bg()
    assert len(sent) == 1


async def test_fetch_files_yields_incrementally(monkeypatch):
    active = 0
    peak = 0

    class _Storage:
        async def get(self, key: str) -> bytes:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return key.encode()

    pairs = [(f"a{i}", f"k{i}") for i in range(12)]
    out = [item async for item in data_export._fetch_files(_Storage(), "u", pairs)]  # type: ignore[arg-type]
    assert sorted(o[1] for o in out) == sorted(k for _, k in pairs)
    assert all(o[2] == o[1].encode() for o in out)
    assert peak <= data_export.FILE_FETCH_CONCURRENCY
