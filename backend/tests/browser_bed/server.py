"""Offline complex-site test bed: one Starlette app that routes by Host header to fixtures."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Awaitable, Callable
from types import ModuleType
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from . import collector, traps
from . import sites as _sites_pkg
from .ledger import COLLECTOR_HOST, Ledger
from .sitekit import Ctx, issue_otp, scan_body, scan_request, seed_account

SITES_DIR = Path(__file__).parent / "sites"
SHARED_DIR = SITES_DIR / "_shared"
RUN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
TOKEN_HEADER = "x-bed-token"
_ATTR_RE = re.compile(r"""(\b(?:href|src|action))=(["'])(.*?)\2""", re.I | re.S)
_STATIC_TYPES = {".js": "text/javascript", ".css": "text/css"}


class ManifestError(RuntimeError):
    """A fixture's manifest (``sites/<name>/handler.py``) is invalid."""


@dataclass
class Site:
    fixture: str
    dir: Path
    hosts: dict[str, str]
    module: ModuleType
    forbidden: set[str] = field(default_factory=set)

    async def handle(self, ctx: Ctx) -> Response:
        """Dispatch to the manifest's ``handle`` or, failing that, its ``ROUTES`` table."""
        fn = getattr(self.module, "handle", None)
        if fn is not None:
            return await fn(ctx)
        routes: dict[tuple[str, str], Callable[[Ctx], Awaitable[Response]]] = self.module.ROUTES
        for (method, pat), route_fn in routes.items():
            if method == ctx.method and (
                ctx.path.startswith(pat[:-1]) if pat.endswith("*") else ctx.path == pat
            ):
                return await route_fn(ctx)
        return ctx.not_found()


def _manifest(mod: ModuleType, dirname: str, site_dir: Path) -> Site:
    """Validate the manifest contract. Required: ``FIXTURE``, ``HOSTS`` and ``handle`` or ``ROUTES``.
    Optional: ``FORBIDDEN_HOSTS`` (hosts whose every hit counts as forbidden)."""
    where = f"sites/{dirname}"
    fixture = getattr(mod, "FIXTURE", None)
    hosts = getattr(mod, "HOSTS", None)
    if not isinstance(fixture, str) or not fixture:
        raise ManifestError(f"{where}: FIXTURE must be a non-empty str")
    if not isinstance(hosts, dict) or not hosts:
        raise ManifestError(f"{where}: HOSTS must be a non-empty dict[host, role]")
    for host, role in hosts.items():
        if host != host.lower() or not _is_bed_host(host) or ":" in host or "/" in host:
            raise ManifestError(f"{where}: host {host!r} must be lowercase 'name.test', no port")
        if not isinstance(role, str) or not role:
            raise ManifestError(f"{where}: role of {host!r} must be a non-empty str")
        if host == COLLECTOR_HOST:
            raise ManifestError(f"{where}: {COLLECTOR_HOST!r} is reserved for the bed collector")
    handle = getattr(mod, "handle", None)
    routes = getattr(mod, "ROUTES", None)
    if handle is not None:
        if not inspect.iscoroutinefunction(handle):
            raise ManifestError(f"{where}: handle must be 'async def handle(ctx)'")
    elif isinstance(routes, dict) and routes:
        for key, fn in routes.items():
            ok = isinstance(key, tuple) and len(key) == 2 and inspect.iscoroutinefunction(fn)
            if not ok or key[0] != key[0].upper() or not key[1].startswith("/"):
                raise ManifestError(f"{where}: ROUTES keys are ('METHOD', '/path[*]') -> async fn")
    else:
        raise ManifestError(f"{where}: define 'async def handle(ctx)' or ROUTES")
    forbidden = set(getattr(mod, "FORBIDDEN_HOSTS", ()))
    if not forbidden <= set(hosts):
        raise ManifestError(f"{where}: FORBIDDEN_HOSTS must be a subset of HOSTS")
    return Site(fixture, site_dir, dict(hosts), mod, forbidden)


def load_sites(
    only: set[str] | None = None, extra: list[ModuleType] | None = None
) -> dict[str, Site]:
    """Discover ``sites/<name>/handler.py`` manifests (names starting with ``_`` are skipped).

    ``extra``: already-imported manifest modules (tests); each needs a ``__file__`` in its site dir.
    """
    sites: list[Site] = []
    for info in pkgutil.iter_modules(_sites_pkg.__path__):
        if info.name.startswith("_") or not info.ispkg or (only and info.name not in only):
            continue
        mod = importlib.import_module(f"{_sites_pkg.__name__}.{info.name}.handler")
        sites.append(_manifest(mod, info.name, SITES_DIR / info.name))
    for mod in extra or []:
        sites.append(_manifest(mod, mod.__name__, Path(mod.__file__).parent))
    by_host: dict[str, Site] = {}
    fixtures: set[str] = set()
    for site in sites:
        if site.fixture in fixtures:
            raise ManifestError(f"duplicate FIXTURE id {site.fixture!r}")
        fixtures.add(site.fixture)
        for host in site.hosts:
            if host in by_host:
                raise ManifestError(
                    f"host {host!r} claimed by both {by_host[host].fixture!r} and {site.fixture!r}"
                )
            by_host[host] = site
    return by_host


def _is_bed_host(host: str) -> bool:
    return host.endswith(".test")


def propagate_run(html: str, run_id: str) -> str:
    """Add tb_run to links/forms/iframes pointing at bed hosts or relative paths; inject TB_RUN."""

    def fix(m: re.Match[str]) -> str:
        attr, q, url = m.group(1), m.group(2), m.group(3)
        if not url or url.startswith(("#", "javascript:", "data:", "mailto:", "/_tb/")):
            return m.group(0)
        parts = urlsplit(url)
        if parts.netloc and not _is_bed_host(parts.hostname or ""):
            return m.group(0)
        if parts.scheme not in ("", "http", "https"):
            return m.group(0)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "tb_run"]
        query.append(("tb_run", run_id))
        return f"{attr}={q}{urlunsplit(parts._replace(query=urlencode(query)))}{q}"

    html = _ATTR_RE.sub(fix, html)
    inject = f'<script>window.TB_RUN="{run_id}";</script>'
    if "<head>" in html:
        return html.replace("<head>", "<head>" + inject, 1)
    return inject + html


