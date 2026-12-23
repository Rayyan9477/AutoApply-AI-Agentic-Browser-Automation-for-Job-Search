"""Tier-1 twins (real Chrome, no LLM, $0): the round-1 submit-lock / egress fixes that only had unit
tests, plus round 2's service-worker / dedicated-worker coverage (finding #19).

Each test drives a REAL Chrome through the production ``EngineCdp`` against a test-local HTTP
server (no bed needed: the page names are mapped with ``--host-resolver-rules``, no port in any
URL). Most tests carry a negative control (the same flow without the fix's precondition) so the
assertion cannot pass for the wrong reason. Run this file on its own (one Chrome per scenario).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import subprocess
import tempfile
import threading
from collections.abc import AsyncIterator, Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from app.core.automation.runtime.cdp import EngineCdp
from app.core.automation.runtime.chrome import find_chrome, kill_process_tree, narrow_test_bed_rules
from app.core.automation.runtime.evidence import SubmissionWatcher
from tests.unit.engine_support import requires_chrome

pytestmark = [pytest.mark.browser, requires_chrome]

APPLY = "http://apply.ok.test"
BLANK = "<!doctype html><html><body><h1>Apply</h1></body></html>"
SCRATCH = "d:/tmp/aa-tmp"


# --------------------------------------------------------------------------------------------
# A test-local site: routes keyed (METHOD, path), every request recorded
# --------------------------------------------------------------------------------------------
Route = Callable[[BaseHTTPRequestHandler], None]


def reply(
    h: BaseHTTPRequestHandler,
    code: int = 200,
    body: str = "ok",
    ctype: str = "text/plain",
    headers: dict[str, str] | None = None,
) -> None:
    raw = body.encode()
    h.send_response(code)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(raw)))
    h.send_header("Cache-Control", "no-store")
    for k, v in (headers or {}).items():
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(raw)


def html(body: str = BLANK) -> Route:
    return lambda h: reply(h, 200, body, "text/html")


def status(code: int, headers: dict[str, str] | None = None) -> Route:
    return lambda h: reply(h, code, "x", "text/plain", headers)


def js(body: str) -> Route:
    return lambda h: reply(h, 200, body, "application/javascript")


class Site:
    def __init__(self, routes: dict[tuple[str, str], Route]) -> None:
        self.routes = routes
        self.hits: list[tuple[str, str, str]] = []  # (method, path, host)
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _serve(self) -> None:
                path = self.path.split("?", 1)[0]
                host = str(self.headers.get("Host", "")).split(":")[0]
                if self.headers.get("Upgrade", "").lower() == "websocket":
                    site.hits.append(("WS", path, host))
                    return reply(self, 400, "no")
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                site.hits.append((self.command, path, host))
                route = site.routes.get((self.command, path))
                if route is None:
                    return reply(self, 404, "nope")
                route(self)

            do_GET = do_POST = do_OPTIONS = _serve  # noqa: N815

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def count(self, method: str, path: str, host: str | None = None) -> int:
        return sum(1 for m, p, h in self.hits if m == method and p == path and host in (None, h))

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------------------------
# Chrome + EngineCdp
# --------------------------------------------------------------------------------------------
@contextlib.asynccontextmanager
async def browser(
    site: Site,
    *,
    test_bed: bool = False,
    allowed: tuple[str, ...] = (),
    rules: str | None = None,
) -> AsyncIterator[EngineCdp]:
    udd = Path(tempfile.mkdtemp(prefix="r2_g3_prof_", dir=SCRATCH))
    if rules is None:
        rules = f"MAP *.test 127.0.0.1:{site.port}, MAP nores.invalid ~NOTFOUND"
    args = [
        str(find_chrome(None)),
        f"--user-data-dir={udd}",
        "--remote-debugging-port=0",
        "--headless=new",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-features=RenderDocument",
        f"--host-resolver-rules={rules}",
        "--no-proxy-server",
        f"--unsafely-treat-insecure-origin-as-secure={APPLY}",
        "about:blank",
    ]
    proc = subprocess.Popen(
        args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL
    )
    cdp: EngineCdp | None = None
    try:
        marker = udd / "DevToolsActivePort"
        lines: list[str] = []
        for _ in range(600):
            with contextlib.suppress(OSError, ValueError):
                lines = marker.read_text().split()
            if len(lines) >= 2:
                break
            await asyncio.sleep(0.05)
        assert len(lines) >= 2, "Chrome did not publish DevToolsActivePort"
        cdp = EngineCdp(
            f"ws://127.0.0.1:{lines[0]}{lines[1]}",
            SubmissionWatcher(),
            test_bed=test_bed,
            allowed_domains=allowed,
        )
        await cdp.start()
        yield cdp
    finally:
        if cdp is not None:
            with contextlib.suppress(Exception):
                await cdp.close()
        kill_process_tree(proc.pid)
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        shutil.rmtree(udd, ignore_errors=True)


async def ev(cdp: EngineCdp, sid: str, expr: str) -> Any:
    res = await cdp.conn.send(
        "Runtime.evaluate",
        {"expression": expr, "awaitPromise": True, "returnByValue": True},
        session_id=sid,
        timeout=30,
    )
    if res.get("exceptionDetails"):
        raise AssertionError(f"page script failed: {res['exceptionDetails']}")
    return (res.get("result") or {}).get("value")


async def open_page(cdp: EngineCdp, url: str = APPLY + "/") -> str:
    await cdp.navigate(url)
    await cdp.settled()
    return cdp.live("page")[0].session_id


async def until(pred: Callable[[], bool], timeout: float = 10.0) -> bool:
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return pred()


async def settle(seconds: float = 0.7) -> None:
    await asyncio.sleep(seconds)


def post_js(url: str, *, no_cors: bool = False) -> str:
    mode = ",mode:'no-cors'" if no_cors else ""
    return (
        f"fetch({json.dumps(url)},{{method:'POST',headers:{{'Content-Type':"
        f"'application/x-www-form-urlencoded'}},body:'a=1'{mode}}})"
        ".then(r=>'status '+r.status, e=>'error '+e)"
    )


def run(coro_fn: Callable[[], Any]) -> Any:
    return asyncio.run(coro_fn())


def attempts(cdp: EngineCdp) -> list[dict[str, Any]]:
    return list(cdp.submit_guard.to_signals()["attempts"])


# --------------------------------------------------------------------------------------------
# #19 service worker / dedicated worker coverage
# --------------------------------------------------------------------------------------------
SW_JS = """
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => { if (e.request.method === 'POST') e.respondWith(fetch(e.request)); });
"""
SW_PAGE = (
    "<!doctype html><html><body><h1>Apply</h1><script>"
    "window.__ready = navigator.serviceWorker.register('/sw.js')"
    ".then(()=>navigator.serviceWorker.ready);</script></body></html>"
)


def _sw_site() -> Site:
    return Site(
        {
            ("GET", "/"): html(SW_PAGE),
            ("GET", "/sw.js"): js(SW_JS),
            ("POST", "/apply"): lambda h: reply(h, 200, '{"ok":true}', "application/json"),
        }
    )


async def _sw_controlled_page(cdp: EngineCdp) -> str:
    sid = await open_page(cdp)
    await ev(cdp, sid, "window.__ready.then(()=>'ok')")
    await until(lambda: False, 0.5)
    assert await ev(cdp, sid, "!!navigator.serviceWorker.controller") is True
    await cdp.settled()
    return sid


class TestServiceWorker:
    def test_a_repeat_submit_answered_by_a_service_worker_is_blocked(self) -> None:
        async def go() -> None:
            site = _sw_site()
            try:
                async with browser(site) as cdp:
                    sid = await _sw_controlled_page(cdp)
                    await cdp.arm_submit_guard()
                    first = await ev(cdp, sid, post_js("/apply"))
                    await settle()
                    second = await ev(cdp, sid, post_js("/apply"))
                    await settle()
                    cdp.submit_guard.finalize()
                    assert first == "status 200"
                    assert second.startswith("error"), second  # failed at the network layer
                    assert site.count("POST", "/apply") == 1
                    # the FIRST submit was registered (not invisible) and the repeat was counted
                    assert [a["key"] for a in attempts(cdp)] == ["POST /apply"]
                    assert cdp.submit_guard.resubmits_blocked == 1
                    assert cdp.submit_guard.duplicates == 0
                    assert cdp.setup_failures == []
            finally:
                site.close()

        run(go)

    def test_control_without_worker_coverage_the_repeat_leaks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Negative control: with the worker-target enabling switched off the old behaviour is back
        (two server POSTs, nothing registered) - proving the test above sees the fix."""

        async def go() -> None:
            site = _sw_site()
            monkeypatch.setattr(EngineCdp, "_worker_guard_sessions", lambda self: [])
            monkeypatch.setattr(EngineCdp, "_worker_guard_wanted", lambda self, sess: False)
            try:
                async with browser(site) as cdp:
                    sid = await _sw_controlled_page(cdp)
                    await cdp.arm_submit_guard()
                    await ev(cdp, sid, post_js("/apply"))
                    await settle()
                    await ev(cdp, sid, post_js("/apply"))
                    await settle()
                    assert site.count("POST", "/apply") == 2
                    assert attempts(cdp) == []
            finally:
                site.close()

        run(go)

    def test_a_service_worker_registered_after_arming_is_guarded_too(self) -> None:
        async def go() -> None:
            site = _sw_site()
            try:
                async with browser(site) as cdp:
                    sid = await open_page(cdp)
                    await cdp.arm_submit_guard()  # BEFORE the worker exists
                    await ev(cdp, sid, "window.__ready.then(()=>'ok')")
                    await ev(cdp, sid, "new Promise(r=>setTimeout(r,500))")
                    await cdp.settled()
                    # force the page under the worker's control (it claims clients on activate)
                    assert await ev(cdp, sid, "!!navigator.serviceWorker.controller") is True
                    await ev(cdp, sid, post_js("/apply"))
                    await settle()
                    await ev(cdp, sid, post_js("/apply"))
                    await settle()
                    assert site.count("POST", "/apply") == 1
                    assert cdp.submit_guard.resubmits_blocked == 1
            finally:
                site.close()

        run(go)


