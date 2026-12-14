"""Apply-target resolution: which site the browser applies on, and what it needs.

A job's *source* (``job.platform``, e.g. ``"exa"``) says where it was discovered, not where
the application form lives. The apply target is derived from the job URL's host (and, after the
parent's preflight, the host the URL finally redirects to):

- a LinkedIn / Indeed / Glassdoor host is a board. Boards are REFUSED for live apply
  (:func:`ensure_live_apply_allowed` raises ``BOARD_APPLY_DISABLED``); regional domains count
  (``www.glassdoor.co.uk``): the board label followed by a short public suffix at a label
  boundary, so ``glassdoor.example.com`` or ``notlinkedin.com`` is not a board;
- anything else (Greenhouse, Workday, Lever, a company careers page, ...) is a ``career_site``
  apply that needs no saved session.

``allowed_domains`` (browser-use 1.x ``Browser(allowed_domains=...)``) is:
``*.<registrable(job host)>`` + ``*.<registrable(final host)>`` + the hosted-ATS roots (a careers
page hands off to an ATS) + the board domain for boards. The registrable domain comes from
tldextract's OFFLINE bundled snapshot with the private section of the Public Suffix List
included, so ``acme.github.io`` admits ``*.acme.github.io`` and never all of ``github.io``.

Patterns are scheme-less ``*.<d>``: in browser-use 1.x that matches ``<d>`` and its subdomains
over http and https against the parsed hostname (a ``https://<d>`` pattern would be https only).
Patterns for TYPING secrets (``sensitive_data``) are built in ``answers.py``: scheme-less means
https only there, so the offline test bed needs ``http*://``.
"""

from __future__ import annotations

import contextlib
import ipaddress
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any
from urllib.parse import unquote, urlparse

import idna
import structlog
import tldextract

from app.core.automation.runtime.tenant import (
    BED_TENANT_EXTRACTORS,
    TENANT_HOSTS,
    TenantRef,
    extractor_for,
    root_of,
    tenant_ref,
    url_host,
)
from app.core.exceptions import AutoApplyError
from app.models.job import Job

logger = structlog.get_logger(__name__)

CAREER_SITE = "career_site"

# Boards whose apply flow runs behind the user's own login (assisted-login session). The
# ``.com`` domain is only the fallback for a job with no URL host; a real host is matched by
# ``_BOARD_HOST`` and scoped to its own registrable domain.
BOARD_DOMAINS: dict[str, str] = {
    "linkedin": "linkedin.com",
    "indeed": "indeed.com",
    "glassdoor": "glassdoor.com",
}

# The board label followed by a short public suffix (``com``, ``co.uk``, ``com.au``, ``de``),
# at a label boundary. Group ``domain`` is the registrable domain, group ``board`` the platform.
_BOARD_HOST = re.compile(r"(^|\.)(?P<domain>(?P<board>linkedin|indeed|glassdoor)\.[a-z.]{2,6})$")

