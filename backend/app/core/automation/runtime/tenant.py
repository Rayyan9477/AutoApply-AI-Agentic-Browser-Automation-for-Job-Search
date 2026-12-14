"""Tenant pinning for path-tenant ATSs (Greenhouse, Lever, Ashby, SmartRecruiters, Workable ...).

Several ATSs serve EVERY employer from ONE host and put the tenant in the URL path
(``jobs.lever.co/<slug>/...``) or query (``/embed/job_app?for=<slug>``). browser-use 1.x scopes
secrets (``sensitive_data``) and ``allowed_domains`` by HOST only: a pattern's path is silently
dropped, so a path-tenant host is typable (and navigable) for every employer on it. This module is
the engine-side answer, pure and dependency-free (it is imported by the parent's target resolver
and by the isolated child's CDP layer):

* :func:`tenant_ref` derives ``(root, key)`` from a URL with a per-root extractor table;
* :func:`decide` is the per-request verdict the engine's CDP layer applies to every DOCUMENT
  request whose host lies under a pinned root, in any frame; a non-GET fetch / XHR / beacon there
  is refused when it is addressed to another tenant (:func:`write_off_pin`).

Pins are per ROOT (``greenhouse.io=acme`` covers ``boards.``, ``job-boards.`` and
``job-boards.eu.``), so the vendor's own canonical-host redirect keeps working. Host-tenant ATSs
(Workday, iCIMS, BambooHR) are isolated by their host pattern already and get no pin.

Only roots whose URL shape a reviewer checked are in :data:`TENANT_EXTRACTORS`; a path-tenant root
without an extractor is refused for live apply (``ATS_TENANT_UNVERIFIED``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import SplitResult, unquote, urlsplit

import idna

MAX_PINS = 8
MAX_KEY_LEN = 128
_KEY = re.compile(r"[a-z0-9._~-]{1,128}")
# Ashby board slugs are company NAMES (``Alpaca%20Research``, ``A&B``): space and ``& ' + ,`` too,
# never padded with spaces. No separator (``/ ? # \``), no ``%`` left after the one decode, no
# control character: those stay INVALID on every root.
_KEY_WIDE = re.compile(r"[a-z0-9._~&'+,-](?:[a-z0-9._~&'+, -]{0,126}[a-z0-9._~&'+,-])?")
_STRIP = re.compile(r"[\t\r\n]")  # Chrome removes these anywhere in a URL

# extractor outcomes
KEY = "key"  # the URL names a tenant
ALIAS = "alias"  # a reviewed vendor URL shape that carries no tenant (redirects to the real one)
NONE = "none"  # tenant-less (home, login, static page, confirmation, API path)
INVALID = "invalid"  # malformed or ambiguous tenant (encoded slash, repeated ``for=``, bad chars)

Shape = tuple[str, str | None]
Extractor = Callable[[list[str], dict[str, list[str]]], Shape]


@dataclass(frozen=True)
class TenantRef:
    """``key`` is the casefolded tenant of ``root`` (the ATS vendor's registrable domain)."""

    root: str
    key: str


def _norm_key(raw: str, *, wide: bool = False) -> Shape:
    """One percent-decode, casefold, charset check. Anything else is INVALID, never a key."""
    key = unquote(raw).casefold()
    if not (_KEY_WIDE if wide else _KEY).fullmatch(key) or key in {".", ".."}:
        return INVALID, None
    return KEY, key


# First path segments that are never a tenant on any ATS: the vendor's own tenant-less pages
# (confirmation, sign-in, static assets, API) and Cloudflare's reserved ``/cdn-cgi/`` (email
# protection, challenges) on any host. Tenant-less is not "any tenant": see ``decide`` (R4).
_GENERIC_RESERVED = ("api", "assets", "cdn-cgi", "confirmation", "login", "logout", "static")


def _seg0(
    reserved: Iterable[str] = (), alias: Iterable[str] = (), *, wide: bool = False
) -> Extractor:
    reserved_set, alias_set = frozenset((*_GENERIC_RESERVED, *reserved)), frozenset(alias)

    def extract(segs: list[str], _qs: dict[str, list[str]]) -> Shape:
        if not segs:
            return NONE, None
        first = segs[0].casefold()
        if first in alias_set:
            return ALIAS, None
        if first in reserved_set:
            return NONE, None
        return _norm_key(segs[0], wide=wide)

    return extract


def _embed_aware(reserved: Iterable[str] = ()) -> Extractor:
    """Path tenant (``/<slug>/jobs/<id>``) plus the Greenhouse embed shape: the iframe an employer
    puts on its own site carries the tenant in the QUERY, ``/embed/job_app?for=<slug>``,
    ``/embed/job_board?for=<slug>``, ``/embed/job_board/js?for=<slug>``. On a tenant-less path
    (``/?for=<slug>``, ``/confirmation?for=<slug>``) a ``for=`` names the tenant too; a tenant
    path names it whatever its query says."""
    by_path = _seg0(reserved)

    def extract(segs: list[str], qs: dict[str, list[str]]) -> Shape:
        values = qs.get("for", [])
        by_query: Shape = (
            _norm_key(values[0]) if len(values) == 1 and values[0] else (INVALID, None)
        )  # an empty or repeated for=: which tenant would the vendor pick?
        if segs and segs[0].casefold() == "embed":
            # /embed/job_app?token=...: the vendor resolves the tenant itself
            return by_query if values else (ALIAS, None)
        shape = by_path(segs, qs)
        return by_query if shape[0] == NONE and values else shape

    return extract


_greenhouse = _embed_aware()


_SR_COMPANY_AT_2 = frozenset({"oneclick-ui", "external-referrals"})


def _smartrecruiters(segs: list[str], qs: dict[str, list[str]]) -> Shape:
    # /<CompanyId>/<id>-<title>. Vendor prefixes name the company deeper: one-click apply
    # /oneclick-ui/company/<CompanyId>/..., referrals /external-referrals/company/<CompanyId>/...,
    # the employee portal /ni/<CompanyId>/... Any other structure under a vendor prefix is
    # INVALID (denied), never tenant-less: R4 would let it load from the pinned frame.
    first = segs[0].casefold() if segs else ""
    if first in _SR_COMPANY_AT_2:
        if len(segs) >= 3 and segs[1].casefold() == "company":
            return _norm_key(segs[2])
        return INVALID, None
    if first == "ni":
        return _norm_key(segs[1]) if len(segs) >= 2 else (INVALID, None)
    return _seg0()(segs, qs)


# Reviewed roots only. Greenhouse also serves ``boards-api.`` (JSON), which never is a Document.
TENANT_EXTRACTORS: Mapping[str, Extractor] = {
    "greenhouse.io": _greenhouse,
    "lever.co": _seg0(),  # jobs.lever.co/<slug>/<posting-id>[/apply]
    "ashbyhq.com": _seg0(wide=True),  # jobs.ashbyhq.com/<org>/<job-id>[/application]
    "smartrecruiters.com": _smartrecruiters,
    "workable.com": _seg0(reserved=("oops",), alias=("j",)),  # apply.workable.com/<slug>/j/<code>
    "jobvite.com": _seg0(),  # jobs.jobvite.com/<slug>/job/<id>[/apply]
}
# The hosts of each reviewed root that carry a tenant. Every other host under the root is the
# vendor's own (``www.`` marketing and legal pages, ``my.greenhouse.io`` sign-in, ``app.`` the
# recruiter UI): tenant-less, so R4 admits it only from the pinned frame and it never counts as
# "another tenant". These hosts are also the exact-host PII patterns of a pinned root.
TENANT_HOSTS: Mapping[str, tuple[str, ...]] = {
    "greenhouse.io": (
        "boards.greenhouse.io",
        "job-boards.greenhouse.io",
        "boards.eu.greenhouse.io",
        "job-boards.eu.greenhouse.io",
    ),
    "lever.co": ("jobs.lever.co", "jobs.eu.lever.co"),
    "ashbyhq.com": ("jobs.ashbyhq.com",),
    "smartrecruiters.com": ("jobs.smartrecruiters.com", "careers.smartrecruiters.com"),
    "workable.com": ("apply.workable.com",),
    "jobvite.com": ("jobs.jobvite.com",),
}
assert TENANT_HOSTS.keys() == TENANT_EXTRACTORS.keys()
# Test-bed path-tenant roots (``.test`` never resolves in production): consulted for bed hosts only.
BED_TENANT_EXTRACTORS: Mapping[str, Extractor] = {
    "gh-hosted.test": _seg0(),
    "lever-like.test": _seg0(),
    "ashby-like.test": _seg0(),
    # path tenant AND the /embed/job_app?for=<slug> iframe shape; a tenant-less shared /apply
    "pt-ats.test": _embed_aware(reserved=("apply",)),
}


# Tenant-less paths (first segment) on a root's tenant hosts that a pinned page may POST a Document
# to (R4 for writes): a vendor's shared submit endpoint that routes by the BODY, reviewed per root.
# None is reviewed in production: a tenant-less write there (``/api/...``, ``/confirmation``, a
# vendor host such as ``app.jobvite.com``) could carry the page to any employer, so it is refused.
TENANTLESS_SUBMIT: Mapping[str, frozenset[str]] = {}
BED_TENANTLESS_SUBMIT: Mapping[str, frozenset[str]] = {"pt-ats.test": frozenset({"apply"})}
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def extractor_for(root: str, *, test_bed: bool = False) -> Extractor | None:
    found = TENANT_EXTRACTORS.get(root)
    if found is None and test_bed:
        found = BED_TENANT_EXTRACTORS.get(root)
    return found


def url_host(url: str) -> str:
    """Lower-case ASCII hostname of ``url`` as Chrome would send it ('' if none)."""
    raw = _STRIP.sub("", (url or "").strip()).replace("\\", "/")
    try:
        host = (urlsplit(raw).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    if host and not host.isascii():
        try:
            host = idna.encode(host, uts46=True).decode("ascii")
        except (idna.IDNAError, UnicodeError):
            return ""
    return host


def root_of(host: str, roots: Iterable[str]) -> str | None:
    """The pinned root ``host`` is (or lies under), at a label boundary; the longest wins."""
    best: str | None = None
    for root in roots:
        if (host == root or host.endswith("." + root)) and (best is None or len(root) > len(best)):
            best = root
    return best


# A dot-segment with a path parameter: Tomcat / Spring resolve ``..;x`` as ``..``.
_DOT_PARAM = re.compile(r"\.{1,2};.*")


def _segments(path: str) -> list[str] | None:
    """Path segments with dot-segments resolved (also when percent-encoded) and empties dropped.

    None when a segment is one some server could read as a separator or a dot-segment although
    Chrome sends it unresolved: an encoded ``/`` or ``\\`` (``..%2f``), ``..;``, or a ``%`` left
    after the one decode (double encoding). Which tenant such a path reaches is the vendor's
    stack's guess, so it names none (INVALID)."""
    out: list[str] = []
    for seg in path.split("/"):
        plain = unquote(seg)
        if plain == "..":
            if out:
                out.pop()
        elif plain in ("", "."):
            continue
        elif any(c in plain for c in "/\\%") or _DOT_PARAM.fullmatch(plain):
            return None
        else:
            out.append(seg)
    return out


def _split(url: str) -> SplitResult | None:
    raw = _STRIP.sub("", (url or "").strip()).replace("\\", "/")
    try:
        return urlsplit(raw)
    except ValueError:
        return None


def _query(query: str) -> dict[str, list[str]]:
    """Query parameters with RAW values (decoded exactly once, later, by ``_norm_key``); names are
    decoded and case-sensitive: ``FOR=`` is not ``for=``."""
    out: dict[str, list[str]] = {}
    for pair in query.split("&"):
        if pair:
            name, _, value = pair.partition("=")
            out.setdefault(unquote(name), []).append(value)
    return out


def classify(url: str, root: str, *, test_bed: bool = False) -> Shape:
    """``(KEY, key)``, ``(ALIAS, None)``, ``(NONE, None)`` or ``(INVALID, None)`` for ``url`` as a
    document of ``root``. A root with no extractor is NONE (callers refuse it earlier)."""
    extract = extractor_for(root, test_bed=test_bed)
    if extract is None:
        return NONE, None
    hosts = TENANT_HOSTS.get(root)
    if hosts is not None and url_host(url) not in hosts:
        return NONE, None  # a vendor-owned host of the root: no employer lives there
    parts = _split(url)
    segs = _segments(parts.path) if parts is not None else None
    if parts is None or segs is None:
        return INVALID, None
    return extract(segs, _query(parts.query))


def alias_root(url: str) -> str | None:
    """The reviewed root when ``url`` is a vendor ALIAS shape (no tenant; the vendor redirects it to
    the real one) on one of that root's tenant hosts, else None. Production roots only."""
    host = url_host(url)
    root = root_of(host, TENANT_EXTRACTORS)
    if root is None or host not in TENANT_HOSTS.get(root, ()):
        return None
    return root if classify(url, root)[0] == ALIAS else None


def path_segments(url: str) -> list[str] | None:
    """Path segments of ``url`` as the tenant layer reads them (dot-segments resolved); None when
    the path is ambiguous (encoded separators, ``..;``, double encoding)."""
    parts = _split(url)
    return _segments(parts.path) if parts is not None else None


def tenant_ref(url: str, *, test_bed: bool = False) -> TenantRef | None:
    """The ``(root, key)`` a URL names, or None (tenant-less, alias, invalid, unreviewed root)."""
    host = url_host(url)
    roots = (*TENANT_EXTRACTORS, *(BED_TENANT_EXTRACTORS if test_bed else ()))
    root = root_of(host, roots)
    if root is None:
        return None
    kind, key = classify(url, root, test_bed=test_bed)
    return TenantRef(root, key) if kind == KEY and key else None


def valid_key(key: str) -> bool:
    """A key some extractor can produce (the request contract's check; the widest charset)."""
    return bool(_KEY_WIDE.fullmatch(key)) and key not in {".", ".."}


def pin_patterns(roots: Iterable[str]) -> list[str]:
    """Fetch URL patterns. No '/' after the root: a URL with an explicit port (``host:8443/``) or
    a trailing-dot host (``host./``) must be paused too. Over-matching (``<root>.evil.com``) is
    fine: the decision is made on the parsed host (``decide``)."""
    out: list[str] = []
    for root in roots:
        out += [f"*://{root}*", f"*://*.{root}*"]
    return out


@dataclass(frozen=True)
class Verdict:
    deny: bool
    reason: str
    root: str = ""


ALLOW_UNPINNED = Verdict(False, "unpinned")


def _tenantless_submit(url: str, root: str, *, test_bed: bool) -> bool:
    """A reviewed tenant-less submit endpoint of ``root`` (``TENANTLESS_SUBMIT``)."""
    paths = TENANTLESS_SUBMIT.get(root) or (BED_TENANTLESS_SUBMIT.get(root) if test_bed else None)
    hosts = TENANT_HOSTS.get(root)
    if not paths or (hosts is not None and url_host(url) not in hosts):
        return False
    parts = _split(url)
    segs = _segments(parts.path) if parts is not None else None
    return segs is not None and bool(segs) and segs[0].casefold() in paths


def decide(
    url: str,
    pins: Mapping[str, str],
    *,
    frame_url: str | None,
    chain_ok: bool,
    test_bed: bool = False,
    method: str = "GET",
) -> Verdict:
    """The verdict for ONE Document request (any frame, any method).

    * R1 same tenant: allow. R2 another tenant (or an invalid / ambiguous key): deny.
    * R3 a reviewed alias shape (no tenant, e.g. Workable ``/j/<code>``): allow only as a redirect
      hop of an allowed chain (``chain_ok``).
    * R4 tenant-less (confirmation page, login, a vendor host): allow as a hop of an allowed chain,
      or when the frame being navigated currently shows the pinned tenant (``frame_url``); a fresh
      tab or a blank injected frame going straight there is denied. From the pinned frame, a
      non-GET (a form POST: the page's data) is allowed only to a reviewed tenant-less submit
      endpoint (``TENANTLESS_SUBMIT``): elsewhere the body or query may name any employer.
    Hosts outside every pinned root are not this layer's business. Never raises on bad input: an
    unparsable URL under a pinned root is denied.
    """
    host = url_host(url)
    root = root_of(host, pins)
    if root is None:
        return ALLOW_UNPINNED
    kind, key = classify(url, root, test_bed=test_bed)
    if kind == KEY:
        if key == pins[root]:
            return Verdict(False, "same_tenant", root)
        return Verdict(True, "other_tenant", root)
    if kind == INVALID:
        return Verdict(True, "invalid_tenant", root)
    if kind == ALIAS:
        return Verdict(not chain_ok, "alias_chained" if chain_ok else "alias_unchained", root)
    if chain_ok:
        return Verdict(False, "tenantless_chained", root)
    if frame_url:
        fkind, fkey = classify(frame_url, root, test_bed=test_bed)
        if (
            root_of(url_host(frame_url), (root,)) is not None
            and fkind == KEY
            and fkey == pins[root]
        ):
            if method.upper() in _SAFE_METHODS or _tenantless_submit(url, root, test_bed=test_bed):
                return Verdict(False, "tenantless_from_pinned_frame", root)
            return Verdict(True, "tenantless_write", root)
    return Verdict(True, "tenantless_off_pin", root)


def landed_on_other_tenant(url: str, pins: Mapping[str, str], *, test_bed: bool = False) -> str:
    """Root when a COMMITTED document / same-document URL names another tenant of a pinned root
    (the backstop for commits Fetch cannot see: pushState routing, bfcache); else ''."""
    host = url_host(url)
    root = root_of(host, pins)
    if root is None:
        return ""
    kind, key = classify(url, root, test_bed=test_bed)
    if kind == INVALID or (kind == KEY and key != pins[root]):
        return root
    return ""


def write_off_pin(url: str, pins: Mapping[str, str], *, test_bed: bool = False) -> str:
    """Root when a non-GET fetch / XHR / beacon under a pinned root is ADDRESSED to another tenant,
    else ''. Addressed means ``/<other>/<resource>`` (every reviewed vendor's application endpoint
    is a tenant followed by what is posted to) or a path-confusion segment (``_segments``).

    A one-segment or empty path is the vendor's own endpoint, not a tenant (Lever's
    ``/parseResume``, the bed's ``/parse`` / ``/submit`` / shared ``/apply``), and a shape the
    extractor finds odd (a vendor prefix) is not judged either: a page's own calls must pass."""
    host = url_host(url)
    root = root_of(host, pins)
    hosts = TENANT_HOSTS.get(root or "")
    if root is None or (hosts is not None and host not in hosts):
        return ""
    parts = _split(url)
    segs = _segments(parts.path) if parts is not None else None
    if segs is None:
        return root
    if len(segs) < 2:
        return ""
    kind, key = classify(url, root, test_bed=test_bed)
    return root if kind == KEY and key != pins[root] else ""
