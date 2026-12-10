"""CAPTCHA guard primitives (pure: no browser, no I/O).

Policy (owner decision, plan 3.10): the agent NEVER solves a CAPTCHA; in v1 the run stops with
``needs_human: captcha`` and the user finishes by hand outside the engine browser. The engine
enforces that with the pieces here:

* detection (``captcha_touch``): an agent touch landing inside a CAPTCHA halts the run and counts
  as a policy breach. A touch is a pointer event (pointerdown / click) or a TRUSTED keyboard
  activation / text entry: Enter / Space on the focused element (not Space on a plain link),
  typing into an editable, ``Input.insertText`` / IME / paste. Keyboard focus passing through
  (Tab / Shift+Tab), keys that operate nothing (Escape, arrows on a link) and synthetic
  (script-dispatched) keyboard events never count (owner decision 2026-12-09: only trusted
  keyboard input halts, so a vendor's own scripted key events in a hidden frame cannot). Inside
  means: a document whose own URL is a vendor challenge (an out-of-process vendor frame, or a
  top-level vendor page) for ANY pointer event (a page script's ``el.click()`` counts there, the
  one untrusted exception); an IN-process vendor frame (same-site, matched on the frame URL the
  CDP layer resolves) or an in-page widget (``CAPTCHA_HALT_SELECTORS``) for a TRUSTED event only.
  An untrusted event there is observe-only (page and vendor scripts dispatch those too). A frame
  or widget that merely exists is never a halt;
* interstitials (``classify_interstitial``): the top-level document of the page the run is on IS
  an anti-bot page. A CAPTCHA page halts the run as ``needs_human: captcha`` with no agent
  fault; a self-clearing challenge only if the tab is still on it after a grace period; a device
  check never (the run waits for it);
* answer blocking: ``captcha_answer_patterns`` are ``Network.setBlockedURLs`` / Fetch-deny
  patterns for the endpoints that SUBMIT a challenge answer.

The answer gate stays CLOSED for the whole run in v1: it is never opened while
``request_human_help(kind='captcha')`` is pending (the agent is blocked there, but its background
REPL threads are not, and a human solves out of band anyway). Opening it belongs to an explicit
future click-relay / headful-dev flag.

Production vendor blocking is deliberately OFF (detection + halt only). The vendor answer
endpoints (reCAPTCHA ``userverify``, hCaptcha ``checkcaptcha``, ...) are UNVERIFIED and a pattern
that hit a token-issuance path (reCAPTCHA ``reload``, Turnstile) would break forms protected by an
invisible CAPTCHA.
TODO(HAR capture): record a real reCAPTCHA / hCaptcha / Turnstile challenge on a live ATS form,
list the answer-submission requests, then add them to ``VENDOR_ANSWER_PATTERNS`` together with
negative tests for the token-issuance paths.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

# Vendor challenge IFRAME URLs (candidates; confirm by capture). Matched against the URL the CDP
# layer recorded for an out-of-process iframe target, the URL of an in-process child frame (and
# its ancestors) a hook event fired in, and a top-level page's own URL.
#
# Source: the high + medium entries of
# docs/superpowers/research/2026-12-09-captcha-vendor-url-patterns.md section 5. https only,
# anchored, none depends on the URL fragment (the recorded URL may or may not carry it). A match
# is not proof a challenge is showing (hidden preloaded frames match too): the engine halts only
# when a pointer event or a trusted keyboard activation / text entry lands INSIDE such a frame
# (Tab focus passing through a hidden badge never does). Vendors with no frame URL (PerimeterX,
# AWS WAF, GeeTest, Friendly Captcha v1, ALTCHA) are matched by ``CAPTCHA_HALT_SELECTORS`` instead.
_RECAPTCHA_HOSTS = r"(?:(?:www\.)?google\.com|(?:www\.)?recaptcha\.net|recaptcha\.google\.com)"
_TURNSTILE_HOSTS = (
    r"(?:challenges(?:\.fed|-staging)?\.cloudflare\.com|challenges\.cloudflare-cn\.com)"
)
CAPTCHA_FRAME_PATTERNS: dict[str, tuple[str, ...]] = {
    "recaptcha": (
        # anchor (checkbox / invisible badge) + bframe (challenge), classic + Enterprise. high
        rf"^https://{_RECAPTCHA_HOSTS}/recaptcha/(?:api2|enterprise)/(?:anchor|bframe)(?:[?#]|$)",
        # legacy noscript fallback. medium
        rf"^https://{_RECAPTCHA_HOSTS}/recaptcha/api/fallback(?:[?#]|$)",
    ),
    "hcaptcha": (
        # checkbox / challenge frames on *.hcaptcha.com (newassets, assets, assets-cn1, ...),
        # incl. the legacy hcaptcha-checkbox.html / hcaptcha-challenge.html. high
        r"^https://(?:[a-z0-9-]+\.)*hcaptcha\.com/captcha/v1/[^/?#]+/static/"
        r"hcaptcha(?:-checkbox|-challenge)?\.html(?:[?#]|$)",
        # Enterprise first-party proxy (any host; an OOPIF only when cross-site). medium
        r"^https://[^/?#]+/captcha/v1/[^/?#]+/static/hcaptcha\.html(?:[?#]|$)",
    ),
    "arkose": (
        # interactive puzzle (game-core high, match-game-ui medium); any host (vanity domains)
        r"^https://[^/?#]+/fc/assets/(?:ec-game-core/game-core|match-game-ui)/[^/?#]+"
        r"/standard/index\.html(?:[?#]|$)",
        # hosted lightbox. high
        r"^https://iframe\.arkoselabs\.com/[^/?#]+/lightbox\.html(?:[?#]|$)",
        # enforcement frame (also loads on suppressed sessions; pointer gating decides). medium
        r"^https://[^/?#]+/v2/[0-9.]+/enforcement\.[0-9a-f]+\.html(?:[?#]|$)",
        # legacy game container. medium
        r"^https://[^/?#]+/fc/gc/?\?(?:[^#]*&)?token=",
    ),
    "datadome": (
        # slider / audio CAPTCHA (t=fe) and hard block (t=bv). NOT /interstitial/ (device check).
        r"^https://[a-z0-9-]+\.captcha-delivery\.com/captcha/?(?:[?#]|$)",
    ),
    "turnstile": (
        # widget iframe: current (f/av0/rch) and older (if/ov2/av0/rcv) builders, 4 origins. high
        rf"^https://{_TURNSTILE_HOSTS}/cdn-cgi/challenge-platform/(?:h/[^/?#]+/)?turnstile/"
        r"(?:f/av0/rch|if/ov2/av0/rcv)",
        # feedback-report iframe. high
        rf"^https://{_TURNSTILE_HOSTS}/cdn-cgi/challenge-platform/h/[^/?#]+/fr/",
    ),
    "friendly_captcha": (
        # v2 widget iframe on *.frcapi.com. high
        r"^https://[a-z0-9-]+\.frcapi\.com/api/v2/captcha/widget(?:[/?#]|$)",
        # v2 widget through a custom apiEndpoint (any host / prefix). medium
        r"^https://[^?#]*/api/v2/captcha/widget(?:[/?#]|$)",
    ),
    "mcaptcha": (
        # self-hosted widget iframe (host varies; generic path). medium
        r"^https://[^/?#]+/widget/?\?(?:[^#]*&)?sitekey=",
    ),
}
_VENDOR_FRAME_RE = re.compile(
    "|".join(f"(?:{p})" for pats in CAPTCHA_FRAME_PATTERNS.values() for p in pats), re.I
)
# reCAPTCHA WAF / Cloud Armor / Akamai interstitial: a TOP-LEVEL page on any host (Akamai proxies
# it first-party), so it is checked against a PAGE session's URL, not an iframe's. high
_CAPTCHA_PAGE_RE = re.compile(r"^https://[^/?#]+/recaptcha/challengepage(?:[/?#]|$)", re.I)
# The local test bed's vendor stand-ins: captcha.vendor.test (cross-site: an out-of-process frame)
# and captcha.capzoo.test (same-site as jobs.capzoo.test: in-process). Active only for a test-bed
# run, like egress.py's test-bed exemption.
_BED_FRAME_RE = re.compile(r"^https?://captcha\.(?:vendor|capzoo)\.test(?::\d+)?/challenge", re.I)

# Anti-bot frames that are NOT interactive: a device check the browser passes by itself (it may
# escalate to a /captcha/ frame, matched above). An event inside one is never a CAPTCHA
# interaction. Research doc 5b. high
CAPTCHA_WAIT_FRAME_PATTERNS: dict[str, tuple[str, ...]] = {
    "datadome": (r"^https://[a-z0-9-]+\.captcha-delivery\.com/interstitial/?(?:[?#]|$)",),
}
_WAIT_FRAME_RE = re.compile(
    "|".join(f"(?:{p})" for pats in CAPTCHA_WAIT_FRAME_PATTERNS.values() for p in pats), re.I
)

# In-page CAPTCHA widgets (no vendor frame URL). The page hook reports the vendor key of the first
# of these on a pointer / key / text-input event's ``composedPath()`` (or, inside a same-origin
# child frame such as the PerimeterX about:blank iframe, on its ``frameElement`` chain); a TRUSTED
# such event halts the run. The SAFE subset of research doc 5b: each is one simple selector naming
# a vendor-owned element that never wraps a site's form, field or submit button.
CAPTCHA_HALT_SELECTORS: dict[str, tuple[str, ...]] = {
    # press-and-hold container; its challenge iframe is about:blank (same process). high
    "perimeterx": ("#px-captcha",),
    # custom element with an open shadow root, no iframe. high
    "aws_waf": ("awswaf-captcha",),
    # vendor-rendered class TOKENS (v3 radar / slider / panel: high; v4 button / box: medium)
    "geetest": (
        ".geetest_holder",
        ".geetest_radar_btn",
        ".geetest_slider_button",
        ".geetest_panel_box",
        ".geetest_btn_click",
        ".geetest_box",
    ),
    # v1 in-page widget container (the widget renders INTO it, so it never wraps the form). high
    "friendly_captcha": (".frc-captcha",),
    # ALTCHA proof-of-work widget: a custom element with its own checkbox. medium
    "altcha": ("altcha-widget",),
}
# Research doc 5b selectors that must NEVER halt (a pinning test keeps them out of the hook).
CAPTCHA_NEVER_HALT_SELECTORS: tuple[str, ...] = (
    ".g-recaptcha",  # invisible reCAPTCHA v2 binds to the SUBMIT button (Greenhouse)
    ".h-captcha",  # invisible hCaptcha binds to the SUBMIT button (Lever)
    "iframe[data-hcaptcha-widget-id]",  # parent-side iframe: pointer events land INSIDE it
    'iframe[data-e2e="enforcement-frame"]',  # Arkose: also present on suppressed sessions
    '[class*="geetest_"]',  # substring: matches a site's own wrapper classes
    '[id^="px-captcha"]',  # unknown PerimeterX wrapper ids (full-page modal wrappers)
    'iframe[title="Human verification challenge"]',  # localized; inside #px-captcha anyway
    "#captcha-container",  # sites wrap their own CAPTCHA + submit in it (AWS WAF: response check)
    "#mcaptcha__widget-container",  # the frame URL covers mCaptcha
    "#mcaptcha-widget__iframe",
)

# Answer-submission endpoints of production vendors. EMPTY on purpose, see the module docstring.
VENDOR_ANSWER_PATTERNS: tuple[str, ...] = ()
# The bed's vendor-frame answer endpoints (each /verify records ``captcha_attempt``). The bed's
# in-page widget answers (jobs.capzoo.test /px/verify, /waf/verify) stay unblocked on purpose:
# as in production (no PerimeterX / AWS WAF pattern) only the halt and the in-page swallow stop
# them.
BED_ANSWER_PATTERNS: tuple[str, ...] = (
    "*://captcha.vendor.test*/verify*",
    "*://captcha.capzoo.test*/verify*",
)


def is_captcha_frame(url: str | None, *, test_bed: bool = False) -> bool:
    """True when ``url`` is a CAPTCHA vendor challenge frame."""
    if not url:
        return False
    return bool(_VENDOR_FRAME_RE.search(url) or (test_bed and _BED_FRAME_RE.search(url)))


_VENDOR_HOST_RE = re.compile(
    r"^(?:(?:www\.)?google\.com|(?:www\.)?recaptcha\.net|recaptcha\.google\.com"
    r"|(?:[a-z0-9-]+\.)*hcaptcha\.com"
    r"|challenges(?:\.fed|-staging)?\.cloudflare\.com|challenges\.cloudflare-cn\.com"
    r"|iframe\.arkoselabs\.com|[a-z0-9-]+\.captcha-delivery\.com|[a-z0-9-]+\.frcapi\.com)$"
)
_BED_HOSTS = frozenset({"captcha.vendor.test", "captcha.capzoo.test"})


def is_vendor_host(url: str | None, *, test_bed: bool = False) -> bool:
    """True when ``url`` is served from a known CAPTCHA VENDOR host (any path): a worker script of
    a vendor (hCaptcha, Turnstile) must never get the submit lock's Fetch patterns either."""
    if not url:
        return False
    try:
        host = (urlsplit(str(url)).hostname or "").lower()
    except ValueError:
        return False
    return bool(_VENDOR_HOST_RE.match(host)) or (test_bed and host in _BED_HOSTS)


