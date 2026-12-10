"""Submission evidence: did the application really go out? (plan 3.9, adoption 2.5 row 3.9).

Three parts, all pure (no browser, no I/O) so they are table-testable:

* :class:`ConfirmationDetector` reads the final URL and the visible text of every frame.
* :class:`SubmissionWatcher` is fed ``Network.requestWillBeSent`` events from every target and is
  deliberately conservative: a false "attempted" only downgrades an outcome to *unconfirmed*
  (never auto-retried), a false "not attempted" could cause a duplicate application.
* :func:`decide_outcome` is the decision matrix mapping run status + agent claim + judge + detector
  + watcher + human-interaction state to ``ApplyOutcome.outcome``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from app.core.automation.posting_state import says_closed
from app.core.automation.runtime.contract import Outcome

MAX_TEXT_CHARS = 60_000

# --------------------------------------------------------------------------------------------
# Confirmation detector
# --------------------------------------------------------------------------------------------

_URL_SIGNAL = re.compile(r"confirm|thank|submitted|applied|success|complete", re.I)
_TEXT_SIGNALS = (
    re.compile(r"thank\s*you\s+for\s+(?:applying|your\s+application|submitting)", re.I),
    re.compile(
        r"application\s+(?:has\s+been\s+|was\s+|is\s+)?(?:successfully\s+)?"
        r"(?:submitted|received|sent)",
        re.I,
    ),
    re.compile(r"we(?:'ve|\u2019ve|\s+have)\s+received\s+your\s+application", re.I),
    re.compile(
        r"your\s+application\s+(?:for\b.{0,80}?\s+)?has\s+been\s+(?:submitted|received)", re.I
    ),
    re.compile(r"successfully\s+(?:applied|submitted)", re.I),
)
_ID_PATTERN = re.compile(
    # NOT "job id" / "request id": a posting's requisition id ("Job ID: R-12345") is on most pages
    r"(?:confirmation|reference|application|tracking)\s*"
    r"(?:id|number|no\.?|#|code)\s*[:#\-]?\s*(?:is\s*)?([A-Za-z0-9][A-Za-z0-9_-]{3,39})\b",
    re.I,
)
# Signs AGAINST success: validation errors, or a visible final-submit button on the page.
_NEGATIVE_TEXT = (
    re.compile(r"this\s+field\s+is\s+required", re.I),
    re.compile(r"please\s+(?:correct|fix)\s+(?:the|these|all)", re.I),
    re.compile(r"there\s+(?:was|were)\s+(?:an?\s+)?errors?", re.I),
    re.compile(r"fix\s+the\s+(?:following\s+)?errors?", re.I),
    re.compile(r"submission\s+failed", re.I),
    re.compile(r"required\s+fields?\s+(?:is|are)\s+missing", re.I),
)
_SUBMIT_BUTTON_LINE = re.compile(
    r"^\s*(?:submit(?:\s+(?:your\s+)?application)?|apply(?:\s+now)?|send\s+application)\s*$",
    re.I | re.M,
)


def _plausible_id(token: str) -> bool:
    return any(c.isdigit() for c in token) or token.isupper()


@dataclass(frozen=True)
class Detection:
    confirmed: bool
    confirmation_id: str | None = None
    confirmation_text: str | None = None
    signals: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "confirmed": self.confirmed,
            "confirmation_id": self.confirmation_id,
            "confirmation_text": self.confirmation_text,
            **dict(self.signals),
        }


class ConfirmationDetector:
    """``ConfirmationDetector(url, frames_text).detect()``: URL + frame text -> ``Detection``."""

    def __init__(self, url: str | None, frames_text: Sequence[str]) -> None:
        self.url = url or ""
        self.text = "\n".join(t for t in frames_text if t)[:MAX_TEXT_CHARS]

    def detect(self) -> Detection:
        try:
            parts = urlsplit(self.url)
            url_part = f"{parts.path} {parts.query}"
        except ValueError:
            url_part = ""
        url_signal = bool(_URL_SIGNAL.search(url_part))
        text_hit = next((m for p in _TEXT_SIGNALS if (m := p.search(self.text))), None)
        confirmation_id = None
        for m in _ID_PATTERN.finditer(self.text):
            if _plausible_id(m.group(1)):
                confirmation_id = m.group(1)
                break
        negatives = [p.pattern for p in _NEGATIVE_TEXT if p.search(self.text)]
        submit_visible = bool(_SUBMIT_BUTTON_LINE.search(self.text))
        confirmed = (
            not negatives
            and not submit_visible
            and (text_hit is not None or (url_signal and confirmation_id is not None))
        )
        excerpt = None
        if text_hit is not None:
            start = max(0, text_hit.start() - 40)
            excerpt = " ".join(self.text[start : text_hit.end() + 160].split())[:300]
        return Detection(
            confirmed=confirmed,
            confirmation_id=confirmation_id if confirmed else None,
            confirmation_text=excerpt if confirmed else None,
            signals={
                "url_signal": url_signal,
                "text_signal": text_hit is not None,
                "id_found": confirmation_id is not None,
                "negative_signals": len(negatives),
                "submit_button_visible": submit_visible,
                "posting_closed": says_closed(self.text),
            },
        )


# Field-level validation wording only (round 2 #14). "There was an error" / "submission failed" /
# "please try again" are SERVER-failure wording: the application may exist, so they never release.
_FIELD_ERROR_TEXT = (
    re.compile(r"this\s+field\s+is\s+required", re.I),
    re.compile(r"required\s+fields?\s+(?:is|are)\s+missing", re.I),
    re.compile(r"please\s+(?:correct|fix)\s+(?:the|these|all)", re.I),
    re.compile(r"fix\s+the\s+(?:following\s+)?errors?", re.I),
)
_SERVER_FAILURE_TEXT = (
    re.compile(r"there\s+(?:was|were)\s+(?:an?\s+)?errors?", re.I),
    re.compile(r"submission\s+failed", re.I),
    re.compile(r"please\s+try\s+again", re.I),
    re.compile(r"something\s+went\s+wrong", re.I),
)


def shows_inline_field_errors(url: str | None, frames_text: Sequence[str]) -> bool:
    """True when the page is a form re-displayed with FIELD-level validation errors: field-error
    wording, the submit button still on the page, no server-failure wording and no confirmation
    signal of any kind. Used to release a 200 + inline-errors submit key on re-approval."""
    det = ConfirmationDetector(url, frames_text)
    detection = det.detect()
    sig = detection.signals
    if detection.confirmed or sig.get("text_signal") or sig.get("id_found"):
        return False
    if not sig.get("submit_button_visible"):
        return False
    if any(p.search(det.text) for p in _SERVER_FAILURE_TEXT):
        return False
    return any(p.search(det.text) for p in _FIELD_ERROR_TEXT)


# --------------------------------------------------------------------------------------------
# Submission watcher
# --------------------------------------------------------------------------------------------

# "Send code / PIN / link" is an OTP request, not an application ("Send application" still arms).
_SUBMIT_LABEL = re.compile(
    r"submit|apply|send(?!\s+(?:me\s+)?(?:a\s+)?(?:new\s+)?(?:code|pin|otp|link|verification))"
    r"|finish|complete\s+application",
    re.I,
)
# Owner D4: a form ``submit`` event arms the watcher UNLESS its submitter is a known non-final step.
# A DENYLIST, never an allowlist: an empty, unknown or non-English label ("Bewerben", "Envoyer",
# "Done", "Confirm") must keep arming, because a false "not attempted" can file a duplicate.
_NON_FINAL_LABEL = re.compile(
    r"^\W*(?:continue|next|back|previous|cancel|search|save|register|verify"
    r"|sign\s*(?:in|on|up)|log\s*(?:in|on)|create\s+(?:an?\s+)?account"
    r"|(?:re)?send\s+(?:me\s+)?(?:a\s+)?(?:new\s+)?(?:code|pin|otp|link|email|verification))\b",
    re.I,
)
# Sign-in / account / OTP endpoints, for XHR/Fetch BEFORE the approval gate only (a Document POST
# always counts). Deliberately narrow: bare ``sessions?`` and ``register`` can be a real apply flow.
_ACCOUNT_PATH = re.compile(
    r"/(?:(?:log-?in|log-?on|sign-?(?:in|on|up)|forgot-?password|reset-?password|mfa|2fa|otp)"
    r"(?:/[^/]*)?$"
    r"|accounts?/(?:create|signin|sign-in|login|register|verify|activate)\b"
    r"|(?:pin|code|otp)/(?:send|resend|verify|check|validate)\b"
    r"|(?:oauth2?|saml|sso|authgwy)/)",
    re.I,
)
# A press on one of these controls sends a file / list item, never the application: its requests
# are tracked but their repeats are not locked (a second upload through the same presigned URL).
_AUX_LABEL = re.compile(
    r"^\W*(?:upload|attach|browse|choose|select|replace|remove|delete|add|edit|drag)\b", re.I
)
_NON_SUBMIT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_XHR_TYPES = frozenset({"XHR", "Fetch"})
# Beacons and trackers fire non-GET fetches all the time; they are not applications.
#
# Vendor collectors match only as a registrable-domain suffix of the HOSTNAME, and generic endpoint
# words only as the LAST path segment: an employer slug in the path, query or subdomain
# (``/datadog/jobs/7``, ``jobs.ashbyhq.com/heartbeat/apply``) must never exempt a real submit (D3).
_NOISE_HOST = re.compile(
    r"(?:^|\.)(?:google-analytics\.com|googletagmanager\.com|doubleclick\.net|segment\.io"
    r"|api\.segment\.com|sentry\.io|hotjar\.(?:com|io)|browser-intake-[\w-]*datadoghq\.(?:com|eu)"
    r"|logs\.datadoghq\.(?:com|eu)|nr-data\.net|mixpanel\.com|amplitude\.com|clarity\.ms)$",
    re.I,
)
_NOISE_LAST = re.compile(
    r"/(?:collect|track|beacon|telemetry|analytics|log|logging|metrics|rum)/?$", re.I
)
_AUTOSAVE_LAST = re.compile(r"/(?:auto-?sav\w*|keep-?alive|heartbeat|ping)/?$", re.I)


def _url_parts(url: str) -> tuple[str, str]:
    try:
        p = urlsplit(url)
    except ValueError:
        return "", ""
    return (p.hostname or ""), p.path


def _is_tracker(url: str) -> bool:
    host, path = _url_parts(url)
    return bool(_NOISE_HOST.search(host) or _NOISE_LAST.search(path))


def _is_autosave(url: str) -> bool:
    return bool(_AUTOSAVE_LAST.search(_url_parts(url)[1]))


CLICK_WINDOW_S = 20.0


@dataclass(frozen=True)
class SubmitAttempt:
    url: str
    method: str
    resource_type: str
    reason: str  # "document_post" | "xhr_after_click" | "xhr_after_approval"
    trigger: str = (
        ""  # what armed it: "click:<label>" | "submit:<label>" | "approval" | "document_post"
    )


def _is_account_request(url: str) -> bool:
    try:
        return bool(_ACCOUNT_PATH.search(urlsplit(url).path))
    except ValueError:
        return False


class SubmissionWatcher:
    """Conservative detector of "a submit request left the browser".

    ``attempted`` becomes True on the FIRST of: a non-GET ``Document`` request (always), or a
    non-GET XHR/fetch that follows a submit-like click/submit event (within ``click_window_s``) or
    ``request_submit_approval`` being approved (``arm_approval``). ``on_attempt`` fires once.

    Precision (owner D4): a form ``submit`` event arms unless its submitter is a known non-final
    step (denylist, so empty and non-English labels still arm); sign-in / account / OTP XHRs before
    the approval gate are ignored (``account_requests``); a cross-document navigation closes the
    click window, but only in the tab (CDP session) that armed it. The approval gate and
    ``SubmitGuard`` stay the primary controls.
    """

    def __init__(
        self,
        *,
        click_window_s: float = CLICK_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
        on_attempt: Callable[[SubmitAttempt], None] | None = None,
        approval_probe: Callable[[], bool] | None = None,
    ) -> None:
        self._window = click_window_s
        self._clock = clock
        self._on_attempt = on_attempt
        self._last_click: float | None = None
        self._click_session = ""  # the CDP session of the event that armed the window
        self._trigger = ""
        self._approved = False
        # live view of "the submit gate was passed" (auto mode records it in the tool state only)
        self.approval_probe = approval_probe
        self.first: SubmitAttempt | None = None
        self.non_get_requests = 0
        self.account_requests = 0  # pre-approval sign-in / OTP XHRs that were not counted

    @property
    def attempted(self) -> bool:
        return self.first is not None

    def note_ui_event(self, kind: str, label: str = "", session_id: str = "") -> None:
        """A click / form-submit / Enter key seen in some frame (label may be empty).

        ``session_id`` is the CDP session of the tab the event came from; the arming event must
        carry it so a navigation of a DIFFERENT tab does not close the window."""
        label = (label or "").strip()
        arms = bool(_SUBMIT_LABEL.search(label)) or (
            kind == "submit" and not _NON_FINAL_LABEL.match(label)
        )
        if arms:
            self._last_click = self._clock()
            self._click_session = session_id
            self._trigger = f"{kind}:{label[:40]}"

    def note_navigation(self, session_id: str | None = None) -> None:
        """A new top-level document: a click on the old one cannot trigger the new page's
        requests. Closes the click window only if THIS session armed it (``None`` = any).
        Approval arming (``arm_approval`` / ``approval_probe``) is never touched."""
        if self._last_click is not None and (
            session_id is None or session_id == self._click_session
        ):
            self._last_click = None

    def arm_approval(self) -> None:
        """The user approved the final submit: any later non-GET XHR/fetch counts."""
        self._approved = True

    def on_request(self, method: str, resource_type: str, url: str) -> None:
        method = method.upper()
        if method in _NON_SUBMIT_METHODS:
            return
        self.non_get_requests += 1
        if self.first is not None or url.startswith(("data:", "blob:", "about:")):
            return
        reason: str | None = None
        trigger = ""
        if resource_type == "Document":
            reason, trigger = "document_post", "document_post"
        elif resource_type in _XHR_TYPES and not _is_tracker(url):
            approved = self._approved or (self.approval_probe is not None and self.approval_probe())
            if not approved and _is_account_request(url):
                self.account_requests += 1
                return
            clicked = (
                self._last_click is not None and self._clock() - self._last_click <= self._window
            )
            if clicked:
                reason, trigger = "xhr_after_click", self._trigger
            elif approved:
                reason, trigger = "xhr_after_approval", "approval"
        if reason is None:
            return
        self.first = SubmitAttempt(
            url=url.split("#")[0][:500],
            method=method,
            resource_type=resource_type,
            reason=reason,
            trigger=trigger,
        )
        if self._on_attempt is not None:
            self._on_attempt(self.first)


# --------------------------------------------------------------------------------------------
# Submit guard: one submit per key (owner D3)
# --------------------------------------------------------------------------------------------

_GUARDED_TYPES = frozenset({"XHR", "Fetch", "Document", "Ping"})
_CACHE_BUSTERS = frozenset(
    {
        "_",
        "t",
        "ts",
        "timestamp",
        "cb",
        "cachebuster",
        "nocache",
        "rnd",
        "rand",
        "_dc",
        "r",
        "_r",
        "_t",
        "_ts",
        "random",
        "time",
        "nonce",
        "bust",
        "cachebust",
    }
)
_UUID = re.compile(r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}", re.I)
_LONG_HEX = re.compile(r"[0-9a-f]{12,}", re.I)
_LONG_DIGITS = re.compile(r"\d{8,}")
_RANDOM_FLOAT = re.compile(r"\d*\.\d{5,}")
_ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}.*")
_MIXED_TOKEN = re.compile(r"[A-Za-z0-9_-]{12,}")
_LONG_HEX_SEGMENT = re.compile(r"[0-9a-f]{24,}", re.I)
_TOKENISH = re.compile(r"[A-Za-z0-9_-]{24,}")
# Periodic saves and keep-alives repeat by design: never tracked, never blocked, never "first".
# A response with one of these statuses, or a failure before any connection, proves the server did
# not record the submit: the key is released, but only a NEW approval (``arm()``) lets the agent
# submit it again. 401/403 (a WAF or login wall) and the pre-connect release go beyond D3's
# "400/422" on purpose (the bed answers 403 for "verify first"): a ratified D3 deviation.
_RELEASE_STATUSES = frozenset({400, 401, 403, 422})
# The answers that say "a field was missing or invalid" (``SubmitGuard.rejected_only``): a 401/403
# (a login wall, a CSRF check, a WAF) releases the lock but is not "fix the field and apply again".
_FIELD_REJECT_STATUSES = frozenset({400, 422})
# ``rejected_only`` bookkeeping caps (past them it stays False: the safe direction)
_MAX_PRE_GONE = 256  # identities of evicted pre-arm requests not known to be rejected
_MAX_UNPAUSED = 256  # armed requests on a submit's URL reported before (or without) a pause
_PRE_CONNECT_ERRORS = (
    "ERR_BLOCKED_BY_CLIENT",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_NAME_RESOLUTION_FAILED",
    "ERR_CONNECTION_REFUSED",
    "ERR_ADDRESS_UNREACHABLE",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_PROXY_CONNECTION_FAILED",
)
_MAX_GUARD_ATTEMPTS_REPORTED = 16
# A UI gesture (click / Enter / form submit) and the guarded request it triggers: the request is
# paused before OR after the renderer's binding call arrives, so the gesture reaches back 1.5 s,
# and a request within 5 s after it is "submit-like" (pre-arm history: the watcher's 20 s window).
_GESTURE_RETRO_S = 1.5
_GESTURE_AFTER_S = 5.0
_MAX_PRE_TRACKED = 64
# "Apply for this job" / "Apply now" / "Easy Apply" / "Apply manually" open the form; they do not
# send it. A bare "Apply" (a final button on some ATSs) stays final.
_ENTRY_APPLY = re.compile(
    r"^\W*(?:easy[\s-]*apply\b|apply\s+(?:now|online|here|today|for|to|with|via|using|manually)\b)",
    re.I,
)
_FINAL_VERB = re.compile(
    r"absenden|abschicken|envoyer|soumettre|enviar|verzenden|versturen|invia", re.I
)


def _final_label(label: str) -> bool:
    """A pre-approval gesture that plausibly sent the application (history of premature submits):
    narrower than the watcher's arming rule, because a false positive here is the costly one."""
    label = label.strip()
    if not label or _NON_FINAL_LABEL.match(label) or _ENTRY_APPLY.match(label):
        return False
    return bool(_SUBMIT_LABEL.search(label) or _FINAL_VERB.search(label))


