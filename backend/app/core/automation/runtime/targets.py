"""Apply-target resolution: which site the browser applies on, and what it needs.

A job's *source* (``job.platform``, e.g. ``"exa"``) says where it was discovered, not where
the application form lives. The apply target is derived from the job URL's host:

- a LinkedIn / Indeed / Glassdoor host is a board apply and needs the user's saved
  assisted-login session for that board. Regional domains count (``www.glassdoor.co.uk``,
  ``glassdoor.com.au``): the board label followed by a short public suffix, at a label
  boundary, so a lookalike such as ``glassdoor.example.com`` or ``notlinkedin.com`` is not a
  board;
- anything else (Greenhouse, Workday, Lever, a company careers page, ...) is a
  ``career_site`` apply that needs no saved session.

``allowed_domains`` scopes the browser (browser-use ``BrowserProfile.allowed_domains``) to the
job host plus the common hosted-ATS domains, since a board or careers page often hands off to
an ATS ("Apply on company site"). A board apply also allows the matched registrable board
domain (``*.glassdoor.co.uk`` for ``www.glassdoor.co.uk``), never a different regional one.

Patterns are domain-only ``*.<d>``. browser-use 0.11.5's navigation guard
(``SecurityWatchdog._is_url_match``) matches that form against the *parsed hostname*: ``<d>``
itself or any ``.<d>`` subdomain, over http or https only. Never emit a scheme-qualified pattern
such as ``https://<d>``: without a glob the guard treats it as a raw ``url.startswith(pattern)``
prefix, which admits ``https://<d>.evil.io`` and ``https://<d>@evil.io`` (userinfo; the real host
is evil.io) and blocks an ``http://`` job URL outright.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from app.models.job import Job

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

# Hosted applicant-tracking systems a job page commonly redirects to.
ATS_DOMAINS: tuple[str, ...] = (
    "greenhouse.io",
    "lever.co",
    "myworkdayjobs.com",
    "workday.com",
    "ashbyhq.com",
    "smartrecruiters.com",
    "icims.com",
    "jobvite.com",
    "bamboohr.com",
    "workable.com",
)


@dataclass(frozen=True)
class ApplyTarget:
    """Where an application is submitted and what the browser needs to get there."""

    platform: str
    allowed_domains: list[str]
    requires_session: bool
    board_domain: str | None = None


def _domain_pattern(domain: str) -> str:
    """Hostname-matched browser-use pattern for ``domain`` and its subdomains (http/https)."""
    return f"*.{domain}"


def _board_for_host(host: str) -> tuple[str, str] | None:
    """``(platform, registrable domain)`` of the board owning ``host``, if it is one."""
    match = _BOARD_HOST.search(host)
    if match is None:
        return None
    return match.group("board"), match.group("domain")


def resolve_apply_target(job: Job) -> ApplyTarget:
    """Resolve the apply target for ``job`` from its URL host.

    A job whose URL has no host (malformed/empty) falls back to ``job.platform`` so a board
    job still demands its session; ``run_apply`` rejects such jobs before any browser starts.
    """
    host = (urlparse(job.url or "").hostname or "").lower()
    platform: str | None = None
    board_domain: str | None = None
    if host:
        board = _board_for_host(host)
        if board is not None:
            platform, board_domain = board
    elif job.platform in BOARD_DOMAINS:
        platform, board_domain = job.platform, BOARD_DOMAINS[job.platform]

    domains: list[str] = []
    if host:
        domains.append(host)
    if board_domain is not None:
        domains.append(board_domain)
    domains.extend(ATS_DOMAINS)

    allowed: list[str] = []
    for domain in domains:
        pattern = _domain_pattern(domain)
        if pattern not in allowed:
            allowed.append(pattern)

    return ApplyTarget(
        platform=platform or CAREER_SITE,
        allowed_domains=allowed,
        requires_session=platform is not None,
        board_domain=board_domain,
    )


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