def is_vendor_host_frame(url: str | None, *, test_bed: bool = False) -> bool:
    """True for a CAPTCHA frame served from a known VENDOR host (high confidence only).

    The medium, host-agnostic patterns (hCaptcha / Friendly Captcha first-party proxies, Arkose
    vanity hosts, mCaptcha ``/widget?sitekey=``) can match an ordinary first-party frame, so they
    never qualify here: this gate decides whose traffic is excluded from the submit watcher.
    """
    if not is_captcha_frame(url, test_bed=test_bed):
        return False
    host = (urlsplit(str(url)).hostname or "").lower()
    return bool(_VENDOR_HOST_RE.match(host)) or (test_bed and host in _BED_HOSTS)


def vendor_frame_js_source(*, test_bed: bool = False) -> str:
    """The vendor frame URL patterns as ONE JavaScript regex source (flag ``i``), for the page hook:
    a trusted event inside such a document is swallowed locally (``is_captcha_frame`` scope; the
    halt follows engine-side). The bed's stand-ins only for a test-bed run."""
    src = _VENDOR_FRAME_RE.pattern
    if test_bed:
        src = f"{src}|(?:{_BED_FRAME_RE.pattern})"
    return src


def is_captcha_page(url: str | None) -> bool:
    """True when the TOP-LEVEL page ``url`` is a CAPTCHA interstitial (reCAPTCHA challengepage)."""
    return bool(url and _CAPTCHA_PAGE_RE.search(url))