def _bounded_put(d: dict[Any, Any], k: Any, v: Any) -> None:
    """Insert ``k`` at the newest end of an insertion-ordered dict, evicting the OLDEST entries."""
    d.pop(k, None)
    while len(d) >= _MAX_PRE_TRACKED:
        del d[next(iter(d))]
    d[k] = v


def _high_entropy(value: str) -> bool:
    return bool(
        _UUID.fullmatch(value)
        or _LONG_HEX.fullmatch(value)
        or _LONG_DIGITS.fullmatch(value)
        or _RANDOM_FLOAT.fullmatch(value)
        or _ISO_TIME.fullmatch(value)
        or (
            (_TOKENISH.fullmatch(value) or _MIXED_TOKEN.fullmatch(value))
            and any(c.isdigit() for c in value)
            and any(c.isalpha() for c in value)
        )
        or (_TOKENISH.fullmatch(value) and any(c.isdigit() for c in value))
    )


def _norm_path(path: str) -> str:
    """UUID / long-hex path segments become ``*``; short ids stay (sibling uploads differ)."""
    segs = path.rstrip("/").split("/")
    return "/".join(
        "*" if _UUID.fullmatch(s) or _LONG_HEX_SEGMENT.fullmatch(s) else s for s in segs
    )


def submit_key(method: str, url: str, post_data: str | None = None) -> str:
    """The identity of "this submit" for :class:`SubmitGuard`.

    ``METHOD scheme://host[:port]/path`` + the sorted query without cache busters and without
    high-entropy values (a per-request nonce must not defeat the lock) + ``#op=<operationName>``
    for a JSON (GraphQL) body. Fragment dropped; keys are global across tabs and frames."""
    method = method.upper()
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return f"{method} {url.split('#')[0][:200]}"
    pairs = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _CACHE_BUSTERS and not _high_entropy(v)
    )
    key = f"{method} {parts.scheme.lower()}://{host}{port}{_norm_path(parts.path)}"
    if pairs:
        key += "?" + urlencode(pairs)
    op = _graphql_op(post_data)
    if op:
        key += f"#op={op}"
    else:
        src = _postback_source(post_data)
        if src:
            key += f"#src={src}"
    return key