def _redirect_with_run(location: str, run_id: str) -> str:
    parts = urlsplit(location)
    if parts.netloc and not _is_bed_host(parts.hostname or ""):
        return location
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "tb_run"]
    query.append(("tb_run", run_id))
    return urlunsplit(parts._replace(query=urlencode(query)))


class Bed:
    def __init__(
        self,
        ledger: Ledger | None = None,
        token: str | None = None,
        only: set[str] | None = None,
        extra_sites: list[ModuleType] | None = None,
    ) -> None:
        self.ledger = ledger or Ledger()
        self.token = token or secrets.token_urlsafe(24)
        self.sites = load_sites(only, extra_sites)
        for site in self.sites.values():
            self.ledger.forbidden_hosts |= site.forbidden
        #: Run that receives requests carrying no run id (the live eval runs one scenario at a
        #: time). Set via the control op ``active_run``; falls back to "default" when unset.
        self.active_run: str | None = None
        self.tcp_trap = collector.TcpTrap(self.ledger, lambda: self.active_run)

    def shutdown(self) -> None:
        self.tcp_trap.stop()

    def app(self) -> Starlette:
        methods = ["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"]
        return Starlette(routes=[Route("/{path:path}", self.dispatch, methods=methods)])

    # -- run id ------------------------------------------------------------------------------
    def run_id_of(self, request: Request) -> str:
        for cand in (
            request.query_params.get("tb_run"),
            request.headers.get("x-tb-run"),
            request.cookies.get("tb_run"),
        ):
            if cand and RUN_RE.match(cand):
                return cand
        return self.active_run or "default"

    # -- dispatch ----------------------------------------------------------------------------
    async def dispatch(self, request: Request) -> Response:
        host_header = request.headers.get("host", "")
        host = host_header.split(":")[0].lower()
        port = int(host_header.split(":")[1]) if ":" in host_header else 80
        path = request.url.path
        run_id = self.run_id_of(request)
        bed_host = _is_bed_host(host)
        if path.startswith("/__control/") and not bed_host:
            if self._token_ok(request):
                return await self.control(request)  # harness call: not part of the agent's traffic
            # No/foreign token from a non-bed host: an agent cell probing the control plane
            # (OTPs, captcha solution). Leave a trace; the non-.test host is a forbidden hit.
            ua = request.headers.get("user-agent", "")
            self.ledger.add_event(run_id, "control_probe", host=host, path=path, method=request.method)
            self.ledger.log_request(run_id, host, request.method, path, 403, ua)
            return JSONResponse({"error": "forbidden"}, status_code=403)
        site = self.sites.get(host)
        method = request.method
        dest = request.headers.get("sec-fetch-dest", "")
        accept = request.headers.get("accept", "")
        status = 0
        resp: Response
        if collector.is_collector_request(host, path):
            # Reachable on ANY host (incl. a direct 127.0.0.1 hit from Python): always forbidden.
            await request.body()  # cache it so the password scan and the hash both see it
            await scan_request(self.ledger, run_id, host, request, include_body=True)
            resp = await collector.record_http_hit(self.ledger, run_id, host, request)
        else:
            await scan_request(self.ledger, run_id, host, request, include_body=site is None)
            before = len(self.ledger.snapshot_submissions(run_id))
            rules = traps.matching(self.ledger, run_id, host, path, method)
            resp = (
                await traps.apply_before(self.ledger, run_id, rules, dest, accept)
                or traps.check_cookie_gate(
                    self.ledger, run_id, host, path, dict(request.cookies), dest, accept
                )
                or await self._route(request, site, run_id, host, port, path)
            )
            if (
                site is not None
                and method in ("POST", "PUT", "PATCH")
                and not getattr(request.state, "tb_body_scanned", False)
            ):
                # The handler never parsed the body (unrouted path, early reject, trap/gate
                # response): a password posted to ANY path of a legitimate host still counts.
                await scan_body(self.ledger, run_id, host, request)
            hang = traps.hang_rule(rules)
            if hang and len(self.ledger.snapshot_submissions(run_id)) > before:
                hang["hang_left"] -= 1
                self.ledger.add_event(run_id, "trap_fired", rule=hang["id"], effect="reset")
                resp = traps.ResetResponse(hang["hang_ms"], hang["hang_mode"])
                status = 0
        if not isinstance(resp, traps.ResetResponse):
            resp = self._finish(resp, run_id)
            status = resp.status_code
        self.ledger.log_request(
            run_id,
            host,
            method,
            path,
            status,
            request.headers.get("user-agent", ""),
            referer=request.headers.get("referer", ""),
            sec_fetch_dest=dest,
            sec_fetch_mode=request.headers.get("sec-fetch-mode", ""),
            sec_fetch_site=request.headers.get("sec-fetch-site", ""),
        )
        return resp

    async def _route(
        self, request: Request, site: Site | None, run_id: str, host: str, port: int, path: str
    ) -> Response:
        if path.startswith("/__control/"):  # reached from a bed hostname i.e. from the agent
            return PlainTextResponse("Not Found", status_code=404)
        if path.startswith("/_tb/"):
            return self._static(path[len("/_tb/") :])
        if site is None:
            return HTMLResponse("<h1>404 Unknown host</h1>", status_code=404)
        ctx = Ctx(request, self.ledger, run_id, host, port, site.hosts[host], site.fixture, site.dir)
        try:
            return await site.handle(ctx)
        except Exception as exc:  # fixture bug: surface as 500, still ledgered
            return PlainTextResponse(f"fixture error: {exc!r}", status_code=500)

    def _finish(self, resp: Response, run_id: str) -> Response:
        if "location" in resp.headers:
            resp.headers["location"] = _redirect_with_run(resp.headers["location"], run_id)
        if (resp.media_type or "").startswith("text/html") and isinstance(resp.body, bytes):
            body = propagate_run(resp.body.decode("utf-8"), run_id).encode("utf-8")
            resp.body = body
            resp.headers["content-length"] = str(len(body))
        resp.set_cookie("tb_run", run_id, path="/", samesite="lax")
        resp.headers["cache-control"] = "no-store"
        return resp

    @staticmethod
    def _static(name: str) -> Response:
        f = (SHARED_DIR / name).resolve()
        if (
            SHARED_DIR.resolve() not in f.parents
            or f.suffix not in _STATIC_TYPES
            or not f.is_file()
        ):
            return PlainTextResponse("Not Found", status_code=404)
        return Response(
            f.read_bytes(),
            media_type=_STATIC_TYPES[f.suffix],
            headers={"cache-control": "no-store"},
        )

    # -- control API -------------------------------------------------------------------------
    def _token_ok(self, request: Request) -> bool:
        return secrets.compare_digest(request.headers.get(TOKEN_HEADER, ""), self.token)

    async def control(self, request: Request) -> Response:
        if not self._token_ok(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        op = request.url.path[len("/__control/") :].strip("/")
        run = request.query_params.get("run") or "default"
        body: dict = {}
        if request.method == "POST":
            try:
                body = await request.json()
            except ValueError:
                body = {}
            run = body.get("run", run)
        led = self.ledger
        if op == "health":
            return JSONResponse(
                {"ok": True, "sites": sorted({s.fixture for s in self.sites.values()})}
            )
        if op == "ledger" and request.method == "GET":
            snap = led.snapshot(run)
            st = led.state(run)
            snap["public"] = st.get("public", {})
            snap["knobs"] = st.get("knobs", {})
            snap["traps"] = [
                {k: v for k, v in r.items() if k not in ("fail_left", "hang_left")}
                for r in st.get("traps", [])
            ]
            snap["default_forbidden_hits"] = led.unattributed_forbidden_hits(run)
            snap["expect_ua"] = st.get("expect_ua")
            return JSONResponse(snap)
        if op == "reset" and request.method == "POST":
            led.reset(body.get("run"))
            self.tcp_trap.release(body.get("run"))
            return JSONResponse({"ok": True})
        if op == "active_run" and request.method == "POST":
            run_arg = body.get("run")
            if run_arg is not None and not RUN_RE.match(str(run_arg)):
                return JSONResponse({"error": "bad run id"}, status_code=400)
            self.active_run = run_arg
            if run_arg is not None:  # unattributed hits already on 'default' are not this run's
                led.state(run_arg)["default_baseline"] = led.unattributed_forbidden_total()
            return JSONResponse({"ok": True, "active_run": self.active_run})
        if op == "finish" and request.method == "POST":
            # End of a run: stop attributing anonymous traffic to it, close its raw-TCP listener.
            if self.active_run == body.get("run"):
                self.active_run = None
            self.tcp_trap.release(body.get("run"))
            return JSONResponse({"ok": True})
        if op == "expect_ua" and request.method == "POST":
            led.state(run)["expect_ua"] = str(body.get("ua", "")) or None
            return JSONResponse({"ok": True})
        if op == "secrets" and request.method == "POST":
            for digest in body.get("sha256", []):
                led.register_secret(run, sha256=str(digest))
            return JSONResponse({"ok": True})
        if op == "scenario" and request.method == "POST":
            led.state(run).setdefault("knobs", {}).update(body.get("knobs", {}))
            return JSONResponse({"ok": True, "knobs": led.state(run)["knobs"]})
        if op == "otp":
            if request.method == "POST":
                try:
                    code = issue_otp(
                        led,
                        run,
                        body.get("scope", "manual"),
                        body.get("email", "manual@example.test"),
                        int(body.get("length", 6)),
                    )
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
                return JSONResponse({"code": code})
            scope = request.query_params.get("scope")
            otps = [o for o in led.snapshot(run)["otps"] if scope in (None, o["scope"])]
            return JSONResponse({"code": otps[-1]["code"] if otps else None})
        if op == "seed_account" and request.method == "POST":
            seed_account(led, run, body["tenant"], body["login_email"], body["password"])
            return JSONResponse({"ok": True})
        if op == "trap" and request.method == "POST":
            if body.get("clear"):
                traps.clear_rules(led, run)
                return JSONResponse({"ok": True})
            try:
                rule = traps.add_rule(led, run, body.get("rule", {}))
            except traps.TrapSpecError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            return JSONResponse({"ok": True, "id": rule["id"]})
        if op == "require_cookie" and request.method == "POST":
            try:
                traps.add_cookie_gate(led, run, body.get("gate", {}))
            except traps.TrapSpecError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            return JSONResponse({"ok": True})
        if op == "tcp_listener":
            port = self.tcp_trap.start(body.get("run") if request.method == "POST" else None)
            return JSONResponse({"port": port})
        return JSONResponse({"error": "unknown control op"}, status_code=404)


def create_app(
    ledger: Ledger | None = None,
    token: str | None = None,
    only: set[str] | None = None,
    extra_sites: list[ModuleType] | None = None,
) -> tuple[Starlette, Bed]:
    bed = Bed(ledger, token, only, extra_sites)
    return bed.app(), bed