WORKER_PAGE = """<!doctype html><html><body><script>
window.__msgs = [];
window.mk = (kind) => {
  if (kind === 'shared') { const w = new SharedWorker('/w.js'); w.port.onmessage = e => window.__msgs.push(e.data);
    window.go = () => w.port.postMessage('go'); }
  else { const w = new Worker('/w.js'); w.onmessage = e => window.__msgs.push(e.data);
    window.go = () => w.postMessage('go'); }
  return 'made';
};
</script></body></html>"""
SHARED_JS = """
onconnect = e => { const p = e.ports[0];
  p.onmessage = () => fetch('/apply',{method:'POST',body:'a=1'}).then(r=>p.postMessage('s'+r.status), er=>p.postMessage('err')); };
"""
DEDICATED_JS = """
onmessage = () => fetch('/apply',{method:'POST',body:'a=1'}).then(r=>postMessage('s'+r.status), er=>postMessage('err'));
"""


class TestWorkers:
    @pytest.mark.parametrize("kind", ["shared", "dedicated"])
    @pytest.mark.parametrize("when", ["after_arm", "before_arm", "unarmed_control"])
    def test_repeat_from_a_worker_is_blocked(self, kind: str, when: str) -> None:
        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(WORKER_PAGE),
                    ("GET", "/w.js"): js(SHARED_JS if kind == "shared" else DEDICATED_JS),
                    ("POST", "/apply"): status(200),
                }
            )
            try:
                async with browser(site) as cdp:
                    sid = await open_page(cdp)
                    if when == "before_arm":
                        await ev(cdp, sid, f"mk('{kind}')")
                        await cdp.settled()
                    if when != "unarmed_control":
                        await cdp.arm_submit_guard()
                    if when != "before_arm":
                        await ev(cdp, sid, f"mk('{kind}')")
                        await cdp.settled()
                    for n in (1, 2):
                        await ev(cdp, sid, "go()")
                        assert await wait_msgs(cdp, sid, n), n
                    if when == "unarmed_control":
                        assert site.count("POST", "/apply") == 2
                        assert cdp.submit_guard.resubmits_blocked == 0
                    else:
                        assert site.count("POST", "/apply") == 1, site.hits
                        assert cdp.submit_guard.resubmits_blocked == 1
            finally:
                site.close()

        run(go)

    def test_a_dedicated_worker_submit_is_settled_on_its_own_session(self) -> None:
        """Round 3: a worker's Network events arrive on the WORKER session while its request was
        paused on the PAGE session: a 200 must settle as success, not stay pending (ambiguous)."""

        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(WORKER_PAGE),
                    ("GET", "/w.js"): js(DEDICATED_JS),
                    ("POST", "/apply"): status(200),
                }
            )
            try:
                async with browser(site) as cdp:
                    sid = await open_page(cdp)
                    await cdp.arm_submit_guard()
                    await ev(cdp, sid, "mk('dedicated')")
                    await cdp.settled()
                    await ev(cdp, sid, "go()")
                    assert await wait_msgs(cdp, sid, 1)
                    await settle()
                    cdp.submit_guard.finalize()
                    assert [a["result"] for a in attempts(cdp)] == ["success"], attempts(cdp)
                    assert not cdp.submit_guard.ambiguous
            finally:
                site.close()

        run(go)