# (ATS root domain, family). Each root is the public apply/careers domain of one vendor's hosted
# ATS; the comment is the typical apply-URL shape (vendor documentation / public career sites;
# only the first ten roots were in the original reviewed set, the rest are unverified against a
# live vendor list: the owner should confirm them before enabling live apply on that family).
_ATS_ROOTS: tuple[tuple[str, str], ...] = (
    ("greenhouse.io", "greenhouse"),  # boards.greenhouse.io/<co>, job-boards.greenhouse.io/<co>
    ("lever.co", "lever"),  # jobs.lever.co/<co>
    ("myworkdayjobs.com", "workday"),  # <tenant>.wd5.myworkdayjobs.com/<site>
    ("workday.com", "workday"),
    ("ashbyhq.com", "ashby"),  # jobs.ashbyhq.com/<co>
    ("smartrecruiters.com", "smartrecruiters"),  # jobs.smartrecruiters.com/<Co>
    ("icims.com", "icims"),  # careers-<co>.icims.com
    ("jobvite.com", "jobvite"),  # jobs.jobvite.com/<co>
    ("bamboohr.com", "bamboohr"),  # <co>.bamboohr.com/careers
    ("workable.com", "workable"),  # apply.workable.com/<co>
    ("myworkdaysite.com", "workday"),  # wd5.myworkdaysite.com/recruiting/<tenant>/<site>
    ("myworkday.com", "workday"),  # wd5.myworkday.com/<tenant>
    ("taleo.net", "taleo"),  # <tenant>.taleo.net/careersection
    # Taleo Business Edition: SHARED pod hosts (phf.tbe.taleo.net/phf01/...?org=<co>), the
    # employer in the query: a query-tenant root with no reviewed extractor (refused)
    ("tbe.taleo.net", "taleo"),
    ("oraclecloud.com", "oracle"),  # <pod>.fa.<region>.oraclecloud.com (NOT statically allowed)
    ("successfactors.com", "successfactors"),  # career5.successfactors.com/career?company=<co>
    ("successfactors.eu", "successfactors"),
    ("sapsf.com", "successfactors"),
    ("sapsf.eu", "successfactors"),
    ("ultipro.com", "ukg"),  # recruiting.ultipro.com/<TENANT>/JobBoard
    ("saashr.com", "ukg"),  # UKG Ready: recruiting.saashr.com/ta/<co>.careers
    ("adp.com", "adp"),  # workforcenow.adp.com/...?cid=<id>, recruiting.adp.com/srccar/...?c=<id>
    ("paylocity.com", "paylocity"),  # recruiting.paylocity.com/recruiting/jobs/Details/<id>/<Co>
    ("breezy.hr", "breezy"),  # <co>.breezy.hr
    ("recruitee.com", "recruitee"),  # <co>.recruitee.com
    ("teamtailor.com", "teamtailor"),  # <co>.teamtailor.com
    ("personio.de", "personio"),  # <co>.jobs.personio.de
    ("personio.com", "personio"),
    ("applytojob.com", "jazzhr"),  # <co>.applytojob.com
    ("rippling.com", "rippling"),  # ats.rippling.com/<co>/jobs
    ("dayforcehcm.com", "dayforce"),  # jobs.dayforcehcm.com/en-US/<co>
    ("avature.net", "avature"),  # <co>.avature.net
    ("eightfold.ai", "eightfold"),  # <co>.eightfold.ai
    ("pinpointhq.com", "pinpoint"),  # <co>.pinpointhq.com
    ("comeet.com", "comeet"),  # www.comeet.com/jobs/<co>/<id>
    ("csod.com", "cornerstone"),  # <co>.csod.com/ux/ats/careersite
    ("brassring.com", "brassring"),  # sjobs.brassring.com/TGnewUI/Search/Home?partnerid=<id>
)
# Roots recognised as an ATS family but NOT put on every job's allowlist: the domain also serves
# arbitrary customer-hosted content (OCI Object Storage), so it is admitted only through a job or
# final host that is itself on it (its registrable domain).
_NOT_STATICALLY_ALLOWED = frozenset({"oraclecloud.com"})
ATS_DOMAINS: tuple[str, ...] = tuple(
    root
    for root, _ in _ATS_ROOTS
    if root not in _NOT_STATICALLY_ALLOWED
    and not any(root.endswith("." + other) for other, _ in _ATS_ROOTS)  # covered by its parent
)
_FAMILY_BY_ROOT = dict(_ATS_ROOTS)
# The offline test bed's ATS-like hosts (``.test`` never resolves in production, so these are
# consulted for test-bed hosts only): ``boards.gh-like.test`` (S2 iframe), ``apply.gh-single.test``
# (S1), ``acme.wd-like.test`` (S12).
_TEST_BED_ATS_ROOTS: tuple[tuple[str, str], ...] = (
    ("gh-like.test", "greenhouse"),
    ("gh-single.test", "greenhouse"),
    ("wd-like.test", "workday"),
)
_TEST_BED_FAMILY = dict(_TEST_BED_ATS_ROOTS)
# Bed hosts that keep the tenant in the PATH (like the production path-tenant roots). Recognised as
# an ATS root (family, pins, no account scope) but NOT added to every bed job's allowlist: a job on
# ``jobs.lever-like.test`` already admits its own registrable domain.
_TEST_BED_PATH_FAMILY = {
    "gh-hosted.test": "greenhouse",
    "lever-like.test": "lever",
    "ashby-like.test": "ashby",
    "pt-ats.test": "lever",
}
assert _TEST_BED_PATH_FAMILY.keys() == BED_TENANT_EXTRACTORS.keys()
# Labels above the root that name the tenant when it is in the HOST (default 1). Workday:
# ``<tenant>.wdN``; Personio: ``<tenant>.jobs``; Oracle: ``<pod>.fa.<region>``.
_TENANT_LABELS: dict[str, int] = {"myworkdayjobs.com": 2, "personio.de": 2, "personio.com": 2}
_TENANT_LABELS["oraclecloud.com"] = 3
# Vendor region / shard labels directly above a host-tenant root: the tenant is the label ABOVE
# the shard (``<co>.na.teamtailor.com``), never the shard (``*.na.teamtailor.com`` is every
# employer on it). A bare shard host then has no tenant label, so no scope at all.
_SHARD_LABELS: dict[str, frozenset[str]] = {"teamtailor.com": frozenset({"na", "eu"})}
# Roots whose tenant is in the URL PATH or QUERY, not the host: one host serves every employer,
# so a host-only scope would merge employers into one vault entry. No reusable account scope
# (``account_scope`` is None) until ``services.site_accounts.normalize_scope`` can express it.
_PATH_TENANT_ROOTS = frozenset(
    {
        "greenhouse.io",
        "lever.co",
        "ashbyhq.com",
        "smartrecruiters.com",
        "jobvite.com",
        "workable.com",
        "myworkdaysite.com",
        "myworkday.com",
        "successfactors.com",
        "successfactors.eu",
        "sapsf.com",
        "sapsf.eu",
        "ultipro.com",
        "saashr.com",
        "adp.com",
        "paylocity.com",
        "rippling.com",
        "dayforcehcm.com",
        "comeet.com",
        "brassring.com",
        "workday.com",  # community./impl./www.: vendor service hosts, no tenant in the host
        "tbe.taleo.net",  # ?org=<co> on shared pods
    }
)
# Vendor service labels: ``login.icims.com`` / ``api.breezy.hr`` are the vendor's own hosts, never
# a tenant, so they get no account scope and never count as an ATS handoff.
_SERVICE_LABELS = frozenset(
    {
        "www", "login", "api", "app", "community", "impl", "support", "help", "docs", "auth",
        "sso", "id", "accounts", "static", "cdn", "status", "marketing", "info", "mail",
        "blog", "partners", "partner", "marketplace", "developer", "developers", "go", "kb",
        "ir", "news", "press", "resources", "learn", "events",
    }
)  # fmt: skip

