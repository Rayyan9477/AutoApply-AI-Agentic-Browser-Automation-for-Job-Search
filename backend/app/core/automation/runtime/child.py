"""Entrypoint of the isolated engine child: ``python -I -B -X utf8 -m ...runtime.child``.

The child speaks NDJSON on private fds (see ``protocol``), runs ``run_engine`` and reports through
``ChildIO``. The module top imports only stdlib, ``child_hardening`` and ``protocol`` so signal
handlers are installed BEFORE ``browser_use`` is ever imported (browser-use only installs its own
handlers over ``SIG_DFL``). There is NO test hook in ``Init``: a scripted model can only be
injected by ``tests/browser_bed/scripted_child.py`` passing ``test_hooks`` to ``main``; the
production entry hard-codes its engine options. Spec sections 6, 7 and 15.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import io
import json
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from app.core.automation.runtime import child_hardening as hardening
from app.core.automation.runtime import protocol as proto
from app.core.automation.runtime.contract import (
    ContractError,
    CostEntry,
    EngineIOBase,
    InterventionAnswer,
)

EXIT_OK, EXIT_INIT, EXIT_INTERNAL, EXIT_HARDENING, EXIT_HOOKS, EXIT_PARENT_GONE, EXIT_FORCED = (
    0,
    64,
    70,
    71,
    72,
    73,
    75,
)
ACK_WAIT_S = 15.0
INIT_WAIT_S = 30.0
OUTCOME_DRAIN_S = 5.0
_QUEUE_MAX = 256


@dataclass(frozen=True)
class ChildTestHooks:
    """Passed ONLY by ``tests/browser_bed/scripted_child.py`` (never reachable from ``Init``)."""

    engine_options: Callable[[Any], Any]
    diag_path: Path | None = None
    ignore_cancel: bool = False


# ---- channel ------------------------------------------------------------------------------


class ChildChannel:
    """One reader thread and one writer thread bridged to the event loop (spec R4, R5)."""

    def __init__(self, proto_in: int, proto_out: int, loop: asyncio.AbstractEventLoop) -> None:
        self._in, self._out, self._loop = proto_in, proto_out, loop
        self._q: queue.Queue[tuple[bytes, asyncio.Future[None] | None] | None] = queue.Queue(
            maxsize=_QUEUE_MAX
        )
        self._seq = 0
        self.cancel_requested = asyncio.Event()
        self.parent_gone = asyncio.Event()
        self.cancel_teardown_s: float | None = None
        self._init_fut: asyncio.Future[Any] = loop.create_future()
        self._replies: dict[int, asyncio.Future[Any]] = {}
        self._early: dict[int, Any] = {}
        self._started = False

    # -- lifecycle --
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        threading.Thread(target=self._read_loop, name="aa-proto-in", daemon=True).start()
        threading.Thread(target=self._write_loop, name="aa-proto-out", daemon=True).start()

    def _read_loop(self) -> None:
        first = True
        try:
            fh = os.fdopen(self._in, "rb", buffering=0)
            reader = io.BufferedReader(fh, buffer_size=65536)
            while True:
                line = reader.readline(proto.MAX_INIT_BYTES + 1 if first else 65537)
                if not line:
                    break
                try:
                    frame: Any = proto.decode_parent(line, init=first)
                except ValueError as exc:
                    frame = exc
                was_first, first = first, False
                self._loop.call_soon_threadsafe(self._on_frame, frame, was_first)
        except (OSError, ValueError):
            pass
        self._loop.call_soon_threadsafe(self._on_eof)

    def _on_eof(self) -> None:
        self.parent_gone.set()
        if not self._init_fut.done():
            self._init_fut.set_result(None)
        for fut in self._replies.values():
            if not fut.done():
                fut.set_result(None)

    def _on_frame(self, frame: Any, was_first: bool) -> None:
        if isinstance(frame, ValueError):
            if was_first and not self._init_fut.done():
                self._init_fut.set_exception(frame)
            else:
                self.parent_gone.set()  # a malformed parent frame: stop
            return
        if frame.t == "init":
            if not self._init_fut.done():
                self._init_fut.set_result(frame)
        elif frame.t == "cancel":
            self.cancel_teardown_s = frame.teardown_s
            self.cancel_requested.set()
        elif frame.t in ("ack", "answer"):
            fut = self._replies.get(frame.re)
            if fut is not None and not fut.done():
                fut.set_result(frame)
            else:
                self._early[frame.re] = frame

    def _write_loop(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            data, fut = item
            err: BaseException | None = None
            try:
                view = memoryview(data)
                while view:
                    n = os.write(self._out, view)
                    view = view[n:]
            except OSError as exc:
                err = exc
                self._loop.call_soon_threadsafe(self.parent_gone.set)
            if fut is not None:
                self._loop.call_soon_threadsafe(_resolve, fut, err)

    # -- sending --
    def _build(self, cls: type[BaseModel], fields: dict[str, Any]) -> bytes:
        frame = cls.model_validate({"seq": self._seq, **fields}, strict=False)
        return proto.encode(frame)

    async def send(self, cls: type[BaseModel], **fields: Any) -> int:
        """Must-deliver: returns the frame's seq once it is written and flushed."""
        while self._q.full():
            if self.parent_gone.is_set():
                raise BrokenPipeError("parent gone")
            await asyncio.sleep(0.01)
        data = self._build(cls, fields)
        seq = self._seq
        self._seq += 1
        fut: asyncio.Future[None] = self._loop.create_future()
        self._q.put_nowait((data, fut))
        await fut
        return seq

    def send_droppable(self, cls: type[BaseModel], **fields: Any) -> bool:
        if self._q.full():
            return False
        data = self._build(cls, fields)
        self._seq += 1
        self._q.put_nowait((data, None))
        return True

    def send_raw_nowait(self, cls: type[BaseModel], **fields: Any) -> None:
        with contextlib.suppress(queue.Full):
            data = self._build(cls, fields)
            self._seq += 1
            self._q.put_nowait((data, None))

    async def wait_init(self, timeout: float) -> Any:
        return await asyncio.wait_for(asyncio.shield(self._init_fut), timeout)

    async def wait_reply(self, seq: int, timeout: float) -> Any | None:
        if seq in self._early:
            return self._early.pop(seq)
        fut: asyncio.Future[Any] = self._loop.create_future()
        self._replies[seq] = fut
        try:
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError:
            return None
        finally:
            self._replies.pop(seq, None)

    def close(self) -> None:
        with contextlib.suppress(queue.Full):
            self._q.put_nowait(None)