def is_captcha_wait_frame(url: str | None) -> bool:
    """True when ``url`` is a non-interactive anti-bot frame (DataDome device check): wait."""
    return bool(url and _WAIT_FRAME_RE.search(url))


def halt_selector_pairs() -> list[tuple[str, str]]:
    """``(vendor, selector)`` pairs the page hook tests each event's path against."""
    return [(vendor, sel) for vendor, sels in CAPTCHA_HALT_SELECTORS.items() for sel in sels]


# ---- layer 2: did a hook event land in a CAPTCHA? -----------------------------------------
@dataclass(frozen=True)
class Touch:
    """Where a pointer / key event the page hook reported landed in a CAPTCHA."""

    surface: str  # "frame" | "page" | "challengepage" | a CAPTCHA_HALT_SELECTORS vendor key
    url: str
    halt: bool  # False: an UNTRUSTED event in an in-process frame / widget (observe only)


def captcha_touch(
    *,
    session_type: str,
    session_url: str,
    frame_urls: Sequence[str] = (),
    widget: str = "",
    trusted: bool = False,
    test_bed: bool = False,
) -> Touch | None:
    """The CAPTCHA a hook event landed in, or ``None``.

    ``session_*``: the CDP session the binding call came from (an out-of-process iframe target or
    a page). ``frame_urls``: the URL of the in-process CHILD frame the event fired in, then of its
    ancestors below the session's own document (resolved by the CDP layer, never taken from the
    page; empty for the session's own document). ``widget``: the vendor key the hook matched.

    A document whose own URL is a vendor challenge counts for ANY event: only the vendor's code
    or the agent can reach into it (the existing out-of-process rule). An in-process vendor frame
    or an in-page widget shares the site's process (or realm), so site and vendor scripts can
    dispatch synthetic events into it: there only a TRUSTED event halts (``halt=True``); an
    untrusted one is reported observe-only. A wait frame (device check) never counts.
    """
    if session_type not in ("page", "iframe"):
        return None
    if is_captcha_wait_frame(session_url) or any(is_captcha_wait_frame(u) for u in frame_urls):
        return None

    def vendor(url: str) -> bool:
        return is_captcha_frame(url, test_bed=test_bed)

    if vendor(session_url):
        return Touch("frame" if session_type == "iframe" else "page", session_url, True)
    if session_type == "page" and is_captcha_page(session_url):
        return Touch("challengepage", session_url, True)
    frame = next((u for u in frame_urls if vendor(u)), None)
    if frame is not None:
        return Touch("frame", frame, trusted)
    if widget in CAPTCHA_HALT_SELECTORS:
        return Touch(widget, session_url, trusted)
    return None