# Identity-provider sign-in hosts: a shared form (Google/Microsoft Forms) limited to a response or
# an organisation redirects an anonymous visitor here. Exact-host only, never an account scope.
_IDP_HOSTS = frozenset(
    {
        "accounts.google.com",
        "accounts.youtube.com",
        "login.microsoftonline.com",
        "login.microsoft.com",
        "login.live.com",
        "appleid.apple.com",
    }
)
# Registrable domains of the big identity vendors: an account there is the user's REAL identity,
# so no site account is ever vaulted or generated for them.
_NO_ACCOUNT_REGISTRABLES = frozenset(
    {"google.com", "microsoftonline.com", "microsoft.com", "live.com", "apple.com"}
)

_TEST_SUFFIX = "test"
# Path-style general hosting the bundled PSL does not list as a suffix: ``storage.googleapis.com/
# <bucket>/...`` must not admit every Google API host through ``*.googleapis.com``.
# Shared multi-tenant content hosts get the same treatment: a subdomain-tenanted platform
# (``acme.squarespace.com``) is scoped to its own tenant host, and a path-tenanted form host
# (``docs.google.com/forms/d/<id>``) is an exact host with NO reusable account scope, so a
# redirect through one never admits the whole vendor domain (``*.google.com``). Such a shared
# host (no registrable domain of its own) is REFUSED for live apply: nothing pins the form id
# (``_derive_tenant_scope``). Multi-tenant ATS vendors outside ``_ATS_ROOTS`` are listed the same
# way, so their tenant (``acme.zohorecruit.com``), not the vendor (``*.zohorecruit.com``), is the
# PII and account scope; the path-tenant ones (``app.dover.com/apply/<co>``) are refused.
_EXTRA_SUFFIXES = (
    _TEST_SUFFIX,
    "storage.googleapis.com",
    "squarespace.com",
    "wordpress.com",
    "hire.trakstar.com",  # <co>.hire.trakstar.com (``trakstar.com`` merged every tenant)
    "zohorecruit.com",  # <co>.zohorecruit.com
    "zohorecruit.eu",
    "zohorecruit.in",
    "zohorecruit.com.au",
    "freshteam.com",  # <co>.freshteam.com
    "app.dover.com",  # app.dover.com/apply/<Co>/<id>: path tenant, refused
    "jobs.gem.com",  # jobs.gem.com/<co>/<id>: path tenant, refused
    "join.com",  # join.com/companies/<co>/<id>: path tenant, refused
    "www.join.com",
    "docs.google.com",
    "sites.google.com",
    "forms.office.com",
    "typeform.com",  # <tenant>.typeform.com is a tenant host ...
    "www.typeform.com",  # ... but these are shared hosts: exact host only, no account scope
    "form.typeform.com",
    "jotform.com",
    "www.jotform.com",
    "form.jotform.com",
    "forms.zohopublic.com",
    "forms.zohopublic.eu",
    "forms.zohopublic.in",
    "forms.zohopublic.com.au",
    "forms.zohopublic.jp",
    "eu.jotform.com",
    "hipaa.jotform.com",
    "pci.jotform.com",
    "submit.jotform.com",
    "googleusercontent.com",
    "script.googleusercontent.com",  # Apps Script ContentService redirects here
    "script.google.com",  # Apps Script web apps: anyone can publish
    "drive.google.com",
    "forms.cloud.microsoft",
    "forms.microsoft.com",
    "tally.so",
    "airtable.com",
)


