"""Apply-URL preflight (parent process, no LLM): is the posting reachable, safe and still open?

Steps (plan 3.8): upgrade the INITIAL ``http`` URL to ``https`` (test-bed hosts excepted; a later
redirect to ``http`` is followed as ``http``, which legacy http-only career pages need), follow at
most :data:`MAX_REDIRECTS` redirects MANUALLY (every hop is re-validated, so a redirect to a private
host is refused before any request), refuse IP literals and hosts that resolve to a non-global
address (SSRF), and detect a closed posting (HTTP 404/410 or a "no longer accepting
applications" page) so the run ends as ``POSTING_CLOSED`` at zero LLM cost.

The returned ``final_host`` feeds the browser allowlist (``resolve_apply_target(final_host=)``).
Bot walls (401/403/429/999) are NOT a verdict: the real browser may still get through.

Pinning: with the OWNED client (the production path) each hop's checked addresses are PINNED: the
connection goes to one of the addresses that passed the check, never to a second DNS lookup, and
the name checked is the ASCII (IDNA2008 / UTS46) wire name httpx would use. Userinfo and a
trailing dot are dropped from the request URL. An injected ``client=`` (tests) bypasses pinning.

Limits: that only covers the preflight's own GET. The browser later resolves the final host
itself and Chrome does not re-check DNS answers, so the real SSRF boundary for the browser is the
isolation sandbox plus its egress controls.
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpcore
import httpx
import structlog

from app.core.automation.posting_state import says_closed
from app.core.automation.runtime import tenant
from app.core.automation.runtime.targets import (
    handoff_capable_ats_host,
    is_ip_host,
    is_test_bed_host,
    normalize_host,
)
from app.core.automation.runtime.tenant import TENANT_HOSTS

logger = structlog.get_logger(__name__)

MAX_REDIRECTS = 5
TIMEOUT_S = 10.0
MAX_BODY_BYTES = 256 * 1024
MAX_HANDOFF_HOSTS = 5
_USER_AGENT = "Mozilla/5.0 (compatible; AutoApplyPreflight/1.0)"

Outcome = Literal["ok", "posting_closed", "blocked", "unreachable", "invalid_url"]
Resolver = Callable[[str], Awaitable[list[str]]]

_FAILURE_CODES: dict[str, str] = {
    "posting_closed": "POSTING_CLOSED",
    "blocked": "URL_BLOCKED",
    "unreachable": "PREFLIGHT_UNREACHABLE",
    "invalid_url": "INVALID_APPLY_URL",
}


@dataclass(frozen=True)
class PreflightResult:
    outcome: Outcome
    final_url: str = ""
    final_host: str = ""
    redirects: int = 0
    status_code: int | None = None
    reason: str = ""
    # Hosts of known ATS vendors linked from the final page (iframe/link/form), at most
    # ``MAX_HANDOFF_HOSTS``; never fetched. Feeds ``resolve_apply_target(handoff_hosts=)``.
    handoff_hosts: tuple[str, ...] = ()
    # The absolute URLs behind ``handoff_hosts`` (a path-tenant ATS names its tenant there).
    handoff_urls: tuple[str, ...] = ()
    # True when the handoff is the single a/href fallback (the page embeds no ATS): a link, maybe
    # an employee-portal one, not necessarily where the application form lives.
    handoff_linked: bool = False

    @property
    def ok(self) -> bool:
        return self.outcome == "ok"

    @property
    def failure_code(self) -> str | None:
        return None if self.ok else _FAILURE_CODES[self.outcome]


async def _system_resolver(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=0)
    return sorted({str(info[4][0]) for info in infos})


_V6_EMBEDDING_V4 = tuple(
    ipaddress.IPv6Network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "::ffff:0:0:0/96", "::/96")
)


def _embedded_v4(ip: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """IPv4 addresses an IPv6 address would reach through a translation mechanism."""
    out: list[ipaddress.IPv4Address] = []
    if ip.ipv4_mapped is not None:
        out.append(ip.ipv4_mapped)
    elif any(ip in net for net in _V6_EMBEDDING_V4):
        out.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if ip.sixtofour is not None:
        out.append(ip.sixtofour)
    if ip.teredo is not None:
        out.extend(ip.teredo)
    return out


def _is_unsafe_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0].strip("[]"))
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address):
        if any(not v4.is_global for v4 in _embedded_v4(ip)):
            return True
        if ip.ipv4_mapped is not None:
            return not ip.ipv4_mapped.is_global
    return not ip.is_global


# --- linear HTML scan -------------------------------------------------------------------------
# One forward pass: every character is consumed at most a constant number of times (``html.parser``
# and backtracking regexes are quadratic on hostile markup). A tag is parsed by a small state
# machine (name, attributes, quoted/unquoted values) with only non-nested, non-overlapping
# patterns, and ends where the HTML tokenizer ends it; an unterminated quote or raw-text element
# runs to the end of the text, as it does in a browser. The page is always scanned in a thread.
_SKIP_ELEMENTS = frozenset({"script", "style", "template", "noscript", "svg"})
_HEADING_TAGS = frozenset({"title", "h1", "h2", "h3"})
_LINK_ATTR = {"iframe": "src", "a": "href", "form": "action", "script": "src"}
# A ``<script src>`` only counts as an ATS handoff when it is a vendor EMBED LOADER (Greenhouse
# ``/embed/job_board/js?for=<slug>``): the loader builds the application iframe client-side, so
# no iframe is in the HTML. Every other script is ignored (a CDN, analytics, the vendor's app JS).
_EMBED_LOADER_PREFIX = "/embed/"
_MAX_LINKS = 400
_MAX_HEADLINE = 2000
_ASCII_LOWER = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}  # length-preserving lower()
_TAG_NAME = re.compile(r"[A-Za-z][^\s/>]*")
_SEP = re.compile(r"[\s/]*")
_ATTR_NAME = re.compile(r"=?[^\s/>=]*")
_EQUALS = re.compile(r"\s*=\s*")
_UNQUOTED = re.compile(r"[^\s>]*")


@dataclass(frozen=True)
class ScannedPage:
    visible: str  # lower-cased, whitespace-collapsed text outside script/style/head/comments
    headlines: str  # text of <title> and <h1>-<h3>
    # (tag, raw value) of iframe@src, a@href, form@action and script@src only
    links: tuple[tuple[str, str], ...]


def _parse_open_tag(
    body: str, start: int, name_end: int, want: str | None
) -> tuple[int, str | None]:
    """``(index after the tag, value of attribute want)``; index ``-1`` when the text ends first.
    Single forward pass over the attributes starting at ``name_end``."""
    n = len(body)
    i = name_end
    value: str | None = None
    while True:
        i = _SEP.match(body, i).end()  # type: ignore[union-attr]
        if i >= n:
            return -1, value
        if body[i] == ">":
            return i + 1, value
        attr = _ATTR_NAME.match(body, i)
        key_end = attr.end() if attr is not None else i + 1
        key = body[i:key_end] if want is not None and value is None else ""
        i = key_end
        eq = _EQUALS.match(body, i)
        if eq is None:
            continue
        i = eq.end()
        if i >= n:
            return -1, value
        quote = body[i]
        if quote in "\"'":
            close = body.find(quote, i + 1)
            if close == -1:
                return -1, value
            raw, i = body[i + 1 : close], close + 1
        else:
            end = _UNQUOTED.match(body, i).end()  # type: ignore[union-attr]
            raw, i = body[i:end], end
        if key and key.lower() == want:
            value = raw


def scan_html(body: str) -> ScannedPage:
    """Linear single-pass scan of ``body`` (capped at ``MAX_BODY_BYTES`` characters)."""
    body = body[:MAX_BODY_BYTES]
    low = body.translate(_ASCII_LOWER)
    n = len(body)
    text: list[str] = []
    heads: list[str] = []
    links: list[tuple[str, str]] = []
    heading: str | None = None
    head_buf: list[str] = []
    in_head = False
    pos = 0
    while pos < n:
        lt = body.find("<", pos)
        chunk = body[pos : lt if lt != -1 else n]
        if chunk:
            if not in_head:
                text.append(chunk)
            if heading is not None:
                head_buf.append(chunk)
        if lt == -1:
            break
        if body.startswith("<!--", lt):
            end = body.find("-->", lt + 4)
            if end == -1:
                break
            pos = end + 3
            continue
        nxt = body[lt + 1 : lt + 2]
        if nxt == "/":
            name_m = _TAG_NAME.match(body, lt + 2)
            if name_m is None:
                pos = lt + 1
                continue
            gt = body.find(">", name_m.end())
            if gt == -1:
                if not in_head:
                    text.append(body[lt:])
                break
            pos = gt + 1
            name = name_m.group().lower()
            if name == "head":
                in_head = False
            if heading is not None and name == heading:
                heads.append(" ".join(head_buf)[:_MAX_HEADLINE])
                heading = None
            text.append(" ")
            continue
        if nxt in ("!", "?"):
            gt = body.find(">", lt)
            if gt == -1:
                if not in_head:
                    text.append(body[lt:])
                break
            pos = gt + 1
            text.append(" ")
            continue
        name_m = _TAG_NAME.match(body, lt + 1)
        if name_m is None:
            pos = lt + 1
            continue
        name = name_m.group().lower()
        want = _LINK_ATTR.get(name) if len(links) < _MAX_LINKS else None
        end, value = _parse_open_tag(body, lt, name_m.end(), want)
        if end == -1:
            if not in_head:
                text.append(body[lt:])
            break
        pos = end
        text.append(" ")
        if heading is not None:
            head_buf.append(" ")
        if value is not None:
            links.append((name, value))
        if name == "head":
            in_head = True
        elif name == "body":
            in_head = False
        elif name in _HEADING_TAGS:
            heading, head_buf = name, []
        elif name in _SKIP_ELEMENTS:
            close_at = low.find("</" + name, pos)
            if close_at == -1:
                break  # no closer: the element's contents run to the end of the text
            gt = body.find(">", close_at)
            pos = n if gt == -1 else gt + 1
    return ScannedPage(
        visible=" ".join("".join(text).lower().split()),
        headlines=" ".join(" ".join(heads).lower().split()),
        links=tuple(links),
    )


def _closed_scan(page: ScannedPage) -> bool:
    """True when the page's VISIBLE text says the posting is closed; the generic phrases count
    only in the title or a heading."""
    return says_closed(page.visible, page.headlines)


def _closed_text(body: str) -> bool:
    return _closed_scan(scan_html(body))


def _prepare(
    url: str, allow_test_bed: bool, *, upgrade: bool = True
) -> tuple[str, str, str] | PreflightResult:
    """``(request_url, host, wire_host)`` for a hop, or the refusal result. Only the first hop is
    upgraded. ``wire_host`` is the ASCII name httpx puts on the wire (resolve THIS one); the
    request URL is rebuilt from it, so userinfo and a trailing dot are dropped."""
    raw = (url or "").strip()
    try:
        parts = urlsplit(raw)
        host = normalize_host(parts.netloc) if parts.scheme else ""
        port = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return PreflightResult("invalid_url", reason="malformed URL")
    if parts.scheme.lower() not in {"http", "https"} or not host:
        return PreflightResult("invalid_url", reason="not an http(s) URL with a host")
    try:
        host.encode("idna")  # empty / over-long labels would crash getaddrinfo and httpx later
        wire_host = httpx.URL(f"{parts.scheme.lower()}://{parts.netloc}").raw_host.decode("ascii")
    except (UnicodeError, httpx.InvalidURL):
        return PreflightResult("invalid_url", reason="host is not a valid hostname")
    wire_host = wire_host.rstrip(".")
    if not wire_host:
        return PreflightResult("invalid_url", reason="host is not a valid hostname")
    test_bed = allow_test_bed and is_test_bed_host(host)
    if (is_ip_host(host) or is_ip_host(wire_host)) and not test_bed:
        return PreflightResult("blocked", reason="IP-literal hosts are not allowed")
    scheme = parts.scheme.lower()
    if upgrade and scheme == "http" and not test_bed:
        scheme = "https"
    netloc = f"[{wire_host}]" if ":" in wire_host else wire_host
    if port is not None:
        netloc += f":{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, "")), host, wire_host


def _wire_host(host: str) -> str:
    """The ASCII (IDNA2008 / UTS46) name httpx puts on the wire; ``""`` if it cannot be encoded."""
    try:
        return httpx.URL(f"https://{host}").raw_host.decode("ascii").rstrip(".")
    except (UnicodeError, httpx.InvalidURL):
        return ""


def _link_targets(
    links: tuple[tuple[str, str], ...], base_url: str, *, allow_test_bed: bool, tags: frozenset[str]
) -> list[tuple[str, str]]:
    """``(host, absolute url)`` of every handoff-capable ATS link, one entry per distinct URL
    (hosts repeat when one host carries several tenant URLs; capped at ``MAX_HANDOFF_HOSTS``)."""
    found: list[tuple[str, str]] = []
    for tag, raw in links:
        if tag not in tags:
            continue
        try:
            # an attribute value is HTML: ``?token=1&amp;for=acme`` is ``?token=1&for=acme``
            absolute = urljoin(base_url, html.unescape(raw).strip())
            target = urlsplit(absolute)
            if target.scheme.lower() not in {"http", "https"}:
                continue
            host = _wire_host(normalize_host(target.netloc))
        except ValueError:
            continue
        if tag == "script" and not target.path.startswith(_EMBED_LOADER_PREFIX):
            continue
        if not host or is_ip_host(host) or (host, absolute) in found:
            continue
        if is_test_bed_host(host) and not allow_test_bed:
            continue
        if handoff_capable_ats_host(host):
            found.append((host, absolute))
        if len(found) >= MAX_HANDOFF_HOSTS:
            break
    return found


_EMBED_TAGS = frozenset({"iframe", "form", "script"})
_LINK_TAGS = frozenset({"a"})


def _handoffs(
    links: tuple[tuple[str, str], ...], base_url: str, *, allow_test_bed: bool
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    """``(hosts, urls, linked)`` of the page's ATS handoff.

    Tenant-bearing known-ATS hosts the page EMBEDS (iframe src / form action / an embed-loader
    script), deduplicated and capped, with their absolute URLs (they carry the tenant of a
    path-tenant ATS, ``/embed/job_app?for=<slug>``); only when it embeds none, the FIRST linked
    one (a/href) as a single-host fallback (aggregator and "similar jobs" links must not widen
    the PII scope), and then ``linked`` is True. Only ever named, never fetched; IP literals and
    vendor service/footer hosts are skipped; test-bed roots count only on the bed."""
    found = _link_targets(links, base_url, allow_test_bed=allow_test_bed, tags=_EMBED_TAGS)
    linked = not found
    if linked:
        found = _link_targets(links, base_url, allow_test_bed=allow_test_bed, tags=_LINK_TAGS)[:1]
    hosts = tuple(dict.fromkeys(host for host, _ in found))
    return hosts, tuple(url for _, url in found), linked and bool(found)


def _handoff_hosts(
    links: tuple[tuple[str, str], ...], base_url: str, *, allow_test_bed: bool
) -> tuple[str, ...]:
    return _handoffs(links, base_url, allow_test_bed=allow_test_bed)[0]


def _handoff_urls(
    links: tuple[tuple[str, str], ...], base_url: str, *, allow_test_bed: bool
) -> tuple[str, ...]:
    return _handoffs(links, base_url, allow_test_bed=allow_test_bed)[1]


def _workable_alias(alias: list[str], target: list[str]) -> bool:
    """``/j/<code>`` redirects to ``/<slug>/j/<code>/`` (same code, nothing else)."""
    return (
        len(alias) == 2
        and alias[0] == "j"
        and len(target) == 3
        and target[1] == "j"
        and target[2] == alias[1]
    )


# Reviewed tenant-less aliases whose tenant the vendor reveals in a server redirect: root -> does
# the redirect target's path match the alias's (``alias_segments``, ``target_segments``)? Add a root
# here only after checking the vendor's real redirect (and that it has an extractor + ``ALIAS``).
ALIAS_SHAPES: dict[str, Callable[[list[str], list[str]], bool]] = {"workable.com": _workable_alias}
ALIAS_TIMEOUT_S = 5.0  # in all, per lookup
MAX_ALIAS_LOOKUPS = 3
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# OFF. A resolved alias PINS its root, and the engine denies an alias request that is not a redirect
# hop (``tenant.decide`` R3). The careers page's alias iframe or link IS such a first hop, so with
# the pin the form could never load. Unpinned (the alias stays, the root is dropped from the PII
# scope) it loads with no PII in scope. Switch on only together with an engine path that admits
# exactly the resolved alias as a first hop; until then the lookup would only cost requests.
RESOLVE_HANDOFF_ALIASES = False


def _plain_netloc(url: str) -> bool:
    """No userinfo, no port but the https default (neither the page nor the vendor picks one) and
    no ``\\`` (a browser reads it as ``/``, urllib does not, so they would disagree on the host)."""
    try:
        parts = urlsplit(url)
        port = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return False
    return "@" not in parts.netloc and "\\" not in url and port in (None, 443)


async def _resolve_alias(
    alias_url: str,
    http: httpx.AsyncClient,
    resolve: Resolver,
    pins: dict[str, list[str]],
) -> str | None:
    """The tenant URL a reviewed vendor alias redirects to, or None (fail closed).

    ONE GET, redirects never followed, at most ``ALIAS_TIMEOUT_S`` in all, body never read, no
    cookies and no applicant data; the same https / IP-literal / SSRF-address / pinned-connection
    rules as the preflight hop. The alias and the ``Location`` must have a plain netloc
    (``_plain_netloc``). Accepted only when the ``Location`` stays on a tenant host of the SAME
    reviewed root over https, names a valid tenant key and matches the root's reviewed alias
    shape."""
    root = tenant.alias_root(alias_url)
    shape = ALIAS_SHAPES.get(root or "")
    alias_segs = tenant.path_segments(alias_url)
    if root is None or shape is None or alias_segs is None or not _plain_netloc(alias_url):
        return None
    prepared = _prepare(alias_url, False)
    if isinstance(prepared, PreflightResult):
        return None
    request_url, _host, wire_host = prepared
    try:
        addresses = await resolve(wire_host)
    except (UnicodeError, ValueError, OSError):
        return None
    if not addresses or any(_is_unsafe_ip(a) for a in addresses):
        return None
    pins[wire_host.lower()] = list(addresses)
    try:
        request = http.build_request("GET", request_url, timeout=ALIAS_TIMEOUT_S)
        request.headers.pop("cookie", None)
        async with asyncio.timeout(ALIAS_TIMEOUT_S):  # in all: per-phase timeouts add up
            response = await http.send(request, stream=True, follow_redirects=False, auth=None)
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError):
        return None
    try:
        location = response.headers.get("location")
        if response.status_code not in _REDIRECT_STATUSES or not location:
            return None
    finally:
        await response.aclose()
    try:
        target = urljoin(request_url, location.strip())
        parts = urlsplit(target)
    except ValueError:
        return None
    segs = tenant.path_segments(target)
    if (
        parts.scheme.lower() != "https"
        or not _plain_netloc(target)
        or segs is None
        or tenant.url_host(target) not in TENANT_HOSTS.get(root, ())
    ):
        return None
    ref = tenant.tenant_ref(target)  # a valid tenant key of the reviewed root, else None
    if ref is None or ref.root != root or not shape(alias_segs, segs):
        return None
    return target


async def _resolve_alias_handoffs(
    urls: tuple[str, ...],
    http: httpx.AsyncClient,
    resolve: Resolver,
    pins: dict[str, list[str]],
) -> tuple[str, ...]:
    """``urls`` with each reviewed alias replaced by the tenant URL it resolved to (at most
    ``MAX_ALIAS_LOOKUPS`` lookups; an alias that does not resolve stays as it was)."""
    out: list[str] = []
    lookups = 0
    for url in urls:
        resolved = None
        if lookups < MAX_ALIAS_LOOKUPS and tenant.alias_root(url) in ALIAS_SHAPES:
            lookups += 1
            resolved = await _resolve_alias(url, http, resolve, pins)
        out.append(resolved or url)
    return tuple(dict.fromkeys(out))


async def _read_text(response: httpx.Response) -> str:
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        chunks.append(chunk)
        size += len(chunk)
        if size >= MAX_BODY_BYTES:
            break
    return b"".join(chunks)[:MAX_BODY_BYTES].decode(response.encoding or "utf-8", "replace")


class _PinningBackend(httpcore.AsyncNetworkBackend):
    """Connects ``host`` ONLY to addresses that already passed the SSRF check (``pins``), so the
    name is never resolved a second time. An unpinned host fails closed."""

    def __init__(self, pins: dict[str, list[str]]) -> None:
        self._pins = pins
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = self._pins.get(host.lower().rstrip("."))
        if not addresses:
            raise httpcore.ConnectError(f"{host} has no validated address")
        last: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        raise last or httpcore.ConnectError(f"cannot connect to {host}")

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PinnedTransport(httpx.AsyncHTTPTransport):
    """``AsyncHTTPTransport`` whose connection pool dials pinned addresses only (no keep-alive,
    so every hop re-validates its own pins)."""

    def __init__(self, pins: dict[str, list[str]]) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_keepalive_connections=0,
            network_backend=_PinningBackend(pins),
        )


class BedTransport(httpx.AsyncBaseTransport):
    """Offline test-bed transport: requests to ``*.test`` / loopback hosts go to
    ``127.0.0.1:<port>`` with the ORIGINAL ``Host`` header (the bed routes by host name, and
    ``.test`` never resolves). Every other host passes through to ``inner`` untouched."""

    def __init__(self, port: int, *, inner: httpx.AsyncBaseTransport | None = None) -> None:
        self._port = port
        self._inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if is_test_bed_host(request.url.host):
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self._port)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def run_preflight(
    url: str,
    *,
    allow_test_bed: bool = False,
    client: httpx.AsyncClient | None = None,
    resolver: Resolver | None = None,
    test_bed_port: int | None = None,
) -> PreflightResult:
    """Preflight ``url``. ``allow_test_bed`` lets ``*.test``/loopback hosts keep ``http`` and skip
    the private-address check (offline test bed only); every other host is held to the rules.

    ``.test`` names do not resolve, so against the offline bed pass ``test_bed_port`` (the owned
    client then uses :class:`BedTransport`) or inject a ``client`` with an equivalent transport.
    Without either, a test-bed host is simply ``unreachable``.
    """
    resolve = resolver or _system_resolver
    owns_client = client is None
    pins: dict[str, list[str]] = {}
    if allow_test_bed and test_bed_port:
        pins["127.0.0.1"] = ["127.0.0.1"]  # BedTransport's rewrite target, bed mode only
    transport: httpx.AsyncBaseTransport = _PinnedTransport(pins)
    if allow_test_bed and test_bed_port:
        transport = BedTransport(test_bed_port, inner=transport)
    http = client or httpx.AsyncClient(
        timeout=TIMEOUT_S,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": _USER_AGENT},
        transport=transport,
    )
    try:
        current = url
        for hop in range(MAX_REDIRECTS + 1):
            prepared = _prepare(current, allow_test_bed, upgrade=hop == 0)
            if isinstance(prepared, PreflightResult):
                if hop > 0 and prepared.outcome == "invalid_url":
                    return PreflightResult("blocked", reason="redirect to a non-http(s) URL")
                return prepared
            request_url, host, wire_host = prepared
            if not (allow_test_bed and is_test_bed_host(host)):
                try:
                    addresses = await resolve(wire_host)
                except (UnicodeError, ValueError):
                    return PreflightResult("invalid_url", reason="host is not a valid hostname")
                except OSError:
                    return PreflightResult("unreachable", reason=f"cannot resolve {host}")
                if not addresses or any(_is_unsafe_ip(a) for a in addresses):
                    logger.warning("preflight_private_host_blocked", host=host)
                    return PreflightResult(
                        "blocked", reason=f"{host} resolves to a private address"
                    )
                pins[wire_host.lower()] = list(addresses)
            try:
                async with http.stream(
                    "GET", request_url, timeout=TIMEOUT_S, follow_redirects=False
                ) as response:
                    status = response.status_code
                    if status in (301, 302, 303, 307, 308) and response.headers.get("location"):
                        current = urljoin(request_url, response.headers["location"])
                        continue
                    final = PreflightResult(
                        "ok", request_url, host, hop, status, reason=f"HTTP {status}"
                    )
                    if status in (404, 410):
                        return PreflightResult(
                            "posting_closed", request_url, host, hop, status, f"HTTP {status}"
                        )
                    if 500 <= status < 600:
                        return PreflightResult(
                            "unreachable", request_url, host, hop, status, f"HTTP {status}"
                        )
                    if status == 200:
                        body = await _read_text(response)
                        page = await asyncio.to_thread(scan_html, body)
                        if _closed_scan(page):
                            return PreflightResult(
                                "posting_closed", request_url, host, hop, status, "posting closed"
                            )
                        handoff, urls, linked = _handoffs(
                            page.links, request_url, allow_test_bed=allow_test_bed
                        )
                        if RESOLVE_HANDOFF_ALIASES:  # off: see its comment
                            # at most MAX_ALIAS_LOOKUPS more bounded requests, one per alias
                            urls = await _resolve_alias_handoffs(urls, http, resolve, pins)
                        return replace(
                            final,
                            handoff_hosts=handoff,
                            handoff_urls=urls,
                            handoff_linked=linked,
                        )
                    return final
            except httpx.InvalidURL:
                return PreflightResult("invalid_url", reason="malformed URL")
            except httpx.HTTPError as exc:
                return PreflightResult(
                    "unreachable", request_url, host, hop, reason=type(exc).__name__
                )
        return PreflightResult("unreachable", reason=f"more than {MAX_REDIRECTS} redirects")
    finally:
        if owns_client:
            await http.aclose()