def _resolve(fut: asyncio.Future[None], err: BaseException | None) -> None:
    if fut.done():
        return
    if err is None:
        fut.set_result(None)
    else:
        fut.set_exception(BrokenPipeError(str(err)))


# ---- ChildIO ------------------------------------------------------------------------------


def _clip(text: str | None, limit: int) -> str | None:
    return None if text is None else text[:limit]


class ChildIO(EngineIOBase):
    """``EngineIO`` over the protocol; the four CDP methods are answered by the engine."""

    def __init__(self, chan: ChildChannel) -> None:
        self._chan = chan

    async def emit_step(self, step: int, detail: str) -> None:
        self._chan.send_droppable(proto.Step, n=max(0, min(step, 100_000)), detail=detail[:160])

    async def emit_cost(self, entry: CostEntry, spent_usd: float) -> None:
        await self._chan.send(
            proto.Cost,
            model=proto.sanitize_model(entry.model),
            input_tokens=min(entry.input_tokens, 100_000_000),
            output_tokens=min(entry.output_tokens, 100_000_000),
            cache_read_tokens=min(entry.cache_read_tokens, 100_000_000),
            cache_write_tokens=min(entry.cache_write_tokens, 100_000_000),
            cost_usd=min(entry.cost_usd, 100.0),
            price_known=entry.price_known,
            spent_usd=max(0.0, spent_usd),
        )

    async def emit_submit_attempt(self, *, url: str, method: str, step: int | None) -> None:
        verb = (
            method.upper()
            if method.upper() in ("POST", "PUT", "PATCH", "DELETE", "GET")
            else "POST"
        )
        seq = await self._chan.send(
            proto.SubmitAttempt,
            url=url[:2048],
            method=verb,
            step=step if step and step > 0 else None,
        )
        await self._chan.wait_reply(seq, ACK_WAIT_S)  # the parent already holds the frame

    async def request_intervention(
        self,
        *,
        kind: str,
        prompt: str,
        options: Sequence[str] = (),
        required: bool = True,
        timeout_s: float,
        screenshot_b64: str | None = None,
        host: str | None = None,
        summary: Any = None,
    ) -> InterventionAnswer:
        cap = 2000 if kind in ("submit_approval", "question") else 500
        seq = await self._chan.send(
            proto.InterventionRequest,
            kind=kind,
            prompt=prompt[:cap],
            options=[o[:200] for o in list(options)[:10]],
            required=required,
            timeout_s=max(0.1, min(float(timeout_s), 3600.0)),
            screenshot_b64=screenshot_b64
            if screenshot_b64 and len(screenshot_b64) <= 7_000_000
            else None,
            host=_clip(host, 253),
            summary=_summary(summary),
        )
        answer: Any = None
        try:
            answer = await self._chan.wait_reply(seq, timeout_s + 3)
        finally:
            if answer is None:
                with contextlib.suppress(Exception):
                    await self._chan.send(proto.InterventionAbandon, re=seq)
        if answer is None or answer.t != "answer":
            return InterventionAnswer(request_id="timeout", status="timed_out")
        return InterventionAnswer(
            request_id=answer.request_id or "answer",
            status=answer.status,
            text=answer.text,
            approved=answer.approved,
        )