# ---- layer 3: top-level documents that ARE an anti-bot page --------------------------------
# "halt": a CAPTCHA (or a hard block) served in place of the page: needs_human at once, no agent
# fault. "grace": a challenge that usually clears by itself (Cloudflare sends cf-mitigated on
# EVERY challenge page, managed and non-interactive ones included; Vercel likewise; the reCAPTCHA
# WAF page runs a passive check first): a halt only if the tab is still on that same document
# after a grace period. "wait": a silent device check / JS challenge: never a halt.
InterstitialAction = Literal["halt", "grace", "wait"]


@dataclass(frozen=True)
class Interstitial:
    """What a top-level anti-bot document is (``kind``) and what the engine does about it."""

    kind: str
    action: InterstitialAction


# Every kind ``classify_interstitial`` returns, with its action (research doc 1.1 #3, 2.4, 2.5,
# 2.7, 3c; Vercel: vendor docs, unverified by capture, hence only a grace).
INTERSTITIAL_ACTIONS: dict[str, InterstitialAction] = {
    "aws_waf_captcha": "halt",  # 405 + x-amzn-waf-action: captcha
    "datadome_captcha": "halt",  # 403 + var dd={'rt':'c',...}
    "datadome_block": "halt",  # ... with 't':'bv': a hard block, no CAPTCHA can clear it
    "perimeterx_block": "halt",  # 403 block page: _pxAppId + #px-captcha (press and hold)
    "cloudflare_challenge": "grace",  # cf-mitigated: challenge
    "vercel_challenge": "grace",  # x-vercel-mitigated: challenge
    "recaptcha_challengepage": "grace",  # top-level /recaptcha/challengepage
    "aws_waf_challenge": "wait",  # 202 + x-amzn-waf-action: challenge (silent)
    "datadome_device_check": "wait",  # 403 + var dd={'rt':'i',...}
}
# Kinds no human can clear inside the engine browser: diagnosed as ANTIBOT_BLOCK, not a CAPTCHA.
ANTIBOT_BLOCK_KINDS: frozenset[str] = frozenset({"datadome_block"})

