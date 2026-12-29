"""A real Arq worker for LNX-2 (Linux only): ``python -m arq <this module>.Settings``.

``Settings`` SUBCLASSES the production ``tasks.BrowserWorkerSettings`` (queue handling, Arq's own
SIGTERM handler, ``job_completion_wait``, ``job_timeout``) and only swaps in what a test needs: a
private Redis queue, no DB-touching startup hook and one job, ``run_isolated``, that runs the
REAL ``IsolatedEngine`` against the scripted child (``tests/browser_bed/scripted_child.py``).

Environment (set by the test): ``AA_LNX2_REDIS_URL``, ``AA_LNX2_QUEUE``, ``AA_LNX2_DRAIN_S``
(``job_completion_wait`` override; unset keeps the production value).
"""

from __future__ import annotations

import asyncio
import json
import os
import pickle
import signal
import sys
import time
from pathlib import Path
from typing import Any

from arq.connections import RedisSettings

from app.core.automation.runtime.contract import EngineIOBase, InterventionAnswer
from app.core.automation.runtime.isolation import ChildSpec, IsolatedEngine, SlotPool
from app.workers.tasks import BrowserWorkerSettings
from tests.unit.isolation_support import StubBroker, make_cfg

SCRIPTED = Path(__file__).resolve().parents[2] / "browser_bed" / "scripted_child.py"


def _sigterm_handler_name() -> str | None:
    """The callback the running loop calls on SIGTERM (Arq's ``Worker.handle_sig``)."""
    loop = asyncio.get_running_loop()
    handle = getattr(loop, "_signal_handlers", {}).get(signal.SIGTERM)
    cb = getattr(handle, "_callback", None)  # Arq registers ``partial(handler, signum)``
    cb = getattr(cb, "func", cb)
    return getattr(cb, "__qualname__", None) if cb is not None else None


class _IO(EngineIOBase):
    def __init__(self, cost_file: Path) -> None:
        self.submission_attempted = False
        self.cost_file = cost_file
        self.total = 0.0

    async def emit_step(self, step: int, detail: str) -> None:
        return None

    async def emit_cost(self, entry: Any, spent_usd: float) -> None:
        self.total = spent_usd
        self.cost_file.write_text(str(spent_usd), encoding="utf-8")

    async def emit_submit_attempt(self, *, url: str, method: str, step: int | None) -> None:
        self.submission_attempted = True

    async def request_intervention(self, **kw: Any) -> InterventionAnswer:
        return InterventionAnswer("r1", "answered", approved=True)


async def run_isolated(
    ctx: dict[str, Any], req_path: str, script_path: str, run_root: str, out_path: str
) -> None:
    """Run the isolated scripted engine; on cancel, write what the worker would bill."""
    out = Path(out_path)
    req = pickle.loads(Path(req_path).read_bytes())
    cfg = make_cfg(Path(run_root), cancel_grace_s=10.0)
    pids: list[int] = []
    eng = IsolatedEngine(
        cfg,
        broker=StubBroker(),  # type: ignore[arg-type]
        slots=SlotPool(uid_base=None, slots=1),
        spec=ChildSpec(argv=("-I", str(SCRIPTED), "--script", script_path)),
        on_spawn=pids.append,
    )
    io = _IO(out.with_suffix(".cost"))
    before = _sigterm_handler_name()
    t0 = time.monotonic()
    try:
        outcome = await eng(req, io)
    except asyncio.CancelledError as exc:
        o = getattr(exc, "outcome", None)
        out.write_text(
            json.dumps(
                {
                    "cancelled": True,
                    "cost_usd": getattr(o, "cost_usd", None),
                    "stop_reason": getattr(o, "stop_reason", None),
                    "survivors": (o.signals or {}).get("isolation", {}).get("survivors")
                    if o
                    else None,
                    "run_dir_removed": (o.signals or {}).get("isolation", {}).get("run_dir_removed")
                    if o
                    else None,
                    "io_cost": io.total,
                    "pids": pids,
                    "handler_before": before,
                    "handler_at_cancel": _sigterm_handler_name(),
                    "browser_use_in_worker": "browser_use" in sys.modules,
                    "cancel_took_s": time.monotonic() - t0,
                }
            ),
            encoding="utf-8",
        )
        raise
    out.write_text(json.dumps({"cancelled": False, "outcome": outcome.outcome}), encoding="utf-8")


# Arq reads ``vars(settings_cls)`` only (inherited attributes are ignored), so the production
# class's attributes are copied, not inherited: drain, job_timeout, max_jobs, handlers stay real.
_queue = os.environ.get("AA_LNX2_QUEUE", "aa-lnx2-test")
_overrides: dict[str, Any] = {
    "redis_settings": RedisSettings.from_dsn(
        os.environ.get("AA_LNX2_REDIS_URL", "redis://localhost:6379/15")
    ),
    "queue_name": _queue,
    "health_check_key": f"{_queue}:health-check",
    "functions": [run_isolated],
    "on_startup": None,  # the production hook needs the DB
    "on_shutdown": None,
    "max_tries": 1,
}
if os.environ.get("AA_LNX2_DRAIN_S"):
    _overrides["job_completion_wait"] = int(os.environ["AA_LNX2_DRAIN_S"])
_prod = {k: v for k, v in vars(BrowserWorkerSettings).items() if not k.startswith("__")}
Settings = type("Settings", (), {**_prod, **_overrides})