def _summary(raw: Any) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        fields = [
            {"label": str(f.get("label", ""))[:100], "value": str(f.get("value", ""))[:500]}
            for f in list(raw.get("fields", []))[:20]
        ]
        files = [
            {
                "name": str(f.get("name", ""))[:120],
                "size": max(0, min(int(f.get("size", 0)), 52_428_800)),
            }
            for f in list(raw.get("files", []))[:5]
        ]
        return {"fields": fields, "files": files}
    except (AttributeError, TypeError, ValueError):
        return None


# ---- bootstrap ----------------------------------------------------------------------------


def _install_signals(loop: asyncio.AbstractEventLoop, request_cancel: Callable[[], None]) -> None:
    assert not any(
        m == "browser_use" or m.startswith("browser_use.") for m in sys.modules
    ), "browser_use was imported before the signal handlers"
    if sys.platform == "win32":
        for name in ("SIGTERM", "SIGBREAK", "SIGINT"):
            sig = getattr(signal, name, None)
            if sig is not None:
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(request_cancel))
        return
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        loop.add_signal_handler(sig, request_cancel)


def _prepare_env() -> None:
    from app.observability.browser_env import prepare_browser_use_env

    prepare_browser_use_env()  # the first browser_use import


def _import_engine() -> Any:
    from app.core.automation.runtime import engine

    return engine


@dataclass
class Bootstrap:
    """The bootstrap steps as injectable callables (CHILD-ORDER proves their order)."""

    take_fds: Callable[[], tuple[int, int]] = hardening.take_protocol_fds
    harden: Callable[[hardening.Expected], hardening.HardeningReport] = hardening.harden
    install_signals: Callable[[asyncio.AbstractEventLoop, Callable[[], None]], None] = (
        _install_signals
    )
    prepare_env: Callable[[], None] = _prepare_env
    import_engine: Callable[[], Any] = _import_engine


def _scrub_sys_path() -> None:
    """Drop the run dir (our cwd) from ``sys.path``: ``litellm`` appends ``os.getcwd()`` at import
    time, and model code can write into the run dir: a planted module must never be importable."""
    cwd = os.path.normcase(os.path.realpath(os.getcwd()))
    sys.path[:] = [p for p in sys.path if not p or os.path.normcase(os.path.realpath(p)) != cwd]
    sys.path[:] = [p for p in sys.path if p]  # "" means the cwd too