class BoardApplyDisabledError(AutoApplyError):
    """Boards (LinkedIn/Indeed/Glassdoor) are refused for live apply (owner decision)."""

    def __init__(self, platform: str) -> None:
        super().__init__(
            f"Live apply on {platform} is not supported; apply on the employer's career site.",
            code="BOARD_APPLY_DISABLED",
        )
        self.platform = platform


class TenantUnverifiedError(AutoApplyError):
    """A path-tenant ATS whose URL shape no reviewer verified: the applicant's PII cannot be pinned
    to one employer there, so live apply is refused (owner should review the family first)."""

    def __init__(self, roots: Iterable[str]) -> None:
        self.roots = tuple(roots)
        super().__init__(
            "Live apply is not enabled for this ATS yet (its employer pages are not verified): "
            "apply on the employer's site.",
            code="ATS_TENANT_UNVERIFIED",
        )


class TenantUnpinnableError(AutoApplyError):
    """Every PII scope of the target was dropped: the employer cannot be named on its ATS (an
    alias the preflight did not resolve, a page naming two tenants), so no PII could be typed."""

    def __init__(self, hosts: Iterable[str]) -> None:
        self.hosts = tuple(hosts)
        super().__init__(
            "Live apply cannot tell which employer this posting belongs to on its ATS: "
            "apply on the employer's site.",
            code="ATS_TENANT_UNPINNABLE",
        )


@dataclass(frozen=True)
class ApplyTarget:
    """Where an application is submitted and what the browser needs to get there."""

    platform: str
    allowed_domains: list[str]
    requires_session: bool
    board_domain: str | None = None
    ats_family: str | None = None
    skill_domain: str = "site:unknown"
    account_scope: str | None = None
    job_host: str | None = None
    registrable: str | None = None
    # Narrow typing scope for contact PII (the tenant being applied to, never every ATS vendor).
    # Always within ``allowed_domains``; always computed: EMPTY means PII may be typed NOWHERE
    # (every scope was dropped, ``ensure_tenant_scoped`` refuses it), never "every allowed domain".
    pii_domains: list[str] = field(default_factory=list)
    # ``(root, key)`` tenant pins the engine enforces at the CDP layer for every path-tenant ATS in
    # ``pii_domains`` (``tenant.py``). A host-tenant ATS needs none: its host pattern is the tenant.
    tenant_pins: tuple[tuple[str, str], ...] = ()
    # path-tenant roots in the target with no reviewed extractor: refused for live apply
    tenant_unverified: tuple[str, ...] = ()
    # hosts dropped from ``pii_domains``: no derivable tenant, or two different ones (fail closed)
    tenant_dropped: tuple[str, ...] = ()


@lru_cache(maxsize=1)
def _extractor() -> tldextract.TLDExtract:
    """Offline extractor: bundled snapshot only (no network, no disk cache), PSL private
    domains included, plus the reserved ``test`` suffix (test bed) and path-style hosting."""
    return tldextract.TLDExtract(
        suffix_list_urls=(),
        cache_dir=None,
        include_psl_private_domains=True,
        extra_suffixes=_EXTRA_SUFFIXES,
    )


def normalize_host(value: str) -> str:
    """Lower-case hostname without port, brackets, userinfo or a trailing dot ('' if none).
    An internationalized name is returned as its ASCII (IDNA2008 / UTS46) A-label, the form
    httpx and Chrome use, so allowlists, secret patterns and scopes agree with the wire name."""
    raw = (value or "").strip()
    if "://" not in raw:
        raw = "//" + raw
    try:
        host = urlparse(raw).hostname or ""
    except ValueError:
        return ""
    host = host.lower().rstrip(".")
    if not host.isascii():
        with contextlib.suppress(idna.IDNAError, UnicodeError):  # else left as typed: preflight
            host = idna.encode(host, uts46=True).decode("ascii")  # refuses it as invalid
    return host


_NUMERIC_LABEL = re.compile(r"\d+|0x[0-9a-f]*")


def is_ip_host(host: str) -> bool:
    """True for an IP literal, including the non-canonical IPv4 spellings browsers and
    ``getaddrinfo`` accept (``2130706433``, ``0x7f.1``, ``127.1``, ``0177.0.0.1``): like the
    WHATWG "ends in a number" rule, a host whose LAST label is numeric counts as an IPv4."""
    h = unquote(host or "").strip().strip("[]").lower().rstrip(".")
    try:
        ipaddress.ip_address(h)
    except ValueError:
        pass
    else:
        return True
    return bool(h) and _NUMERIC_LABEL.fullmatch(h.rsplit(".", 1)[-1]) is not None


