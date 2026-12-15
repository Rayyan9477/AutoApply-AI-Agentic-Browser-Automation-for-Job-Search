"""Process-isolated PDF/DOCX parsing with a hard timeout.

``PARSER__ISOLATION=process`` (the production default) runs extraction in a ``spawn``-ed child
(Windows-compatible) that is killed on timeout; on POSIX the child also gets an address-space
cap. ``inline`` runs the same checks in a worker thread (tests). Concurrent parses are bounded
by a semaphore. Every failure surfaces as ``ResumeParseError`` (``RESUME_PARSE_FAILED``, 422)
with a user-safe message; the internal reason is only logged.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import weakref
from collections.abc import Callable
from typing import Any

import structlog

from app.config.settings import get_settings
from app.core.doc_extract import (
    CHILD_MEMORY_LIMIT_BYTES,
    GENERIC_FAILURE,
    Limits,
    child_entry,
    extract_text,
)
from app.core.exceptions import ParseError

logger = structlog.get_logger(__name__)

TIMEOUT_MESSAGE = "This file took too long to process. Try a simpler or smaller file."
_JOIN_GRACE_S = 5.0

_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


class ResumeParseError(ParseError):
    """A résumé file could not be parsed safely; ``message`` is safe to show the user."""

    def __init__(self, message: str = GENERIC_FAILURE) -> None:
        super().__init__("", message)
        self.code = "RESUME_PARSE_FAILED"


def _limits() -> Limits:
    p = get_settings().parser
    return Limits(
        p.max_pages, p.max_uncompressed_bytes, p.max_zip_members, p.max_child_memory_bytes
    )


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(max(1, get_settings().parser.max_concurrency))
        _semaphores[loop] = sem
    return sem


def _run_process(
    target: Callable[..., Any],
    args: tuple[Any, ...],
    timeout_s: float,
    proc_sink: list[Any] | None = None,
    memory_limit: int = CHILD_MEMORY_LIMIT_BYTES,
) -> Any:
    """Blocking: run ``target(*args)`` in a spawned child; kill it on timeout. Thread-safe."""
    ctx = multiprocessing.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    proc = ctx.Process(
        target=child_entry, args=(child_conn, target, args, memory_limit), daemon=True
    )
    proc.start()
    child_conn.close()
    if proc_sink is not None:
        proc_sink.append(proc)
    try:
        if not parent_conn.poll(timeout_s):
            logger.warning("parser_sandbox.timeout", timeout_s=timeout_s)
            raise ResumeParseError(TIMEOUT_MESSAGE)
        try:
            kind, payload = parent_conn.recv()
        except (EOFError, OSError) as exc:
            proc.join(1.0)
            logger.warning("parser_sandbox.child_crashed", exitcode=proc.exitcode)
            raise ResumeParseError(GENERIC_FAILURE) from exc
    finally:
        parent_conn.close()
        proc.join(0.5)
        if proc.is_alive():
            proc.kill()
            proc.join(_JOIN_GRACE_S)
    if kind == "ok":
        return payload
    if kind == "rejected":
        logger.info("parser_sandbox.rejected", reason=payload)
        raise ResumeParseError(str(payload))
    logger.warning("parser_sandbox.child_error", reason=payload)
    raise ResumeParseError(GENERIC_FAILURE)


def _run_inline(path: str, suffix: str, limits: Limits) -> str:
    try:
        return extract_text(path, suffix, limits)
    except ParseError as exc:
        logger.info("parser_sandbox.rejected", reason=exc.message)
        raise ResumeParseError(exc.message) from exc
    except Exception as exc:
        logger.warning("parser_sandbox.inline_error", reason=f"{type(exc).__name__}: {exc}"[:300])
        raise ResumeParseError(GENERIC_FAILURE) from exc


async def extract_isolated(path: str, suffix: str) -> str:
    """Extract text from a PDF/DOCX under the configured isolation. Raises ResumeParseError."""
    settings = get_settings().parser
    limits = _limits()
    async with _semaphore():
        if settings.isolation == "process":
            return await asyncio.to_thread(
                _run_process,
                extract_text,
                (path, suffix, limits),
                settings.timeout_s,
                None,
                limits.max_child_memory_bytes,
            )
        return await asyncio.to_thread(_run_inline, path, suffix, limits)