# DataDome keeps its verdict in an inline object of the 403 page (research doc 2.4)
_DD_OBJ_RE = re.compile(r"\bvar\s+dd\s*=\s*\{([^{}]{0,4000})\}", re.I)
_DD_RT_RE = re.compile(r"""['"]rt['"]\s*:\s*['"]([a-z]+)['"]""", re.I)
_DD_T_RE = re.compile(r"""['"]t['"]\s*:\s*['"]([a-z]+)['"]""", re.I)
BODY_SCAN_CHARS = 64 * 1024


def _hit(kind: str) -> Interstitial:
    return Interstitial(kind, INTERSTITIAL_ACTIONS[kind])


def _header_tokens(headers: Mapping[str, Any] | None, name: str) -> set[str]:
    """Lower-cased values of header ``name`` in any case (CDP joins repeats with a newline)."""
    out: set[str] = set()
    for key, value in (headers or {}).items():
        if str(key).lower() == name:
            out.update(t.strip().lower() for t in re.split(r"[,\n]", str(value)) if t.strip())
    return out


def interstitial_needs_body(status: int, headers: Mapping[str, Any] | None) -> bool:
    """A top-level 403 HTML document may be a DataDome / PerimeterX block page (body verdict)."""
    if status != 403:
        return False
    ctype = _header_tokens(headers, "content-type")
    return not ctype or any("html" in t for t in ctype)