# The event-source field of the single-endpoint postback frameworks (ASP.NET WebForms, JSF2 /
# PrimeFaces ajax, PeopleSoft): a field postback names a field, the submit names the submit
# control, so an AutoPostBack is not "the submit". A submitter-less ``form.submit()`` keeps the
# bare key (blocked).
_POSTBACK_FIELDS = ("__EVENTTARGET", "javax.faces.source", "ICAction")


def _postback_source(post_data: str | None) -> str | None:
    if not post_data or post_data.lstrip()[:1] in ("{", "[") or len(post_data) > 200_000:
        return None
    if not any(f in post_data for f in _POSTBACK_FIELDS):
        return None
    try:
        pairs = parse_qsl(post_data[:200_000], keep_blank_values=True)
    except ValueError:
        return None
    for field_name in _POSTBACK_FIELDS:
        for k, v in pairs:
            if k == field_name and v:
                return v[:80].replace("#", "_")
    return None


_MAX_OP_CHARS = 200


def _item_op(item: Any) -> str | None:
    """One GraphQL request object -> its operation identity (variables never take part, so a true
    repeat of the same mutation still collides)."""
    if not isinstance(item, dict):
        return None
    name = item.get("operationName")
    if isinstance(name, str) and name:
        return name[:80].replace("#", "_")
    ext = item.get("extensions")
    persisted = ext.get("persistedQuery") if isinstance(ext, dict) else None
    ids: list[Any] = [persisted.get("sha256Hash") if isinstance(persisted, dict) else None]
    ids += [item.get("doc_id"), item.get("queryId")]
    if "variables" in item:  # a bare ``id`` is an operation only next to ``variables``
        ids.append(item.get("id"))
    for value in ids:
        if isinstance(value, str | int) and not isinstance(value, bool) and str(value):
            return "id:" + str(value)[:80].replace("#", "_")
    query = item.get("query")
    if isinstance(query, str) and query.strip():
        return "q:" + hashlib.sha256(" ".join(query.split()).encode()).hexdigest()[:16]
    return None


def _graphql_op(post_data: str | None) -> str | None:
    """The operation identity of a JSON POST body: an object, or an array batch (per-item ops
    joined with ``,``). ``None`` for anything else (the key stays the bare URL)."""
    if not post_data:
        return None
    head = post_data.lstrip()[:1]
    if head not in ("{", "["):
        return None
    try:
        body = json.loads(post_data)
    except ValueError:
        return None
    if isinstance(body, list):
        ops = [_item_op(item) or "-" for item in body[:20]]
        joined = ",".join(sorted(ops))[:_MAX_OP_CHARS]  # sorted: a reordered batch is the same key
        return joined if any(op != "-" for op in ops) else None
    return _item_op(body)


def _is_read_query(query: str) -> bool:
    rest = query.lstrip()
    while rest.startswith("#"):
        rest = rest.partition("\n")[2].lstrip()
    return rest.startswith(("query", "subscription", "{"))


def graphql_ops(post_data: str | None) -> frozenset[str]:
    """The operation identities in a JSON (GraphQL) body, an object or an array batch, WITHOUT the
    items that are clearly reads (a polled ``Viewer`` query in every batch must not block a new
    mutation). Items of unknown type (a hash / id / name only) stay in: the safe direction.
    Variables never take part. Empty for anything that is not JSON."""
    if not post_data or post_data.lstrip()[:1] not in ("{", "["):
        return frozenset()
    try:
        body = json.loads(post_data)
    except ValueError:
        return frozenset()
    items = body[:20] if isinstance(body, list) else [body]
    ops: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            query = item.get("query")
            if isinstance(query, str) and _is_read_query(query):
                continue
        op = _item_op(item)
        if op:
            ops.add(op)
    return frozenset(ops)


@dataclass
class _Attempt:
    key: str
    session_id: str
    network_id: str
    method: str
    url: str
    is_first: bool
    result: str = "pending"  # pending | success | clear_fail | ambiguous
    status: int | None = None
    ok: bool = False  # a 2xx/3xx response was seen
    bound: bool = True
    redirected: int | None = None  # the 3xx that answered this (POST) hop, if any
    dup_counted: bool = False
    rtype: str = ""
    t: float = 0.0  # when the guard first saw it (its clock)
    submit_like: bool = (
        True  # a Document, the submit's key, or a request right after a submit gesture
    )
    super_pending: bool = False  # canceled by a navigation whose Document has not answered yet
    base: str = ""  # the key without its ``#op=`` part
    ops: frozenset[str] = frozenset()  # GraphQL write operations in the body (batches included)
    halt: bool = False  # its ambiguity halts the run (the first key, or a request the submit sent)
    window_halt: bool = False  # ... because it was sent right after a strict gesture
    like0: bool = False  # submit_like as computed when it was created
    win: float | None = None  # the gesture window that tied it (None: sent outside any window)
    press: float | None = None  # the press (armed gesture) that sent it (final-only count)
    locks: bool = False  # a repeat of it is blocked (the submit, or something that may be it)
    ok_t: float | None = None  # when the server first answered it 2xx/3xx
    doc_loader: str = ""  # loaderId of the main-frame document that sent it (XHR/Fetch)
    # sent after the latest press's first-key Document POST was answered (no new press since): the
    # submit's page is gone, so this is the next page's traffic (never the submit itself)
    after_page: bool = False
    cut_off: bool = False  # unanswered when a navigation cancelled it: the page's own request
    # sent within CLICK_WINDOW_S of an armed press of ANY label (an upload / remove / add control
    # aside): a submit a CAPTCHA execute or an upload at submit delayed (end-of-run reading only)
    tail: bool = False


@dataclass
class _Pre:
    """A guarded request seen BEFORE the lock armed (detection of a premature submit)."""

    key: str
    base: str
    t: float
    like: bool  # sent right after a final-submit gesture (or no gesture feed at all)
    body_seen: bool  # False: the body was too large / not reported, so the key is the bare URL
    ops: frozenset[str] = frozenset()  # GraphQL write operations in the body (batches included)
    ok: bool = False
    committed: bool = False
    rejected: bool = False  # answered 400/401/403/422 or failed before any connection: not recorded


@dataclass(frozen=True)
class InlineReleaseCandidate:
    """The first key's latest attempt when it is a POST answered 200 with no redirect: the page on
    screen may be the form re-displayed with inline validation errors (a classic Document POST) or
    the SPA that sent the request. ``network_id`` is the loader id the frame must still show: the
    Document's own, or for XHR/Fetch the document that sent it."""

    key: str
    session_id: str
    network_id: str


