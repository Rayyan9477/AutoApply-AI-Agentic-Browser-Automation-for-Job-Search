"""Human-in-the-loop intervention rendezvous (CAPTCHA / 2FA / question / submit approval).

The engine blocks in a tool while the user decides; because the worker and the API are separate
processes the rendezvous goes through Redis:

* ``intervene:pending:{user_id}`` (hash, request_id -> JSON): what is waiting for this user. It is
  the source of truth for ``GET /applications/interventions/pending`` and for ownership: the API
  only accepts an answer for a request id that sits in the CALLER's hash.
* ``intervene:answer:{request_id}`` (list): the answer. The API claims the pending entry with
  ``HDEL`` (exactly one answer wins), then ``RPUSH``es; the worker ``BLPOP``s it.

The legacy ``intervene:{application_id}`` helpers stay for the old ``{response}`` body.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any, Literal, cast

from redis.asyncio import Redis

Action = Literal["answer", "approve", "reject", "dismiss"]
ACTIONS: tuple[str, ...] = ("answer", "approve", "reject", "dismiss")
# Kinds the frontend knows (the engine's "site_account" is shown as account_verification).
FRONTEND_KINDS = (
    "captcha",
    "2fa",
    "verification",
    "question",
    "submit_approval",
    "account_verification",
)
# Kinds answered with approve/reject; every other kind is answered with text (or dismissed).
DECISION_KINDS = frozenset({"submit_approval", "account_verification"})
PENDING_TTL_S = 3600
ANSWER_TTL_S = 600
MAX_PROMPT = 500
MAX_SUBMIT_PROMPT = 2000  # the answers/files summary approved before the final submit
MAX_QUESTION_PROMPT = 2000  # ask_user_question: every missing field batched as a numbered list
MAX_ANSWER = 2000
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩]")
_HOST = re.compile(r"[^a-z0-9.\-:\[\]]")


def pending_key(user_id: str) -> str:
    return f"intervene:pending:{user_id}"


def answer_key(request_id: str) -> str:
    return f"intervene:answer:{request_id}"


def intervention_key(application_id: str) -> str:
    """Legacy per-application key (the old ``{response}`` body)."""
    return f"intervene:{application_id}"


def frontend_kind(kind: str) -> str:
    """Engine kind -> the kind the UI renders (``site_account`` is ``account_verification``)."""
    return "account_verification" if kind == "site_account" else kind


def clean_text(value: object, cap: int) -> str:
    """Single-purpose hygiene for text shown to (or typed by) the user: no control chars, capped."""
    return _CONTROL.sub(" ", str(value or "")).strip()[:cap]


def clean_host(value: object) -> str:
    return _HOST.sub("", str(value or "").lower())[:255]


def text_of(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _expired(entry: dict[str, Any], now: datetime) -> bool:
    try:
        return datetime.fromisoformat(str(entry["expires_at"])) <= now
    except (KeyError, ValueError):
        return True


async def list_pending(redis: Redis, user_id: str) -> list[dict[str, Any]]:
    """The caller's live pending requests, oldest first. Expired or corrupt entries are dropped."""
    client = cast(Any, redis)
    raw = await client.hgetall(pending_key(user_id))
    now = datetime.now(UTC)
    live: list[dict[str, Any]] = []
    for rid, blob in raw.items():
        try:
            entry = json.loads(text_of(blob))
        except ValueError:
            entry = None
        if not isinstance(entry, dict) or _expired(entry, now):
            await client.hdel(pending_key(user_id), rid)
            continue
        live.append(entry)
    return sorted(live, key=lambda e: str(e.get("created_at", "")))


async def get_pending(redis: Redis, user_id: str, request_id: str) -> dict[str, Any] | None:
    """One pending request of ``user_id`` (None when unknown, expired or someone else's)."""
    blob = await cast(Any, redis).hget(pending_key(user_id), request_id)
    if blob is None:
        return None
    try:
        entry = json.loads(text_of(blob))
    except ValueError:
        return None
    if not isinstance(entry, dict) or _expired(entry, datetime.now(UTC)):
        return None
    return entry


async def post_answer(
    redis: Redis, user_id: str, request_id: str, action: str, answer: str | None
) -> bool:
    """Claim ``request_id`` (HDEL) and deliver the answer. False when it was already claimed."""
    client = cast(Any, redis)
    if not await client.hdel(pending_key(user_id), request_id):
        return False
    body = json.dumps({"action": action, "answer": clean_text(answer, MAX_ANSWER) or None})
    await client.rpush(answer_key(request_id), body)
    await client.expire(answer_key(request_id), ANSWER_TTL_S)
    return True


def needs_intervention_event(application_id: str, kind: str, prompt: str) -> dict[str, Any]:
    """Legacy WS event (kept for the old path)."""
    return {
        "type": "intervention_required",
        "payload": {"application_id": application_id, "kind": kind, "prompt": prompt},
    }


async def request_intervention(
    redis: Redis, application_id: str, *, timeout: int = 300
) -> str | None:
    """Legacy: block until the user responds via the old API body, or ``None`` on timeout."""
    result = await cast(Any, redis).blpop(intervention_key(application_id), timeout=timeout)
    if result is None:
        return None
    _key, value = result
    return text_of(value)


async def resolve_intervention(redis: Redis, application_id: str, response: str) -> None:
    """Legacy: deliver the user's response to a worker waiting on the old key."""
    key = intervention_key(application_id)
    client = cast(Any, redis)
    await client.rpush(key, response)
    await client.expire(key, ANSWER_TTL_S)