def is_test_bed_host(host: str) -> bool:
    """Hosts of the offline test bed: ``*.test`` (resolver-rule mapped) and loopback names."""
    h = normalize_host(host)
    return h in {"localhost", "127.0.0.1", "::1"} or h == _TEST_SUFFIX or h.endswith(".test")


def registrable_domain(host: str) -> str | None:
    """Registrable domain of ``host`` (``a.b.co.uk`` -> ``b.co.uk``; ``acme.github.io`` ->
    ``acme.github.io``); ``None`` for IP literals and hosts with no public suffix."""
    h = normalize_host(host)
    if not h or is_ip_host(h):
        return None
    ext = _extractor()(h)
    if not ext.suffix or not ext.domain:
        return None
    return f"{ext.domain}.{ext.suffix}"


def _ats_root(host: str) -> str | None:
    h = normalize_host(host)
    roots: tuple[str, ...] = tuple(r for r, _ in _ATS_ROOTS)
    if is_test_bed_host(h):
        roots += (*_TEST_BED_FAMILY, *_TEST_BED_PATH_FAMILY)
    best: str | None = None
    for root in roots:
        if (h == root or h.endswith("." + root)) and (best is None or len(root) > len(best)):
            best = root
    return best


def ats_family_for_host(host: str) -> str | None:
    """ATS family (``greenhouse``, ``workday``, ...) owning ``host``, at a label boundary."""
    root = _ats_root(host)
    if root is None:
        return None
    return (
        _FAMILY_BY_ROOT.get(root) or _TEST_BED_FAMILY.get(root) or _TEST_BED_PATH_FAMILY.get(root)
    )


def _is_path_tenant_root(root: str) -> bool:
    return root in _PATH_TENANT_ROOTS or root in _TEST_BED_PATH_FAMILY


def account_scope_for_host(host: str) -> str | None:
    """Where one ATS account lives: the ATS tenant host (``acme.wd5.myworkdayjobs.com``,
    ``careers-acme.icims.com``, ``eeho.fa.us2.oraclecloud.com``) for a hosted ATS whose tenant is
    in the host, else the registrable domain.

    ``None`` for IP literals, for ATSs that keep the tenant in the path or query
    (``jobs.lever.co/<co>``, ``wd5.myworkdaysite.com/recruiting/<tenant>``, ...), for a bare ATS
    root / shard / region host with no tenant label (``myworkdayjobs.com``,
    ``wd5.myworkdayjobs.com``, ``fa.us2.oraclecloud.com``, ``www.icims.com``) and for hosts with no
    registrable domain (``s3.amazonaws.com``, ``docs.google.com``, ``localhost``): one host serves
    every employer, so there is no safe reusable scope.
    """
    h = normalize_host(host)
    if not h or is_ip_host(h):
        return None
    if h in _IDP_HOSTS:
        return None
    root = _ats_root(h)
    if root is None:
        registrable = registrable_domain(h)
        return None if registrable in _NO_ACCOUNT_REGISTRABLES else registrable
    if _is_path_tenant_root(root):
        return None
    labels = h.split(".")
    root_len = len(root.split("."))
    keep = root_len + _TENANT_LABELS.get(root, 1)
    if len(labels) > root_len and labels[-root_len - 1] in _SHARD_LABELS.get(root, ()):
        keep += 1  # <tenant>.<shard>.<root>
    if len(labels) < keep:
        return None
    scope = labels[-keep:]
    if scope[0] in _SERVICE_LABELS:
        return None
    if root == "oraclecloud.com" and labels[-4] != "fa":
        return None  # only <pod>.fa.<region> hosts are Fusion tenants, not OCI service hosts
    return ".".join(scope)


def handoff_capable_ats_host(host: str) -> bool:
    """True when ``host`` is a known ATS host that can carry an application: a tenant host, or a
    path-tenanted apply host (``boards.greenhouse.io``). A vendor service / marketing host
    (``www.workday.com``, ``www.greenhouse.io``, ``login.icims.com``) is not."""
    h = normalize_host(host)
    root = _ats_root(h)
    if root is None:
        return False
    if _is_path_tenant_root(root):
        labels = h.split(".")
        return len(labels) > len(root.split(".")) and labels[0] not in _SERVICE_LABELS
    return account_scope_for_host(h) is not None