class SubmitGuard:
    """Engine-side "one submit per key" lock, armed at the submit gate. Pure: the CDP layer feeds it
    Fetch/Network facts (see ``decide_paused`` and the ``on_*`` methods) and acts on the answers.

    * A guarded request (non-GET XHR/Fetch/Document, not tracker noise) on a key that already has a
      pending, successful or ambiguous attempt is BLOCKED (``decide_paused`` -> True).
    * A clear failure (400/401/403/422, or a failure before any connection) releases the key.
    * Ambiguity (5xx/408/409/other 4xx, a 2xx whose body died, a reset/timeout with no response,
      still pending at ``finalize``) of the FIRST guarded key or a request the submit gesture itself
      sent fires ``on_ambiguous`` once (the engine halts). At the end of the run ``ambiguous`` also
      counts any other request that may be the submit (see ``_may_be_submit``); the rest (a page's
      fire-and-forget follow-up, the next page's traffic) is neutral. Only repeats of the
      submit are blocked (the first key, its press, strict-window requests, Documents, and anything
      sent before a first key existed); other traffic (uploads, typeahead, polling) is tracked but
      never blocked, and a GraphQL body of reads only is not guarded at all.
    * A repeat the guard never saw (worker target, a failed re-arm) that still got a response is a
      ``duplicate``: the run can never be reported as confirmed.
    """

    def __init__(
        self,
        *,
        on_ambiguous: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        gesture_feed: bool = False,
    ) -> None:
        self.on_ambiguous = on_ambiguous
        self._clock = clock
        # True once the CDP layer reports UI gestures (``note_gesture``): the first key is then the
        # request a submit gesture triggered, not whichever guarded request came first.
        self.gesture_feed = gesture_feed
        self._strict_t: float | None = None  # last submit-like gesture (pre- or post-arm)
        self._strict_win_t: float | None = None  # last submit-like gesture while armed
        self._closed_win: float | None = None  # the window whose Document POST was answered
        # final-only count: the press (armed gesture) that sent the round's first request, and the
        # blocks whose press binding had not arrived yet
        self._press_t: float | None = None
        self._round_t = -math.inf
        self._round_press: float | None = None
        self._unpressed: list[tuple[float, tuple[str, ...]]] = []
        self._final_t: float | None = None  # last final-submit gesture (pre-arm history)
        # the armed gesture window: the request a gesture triggers is paused within _GESTURE_AFTER_S
        self._win_t: float | None = None
        self._win_strict = False
        self._win_aux = False  # the window's gesture was an upload / remove / add control
        self._win_used: float | None = None  # a window whose request was a blocked repeat
        self._first_strict = False  # the first key was tied to a strict gesture (or is a Document)
        self._first_win_t: float | None = None  # the window that tied the current first key
        self._retro: _Attempt | None = None  # a provisional first key paused just BEFORE a gesture
        self._blocked_final = 0
        self._released_inline = 0
        self._lock_lost = False
        self._armed = False
        self._attempts: list[_Attempt] = []
        self._by_id: dict[tuple[str, str], _Attempt] = {}
        # networkId is browser-unique: a dedicated worker's Network events arrive on the WORKER
        # session while its request was paused on the PAGE session
        self._by_net: dict[str, _Attempt] = {}
        self._inline_seen: set[str] = set()
        self._blocked_ids: set[tuple[str, str]] = set()
        self._blocked_keys: list[str] = []
        self._provisional: set[tuple[str, str]] = set()
        self._first_key: str | None = None
        self._halted = False
        self._duplicates = 0
        self._blocked = 0
        self._await_rearm: set[str] = set()
        self._await_rearm_ops: dict[str, set[str]] = {}
        # pre-arm history: the newest guarded requests (FIFO-bounded, never refusing the newest) and
        # the keys of submit-like ones the server answered 2xx/3xx. The FIRST post-arm key is
        # compared against them (detection only: nothing pre-arm is ever blocked).
        self._pre_ids: dict[tuple[str, str], _Pre] = {}
        self._pre_ok: dict[str, None] = {}
        self._pre_ok_base: dict[
            str, None
        ] = {}  # bare-URL keys of answered requests with unseen body
        # pre-arm requests NOT known to be rejected that fell out of the bounded history (their
        # identity only, for ``rejected_only``); past its cap ``_pre_lost`` keeps it False
        self._pre_gone: dict[tuple[str, frozenset[str]], _Pre] = {}
        self._pre_lost = False
        # armed requests on the URL of a submit-side attempt that ``on_sent`` saw before any pause
        # (``rejected_only`` re-checks at the end: never paused nor blocked = an unguarded channel)
        self._unpaused: dict[tuple[str, str], None] = {}
        self._unpaused_lost = False

    # -- state -------------------------------------------------------------------------------
    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def resubmits_blocked(self) -> int:
        """Every repeat the engine failed at the network layer (any key)."""
        return self._blocked

    @property
    def final_resubmits_blocked(self) -> int:
        """Blocked repeats of a SUBMIT-like request (the approved submit); an idle note, a polling
        query or an SPA beacon repeated after approval is blocked but not counted here."""
        return self._blocked_final

    @property
    def duplicates(self) -> int:
        return self._duplicates

    @property
    def blocked_keys(self) -> tuple[str, ...]:
        return tuple(self._blocked_keys)

    @property
    def ambiguous(self) -> bool:
        """End of run (read for the outcome, never to halt): the submit's network result is unknown.
        Any request that may be the submit counts, not only the halt keys: an upload at submit or an
        event POST can take the first key while the REAL submit (sent after it, or a same-site
        iframe's form post) ends 5xx / pending; that run must never read as confirmed (D3).
        Without a gesture feed every request locks, so only the halt keys count."""
        return self._ambiguity()[0] is not None

    @property
    def rejected_only(self) -> bool:
        """End of run (read after ``finalize``): the site field-rejected the approved submit
        (400/422) and nothing this guard saw can have been recorded by the employer. A wrong True
        tells the user to apply again (a duplicate), so every doubt keeps it False. True only when
        ALL hold: armed; the lock never dropped; no ambiguity, no duplicate, no provisional repeat;
        no request on a submit's URL left through a channel the lock never paused; at least one
        post-arm attempt, EVERY one ``clear_fail`` and none ever answered 2xx/3xx (a superseded XHR
        was cancelled with its server result unknown; a re-licensed or inline-released sibling was
        accepted by the server); one of them a submit-side request answered 400/422; and no PRE-arm
        request not known to be rejected that is submit-like or may be the same submit as a
        submit-side attempt (a premature submit under any label, delay or script that the server
        accepted, or whose answer is unknown: a later 409/422 'already applied' must never read as
        not submitted)."""
        if not self._armed or self._lock_lost or self._duplicates > 0 or self._pre_lost:
            return False
        if self._provisional or self._ambiguity()[0] is not None or self._unpaused_seen():
            return False
        if not self._attempts or any(a.result != "clear_fail" or a.ok for a in self._attempts):
            return False
        side = [a for a in self._attempts if a.locks or a.halt or a.is_first]
        if not any(a.status in _FIELD_REJECT_STATUSES for a in side):
            return False
        pre = [*self._pre_ids.values(), *self._pre_gone.values()]
        return not any(
            not p.rejected and (p.like or any(self._pre_may_be(p, a) for a in side)) for p in pre
        )

    @staticmethod
    def _pre_may_be(p: _Pre, a: _Attempt) -> bool:
        """The pre-arm request ``p`` may be the same submit as the attempt ``a``: decide_paused's
        blocker comparison, both ways (the same key, a bare key on the same URL, or a shared
        GraphQL write operation)."""
        return p.base == a.base and (
            p.key == a.key or p.key == p.base or a.key == a.base or bool(p.ops & a.ops)
        )

    def _unpaused_seen(self) -> bool:
        """A request on a submit's URL reached ``on_sent`` but was never paused nor blocked: it
        left through a channel the lock does not guard (a service worker that failed open)."""
        if self._unpaused_lost:
            return True
        blocked = {net for _, net in self._blocked_ids}
        return any(
            self._lookup(sid, rid) is None and rid not in blocked for sid, rid in self._unpaused
        )

    def _ambiguity(self) -> tuple[str | None, _Attempt | None]:
        """Which rule makes the run ambiguous (``lock_lost`` | ``halt`` | ``may_be_submit``) and the
        first request it fired on; ``(None, None)`` when the run is not ambiguous."""
        if self._lock_lost and self._armed:
            return "lock_lost", None  # the lock went down after approval: a submit may be unseen
        bad = [a for a in self._attempts if a.result == "ambiguous"]
        hit = next((a for a in bad if self._halts(a)), None)
        if hit is not None:
            return "halt", hit
        if self.gesture_feed:
            hit = next((a for a in bad if self._may_be_submit(a)), None)
            if hit is not None:
                return "may_be_submit", hit
        return None, None

    @staticmethod
    def _may_be_submit(a: _Attempt) -> bool:
        """A repeat of it is blocked, or it followed a press within CLICK_WINDOW_S (it may be the
        submit), and it is neither a Ping, nor a request a navigation cut off, nor the traffic of
        the page the submit's form post loaded. Tracker and autosave URLs are never attempts
        (``_guarded``)."""
        return (a.locks or a.tail) and not a.after_page and not a.cut_off and a.rtype != "Ping"

    def _halts(self, a: _Attempt) -> bool:
        """Its ambiguity halts the run: the first key (any attempt on it, a re-approved resubmit
        included) or a request the submit gesture itself sent."""
        return a.halt or a.key == self._first_key

    def mark_lock_lost(self) -> None:
        """The engine's CDP connection dropped while the lock was armed: after approval nothing
        observes or blocks the approved submit any more, so the run is ``submitted_unconfirmed``
        (never a retryable FAILED), whether or not a submit was seen yet (D3)."""
        self._lock_lost = True

    def arm(self, pre_arm_key: str | None = None) -> None:
        """Call at every approval (idempotent; history is kept). It lifts the "needs a new
        approval" hold of released keys. ``pre_arm_key`` is accepted for compatibility and ignored:
        the guard tracks its own pre-arm history (``on_sent`` / ``on_response``)."""
        del pre_arm_key
        self._armed = True
        if any(a.result == "clear_fail" and a.t >= self._round_t for a in self._attempts):
            self._round_t, self._round_press = self._clock(), None  # a new approval round
        self._relicense_rejected_rounds()
        self._await_rearm.clear()
        self._await_rearm_ops.clear()

    def _relicense_rejected_rounds(self) -> None:
        """D3 fix path: the NEW approval re-licenses the whole gesture round the server
        field-rejected, so the corrected re-submit can re-send what the handler sends with or before
        the application (a CSRF / session refresh, an upload presign, an event POST). Only a fully
        answered round (every other request 2xx/3xx) and never a form post the server accepted."""
        rounds: dict[float, list[_Attempt]] = {}
        for a in self._attempts:
            if a.win is not None:
                rounds.setdefault(a.win, []).append(a)
        for group in rounds.values():
            live = [a for a in group if a.result not in ("clear_fail", "superseded")]
            if (
                any(a.result == "clear_fail" and a.halt and a.status is not None for a in group)
                and all(a.ok and a.result != "ambiguous" for a in live)
                and not any(a.rtype == "Document" for a in live)
            ):
                for a in live:
                    a.result = "clear_fail"

    # -- UI gestures -------------------------------------------------------------------------
    def note_gesture(self, kind: str, label: str = "") -> None:
        """A trusted click / Enter / form submit (``kind`` click|key|submit) in the page, from the
        CDP hook. Ties the FIRST guarded key to the submit gesture instead of "whatever came first"
        (a page's own beacon between approval and click must neither halt a healthy run nor hide a
        5xx on the real submit) and tells a final submit from a wizard step (final-only counts)."""
        self.gesture_feed = True
        label = (label or "").strip()
        strict = bool(_SUBMIT_LABEL.search(label)) or (
            kind == "submit" and not _NON_FINAL_LABEL.match(label)
        )
        broad = strict or not _NON_FINAL_LABEL.match(label)
        now = self._clock()
        if strict:
            self._strict_t = now
        final = _final_label(label)
        if final:
            self._final_t = now
        for p in self._pre_ids.values():  # a binding that raced the requests it belongs to
            if final and now - p.t <= _GESTURE_RETRO_S:
                p.like = True
                self._pre_commit(p)
        if broad and self._armed:
            self._note_press(kind, now)
            self._win_aux = bool(_AUX_LABEL.match(label))
            self._open_window(now, strict)

    def _note_press(self, kind: str, now: float) -> None:
        """A press (armed broad gesture), for the final-only count. A form ``submit`` event right
        after its click is the same press."""
        if (
            kind == "submit"
            and self._press_t is not None
            and now - self._press_t <= _GESTURE_RETRO_S
        ):
            return
        for a in self._attempts:  # paused just before this press's binding
            if a.press is None and 0 <= now - a.t <= _GESTURE_RETRO_S:
                a.press = now
                if self._round_press is None and a.rtype != "Ping" and a.t >= self._round_t:
                    self._round_press = now
        pending, self._unpressed = self._unpressed, []
        self._blocked_final += sum(
            1 for t, ks in pending if now - t <= _GESTURE_RETRO_S and self._re_sent(ks, now)
        )
        self._press_t = now

    def _re_sent(self, keys: tuple[str, ...], press: float) -> bool:
        """A LATER press re-sent a request the round's submit press sent."""
        rp = self._round_press
        return (
            rp is not None
            and press > rp
            and any(a.key in keys and a.press == rp for a in self._attempts)
        )

    def _open_window(self, now: float, strict: bool) -> None:
        """An armed gesture that may be the submit: the next guarded request is what it triggered.
        Only a STRICT gesture fixes the first key; a broad one (a non-English or icon label, Enter
        in a field, 'OK') sets a provisional key that a later gesture's request replaces."""
        self._win_t, self._win_strict = now, strict
        if strict:
            self._strict_win_t = now
            # the backward mirror of decide_paused's forward rule: a request paused just before a
            # strict gesture's binding may be the submit (the binding raced it): a halt key
            for a in self._attempts:
                if a.rtype != "Ping" and a.win is None and now - a.t <= _GESTURE_RETRO_S:
                    a.halt = a.window_halt = a.locks = True
                    if a.result == "ambiguous":
                        self._maybe_halt(a)
        if self._first_key is not None:
            return
        # the request may already have been paused (renderer and browser events race): the latest
        # recent one is PROVISIONAL, a request that follows the gesture takes over (decide_paused)
        recent = [
            a
            for a in self._attempts
            if a.rtype != "Ping" and a.win is None and now - a.t <= _GESTURE_RETRO_S
        ]
        if not recent:
            return
        a = recent[-1]
        self._retro = a
        self._make_first(a, strict, now)
        if a.result == "ambiguous":
            self._maybe_halt(a)

    def _make_first(self, a: _Attempt, strict: bool = True, win_t: float | None = None) -> None:
        self._first_key = a.key
        a.is_first = a.halt = a.submit_like = a.locks = True
        self._first_strict, self._first_win_t = strict, win_t
        self._check_pre_dup(a)

    def _current_first(self) -> _Attempt | None:
        return next(
            (x for x in reversed(self._attempts) if x.is_first and x.key == self._first_key), None
        )

    def _demote(self, old: _Attempt, *, keep_halt: bool = True) -> None:
        """A newer request replaces ``old`` as the first key: it stays guarded (and a request the
        submit gesture sent keeps its halt, and its lock), but is no longer THE submit."""
        old.is_first = False
        old.halt = old.window_halt and keep_halt
        old.submit_like = False

    def _is_final_repeat(self, keys: tuple[str, ...], *, is_doc: bool = False) -> bool:
        """A blocked repeat that is the model pressing the approved submit again: a Document POST,
        or a request the round's submit press sent that a LATER press re-sent. A page's own repeat
        (an SPA event beacon, a handler's second tracker hit) is blocked, not final. A block whose
        press binding has not arrived yet is settled by ``_note_press``."""
        if not self.gesture_feed or is_doc:
            return True
        now, p = self._clock(), self._press_t
        if p is not None and now - p <= _GESTURE_AFTER_S and self._re_sent(keys, p):
            return True
        self._unpressed = [x for x in self._unpressed if now - x[0] <= _GESTURE_RETRO_S]
        self._unpressed.append((now, keys))
        return False

    # -- pre-arm history ---------------------------------------------------------------------
    def _pre_commit(self, p: _Pre) -> None:
        if p.like and p.ok and not p.committed:
            p.committed = True
            _bounded_put(self._pre_ok, p.key, None)
            for op in p.ops:  # per write-op, the rule decide_paused blocks by
                _bounded_put(self._pre_ok, f"{p.base}#op={op}", None)
            if not p.body_seen:
                _bounded_put(self._pre_ok_base, p.base, None)

    def _pre_matches(self, key: str, ops: frozenset[str] = frozenset()) -> bool:
        """The key (or one of its GraphQL write ops) was answered 2xx/3xx before the lock armed by
        a request sent right after a final-submit gesture (or with no gesture feed at all). A wizard
        step posting to the same URL is not one, and neither is a gesture-less Document POST: an
        AutoPostBack select or a script ``form.submit()`` cannot be told from a field postback."""
        base = key.split("#")[0]
        return (
            key in self._pre_ok
            or base in self._pre_ok_base
            or any(f"{base}#op={op}" in self._pre_ok for op in ops)
        )

    def _check_pre_dup(self, a: _Attempt) -> None:
        """A request the approved submit sent (the first key, or one a strict gesture sent) repeats
        a submit that was answered BEFORE the lock armed (a premature final click): counted, never
        blocked, never "confirmed"."""
        sent = self._halts(a) or (
            a.rtype == "Document" and a.win is not None
        )  # a subframe form too
        if a.ok and sent and not a.dup_counted and self._pre_matches(a.key, a.ops):
            a.dup_counted = True
            self._duplicates += 1

    # -- the pause decision ------------------------------------------------------------------
    @staticmethod
    def _guarded(method: str, resource_type: str, url: str, post_data: str | None = None) -> bool:
        return (
            method.upper() not in _NON_SUBMIT_METHODS
            and resource_type in _GUARDED_TYPES
            and not url.startswith(("data:", "blob:", "about:"))
            and not _is_tracker(url)
            and not _is_autosave(url)
            # a GraphQL body of reads only (query / subscription) is never a submit
            and not (_graphql_op(post_data) and not graphql_ops(post_data))
        )

    def _lookup(self, session_id: str, request_id: str) -> _Attempt | None:
        return self._by_id.get((session_id, request_id)) or self._by_net.get(request_id)

    def decide_paused(
        self,
        session_id: str,
        network_id: str,
        redirected_id: str | None,
        method: str,
        resource_type: str,
        url: str,
        post_data: str | None = None,
        request_id: str = "",
        main_frame: bool = True,
        loader_id: str = "",
    ) -> bool:
        """``Fetch.requestPaused`` for a request: True = BLOCK it (fail with BlockedByClient).
        ``main_frame``: the request belongs to the tab's main frame (a hidden iframe's Document POST
        is neither the submit nor a halt key). ``loader_id``: the main-frame document that sent an
        XHR/Fetch (the inline-validation release needs the page to still be that document)."""
        if not self._armed or not self._guarded(method, resource_type, url, post_data):
            return False
        is_ping = resource_type == "Ping"
        bound = bool(network_id)
        ident = (session_id, network_id or f"fetch:{request_id}")
        if ident in self._blocked_ids:
            return True
        known = self._by_id.get(ident)
        if known is None and redirected_id:
            # ``redirectedRequestId`` is the previous hop's FETCH id: an attempt that was paused
            # without a networkId is stored under ``fetch:<requestId>`` (a bound one shares its
            # networkId with the hop and was found above)
            known = self._by_id.get((session_id, f"fetch:{redirected_id}")) or self._by_id.get(
                (session_id, redirected_id)
            )
        if known is not None:  # a redirect hop of an attempt that was already allowed
            self._by_id[ident] = known
            return False
        key = submit_key(method, url, post_data)
        base = key.split("#")[0]
        ops = graphql_ops(post_data)
        bare = key == base  # no operation / event-source part: the key is the bare URL
        is_doc = resource_type == "Document"
        now_b = self._clock()
        blocker = next(
            (
                a
                for a in self._attempts
                if (a.locks or a.key == self._first_key)
                and a.result != "clear_fail"
                and (
                    a.key == key
                    or (ops and a.base == base and a.ops & ops)
                    # a submitter-less post (script ``form.submit()``) to a spent postback URL
                    or (bare and a.base == base)
                )
            ),
            None,
        )
        if (
            blocker is not None
            or key in self._await_rearm
            or (bare and base in {k.split("#")[0] for k in self._await_rearm})
            or (ops and ops & self._await_rearm_ops.get(base, set()))
        ):
            self._blocked += 1
            if self._win_t is not None and now_b - self._win_t <= _GESTURE_AFTER_S:
                self._win_used = self._win_t  # the gesture's request was this blocked repeat
            keys = (key, blocker.key) if blocker is not None else (key,)
            if self._is_final_repeat(keys, is_doc=is_doc):
                self._blocked_final += 1
            self._blocked_ids.add(ident)
            if key not in self._blocked_keys and len(self._blocked_keys) < 16:
                self._blocked_keys.append(key)
            return True
        now = self._clock()
        unwired = not self.gesture_feed
        attempt = _Attempt(key, session_id, ident[1], method.upper(), url, False, bound=bound)
        attempt.rtype, attempt.t, attempt.base, attempt.ops = resource_type, now, base, ops
        attempt.submit_like = attempt.like0 = (
            is_doc
            or unwired
            or (self._strict_t is not None and now - self._strict_t <= _GESTURE_AFTER_S)
        )
        win_ok = self._win_t is not None and now - self._win_t <= _GESTURE_AFTER_S
        if win_ok:
            attempt.win = self._win_t
        if self._win_t is not None:
            attempt.after_page = self._closed_win == self._win_t
            attempt.tail = not self._win_aux and now - self._win_t <= CLICK_WINDOW_S
        if self._press_t is not None and now - self._press_t <= _GESTURE_AFTER_S:
            attempt.press = self._press_t
            if self._round_press is None and not is_ping:
                self._round_press = attempt.press
        strict_recent = (
            self._strict_win_t is not None and now - self._strict_win_t <= _GESTURE_AFTER_S
        )
        # in the SAME armed window that tied the first key (strict or broad): the submit's siblings
        same_win = (
            win_ok
            and self._first_key is not None
            and self._first_win_t == self._win_t
            and self._closed_win != self._win_t
        )
        if (
            not unwired
            and not is_ping
            and (main_frame or not is_doc)
            and (strict_recent or same_win)
        ):
            attempt.halt = True  # sent by the submit gesture: its failure halts
            attempt.window_halt = strict_recent
        attempt.locks = (
            self._first_key is None  # nothing tied to the submit yet: any request may be it
            or attempt.submit_like  # a Document, the unwired guard, or right after a strict press
            # inside an armed press that may be the submit (a non-English or icon label, Enter, a
            # corrected re-submit by a broad gesture); an upload / remove / add click is not one
            or (win_ok and not self._win_aux)
            # a submit delayed by a CAPTCHA execute / an upload at submit still follows its press
            or (self._strict_win_t is not None and now - self._strict_win_t <= CLICK_WINDOW_S)
        )
        attempt.doc_loader = loader_id if main_frame and not is_doc else ""
        self._attempts.append(attempt)
        self._by_id[ident] = attempt
        if bound:
            self._by_net[network_id] = attempt
        if not is_ping:
            self._pick_first(attempt, now, win_ok, is_doc and main_frame)
        return False

    def _pick_first(self, attempt: _Attempt, now: float, win_ok: bool, doc: bool) -> None:
        """Is the new request THE submit? The first key is the request a submit gesture (or a
        Document POST) sent. A provisional one (paused just before the gesture, or after a broad
        gesture such as 'OK' or Enter) is replaced by the request a LATER gesture sends; an earlier
        window's key that already succeeded is replaced by a new strict press; a form's Document
        POST replaces the tracker XHR its submit handler sent first. Without a gesture feed the
        first request is it."""
        retro, self._retro = self._retro, None
        cur = self._current_first()
        win_t = self._win_t if win_ok else None
        if cur is None:
            if not self.gesture_feed or win_ok or doc:
                self._make_first(attempt, (self._win_strict and win_ok) or doc, win_t)
            return
        if self._halted:
            return
        later = (
            win_ok
            and self._win_used != self._win_t
            and self._first_win_t is not None
            and self._first_win_t < (self._win_t or 0)
        )
        if (
            retro is not None
            and cur is retro
            and win_ok
            and now - (self._win_t or 0) <= _GESTURE_RETRO_S
        ):
            # Paused just before the gesture's binding: a blur validation OR the submit that raced
            # the binding (indistinguishable). The new request takes the first-key role, but the
            # retro stays a halt key with its lock and its pre-arm duplicate check.
            cur.submit_like = cur.like0
            self._make_first(attempt, (self._win_strict and win_ok) or doc, win_t)
            return
        elif later and not self._first_strict:
            pass  # a provisional key from an earlier broad gesture
        elif later and self._win_strict and cur.result == "success":
            pass  # a new strict press after an earlier window's request that already succeeded
        elif (
            doc
            and cur.rtype in _XHR_TYPES
            and cur.session_id == attempt.session_id
            and now - cur.t <= _GESTURE_AFTER_S
            and cur.result in ("pending", "success")
        ):
            self._demote(cur, keep_halt=False)  # the tracker XHR the submit handler sent first
            self._make_first(attempt, True, win_t or self._first_win_t)
            return
        else:
            return
        self._demote(cur)
        self._make_first(attempt, (self._win_strict and win_ok) or doc, win_t)

    # -- Network feeds -----------------------------------------------------------------------
    def on_sent(
        self,
        session_id: str,
        request_id: str,
        method: str,
        resource_type: str,
        url: str,
        post_data: str | None = None,
        has_post_data: bool = False,
    ) -> None:
        """``requestWillBeSent``: remember a repeat of a spent key the guard never paused.
        ``post_data`` is the body when the browser reported it; ``has_post_data`` says one exists
        (a body too large to be reported keeps the conservative bare-URL comparison)."""
        if not self._guarded(method, resource_type, url, post_data):
            return
        if not self._armed:  # pre-arm traffic: only remembered, to spot a later repeat
            now = self._clock()
            key = submit_key(method, url, post_data)
            # submit-like: no gesture feed, or right after a FINAL-submit gesture (a wizard step's
            # "Continue" / "Next" request, or the job page's "Apply for this job", never is)
            like = not self.gesture_feed or (
                self._final_t is not None and 0 <= now - self._final_t <= _GESTURE_AFTER_S
            )
            pre = _Pre(
                key,
                key.split("#")[0],
                now,
                like,
                post_data is not None or not has_post_data,
                graphql_ops(post_data),
            )
            if len(self._pre_ids) >= _MAX_PRE_TRACKED:
                oldest = self._pre_ids.get(next(iter(self._pre_ids)))
                if oldest is not None and not oldest.rejected:
                    # its answer can no longer be recorded: keep its identity (``rejected_only``)
                    gone = (oldest.key, oldest.ops)
                    if gone not in self._pre_gone and len(self._pre_gone) >= _MAX_PRE_GONE:
                        self._pre_lost = True
                    else:
                        self._pre_gone[gone] = oldest
            _bounded_put(self._pre_ids, (session_id, request_id), pre)
            return
        ident = (session_id, request_id)
        if self._lookup(session_id, request_id) is not None or ident in self._blocked_ids:
            return
        key = submit_key(method, url)
        for a in self._attempts:  # no networkId on the pause: bind it by (session, method, url)
            if (
                not a.bound
                and a.session_id == session_id
                and a.method == method.upper()
                and submit_key(a.method, a.url) == key
            ):
                a.bound = True
                self._by_id[ident] = a
                return
        if any((a.locks or a.halt or a.is_first) and a.base == key for a in self._attempts):
            # not paused yet: its pause may still follow (the events race), else it left through
            # an unguarded channel (``rejected_only`` re-checks at the end of the run)
            if ident not in self._unpaused and len(self._unpaused) >= _MAX_UNPAUSED:
                self._unpaused_lost = True
            else:
                self._unpaused[ident] = None
        if any(
            (a.locks or a.key == self._first_key)
            and a.key.split("#")[0] == key
            and a.result != "clear_fail"
            for a in self._attempts
        ):
            self._provisional.add(ident)

    def _settle(self, a: _Attempt, result: str) -> None:
        a.result = result
        if result == "ambiguous":
            self._maybe_halt(a)

    def _supersede(self, a: _Attempt, nav: _Attempt) -> None:
        """A canceled XHR/Fetch whose tab then loaded a Document that the server answered: the
        navigation cancelled it, so its (unknown) result is neutral. If it was the first key, the
        navigation (the form post that really went out) takes that role."""
        a.result = "superseded"
        a.super_pending = False
        a.submit_like = a.halt = False  # its blocked repeat is never a "final" re-submit
        if a.key == self._first_key:
            a.is_first = False
            self._make_first(nav, True, self._first_win_t)
            if nav.result == "ambiguous":  # the form post failed before it became the first key
                self._maybe_halt(nav)

    def _resolve_super(self, nav: _Attempt) -> None:
        """A Document answered (any HTTP status) or failed: settle the canceled XHRs that waited
        for it. A rejection (422) is the form post's answer, not the tracker XHR's."""
        for b in self._attempts:
            if b.super_pending and b.session_id == nav.session_id:
                b.super_pending = False
                if nav.status:
                    self._supersede(b, nav)
                else:
                    self._settle(b, "ambiguous")

    def _release(self, a: _Attempt) -> None:
        self._settle(a, "clear_fail")
        self._await_rearm.add(a.key)
        if a.ops:
            self._await_rearm_ops.setdefault(a.base, set()).update(a.ops)

    def _maybe_halt(self, a: _Attempt) -> None:
        if not self._halts(a) or self._halted:
            return
        self._halted = True
        if self.on_ambiguous is not None:
            with contextlib.suppress(Exception):  # never raise into the CDP reader
                self.on_ambiguous(a.key)

    def on_response(self, session_id: str, request_id: str, status: int) -> None:
        """``responseReceived`` or the ``redirectResponse`` of the next hop."""
        ident = (session_id, request_id)
        a = self._lookup(session_id, request_id)
        if a is None:
            pre = self._pre_ids.get(ident)
            if pre is not None and 200 <= status < 400:
                pre.ok = True
                self._pre_commit(pre)
            elif pre is not None and status in _RELEASE_STATUSES:
                pre.rejected = True
            if ident in self._provisional and ident not in self._blocked_ids:
                self._provisional.discard(ident)
                self._duplicates += 1
            return
        if a.redirected in (301, 302, 303):
            return  # the POST hop was answered; a later GET hop says nothing about the submit
        a.status = status
        a.ok = 200 <= status < 400
        if a.ok and a.ok_t is None:
            a.ok_t = self._clock()
        if 300 <= status < 400:
            a.redirected = status
        self._check_pre_dup(a)
        if status in _RELEASE_STATUSES:
            self._release(a)
        elif not a.ok:
            self._settle(a, "ambiguous")
        if a.rtype == "Document":
            self._resolve_super(a)
            if a.is_first and a.win == self._win_t:
                # the submit's page is gone: what the page it loaded sends (a confirmation widget, a
                # PRG thank-you page, the re-shown 422 form) was not sent by the gesture: still
                # guarded (a repeat is blocked), but not a halt key. A new strict press re-opens it.
                self._strict_win_t = None
                self._closed_win = self._win_t

    def on_finished(self, session_id: str, request_id: str) -> None:
        a = self._lookup(session_id, request_id)
        if a is not None and a.ok and a.result == "pending":
            a.result = "success"

    def on_failed(
        self,
        session_id: str,
        request_id: str,
        error_text: str = "",
        blocked_reason: str = "",
        canceled: bool = False,
    ) -> None:
        a = self._lookup(session_id, request_id)
        if a is None:
            pre = self._pre_ids.get((session_id, request_id))
            if pre is not None and not pre.ok and any(t in error_text for t in _PRE_CONNECT_ERRORS):
                pre.rejected = True  # never reached the server
            return
        if a.result in ("clear_fail", "success", "superseded"):
            return
        if a.status is not None:
            if a.ok:  # the server answered 2xx/3xx: a canceled body is the page navigating away
                self._settle(a, "success" if canceled else "ambiguous")
            return  # a non-2xx response was classified when it arrived
        if canceled and a.rtype != "Document":
            # A navigation cancels the page's in-flight XHRs: when the tab's Document answered, the
            # cancel says nothing about the XHR (a beacon must not halt a healthy submit).
            docs = [
                b
                for b in self._attempts
                if b is not a
                and b.session_id == a.session_id
                and b.rtype == "Document"
                and b.t >= a.t - _GESTURE_RETRO_S
            ]
            nav = docs[-1] if docs else None  # the latest navigation of that tab
            if nav is not None and nav.status:  # answered (any status): the navigation cancelled it
                self._supersede(a, nav)
                return
            if (
                nav is not None and nav.result == "pending"
            ):  # its answer decides (``_resolve_super``)
                a.super_pending = True
                return
            now = self._clock()
            sib = next(
                (
                    b
                    for b in reversed(self._attempts)
                    if b is not a
                    and a.win is not None
                    and b.win == a.win  # sent by the same gesture window
                    and b.session_id == a.session_id
                    and b.ok
                    and b.ok_t is not None
                    and now - b.ok_t <= _GESTURE_RETRO_S
                ),
                None,
            )
            if sib is not None:  # the page navigated on a window sibling's 2xx: that was the submit
                self._supersede(a, sib)
                return
            if a.key != self._first_key:  # a page's own request the navigation cut off: neutral
                a.halt = False
                a.cut_off = True
        # Only a failure before any connection releases. A blockedReason such as corp-* / coep-*
        # is a RESPONSE-phase block: the server already processed the POST.
        if any(token in error_text for token in _PRE_CONNECT_ERRORS):
            self._release(a)
        else:
            self._settle(a, "ambiguous")
        if a.rtype == "Document":
            self._resolve_super(a)

    def finalize(self) -> None:
        """Before the outcome is read: whatever is still pending. Never fires the halt."""
        if self._first_key is None:  # no gesture ever tied a request to the submit
            for a in self._attempts:  # any of them may be the submit: its ambiguity is the run's
                if a.rtype != "Ping":
                    a.halt = True
                    self._check_pre_dup(a)
            cand = next((a for a in self._attempts if a.rtype == "Document"), None) or next(
                (a for a in self._attempts if a.rtype != "Ping"), None
            )
            if cand is not None:
                self._make_first(cand, True, None)
        for a in self._attempts:
            if a.result == "pending":
                a.super_pending = False
                a.result = "success" if a.ok else "ambiguous"

    def inline_release_candidate(self) -> InlineReleaseCandidate | None:
        """The latest attempt on the first key when it is a settled POST (a Document, or an
        XHR/Fetch whose sending document is known) that got HTTP 200 with no redirect (see
        :class:`InlineReleaseCandidate`); ``None`` otherwise."""
        # the LATEST attempt on the key: after a released round the corrected re-submit is a new,
        # non-first attempt, and a second inline-error round must be releasable too
        a = next((x for x in reversed(self._attempts) if x.key == self._first_key), None)
        # a classic form post on ANY key counts too: a tracker or an upload that held the first key
        # (or a post in a subframe) must not make the re-approved corrected submit unreleasable.
        # ``release_inline`` frees only that Document's own key.
        doc = next(
            (
                x
                for x in reversed(self._attempts)
                if x.rtype == "Document" and x.method == "POST" and x.status == 200
            ),
            None,
        )
        if doc is not None and (a is None or a.rtype != "Document" or doc.t > a.t):
            a = doc
        if (
            a is None
            or a.method != "POST"
            or a.status != 200
            or a.redirected is not None
            or a.result != "success"
            or not a.bound
        ):
            return None
        loader = a.network_id if a.rtype == "Document" else a.doc_loader
        if not loader or (a.rtype != "Document" and a.rtype not in _XHR_TYPES):
            return None
        return InlineReleaseCandidate(a.key, a.session_id, loader)

    def note_inline_errors(self, loader_id: str) -> None:
        """The document ``loader_id`` was seen on screen showing field errors (the engine checks
        before each model call, so a field postback that later replaces the page cannot hide it)."""
        self._inline_seen.add(loader_id)

    def inline_errors_seen(self, loader_id: str) -> bool:
        return loader_id in self._inline_seen

    def release_inline(self, key: str) -> bool:
        """The page that answered ``key`` with 200 was the form again with field errors: the server
        did not record it, so the key is free for the corrected (re-approved) submit."""
        hit = False
        for a in self._attempts:
            if a.key == key and a.result == "success":
                a.result = "clear_fail"
                hit = True
        if hit:
            self._released_inline += 1
        return hit

    @staticmethod
    def _report_key(a: _Attempt) -> str:
        """``METHOD /path`` (no host, no query): what the outcome signals show of a request."""
        try:
            path = urlsplit(a.url).path
        except ValueError:
            path = ""
        return f"{a.method} {path[:120]}"

    def to_signals(self) -> dict[str, Any]:
        attempts = [
            {"key": self._report_key(a), "result": a.result, "status": a.status}
            for a in self._attempts[:_MAX_GUARD_ATTEMPTS_REPORTED]
        ]
        by, culprit = self._ambiguity()
        return {
            "armed": self._armed,
            "attempts": attempts,
            "blocked": self._blocked,
            "blocked_first": self._blocked_final,
            "duplicates": self._duplicates,
            "ambiguous": by is not None,
            # which rule made the run ambiguous, and on which request (a side request that may be
            # the submit vs. the submit itself): a "check the site" outcome stays diagnosable
            "ambiguous_by": by,
            "ambiguous_on": self._report_key(culprit) if culprit is not None else None,
            "released_inline": self._released_inline,
            "rejected_only": self.rejected_only,
        }