def _expected_from_env() -> hardening.Expected:
    env = os.environ
    level = env.get("AA_LEVEL", "same_user")
    return hardening.Expected(
        level=level,
        uid=int(env["AA_EXPECTED_UID"]) if env.get("AA_EXPECTED_UID") else None,
        gid=int(env["AA_EXPECTED_GID"]) if env.get("AA_EXPECTED_GID") else None,
        parent_pid=int(env.get("AA_PARENT_PID", "0") or 0),
        max_procs=int(env.get("AA_MAX_PROCS", "4096") or 4096),
    )


def _raw_fatal(proto_out: int, code: str, detail: str = "") -> None:
    with contextlib.suppress(Exception):
        data = proto.encode(proto.Fatal(seq=0, code=code, detail=detail[:200]))  # type: ignore[arg-type]
        os.write(proto_out, data)


def _diag(hooks: ChildTestHooks | None, stage: str, **extra: Any) -> None:
    """Test entry only: a snapshot of the child's own state for TIER-2/5."""
    if hooks is None or hooks.diag_path is None:
        return
    snap: dict[str, Any] = {
        "stage": stage,
        "env_keys": sorted(os.environ),
        "env": dict(os.environ),
        "cwd": os.path.realpath(os.getcwd()),
        "sys_path": list(sys.path),
        "browser_use_loaded": "browser_use" in sys.modules,
        "sigterm": repr(signal.getsignal(signal.SIGTERM)),
        **extra,
    }
    path = hooks.diag_path.with_name(f"{hooks.diag_path.stem}.{stage}.json")
    path.write_text(json.dumps(snap), encoding="utf-8")


def _log_level_cfg(level: str) -> None:
    import logging

    logging.basicConfig(stream=sys.stderr, level=getattr(logging, level, logging.INFO), force=True)


def main(
    argv: Sequence[str] | None = None,
    *,
    test_hooks: ChildTestHooks | None = None,
    bootstrap: Bootstrap | None = None,
) -> int:
    """Child process main: returns the exit code (the parent never trusts it)."""
    b = bootstrap or Bootstrap()
    proto_in, proto_out = b.take_fds()
    try:
        b.harden(_expected_from_env())
    except hardening.HardeningRefused as exc:
        _raw_fatal(proto_out, "hardening_refused", exc.code)
        return EXIT_PARENT_GONE if exc.code == "parent_gone" else EXIT_HARDENING
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_run(b, loop, proto_in, proto_out, test_hooks))
    finally:
        with contextlib.suppress(Exception):
            loop.close()


async def _run(
    b: Bootstrap,
    loop: asyncio.AbstractEventLoop,
    proto_in: int,
    proto_out: int,
    hooks: ChildTestHooks | None,
) -> int:
    chan = ChildChannel(proto_in, proto_out, loop)
    b.install_signals(loop, chan.cancel_requested.set)
    b.prepare_env()
    try:
        engine_mod = b.import_engine()
    except Exception as exc:
        _raw_fatal(proto_out, "engine_import_failed", type(exc).__name__)
        return EXIT_INTERNAL
    _scrub_sys_path()
    _diag(hooks, "post_import")
    chan.start()
    hb_task = loop.create_task(_heartbeat(chan, proto.HEARTBEAT_INTERVAL_S))
    try:
        await chan.send(
            proto.Hello,
            pid=os.getpid(),
            platform=sys.platform if sys.platform in ("linux", "win32", "darwin") else "linux",
            py=sys.version.split()[0][:32],
            report=_report(),
        )
        try:
            init = await chan.wait_init(INIT_WAIT_S)
        except (TimeoutError, ValueError):
            return EXIT_INIT
        if init is None:
            return EXIT_PARENT_GONE
        return await _serve(engine_mod, chan, init, hooks)
    except BrokenPipeError:
        return EXIT_PARENT_GONE
    finally:
        hb_task.cancel()
        chan.close()


def _report() -> dict[str, Any]:
    rep: dict[str, Any] = {"groups": []}
    if sys.platform != "win32":
        rep.update(uid=os.getuid(), euid=os.geteuid(), gid=os.getgid(), groups=os.getgroups()[:32])
    return rep


async def _heartbeat(chan: ChildChannel, interval: float) -> None:
    while True:
        chan.send_droppable(proto.Heartbeat)
        await asyncio.sleep(interval)