def skill_domain_for_host(host: str) -> str:
    """``ats:<family>`` for a known ATS, else ``site:<registrable>``."""
    family = ats_family_for_host(host)
    if family:
        return f"ats:{family}"
    return f"site:{registrable_domain(host) or normalize_host(host) or 'unknown'}"


def _domain_pattern(domain: str, *, exact: bool = False) -> str:
    """Hostname-matched browser-use pattern for ``domain`` and its subdomains (http/https), or the
    exact host when it has no registrable domain (a public suffix such as ``s3.amazonaws.com``:
    ``*.`` of it would admit every tenant of the platform)."""
    return domain if exact else f"*.{domain}"


def _board_for_host(host: str) -> tuple[str, str] | None:
    """``(platform, registrable domain)`` of the board owning ``host``, if it is one."""
    match = _BOARD_HOST.search(host)
    if match is None:
        return None
    return match.group("board"), match.group("domain")


def _tenant_pattern(host: str) -> str | None:
    """Narrowest typing pattern for the tenant at ``host``: ``*.<registrable>`` for an ordinary
    site, ``*.<tenant host>`` for an ATS that keeps the tenant in the host, the exact host for an
    ATS (or shared host) that keeps it in the path or has no tenant label."""
    h = normalize_host(host)
    if not h or is_ip_host(h):
        return None
    if h in _IDP_HOSTS:
        return h
    root = _ats_root(h)
    if root is None:
        registrable = registrable_domain(h)
        return _domain_pattern(registrable) if registrable else h
    scope = account_scope_for_host(h)
    return f"*.{scope}" if scope else h


def _covered_by(pattern: str, allowed: list[str]) -> bool:
    base = pattern.removeprefix("*.")
    for entry in allowed:
        if entry.startswith("*."):
            d = entry[2:]
            if base == d or base.endswith("." + d):
                return True
        elif base == entry and base == pattern:
            return True
    return False


@dataclass(frozen=True)
class _TenantScope:
    pins: tuple[tuple[str, str], ...] = ()
    unverified: tuple[str, ...] = ()
    unverified_hosts: tuple[str, ...] = ()
    dropped_hosts: tuple[str, ...] = ()


def _is_shared_host(host: str) -> bool:
    """A multi-tenant host with no registrable domain of its own (``docs.google.com``,
    ``tally.so``, ``s3.amazonaws.com``): its exact-host pattern admits every form on it."""
    return (
        bool(host)
        and host not in _IDP_HOSTS
        and not is_ip_host(host)
        and not is_test_bed_host(host)
        and _ats_root(host) is None
        and registrable_domain(host) is None
    )


def _ref(url: str) -> TenantRef | None:
    return tenant_ref(url, test_bed=is_test_bed_host(url_host(url))) if url else None


def _derive_tenant_scope(
    pii_hosts: list[str],
    start_url: str,
    handoff_urls: Iterable[str],
    *,
    origins: Iterable[str],
    handoff_linked: bool,
) -> _TenantScope:
    """Pin the tenant of every path-tenant ATS host in ``pii_hosts`` (per ROOT).

    * The root the browser STARTS on (``start_url``: the final URL after server redirects) is
      named by that URL alone: another tenant of the same root on the page is not an ambiguity,
      it is a page the engine's pin refuses. No key there (an alias, a landing page): dropped.
    * Any other root is named by the handoff URLs the preflight kept (an embed's ``for=``, the
      linked apply URL): one distinct key pins it; none or several drop it (fail closed).
    * A root with no reviewed extractor, a shared form host (``_is_shared_host``), or a host of a
      host-tenant ATS with no tenant label (a vendor / shard host: ``app.eightfold.ai``) is
      ``unverified`` (live apply is refused) when it is where the form lives: an origin, or an
      EMBED on the page. Named only by the single-LINK fallback (an employee-portal link in a
      careers page's header), it is merely dropped from the PII scope.
    A dropped host leaves the PII scope altogether.
    """
    origin_set = set(origins)
    by_root: dict[str, list[str]] = {}
    unverified: list[str] = []
    unverified_hosts: list[str] = []
    dropped: list[str] = []

    def refuse_or_drop(root: str, hosts: list[str]) -> None:
        if handoff_linked and not origin_set.intersection(hosts):
            dropped.extend(hosts)
        else:
            unverified.append(root)
            unverified_hosts.extend(hosts)

    for host in pii_hosts:
        root = _ats_root(host)
        if root is not None and _is_path_tenant_root(root):
            by_root.setdefault(root, []).append(host)
        elif root is None and _is_shared_host(host):
            refuse_or_drop(host, [host])
        elif root is not None and account_scope_for_host(host) is None:
            # a host-tenant ATS's own / shard host (app.eightfold.ai/careers?domain=<co>,
            # na.teamtailor.com): no tenant label, one host for every employer
            refuse_or_drop(root, [host])
    pins: list[tuple[str, str]] = []
    start_host = url_host(start_url)
    start_ref = _ref(start_url)
    refs = [r for r in map(_ref, handoff_urls) if r is not None]
    for root, hosts in by_root.items():
        if extractor_for(root, test_bed=any(is_test_bed_host(h) for h in hosts)) is None:
            refuse_or_drop(root, hosts)
            continue
        if root_of(start_host, (root,)) is not None:
            keys = {start_ref.key} if start_ref is not None and start_ref.root == root else set()
        else:
            keys = {r.key for r in refs if r.root == root}
        if len(keys) == 1:
            pins.append((root, next(iter(keys))))
        else:
            logger.warning("apply.tenant_unpinnable", root=root, keys=len(keys))
            dropped += hosts
    return _TenantScope(tuple(pins), tuple(unverified), tuple(unverified_hosts), tuple(dropped))