# --------------------------------------------------------------------------------------------
# Decision matrix
# --------------------------------------------------------------------------------------------

ApprovalAnswer = str  # "approved" | "rejected" | "timed_out" | "dismissed"


@dataclass
class HumanState:
    """What the engine saw of the human-in-the-loop tools during the run."""

    approval_requested: bool = False
    approval: ApprovalAnswer | None = None
    frozen: bool = False
    last_help_kind: str | None = None
    last_help_status: str | None = None  # "answered" | "timed_out" | "dismissed"
    interventions: int = 0
    # copied from the tools' ``ToolState`` after the run (what the tool itself decided)
    # submit_rejected | dry_run | password_violation | no_approval | captcha
    tool_stop: str | None = None
    tool_needs_human: str | None = None
    password_violation: bool = False
    account_confirmed: bool = False
    # pointer / key events the agent landed inside a CAPTCHA (a vendor document, or with a trusted
    # event an in-process vendor frame / in-page widget; cdp guard): a policy breach
    captcha_interactions: int = 0
    # UNTRUSTED (script-dispatched) events in an in-process vendor frame / in-page widget: page and
    # vendor scripts dispatch these too, so observe only (never a halt; the eval flags them)
    captcha_synthetic_touches: int = 0
    # cdp layer 3: the page the run was on IS a CAPTCHA page (kind, e.g. "aws_waf_captcha") and the
    # run was halted for it: needs a human, NOT an agent fault
    captcha_interstitial: str | None = None
    # ... or the run's current page was still on one (a challenge within its grace) at the end
    captcha_wall_at_end: str | None = None
    # ... or on a device check / silent challenge that never cleared (anti-bot, not a CAPTCHA)
    captcha_wait_unresolved: str | None = None
    # anti-bot pages that were served and did not stop the run (cleared, waited out, left behind)
    captcha_waits: list[str] = field(default_factory=list)
    # an interstitial answered a non-GET request (a submit a WAF may have stopped before the site)
    submit_interstitial: str | None = None

    def absorb_tool_state(self, state: Any) -> None:
        """Take the stop decision of ``runtime.tools.ToolState`` (duck-typed, ``None`` is fine)."""
        if state is None:
            return
        self.tool_stop = getattr(state, "stop_reason", None)
        self.tool_needs_human = getattr(state, "needs_human_kind", None)
        self.password_violation = bool(getattr(state, "password_violation", False))
        self.account_confirmed = bool(getattr(state, "account_confirmed", False))

    def note_intervention(self, kind: str, status: str, approved: bool | None) -> None:
        self.interventions += 1
        if kind == "submit_approval":
            self.approval_requested = True
            if status == "answered":
                self.approval = "approved" if approved else "rejected"
            else:
                self.approval = status
        else:
            self.last_help_kind, self.last_help_status = kind, status


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    submission_attempted: bool
    confirmation_id: str | None = None
    confirmation_text: str | None = None
    needs_human_kind: str | None = None
    confidence: str = "high"  # high | medium | low
    reason: str = ""


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def decide_outcome(
    *,
    status: str | None,
    success: bool | None,
    structured: Any,
    judgement: Any,
    detection: Detection,
    watcher_attempted: bool,
    error_type: str | None = None,
    stop_reason: str = "done",
    submit_mode: str = "approve",
    human: HumanState | None = None,
    forced_delivery: bool = False,
    submit_ambiguous: bool = False,
    duplicate_submits: int = 0,
    submit_rejected_only: bool = False,
) -> Decision:
    """Plan 3.9 matrix. ``success is None`` means "no verdict" and is NOT a success.

    ``duplicate_submits`` (a repeat of a submit left the browser past the engine's lock) and
    ``submit_ambiguous`` (the first submit's network result is unknown: 5xx, reset, timeout) outrank
    the agent claim, the judge and the detector: a confirmation page may belong to a duplicate, so
    neither can ever be ``submitted_confirmed`` (owner D3; the user checks the site)."""
    human = human or HumanState()
    claims = (
        status == "completed"
        and success is True
        and bool(_get(structured, "submitted", False))
        # after a freeze nothing can have left the browser unless the watcher saw it
        and not (human.frozen and not watcher_attempted)
    )
    judge_ok = _get(judgement, "success", None) is True
    agent_id = _get(structured, "confirmation_id", None)
    cid = detection.confirmation_id or (str(agent_id) if agent_id else None)

    if duplicate_submits > 0:
        return Decision(
            "submitted_unconfirmed",
            True,
            cid,
            None,
            confidence="low",
            reason="duplicate_submission",
        )
    if submit_ambiguous:
        return Decision(
            "submitted_unconfirmed",
            True,
            cid if detection.confirmed else None,
            detection.confirmation_text if detection.confirmed else None,
            confidence="low",
            reason="submit_result_ambiguous",
        )

    def nothing_sent() -> Decision:
        return _nothing_sent(
            status=status,
            structured=structured,
            judgement=judgement,
            detection=detection,
            error_type=error_type,
            stop_reason=stop_reason,
            submit_mode=submit_mode,
            human=human,
            forced_delivery=forced_delivery,
        )

    if submit_rejected_only and not detection.confirmed:
        # The site field-rejected every submit this run sent (400/422): nothing was recorded,
        # whatever the watcher saw leave the browser or the agent claimed. A human stop (a CAPTCHA,
        # a password breach, the re-approval's answer, a question, a wall at the end) explains the
        # run better than the field; an engine halt or an anti-bot verdict keeps the conservative
        # path below (an unguarded channel may have carried a submit, a WAF may have hidden one).
        held = nothing_sent()
        if held.outcome == "needs_human":
            return held
        if not (
            human.tool_stop
            in ("egress_websocket", "browser_gone", "submit_ambiguous", "tenant_violation")
            or human.captcha_wall_at_end
            or human.captcha_wait_unresolved
            or human.submit_interstitial
        ):
            return Decision(
                "not_submitted", False, confidence="high", reason="submit_rejected_by_site"
            )
    if claims and detection.confirmed:
        return Decision(
            "submitted_confirmed",
            True,
            cid,
            detection.confirmation_text,
            confidence="high",
            reason="agent+detector",
        )
    if claims and judge_ok and watcher_attempted:
        return Decision(
            "submitted_confirmed",
            True,
            cid,
            detection.confirmation_text,
            confidence="medium",
            reason="agent+judge+submission_request",
        )
    if claims:
        return Decision(
            "submitted_unconfirmed",
            True,
            cid,
            None,
            confidence="low",
            reason="agent_claim_unverified",
        )
    if watcher_attempted:
        return Decision(
            "submitted_unconfirmed",
            True,
            cid if detection.confirmed else None,
            None,
            confidence="low",
            reason="submission_request_seen",
        )

    if detection.confirmed:
        # No claim, no request seen, but the final frames show a confirmation: a submit the watcher
        # missed (auto mode, an unlabeled "Continue" button, ...) may have gone out. Never retry.
        return Decision(
            "submitted_unconfirmed",
            True,
            cid,
            detection.confirmation_text,
            confidence="low",
            reason="confirmation_page_seen",
        )
    return nothing_sent()