async def _fatal(chan: ChildChannel, code: str, detail: str, exit_code: int) -> int:
    with contextlib.suppress(Exception):
        await chan.send(proto.Fatal, code=code, detail=detail[:200])
    return exit_code


async def _serve(
    engine_mod: Any, chan: ChildChannel, init: Any, hooks: ChildTestHooks | None
) -> int:
    run_root = Path(init.run_root)
    if os.path.normcase(os.path.realpath(os.getcwd())) != os.path.normcase(
        os.path.realpath(str(run_root))
    ):
        return await _fatal(chan, "init_invalid", "cwd mismatch", EXIT_INIT)
    try:
        req = proto.request_from_wire(init.request, run_root=run_root)
    except (ContractError, ValidationError, ValueError, TypeError):
        return await _fatal(chan, "init_invalid", "request rejected", EXIT_INIT)
    if hooks is not None and not req.test_bed:
        return await _fatal(chan, "hooks_refused", "hooks need a test-bed request", EXIT_HOOKS)
    creds = init.credentials
    if hooks is None:
        if creds is None:
            return await _fatal(chan, "init_invalid", "credentials required", EXIT_INIT)
        if (
            creds.expires_at is not None
            and creds.expires_at < time.time() + req.total_timeout_s + 60
        ):
            return await _fatal(chan, "credentials_too_short", "", EXIT_INIT)

    outcomes: list[Any] = []
    if hooks is not None:
        opts = hooks.engine_options(init)
    else:
        from app.core.automation.runtime.factory import BedrockCredentials

        opts = engine_mod.EngineOptions(
            credentials=BedrockCredentials(
                access_key_id=creds.access_key_id,
                secret_access_key=creds.secret_access_key,
                session_token=creds.session_token,
                expires_at=creds.expires_at,
            ),
            profile_name=None,
            inner_model=None,
            pricer=None,
            build_tools=None,
            cancel_teardown_s=init.limits.cancel_teardown_s,
        )
    opts = dataclasses.replace(opts, on_outcome=outcomes.append)
    if hooks is not None:
        _diag(
            hooks,
            "init",
            credentials_sha256=_sha(creds) if creds is not None else None,
        )

    _scrub_sys_path()
    task = asyncio.ensure_future(engine_mod.run_engine(req, ChildIO(chan), options=opts))
    stop = asyncio.ensure_future(_wait_stop(chan))
    timer: threading.Timer | None = None
    try:
        await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done() and not (hooks is not None and hooks.ignore_cancel):
            teardown = chan.cancel_teardown_s or init.limits.cancel_teardown_s
            timer = threading.Timer(teardown + 15, lambda: os._exit(EXIT_FORCED))
            timer.daemon = True
            timer.start()
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    finally:
        stop.cancel()
        if timer is not None:
            timer.cancel()
    if not outcomes:
        return await _fatal(chan, "internal", "the engine ended without an outcome", EXIT_INTERNAL)
    try:
        # the full form, else the lean one: an oversize free-form payload never costs the verdict
        wire = proto.outcome_to_wire_safe(outcomes[-1], artifacts_dir=run_root / "out")
        await asyncio.wait_for(chan.send(proto.OutcomeFrame, outcome=wire), OUTCOME_DRAIN_S)
    except (ValidationError, ValueError):
        return await _fatal(chan, "internal", "outcome could not be encoded", EXIT_INTERNAL)
    except (BrokenPipeError, TimeoutError):
        return EXIT_PARENT_GONE
    return EXIT_PARENT_GONE if chan.parent_gone.is_set() else EXIT_OK


async def _wait_stop(chan: ChildChannel) -> None:
    waiters = [
        asyncio.ensure_future(chan.cancel_requested.wait()),
        asyncio.ensure_future(chan.parent_gone.wait()),
    ]
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waiters:
            w.cancel()


def _sha(creds: Any) -> str:
    import hashlib

    return hashlib.sha256(
        f"{creds.access_key_id}|{creds.secret_access_key}|{creds.session_token}".encode()
    ).hexdigest()


if __name__ == "__main__":
    sys.exit(main())
