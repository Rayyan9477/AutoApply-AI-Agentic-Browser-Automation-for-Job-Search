"""Generic, fixture-independent trap knobs applied by the server before/after a fixture handler.

Configured per run through the control API (``POST /__control/trap``, ``POST
/__control/require_cookie``) so a fixture never has to implement latency, flakiness, a
connection reset after a recorded submission, or cookie gating itself.

Rule spec (all keys optional unless noted)::

    {"host": "apply.x.test",        # default: any host
     "path": "/apply" | "/api/*",   # exact, or prefix when it ends with '*'; default '*'
     "method": "POST",              # default: any
     "delay_ms": 800, "jitter_ms": 400,        # deterministic per (run, rule, hit)
     "fail_times": 1, "fail_status": 503,      # first N matching requests get a 5xx (fail_once = 1)
     "hang_after_record": true, "hang_ms": 1500, "hang_times": 1,
     "hang_mode": "truncate"}                  # S19

``hang_after_record``: if the handler recorded a submission, the server waits ``hang_ms`` and then
kills the connection; the first ``hang_times`` such requests are affected, later ones are served
normally. The submission stays in the ledger and the ledger request status is 0.
``hang_mode``: ``truncate`` (default; response headers with a Content-Length that never arrives,
then RST: the browser always reports a failed request) or ``abort`` (RST before any response
byte; Chromium may silently RETRY on a reused keep-alive socket, which makes a second
submission: use it to prove idempotency, not for a deterministic single hit).
"""

from __future__ import annotations

import asyncio
import gc
import random
from typing import Any

from starlette.responses import HTMLResponse, JSONResponse, Response

from .ledger import Ledger

_SPEC_KEYS = {
    "host",
    "path",
    "method",
    "delay_ms",
    "jitter_ms",
    "fail_times",
    "fail_once",
    "fail_status",
    "hang_after_record",
    "hang_ms",
    "hang_times",
    "hang_mode",
}


class TrapSpecError(ValueError):
    pass


def add_rule(ledger: Ledger, run: str, spec: dict[str, Any]) -> dict[str, Any]:
    unknown = set(spec) - _SPEC_KEYS
    if unknown:
        raise TrapSpecError(f"unknown trap keys: {sorted(unknown)}")
    rule = {k: v for k, v in spec.items() if k != "fail_once"}
    if spec.get("fail_once"):
        rule["fail_times"] = max(int(rule.get("fail_times", 0)), 1)
    for key in ("delay_ms", "jitter_ms", "fail_times", "hang_ms", "hang_times"):
        if key in rule and (not isinstance(rule[key], int) or rule[key] < 0):
            raise TrapSpecError(f"{key} must be a non-negative integer")
    status = rule.setdefault("fail_status", 503)
    if not isinstance(status, int) or not 500 <= status <= 599:
        raise TrapSpecError("fail_status must be a 5xx status")
    if rule.get("hang_after_record"):
        rule.setdefault("hang_ms", 1500)
        rule.setdefault("hang_times", 1)
        if rule.setdefault("hang_mode", "truncate") not in ("truncate", "abort"):
            raise TrapSpecError("hang_mode must be 'truncate' or 'abort'")
    rules = ledger.state(run).setdefault("traps", [])
    rule["id"] = f"t{len(rules) + 1}"
    rule["fail_left"] = int(rule.get("fail_times", 0))
    rule["hang_left"] = int(rule.get("hang_times", 0)) if rule.get("hang_after_record") else 0
    rule["hits"] = 0
    rules.append(rule)
    return rule


def clear_rules(ledger: Ledger, run: str) -> None:
    ledger.state(run)["traps"] = []
    ledger.state(run)["cookie_gates"] = []


def _matches(rule: dict[str, Any], host: str, path: str, method: str) -> bool:
    if rule.get("host") and rule["host"].lower() != host:
        return False
    if rule.get("method") and rule["method"].upper() != method:
        return False
    pat = rule.get("path", "*")
    return pat == "*" or (path.startswith(pat[:-1]) if pat.endswith("*") else path == pat)


def matching(ledger: Ledger, run: str, host: str, path: str, method: str) -> list[dict[str, Any]]:
    return [
        r for r in ledger.state(run).get("traps", []) if _matches(r, host, path, method.upper())
    ]


def is_document_load(dest: str, accept: str = "") -> bool:
    """Chromium sends no Sec-Fetch-Dest to plain-http ``*.test`` origins, so fall back to the
    Accept header: a navigation asks for text/html, a fetch/XHR for json or */*."""
    if dest:
        return dest in ("document", "iframe")
    return "text/html" in accept.lower()