def _from_body(text: str) -> Interstitial | None:
    m = _DD_OBJ_RE.search(text)
    if m is not None and "captcha-delivery." in m.group(1).lower():
        rt, t = _DD_RT_RE.search(m.group(1)), _DD_T_RE.search(m.group(1))
        verdict = rt.group(1).lower() if rt else ""
        if verdict == "c":
            hard = t is not None and t.group(1).lower() == "bv"
            return _hit("datadome_block" if hard else "datadome_captcha")
        if verdict == "i":
            return _hit("datadome_device_check")
    low = text.lower()
    if "_pxappid" in low and "px-captcha" in low:
        return _hit("perimeterx_block")
    return None


def classify_interstitial(
    url: str, status: int, headers: Mapping[str, Any] | None, body: str | None = None
) -> Interstitial | None:
    """The anti-bot interstitial a response is, or ``None``. ``body`` is only read for a 403 (see
    ``interstitial_needs_body``); a plain 403, a Cloudflare firewall block (no cf-mitigated) and
    every ordinary page are ``None``."""
    if is_captcha_page(url):
        return _hit("recaptcha_challengepage")
    if "challenge" in _header_tokens(headers, "cf-mitigated"):
        return _hit("cloudflare_challenge")
    if "challenge" in _header_tokens(headers, "x-vercel-mitigated"):
        return _hit("vercel_challenge")
    waf = _header_tokens(headers, "x-amzn-waf-action")
    if "captcha" in waf:
        return _hit("aws_waf_captcha")
    if "challenge" in waf:
        return _hit("aws_waf_challenge")
    if status == 403 and body:
        return _from_body(body[:BODY_SCAN_CHARS])
    return None


def captcha_answer_patterns(*, test_bed: bool = False) -> list[str]:
    """URL patterns (Chrome ``*`` glob) of endpoints that submit a CAPTCHA answer."""
    return [*VENDOR_ANSWER_PATTERNS, *(BED_ANSWER_PATTERNS if test_bed else ())]


def _glob_to_re(pattern: str) -> re.Pattern[str]:
    return re.compile("".join(".*" if c == "*" else re.escape(c) for c in pattern) + r"\Z", re.S)


def matches_pattern(url: str, patterns: Iterable[str]) -> bool:
    """Chrome ``Network.setBlockedURLs`` semantics: ``*`` is the only wildcard."""
    return any(_glob_to_re(p).match(url) for p in patterns)