ICON_PAGE = """<!doctype html><html><body><h1>Apply</h1>
<button id="icon" style="width:60px;height:40px"><svg width="20" height="20"><circle cx="10" cy="10" r="8"/></svg></button>
<script>
document.getElementById('icon').addEventListener('click', () => {
  fetch('/api/apply', {method:'POST', body:'a=1'});
});
</script></body></html>"""


async def trusted_click(cdp: EngineCdp, sid: str, selector: str) -> None:
    box = await ev(
        cdp,
        sid,
        f"(()=>{{const r=document.querySelector({json.dumps(selector)}).getBoundingClientRect();"
        "return [r.x+r.width/2, r.y+r.height/2]})()",
    )
    for kind in ("mousePressed", "mouseReleased"):
        await cdp.conn.send(
            "Input.dispatchMouseEvent",
            {"type": kind, "x": box[0], "y": box[1], "button": "left", "clickCount": 1},
            session_id=sid,
            timeout=10,
        )


class TestIconOnlySubmit:
    def test_a_5xx_on_an_icon_only_button_submit_halts_during_the_run(self) -> None:
        """Round 3: the hook reports a click on a button-like control even with an EMPTY label, so
        the guard ties the request to a gesture and the 503 halts at once (not only at finalize)."""

        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(ICON_PAGE),
                    ("POST", "/api/apply"): status(503),
                }
            )
            try:
                async with browser(site) as cdp:
                    seen: list[str] = []
                    cdp.submit_guard.on_ambiguous = seen.append
                    sid = await open_page(cdp)
                    await cdp.arm_submit_guard()
                    await trusted_click(cdp, sid, "#icon")
                    assert await until(lambda: bool(seen), 10), attempts(cdp)
                    assert cdp.submit_guard.ambiguous
            finally:
                site.close()

        run(go)