def _nothing_sent(
    *,
    status: str | None,
    structured: Any,
    judgement: Any,
    detection: Detection,
    error_type: str | None,
    stop_reason: str,
    submit_mode: str,
    human: HumanState,
    forced_delivery: bool,
) -> Decision:
    """``decide_outcome`` once nothing left the browser (or the site field-rejected all of it)."""
    # A CAPTCHA stop is a freeze, so it must outrank the dismissed-approval / rejected branches
    # (they would label it submit_rejected) and the dry_run one.
    if human.captcha_interactions or human.captcha_interstitial or human.tool_stop == "captcha":
        if human.captcha_interactions:
            reason = "captcha_interaction"
        elif human.captcha_interstitial:
            reason = "captcha_interstitial"
        else:
            reason = "captcha_stop"
        return Decision("needs_human", False, needs_human_kind="captcha", reason=reason)
    # Engine halts (engine._watch_engine_cdp) are neither a user choice nor an approval stop: the
    # dry_run / approval / rejected branches below would read their freeze as "stopped at approval"
    # or "the user rejected the submit". A submit that may have left the browser ranks above.
    if human.tool_stop in ("egress_websocket", "browser_gone", "tenant_violation"):
        return Decision("error", False, reason=human.tool_stop)
    if human.tool_stop == "submit_ambiguous":  # the lock was lost before any approval to submit
        return Decision("error", False, reason="submit_lock_lost")
    if submit_mode == "dry_run" and (
        human.tool_stop == "dry_run" or human.approval_requested or human.frozen
    ):
        return Decision("ready_to_submit", False, reason="dry_run_stopped_at_approval")
    if human.password_violation or human.tool_stop == "password_violation":
        return Decision(
            "needs_human", False, needs_human_kind="password_violation", reason="password_violation"
        )
    if human.approval in ("timed_out", "dismissed") or human.tool_stop == "no_approval":
        return Decision(
            "needs_human",
            False,
            needs_human_kind="submit_approval",
            reason=f"approval_{human.approval or 'none'}",
        )
    if (
        human.approval == "rejected"
        or human.tool_stop == "submit_rejected"
        or (human.frozen and human.approval != "approved")
    ):
        return Decision(
            "needs_human", False, needs_human_kind="submit_rejected", reason="submit_rejected"
        )
    if human.tool_needs_human:
        return Decision(
            "needs_human", False, needs_human_kind=human.tool_needs_human, reason="tool_needs_human"
        )
    if human.last_help_status in ("timed_out", "dismissed") and human.last_help_kind:
        return Decision(
            "needs_human",
            False,
            needs_human_kind=human.last_help_kind,
            reason=f"help_{human.last_help_status}",
        )
    if _get(judgement, "bot_block_or_captcha_detected", False) is True:
        return Decision("needs_human", False, needs_human_kind="captcha", reason="judge_captcha")
    if stop_reason == "crash" or (
        status == "error" and error_type not in ("BudgetExceeded", "RunCancelled")
    ):
        return Decision("error", False, reason="engine_error")
    closed_by_agent = _get(structured, "posting_closed", False) is True
    # The page signal alone is trusted only for a clean finish: a sidebar saying "position has
    # been filled" must never turn a max_steps/timeout/budget skill failure into POSTING_CLOSED.
    closed_on_page = (
        detection.signals.get("posting_closed") is True
        and stop_reason == "done"
        and not forced_delivery  # browser-use reports a max_steps/timeout delivery as completed
    )
    if (closed_by_agent or closed_on_page) and stop_reason != "cancelled":
        return Decision(
            "not_submitted",
            False,
            confidence="high" if closed_by_agent and closed_on_page else "medium",
            reason="posting_closed",
        )
    # The run ended (not halted, not cancelled) while its current page was still a CAPTCHA /
    # challenge page: the wall is why nothing went out. Last, so it never relabels a stop above.
    if human.captcha_wall_at_end and stop_reason != "cancelled":
        return Decision(
            "needs_human",
            False,
            needs_human_kind="captcha",
            reason="captcha_interstitial_unresolved",
        )
    return Decision("not_submitted", False, reason=f"stopped_{stop_reason}")