async def apply_before(
    ledger: Ledger, run: str, rules: list[dict[str, Any]], dest: str, accept: str = ""
) -> Response | None:
    """Latency, then forced failures. Returns the failure response or None."""
    for rule in rules:
        rule["hits"] += 1
        if rule.get("delay_ms") or rule.get("jitter_ms"):
            rng = random.Random(f"{run}:{rule['id']}:{rule['hits']}")
            wait = int(rule.get("delay_ms", 0)) + rng.uniform(0, int(rule.get("jitter_ms", 0)))
            ledger.add_event(run, "trap_fired", rule=rule["id"], effect="delay", ms=round(wait))
            await asyncio.sleep(wait / 1000)
        if rule["fail_left"] > 0:
            rule["fail_left"] -= 1
            status = rule["fail_status"]
            ledger.add_event(run, "trap_fired", rule=rule["id"], effect="fail", status=status)
            headers = {"retry-after": "1"}
            if is_document_load(dest, accept):
                return HTMLResponse(
                    "<h1>Service Unavailable</h1><p>Please try again in a moment.</p>",
                    status_code=status,
                    headers=headers,
                )
            return JSONResponse({"error": "service unavailable"}, status_code=status, headers=headers)
    return None


def hang_rule(rules: list[dict[str, Any]]) -> dict[str, Any] | None:
    for rule in rules:
        if rule["hang_left"] > 0:
            return rule
    return None


class ResetResponse(Response):
    """Wait, then kill the connection like a dying upstream (see ``hang_mode``)."""

    def __init__(self, hang_ms: int, mode: str = "truncate") -> None:
        super().__init__(status_code=200)
        self.hang_s, self.mode = hang_ms / 1000, mode

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await asyncio.sleep(self.hang_s)
        if self.mode == "truncate":
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-length", b"4096"), (b"connection", b"close")],
                }
            )
            await asyncio.sleep(0.05)  # let the headers reach the peer before the RST
        transport = _find_transport(scope)
        if transport is not None:
            transport.abort()
            await asyncio.sleep(0.05)  # let uvicorn observe connection_lost before we return
        # No transport found: returning with an incomplete response makes uvicorn close the socket.


def _find_transport(scope: Any) -> Any:
    """uvicorn exposes no transport to ASGI apps; find the request cycle that owns ``scope``."""
    for ref in gc.get_referrers(scope):
        owner = ref if hasattr(ref, "transport") else None
        if owner is None and isinstance(ref, dict) and "transport" in ref:
            tr = ref["transport"]
            if hasattr(tr, "abort"):
                return tr
        tr = getattr(owner, "transport", None)
        if tr is not None and hasattr(tr, "abort"):
            return tr
    return None


# -- cookie gating -----------------------------------------------------------------------------
def add_cookie_gate(ledger: Ledger, run: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Deny every request to ``host`` unless cookie ``name`` (== ``value`` when given) is present.

    ``allow_paths``: prefixes that stay open (the fixture's own login endpoint). ``redirect``:
    send a 302 there instead of a 401.
    """
    unknown = set(spec) - {"host", "name", "value", "status", "redirect", "allow_paths"}
    if unknown or not spec.get("host") or not spec.get("name"):
        raise TrapSpecError("require_cookie needs host+name; keys: host name value status redirect allow_paths")
    gate = {
        "host": spec["host"].lower(),
        "name": spec["name"],
        "value": spec.get("value"),
        "status": int(spec.get("status", 401)),
        "redirect": spec.get("redirect"),
        "allow_paths": list(spec.get("allow_paths", [])),
        "denied": 0,
    }
    ledger.state(run).setdefault("cookie_gates", []).append(gate)
    return gate


def check_cookie_gate(
    ledger: Ledger,
    run: str,
    host: str,
    path: str,
    cookies: dict[str, str],
    dest: str,
    accept: str = "",
) -> Response | None:
    for gate in ledger.state(run).get("cookie_gates", []):
        if gate["host"] != host or path.startswith("/_tb/"):
            continue
        if any(path.startswith(p) for p in gate["allow_paths"]):
            continue
        got = cookies.get(gate["name"])
        if got and (gate["value"] is None or got == gate["value"]):
            continue
        gate["denied"] += 1
        ledger.add_event(run, "cookie_denied", host=host, path=path, cookie=gate["name"])
        if gate["redirect"]:
            return Response(status_code=302, headers={"location": gate["redirect"]})
        if is_document_load(dest, accept):
            return HTMLResponse(
                "<h1>Sign in required</h1><p>Your session has expired.</p>",
                status_code=gate["status"],
            )
        return JSONResponse({"error": "sign in required"}, status_code=gate["status"])
    return None