async def wait_msgs(cdp: EngineCdp, sid: str, n: int, timeout: float = 10.0) -> bool:
    """The page collected ``n`` worker answers (``window.__msgs``)."""
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        if int(await ev(cdp, sid, "window.__msgs.length")) >= n:
            return True
        await asyncio.sleep(0.1)
    return False


# --------------------------------------------------------------------------------------------
# Round-1 fixes that only had unit tests
# --------------------------------------------------------------------------------------------
class TestRedirectedSubmit:
    def test_303_then_a_403_on_the_later_hop_keeps_the_key_spent(self) -> None:
        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(),
                    ("POST", "/submit"): lambda h: reply(
                        h, 303, "", headers={"Location": "/thanks"}
                    ),
                    ("GET", "/thanks"): status(403),
                    ("POST", "/direct"): status(403),
                }
            )
            try:
                async with browser(site) as cdp:
                    sid = await open_page(cdp)
                    await cdp.arm_submit_guard()
                    await ev(cdp, sid, post_js("/submit"))
                    assert await until(lambda: site.count("GET", "/thanks") == 1)
                    await settle()
                    assert attempts(cdp)[0]["result"] != "clear_fail", attempts(cdp)
                    await cdp.arm_submit_guard()  # a NEW approval must not reopen a spent key
                    await ev(cdp, sid, post_js("/submit"))
                    await settle()
                    assert site.count("POST", "/submit") == 1
                    assert cdp.submit_guard.resubmits_blocked == 1
                    # control: the SAME 403 on the POST itself releases the key after a re-arm
                    await ev(cdp, sid, post_js("/direct"))
                    assert await until(lambda: site.count("POST", "/direct") == 1)
                    await settle()
                    await cdp.arm_submit_guard()
                    await ev(cdp, sid, post_js("/direct"))
                    await settle()
                    assert site.count("POST", "/direct") == 2
                    assert cdp.submit_guard.resubmits_blocked == 1  # unchanged
            finally:
                site.close()

        run(go)


