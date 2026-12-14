"""Browser egress block list (adoption plan 2.5 row 3.13).

``Network.setBlockedURLs`` is installed on EVERY attached target (pages, OOPIF iframes, workers)
and covers sub-resources. It does NOT cover document requests (navigations, iframes, classic form
posts): those are covered by the engine's ``Fetch`` interception (``cdp.py``), which uses the very
same patterns and the host normalisation in :func:`is_blocked_host`. A TEST-BED run adds a strict
browser-wide allowlist on top (:func:`egress_allowed`, every resource type, owner decision D2).
Without the denylist a page could
make the browser call the ECS credentials endpoint (169.254.170.2, link-local so the security
group never sees it), the instance metadata service, or RFC1918 / loopback services.

The offline test bed is reached through Chromium's ``--host-resolver-rules`` by *hostname*
(``*.test`` -> 127.0.0.1), never by IP literal, so none of these patterns match a bed URL: the bed
needs no exemption and its own loopback origin stays reachable. ``test_bed`` is kept as a
parameter (and ``_TEST_BED_EXEMPT`` as the single place to exempt a pattern) so a future bed on
``*.localhost`` names does not need another code path. Link-local / metadata stay blocked in
every mode.

Chrome's pattern syntax: ``*`` matches any run of characters.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Sequence
from urllib.parse import urlsplit

# Link-local + cloud metadata: ALWAYS blocked (also in the test bed).
_ALWAYS_BLOCKED = (
    "*://169.254.*",  # IMDS, ECS task credentials (169.254.170.2), link-local
    "*://[fe80:*",  # IPv6 link-local
    "*://[::ffff:*",  # IPv4-mapped IPv6 (Chrome rewrites ::ffff:127.0.0.1 as ::ffff:7f00:1)
    "*://[64:ff9b:*",  # NAT64 well-known prefix (embeds any IPv4 incl. 169.254.170.2)
    "*://[fc*",  # unique-local fc00::/7
    "*://[fd*",
    "*://[fd00:ec2::*",  # AWS IMDS over IPv6
    "*://100.100.100.200*",  # Alibaba metadata
    "*://metadata.google.internal*",
    "*://metadata.azure.com*",
    "*://*.internal/*",
    "*://*.internal:*",
    "*://*.internal./*",  # a trailing dot is the same host
    "*://*.internal.:*",
    "*://metadata.google.internal./*",
)

_PRIVATE = (
    "*://127.*",
    "*://0.0.0.0*",
    "*://[::1]*",
    "*://[::]*",
    "*://localhost/*",
    "*://localhost:*",
    "*://*.localhost/*",
    "*://*.localhost:*",
    "*://10.*",
    "*://192.168.*",
    *(f"*://172.{n}.*" for n in range(16, 32)),
    "*://*.local/*",
    "*://*.local:*",
    "*://localhost./*",
    "*://localhost.:*",
    "*://*.localhost./*",
    "*://*.localhost.:*",
    "*://*.local./*",
    "*://*.local.:*",
)

# The bed lives on ``*.test`` names; ``*.local`` / ``*.localhost`` could never be a bed host
# today, so test mode keeps every pattern (kept as a parameter so the list stays one source).
_TEST_BED_EXEMPT: frozenset[str] = frozenset()


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def egress_block_patterns(*, test_bed: bool = False) -> list[str]:
    """Patterns for ``Network.setBlockedURLs`` (deterministic order, no duplicates)."""
    private = [p for p in _PRIVATE if not (test_bed and p in _TEST_BED_EXEMPT)]
    return list(dict.fromkeys([*_ALWAYS_BLOCKED, *private]))


def host_of(url: str) -> str:
    """Lower-case hostname of ``url`` ('' when it has none, e.g. ``about:blank``)."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


_LEGACY_IPV4 = re.compile(r"^[0-9][0-9a-fx.]*$", re.I)


def _normalise_ip(h: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse ``h`` as an IP, unmapping ``::ffff:a.b.c.d`` / NAT64 and legacy ``127.1`` forms."""
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        if not _LEGACY_IPV4.match(h):
            return None
        try:
            ip = ipaddress.IPv4Address(socket.inet_aton(h))
        except (OSError, ValueError):
            return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if ip.sixtofour is not None:
            return ip.sixtofour
    return ip


def is_blocked_host(host: str, *, test_bed: bool = False) -> bool:
    """Pure-Python mirror of the pattern list (used by tests, the Fetch layer and as a second line
    of defence). Normalises a trailing dot and IPv4-in-IPv6 spellings."""
    h = host.strip().strip("[]").lower().rstrip(".")
    if not h:
        return False
    if test_bed and h.endswith(".test"):
        return False
    if h == "localhost" or h.endswith((".localhost", ".local", ".internal")):
        return True
    if h in ("metadata.azure.com", "100.100.100.200"):
        return True
    ip = _normalise_ip(h)
    if ip is None:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_reserved
        or ip.is_multicast
        or ip == ipaddress.ip_address("100.100.100.200")
    )


# Schemes whose "request" is no network egress at all (an error page, an inline resource).
_NO_EGRESS_SCHEMES = frozenset({"data", "blob", "about", "chrome-error"})


def egress_allowed(url: str, allowed_domains: Sequence[str], *, test_bed: bool = False) -> bool:
    """Browser-wide egress ALLOWLIST (owner decision D2): True when a request of ANY resource type
    may leave the browser, i.e. its host is covered by ``allowed_domains`` and is not a private /
    metadata host.

    Only the offline test bed enforces this (``EngineCdp`` gates on ``test_bed``): a production
    run keeps the denylist until the owner approves a per-ATS infrastructure list (CDNs, fonts,
    CAPTCHA widgets, presigned uploads would all be cut by a strict list). The matching is
    browser-use's own ``DomainRules`` (the very rules its main-frame Guard applies), imported
    lazily; the private / metadata denylist stays FIRST so no pattern can ever re-open it."""
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        return False
    if scheme in _NO_EGRESS_SCHEMES:
        return True
    host = host_of(url)
    if not host or is_blocked_host(host, test_bed=test_bed):
        return False
    from browser_use.domains import DomainRules  # lazy: the engine's only heavy import here

    return DomainRules.of(tuple(allowed_domains), None, False).blocked(url) is None
