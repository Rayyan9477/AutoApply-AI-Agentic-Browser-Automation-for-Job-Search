"""``WorkerIO``: the worker-side implementation of the engine's ``EngineIO`` channel.

The engine (in-process today, a child process later) reports through this object:

* ``emit_step`` / ``emit_cost``  -> throttled ``application_progress`` WebSocket events + metrics;
* ``emit_submit_attempt``        -> a DURABLE marker (via ``on_submit_attempt``) before the next
  step, so a crash or kill can never leave a possibly-submitted run looking safe to retry;
* ``request_intervention``       -> persisted in ``intervene:pending:{user_id}``, announced with
  ``intervention_required``, then BLPOPs the answer and announces ``intervention_resolved``.

The five CDP-backed methods (``screenshot_png``, ``current_host``, ``password_fields_match``,
``freeze``, ``arm_submit_guard``) belong to the engine's own CDP connection: ``EngineIOBase`` leaves
them unimplemented (the submit lock cannot be armed from the parent: the tool fails closed) and
``run_engine`` wraps this object in a bound IO that answers them.

Nothing here logs prompts, answers or page text.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from app.core.automation import intervention as iv
from app.core.automation.runtime.contract import (
    CostEntry,
    EngineIOBase,
    InterventionAnswer,
    InterventionKind,
)
from app.core.storage import StorageService
from app.core.storage.keys import screenshot_key
from app.observability.metrics import browser_actions_total

logger = structlog.get_logger(__name__)

PROGRESS_MIN_INTERVAL_S = 1.0
SIGNED_URL_TTL_S = 900
_MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024
_MAX_STEP_DETAIL = 160
_BLPOP_SLICE_S = 5  # wake periodically so a cancelled run does not sit in a long blocking pop

SubmitAttemptSink = Callable[[str, str, int | None], Awaitable[None]]


class WorkerIO(EngineIOBase):
    """``EngineIO`` for one apply run (see module docstring)."""

    def __init__(
        self,
        *,
        redis: Any | None,
        user_id: str,
        application_id: str,
        platform: str,
        storage: StorageService | None = None,
        on_submit_attempt: SubmitAttemptSink | None = None,
        max_cost_events_per_s: float = PROGRESS_MIN_INTERVAL_S,
    ) -> None:
        self._redis = redis
        self._user_id = user_id
        self._application_id = application_id
        self._platform = platform
        self._storage = storage
        self._on_submit_attempt = on_submit_attempt
        self._min_interval = max_cost_events_per_s
        self._last_progress = 0.0
        self.step = 0
        self.spent_usd = 0.0
        self.submission_attempted = False
        self.interventions = 0

    # --- progress -----------------------------------------------------------------------

    async def _publish(self, event: dict[str, Any]) -> None:
        if self._redis is None:
            return
        try:
            from app.api.websocket.bus import publish_progress

            await publish_progress(self._redis, self._user_id, event)
        except Exception as exc:  # a dropped live update must never abort the run
            logger.debug("worker_io.publish_failed", error=str(exc))

    def _progress_due(self) -> bool:
        now = time.monotonic()
        if now - self._last_progress < self._min_interval:
            return False
        self._last_progress = now
        return True

    def _progress(self, detail: str) -> dict[str, Any]:
        return {
            "type": "application_progress",
            "payload": {
                "application_id": self._application_id,
                "status": "applying",
                "detail": detail,
                "step": self.step,
                "cost_usd": round(self.spent_usd, 4),
            },
        }

    async def emit_step(self, step: int, detail: str) -> None:
        self.step = max(self.step, step)
        browser_actions_total.labels(platform=self._platform, action="step").inc()
        if self._progress_due():
            text = iv.clean_text(detail, _MAX_STEP_DETAIL)
            await self._publish(self._progress(f"step {step}: {text}" if text else f"step {step}"))

    async def emit_cost(self, entry: CostEntry, spent_usd: float) -> None:
        self.spent_usd = max(self.spent_usd, float(spent_usd))
        if self._progress_due():
            await self._publish(self._progress(f"step {self.step}" if self.step else "working"))

    async def emit_submit_attempt(self, *, url: str, method: str, step: int | None) -> None:
        """Record durably BEFORE returning: the engine must not run another step until this is
        stored. ``self.submission_attempted`` is set first so even a failing sink is honoured."""
        self.submission_attempted = True
        if self._on_submit_attempt is not None:
            await self._on_submit_attempt(url, method, step)

    # --- interventions ------------------------------------------------------------------

    async def _store_screenshot(self, request_id: str, screenshot_b64: str | None) -> str | None:
        if not screenshot_b64 or self._storage is None:
            return None
        try:
            data = base64.b64decode(screenshot_b64, validate=True)
        except (binascii.Error, ValueError):
            return None
        if not data or len(data) > _MAX_SCREENSHOT_BYTES:
            return None
        key = screenshot_key(self._user_id, self._application_id, f"intervention-{request_id}.png")
        try:
            await self._storage.put(key, data, content_type="image/png")
        except Exception as exc:
            logger.warning("worker_io.screenshot_store_failed", error=str(exc))
            return None
        return key

    async def _sign(self, key: str | None) -> str | None:
        if not key or self._storage is None:
            return None
        try:
            return await self._storage.url_for(key, expires_in=SIGNED_URL_TTL_S)
        except Exception:
            return None

    async def request_intervention(
        self,
        *,
        kind: InterventionKind,
        prompt: str,
        options: Sequence[str] = (),
        required: bool = True,
        timeout_s: float,
        screenshot_b64: str | None = None,
        host: str | None = None,
        summary: Mapping[str, Any] | None = None,
    ) -> InterventionAnswer:
        request_id = uuid.uuid4().hex
        if self._redis is None:
            return InterventionAnswer(request_id=request_id, status="timed_out")
        self.interventions += 1
        now = datetime.now(UTC)
        shot_key = await self._store_screenshot(request_id, screenshot_b64)
        entry: dict[str, Any] = {
            "request_id": request_id,
            "application_id": self._application_id,
            "kind": iv.frontend_kind(kind),
            "prompt": iv.clean_text(
                prompt,
                iv.MAX_SUBMIT_PROMPT
                if kind == "submit_approval"
                else iv.MAX_QUESTION_PROMPT
                if kind == "question"
                else iv.MAX_PROMPT,
            ),
            "host": iv.clean_host(host),
            "screenshot_key": shot_key,
            "options": [iv.clean_text(o, 200) for o in options][:10] or None,
            "summary": dict(summary) if summary else None,
            "required": bool(required),
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=timeout_s)).isoformat(),
        }
        pkey = iv.pending_key(self._user_id)
        await self._redis.hset(pkey, request_id, json.dumps(entry))
        await self._redis.expire(pkey, int(timeout_s) + 120)
        wire = {k: v for k, v in entry.items() if k not in ("screenshot_key", "required")}
        wire["screenshot_url"] = await self._sign(shot_key)
        await self._publish({"type": "intervention_required", "payload": wire})

        result = "expired"
        answer = InterventionAnswer(request_id=request_id, status="timed_out")
        try:
            raw = await self._wait_answer(request_id, timeout_s)
            if raw is not None:
                answer, result = self._parse_answer(request_id, raw)
        finally:
            # Settle even when the run is cancelled mid-wait: the entry must not outlive the
            # request (the UI would offer a modal nobody is listening to).
            await asyncio.shield(self._settle(request_id, shot_key, result))
        return answer

    async def _wait_answer(self, request_id: str, timeout_s: float) -> dict[str, Any] | None:
        assert self._redis is not None
        deadline = time.monotonic() + timeout_s
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            popped = await self._redis.blpop(
                iv.answer_key(request_id), timeout=max(1, min(_BLPOP_SLICE_S, int(left)))
            )
            if popped is None:
                continue
            try:
                body = json.loads(iv.text_of(popped[1]))
            except ValueError:
                return {"action": "dismiss"}
            return body if isinstance(body, dict) else {"action": "dismiss"}

    @staticmethod
    def _parse_answer(request_id: str, body: Mapping[str, Any]) -> tuple[InterventionAnswer, str]:
        action = str(body.get("action") or "dismiss")
        text = iv.clean_text(body.get("answer"), iv.MAX_ANSWER) or None
        if action == "answer" and text:
            return InterventionAnswer(request_id, "answered", text=text), "answered"
        if action == "approve":
            return InterventionAnswer(request_id, "answered", approved=True), "approved"
        if action == "reject":
            return InterventionAnswer(request_id, "answered", approved=False), "rejected"
        return InterventionAnswer(request_id, "dismissed"), "dismissed"

    async def _settle(self, request_id: str, shot_key: str | None, result: str) -> None:
        assert self._redis is not None
        with contextlib.suppress(Exception):
            await self._redis.hdel(iv.pending_key(self._user_id), request_id)
            await self._redis.delete(iv.answer_key(request_id))
        if shot_key and self._storage is not None:
            # The page may show personal data: it is only needed while the request is open.
            with contextlib.suppress(Exception):
                await self._storage.delete(shot_key)
        await self._publish(
            {
                "type": "intervention_resolved",
                "payload": {
                    "request_id": request_id,
                    "application_id": self._application_id,
                    "result": result,
                },
            }
        )