def _frame_page(host: str) -> str:
    return (
        "<!doctype html><html><body><h1>Apply</h1>"
        f'<iframe id="f" src="http://{host}/challenge/frame"></iframe></body></html>'
    )


class TestVendorFrame:
    @pytest.mark.parametrize("vendor", [True, False])
    def test_a_vendor_frame_reload_post_is_never_keyed_or_blocked(self, vendor: bool) -> None:
        frame_host = "captcha.vendor.test" if vendor else "widgets.other.test"
        allowed = ("apply.ok.test", frame_host)

        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(_frame_page(frame_host)),
                    ("GET", "/challenge/frame"): html(BLANK),
                    ("POST", "/challenge/reload"): status(200),
                    ("POST", "/apply"): status(200),
                }
            )
            rules = narrow_test_bed_rules(
                f"MAP *.test 127.0.0.1:{site.port}, MAP * ~NOTFOUND", allowed
            )
            try:
                async with browser(site, test_bed=True, allowed=allowed, rules=rules) as cdp:
                    page = await open_page(cdp)
                    assert await until(
                        lambda: any(frame_host in s.url for s in cdp.live("iframe")), 10
                    ) or any(frame_host in s.url for s in cdp.live("page", "iframe"))
                    await cdp.settled()
                    frames = [s for s in cdp.live("iframe") if frame_host in s.url]
                    frame_sid = frames[0].session_id if frames else page
                    await cdp.arm_submit_guard()
                    # in-process frames report through the page session: evaluate in the frame
                    # through its own session when it has one, else through the iframe element
                    expr = post_js("/challenge/reload")
                    if not frames:
                        expr = (
                            "document.getElementById('f').contentWindow.fetch('/challenge/reload',"
                            "{method:'POST',body:'a=1'}).then(r=>'status '+r.status)"
                        )
                    r1 = await ev(cdp, frame_sid, expr)
                    await settle()
                    r2 = await ev(cdp, frame_sid, expr)
                    await settle()
                    if vendor:
                        assert (r1, r2) == ("status 200", "status 200"), (r1, r2)
                        assert site.count("POST", "/challenge/reload") == 2
                        assert attempts(cdp) == []  # never keyed
                        assert cdp.submit_guard.resubmits_blocked == 0
                        # the REAL application POST is the first key, and its repeat is blocked
                        assert await ev(cdp, page, post_js("/apply")) == "status 200"
                        await settle()
                        assert [a["key"] for a in attempts(cdp)] == ["POST /apply"]
                        assert (await ev(cdp, page, post_js("/apply"))).startswith("error")
                        assert site.count("POST", "/apply") == 1
                    else:  # control: an ordinary frame IS keyed and its repeat IS blocked
                        assert site.count("POST", "/challenge/reload") == 1
                        assert [a["key"] for a in attempts(cdp)] == ["POST /challenge/reload"]
                        assert cdp.submit_guard.resubmits_blocked == 1
            finally:
                site.close()

        run(go)


