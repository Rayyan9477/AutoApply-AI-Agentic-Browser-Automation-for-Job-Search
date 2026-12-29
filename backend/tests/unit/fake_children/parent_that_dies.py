"""KILL-3 helper: an intermediate "worker" that runs ``IsolatedEngine`` with a fake child, writes
the pids it spawned and then waits to be killed (the test SIGKILLs / TerminateProcess'es it)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[3]))

from tests.unit.isolation_support import RecIO, fake_engine, make_cfg, make_request  # noqa: E402


async def main(tmp: Path) -> None:
    pidfile = tmp / "child.pid"
    eng = fake_engine(
        tmp,
        "run_until_cancel",
        out=str(tmp / "c.json"),
        cfg=make_cfg(tmp),
        on_spawn=lambda pid: pidfile.write_text(str(pid)),
    )
    await eng(make_request(tmp), RecIO())


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    asyncio.run(main(Path(sys.argv[1])))
