"""Run the bed by hand: ``python -m tests.browser_bed.serve --port 8765`` (headful debugging)."""

from __future__ import annotations

import argparse

import uvicorn

from .ledger import Ledger
from .server import create_app


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--ledger", default=None, help="optional JSONL mirror path")
    ap.add_argument("--token", default=None, help="control API token (random if omitted)")
    a = ap.parse_args()
    app, bed = create_app(Ledger(a.ledger), a.token)
    print(f"bed on http://{a.host}:{a.port}  control token: {bed.token}")
    print(
        'Chromium flags: --host-resolver-rules="MAP *.test 127.0.0.1:'
        f'{a.port}, MAP * ~NOTFOUND" --no-proxy-server '
        "--webrtc-ip-handling-policy=disable_non_proxied_udp"
    )
    print("Hosts:", ", ".join(sorted(bed.sites)))
    uvicorn.run(app, host=a.host, port=a.port, log_level="info", lifespan="off")


if __name__ == "__main__":
    main()