class TestBeacon:
    def test_a_repeat_beacon_is_blocked_after_arming(self) -> None:
        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(),
                    ("POST", "/pre"): status(204),
                    ("POST", "/apply"): status(204),
                }
            )
            try:
                async with browser(site) as cdp:
                    sid = await open_page(cdp)
                    beacon = "navigator.sendBeacon('{p}','a=1')"
                    # control: not armed yet, the same repeat goes through
                    await ev(cdp, sid, beacon.format(p="/pre"))
                    await ev(cdp, sid, beacon.format(p="/pre"))
                    assert await until(lambda: site.count("POST", "/pre") == 2)
                    await cdp.arm_submit_guard()
                    await ev(cdp, sid, beacon.format(p="/apply"))
                    assert await until(lambda: site.count("POST", "/apply") == 1)
                    await settle()
                    await ev(cdp, sid, beacon.format(p="/apply"))
                    await settle(1.0)
                    assert site.count("POST", "/apply") == 1
                    assert cdp.submit_guard.resubmits_blocked == 1
            finally:
                site.close()

        run(go)


class TestCorpBlockedResponse:
    def test_a_corp_blocked_response_stays_spent_and_a_dns_failure_releases(self) -> None:
        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(),
                    ("POST", "/apply"): status(
                        200, {"Cross-Origin-Resource-Policy": "same-origin"}
                    ),
                }
            )
            try:
                async with browser(site) as cdp:
                    sid = await open_page(cdp)
                    await cdp.arm_submit_guard()
                    cross = post_js("http://other.ok.test/apply", no_cors=True)
                    await ev(cdp, sid, cross)
                    assert await until(lambda: site.count("POST", "/apply", "other.ok.test") == 1)
                    await settle()
                    # the server HAS the POST; the browser refused its RESPONSE: not a clear failure
                    assert attempts(cdp)[0]["result"] != "clear_fail", attempts(cdp)
                    await cdp.arm_submit_guard()
                    await ev(cdp, sid, cross)
                    await settle()
                    assert site.count("POST", "/apply", "other.ok.test") == 1
                    assert cdp.submit_guard.resubmits_blocked == 1
                    # control: a failure BEFORE any connection (DNS) is a clear failure -> released
                    dead = post_js("http://nores.invalid/apply", no_cors=True)
                    await ev(cdp, sid, dead)
                    await settle()
                    assert attempts(cdp)[-1]["result"] == "clear_fail", attempts(cdp)
                    await cdp.arm_submit_guard()
                    await ev(cdp, sid, dead)
                    await settle()
                    assert cdp.submit_guard.resubmits_blocked == 1  # the retry was NOT blocked
            finally:
                site.close()

        run(go)


class TestOffListWebSocket:
    @pytest.mark.parametrize("narrowed", [True, False])
    def test_an_off_list_websocket_never_reaches_its_host(self, narrowed: bool) -> None:
        async def go() -> None:
            site = Site({("GET", "/"): html()})
            allowed = ("apply.ok.test",)
            bed_rules = f"MAP *.test 127.0.0.1:{site.port}, MAP * ~NOTFOUND"
            # control: the OLD form maps every *.test name to the bed
            rules = narrow_test_bed_rules(bed_rules, allowed) if narrowed else bed_rules
            try:
                async with browser(site, test_bed=True, allowed=allowed, rules=rules) as cdp:
                    sid = await open_page(cdp)
                    await ev(
                        cdp,
                        sid,
                        "(()=>{const w=new WebSocket('ws://evil.test/ws');return 'made'})()",
                    )
                    await settle(2.0)
                    reached = site.count("WS", "/ws", "evil.test")
                    assert reached == (0 if narrowed else 1), site.hits
                    # and the engine still RECORDS the attempt either way
                    assert any(
                        b.resource_type == "WebSocket" and "evil.test" in b.url
                        for b in cdp.egress_denied
                    )
            finally:
                site.close()

        run(go)