def resolve_apply_target(
    job: Job,
    *,
    final_host: str | None = None,
    handoff_hosts: Iterable[str] = (),
    final_url: str | None = None,
    handoff_urls: Iterable[str] = (),
    handoff_linked: bool = False,
) -> ApplyTarget:
    """Resolve the apply target for ``job`` from its URL host (and the preflight's final host).

    ``final_url`` / ``handoff_urls`` (the preflight's redirect result and the full URLs of the
    embeds it found) only feed the tenant pins of path-tenant ATSs (``_derive_tenant_scope``);
    ``handoff_linked`` says the handoffs came from the preflight's single-LINK fallback (no embed
    on the page), so an unreviewed ATS there is dropped from the PII scope, not refused.

    A job whose URL has no host (malformed/empty) falls back to ``job.platform`` so a board
    job is still recognised as a board; ``run_apply`` rejects such jobs before any browser starts.
    """
    host = normalize_host(job.url or "") if "://" in (job.url or "") else ""
    final = normalize_host(final_host or "")
    platform: str | None = None
    board_domain: str | None = None
    # A board is refused whichever of the two hosts it is on: an aggregator or tracking URL
    # that redirects to LinkedIn/Indeed must not turn into a career-site apply.
    for candidate in (host, final):
        board = _board_for_host(candidate) if candidate else None
        if board is not None:
            platform, board_domain = board
            break
    if platform is None and not host and job.platform in BOARD_DOMAINS:
        platform, board_domain = job.platform, BOARD_DOMAINS[job.platform]

    patterns: list[str] = []

    def add(pattern: str) -> None:
        if pattern not in patterns:
            patterns.append(pattern)

    # Once preflight has resolved the redirect chain, a pre-redirect origin on a DIFFERENT site
    # (a shortener, a multi-tenant content host) is never loaded by the browser, which starts at
    # the final URL: admitting it would only widen where PII can be typed.
    origins: tuple[str, ...] = (host, final)
    if (
        host
        and final
        and final not in _IDP_HOSTS  # the shared form behind a sign-in redirect stays an origin
        and (registrable_domain(final) or final) != (registrable_domain(host) or host)
    ):
        origins = (final,)
    for h in origins:
        if h and not is_ip_host(h):
            registrable = registrable_domain(h)
            if registrable is None or h in _IDP_HOSTS:
                add(h)
            else:
                add(_domain_pattern(registrable))
    if any(o == "jotform.com" or o.endswith(".jotform.com") for o in origins):
        add("submit.jotform.com")  # forms POST here: navigation only, never a PII scope
    if board_domain is not None:
        add(_domain_pattern(board_domain))
    for domain in ATS_DOMAINS:
        add(_domain_pattern(domain))
    if is_test_bed_host(host) or is_test_bed_host(final):
        for root in _TEST_BED_FAMILY:
            add(_domain_pattern(root))
    allowed = patterns

    pii: list[str] = []
    pii_source: dict[str, str] = {}
    for h in (*origins, *(x for x in handoff_hosts if ats_family_for_host(x))):
        tenant = _tenant_pattern(h) if h else None
        if tenant and tenant not in pii and _covered_by(tenant, allowed):
            pii.append(tenant)
            pii_source[tenant] = normalize_host(h)
    # Path-tenant ATSs: the pattern is host-wide (browser-use cannot express a path), so the engine
    # pins the tenant; a host whose tenant cannot be named leaves the PII scope altogether.
    scope = _derive_tenant_scope(
        [pii_source[p] for p in pii],
        final_url or job.url or "",
        handoff_urls,
        origins=origins,
        handoff_linked=handoff_linked,
    )
    out_of_scope = {*scope.dropped_hosts, *scope.unverified_hosts}
    pii = [p for p in pii if pii_source[p] not in out_of_scope]
    # A pinned root types on every host of the vendor that carries THIS tenant (exact hosts: the
    # Greenhouse loader on ``boards.`` builds its iframe on ``job-boards.``), never on the vendor's
    # own hosts (``my.``, ``www.``). Safe because the engine pin covers every host of the root.
    for root, _ in scope.pins:
        tenant_hosts = TENANT_HOSTS.get(root)
        if tenant_hosts:
            pii = [p for p in pii if _ats_root(pii_source[p]) != root]
            for h in tenant_hosts:
                if _covered_by(h, allowed) and h not in pii:
                    pii.append(h)
                    pii_source[h] = h

    form_host = final or host
    form_registrable = registrable_domain(form_host) if form_host else None
    ats_family = ats_family_for_host(form_host) if form_host else None
    skill_domain = skill_domain_for_host(form_host) if form_host else "site:unknown"
    account_scope = account_scope_for_host(form_host) if form_host else None
    if ats_family is None:
        # A careers page that hands off to an ATS: the sign-up form lives on the ATS tenant host,
        # so the account is scoped THERE (never the careers registrable, never a shared vendor
        # domain). Several tenants, or only path-tenanted hosts, leave no safe scope.
        ats_hosts = [x for x in map(normalize_host, handoff_hosts) if handoff_capable_ats_host(x)]
        if ats_hosts:
            scopes = {account_scope_for_host(x) for x in ats_hosts}
            only = next(iter(scopes)) if len(scopes) == 1 else None
            if only is None:
                account_scope = None
            # The sign-up host must be inside the allowlist (an Oracle tenant is not): else the
            # account would be created for a scope no secret can be scoped to, so the handoff
            # is ignored and the careers-site scope stays.
            elif _covered_by(f"*.{only}", allowed):
                account_scope = only
                ats_family = ats_family_for_host(ats_hosts[0])
                skill_domain = skill_domain_for_host(ats_hosts[0])
    return ApplyTarget(
        platform=platform or CAREER_SITE,
        allowed_domains=allowed,
        requires_session=platform is not None,
        board_domain=board_domain,
        ats_family=ats_family,
        skill_domain=skill_domain,
        account_scope=account_scope,
        job_host=host or None,
        registrable=form_registrable,
        pii_domains=pii,
        tenant_pins=scope.pins,
        tenant_unverified=scope.unverified,
        tenant_dropped=scope.dropped_hosts,
    )


