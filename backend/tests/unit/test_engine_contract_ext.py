"""Contract extension: the engine-CDP methods on EngineIO, the parent-side base, outcome cookies."""

from __future__ import annotations

import pytest

from app.config.settings import RetentionSettings
from app.core.automation.runtime import contract as c
from app.core.automation.runtime.engine import redact_excerpt, write_history


def test_engine_io_declares_the_cdp_methods() -> None:
    for name in (
        "screenshot_png",
        "current_host",
        "password_fields_match",
        "freeze",
        "arm_submit_guard",
    ):
        assert hasattr(c.EngineIO, name)


async def test_base_refuses_to_answer_cdp_methods() -> None:
    base = c.EngineIOBase()
    with pytest.raises(NotImplementedError):  # fail closed: an unwired IO can never arm the lock
        await base.arm_submit_guard()
    with pytest.raises(NotImplementedError):
        await base.screenshot_png()
    with pytest.raises(NotImplementedError):
        base.current_host()
    with pytest.raises(NotImplementedError):
        await base.password_fields_match("x")
    with pytest.raises(NotImplementedError):
        await base.freeze()


def test_outcome_cookies_are_never_in_repr() -> None:
    out = c.ApplyOutcome(
        outcome="not_submitted",
        stop_reason="done",
        submission_attempted=False,
        cookies=({"name": "sid", "value": "SECRETVALUE"},),
    )
    assert "SECRETVALUE" not in repr(out) and out.cookies


def test_retention_history_days_default() -> None:
    assert RetentionSettings().history_days == 90


def test_redact_excerpt_removes_secrets_emails_and_phones() -> None:
    sens = {"*.acme.com": {"x_first_name": "Jordan", "x_password": "Vault#Pass1"}}
    text = "Hello  Jordan\nmail jordan.testcase@example.test call +1 555 0100 pw Vault#Pass1 JORDAN"
    out = redact_excerpt(text, sens)
    assert "Jordan" not in out and "JORDAN" not in out and "Vault#Pass1" not in out
    assert "example.test" not in out and "555 0100" not in out
    assert "<secret:x_first_name>" in out and len(redact_excerpt("a" * 5000, {})) == 2000


def test_write_history_strips_images(tmp_path) -> None:
    import gzip
    import json

    from pydantic_ai.messages import BinaryContent, ModelRequest, UserPromptPart

    msg = ModelRequest(
        parts=[
            UserPromptPart(content=["look", BinaryContent(b"\x89PNG" * 50, media_type="image/png")])
        ]
    )
    dest = tmp_path / "h.json.gz"
    assert write_history([msg], dest) == str(dest)
    raw = gzip.open(dest, "rt", encoding="utf-8").read()
    assert "look" in raw and "image stripped" in raw
    json.loads(raw)