def ensure_live_apply_allowed(target: ApplyTarget) -> None:
    """Refuse board targets for live apply (``BOARD_APPLY_DISABLED``), whatever the flags say."""
    if target.platform != CAREER_SITE:
        raise BoardApplyDisabledError(target.platform)
    if target.tenant_unverified:
        raise TenantUnverifiedError(target.tenant_unverified)


def ensure_tenant_scoped(target: ApplyTarget) -> None:
    """After the preflight: refuse a target whose every PII scope was dropped (no tenant could be
    pinned), instead of a run that could type the applicant's details nowhere. Not called before
    the preflight: an alias URL may still redirect to its tenant on the server."""
    if target.tenant_dropped and not target.pii_domains:
        raise TenantUnpinnableError(target.tenant_dropped)


def session_covers_domain(
    storage_state: dict[str, Any], board_domain: str, *, now: datetime | None = None
) -> bool:
    """True when ``storage_state`` holds an unexpired cookie for ``board_domain``.

    A cookie domain ``d`` (leading ``.`` stripped, lowercased) covers when it equals the board
    domain or either is a dot-boundary suffix of the other (``.glassdoor.com`` covers
    ``www.glassdoor.com``; ``notglassdoor.com`` does not). A state with no domain-bearing
    cookies has unknown coverage, so it is allowed.
    """
    board = board_domain.lower().lstrip(".")
    current = (now or datetime.now(UTC)).timestamp()
    saw_domain = False
    for cookie in storage_state.get("cookies") or []:
        if not isinstance(cookie, dict):
            continue
        raw = cookie.get("domain")
        if not isinstance(raw, str) or not raw.strip("."):
            continue
        saw_domain = True
        domain = raw.lower().lstrip(".")
        if not (domain == board or board.endswith("." + domain) or domain.endswith("." + board)):
            continue
        expires = cookie.get("expires")
        # Session cookie (matches services.platform_session._cookie_expiry): a missing,
        # non-numeric or <= 0 expiry never expires.
        if isinstance(expires, bool) or not isinstance(expires, int | float):
            return True
        if expires <= 0 or expires > current:
            return True
    return not saw_domain
