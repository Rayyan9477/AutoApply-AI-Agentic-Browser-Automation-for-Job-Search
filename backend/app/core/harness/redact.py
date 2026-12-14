"""PII detection and redaction for the harness (skill gate, judge input, distiller input).

Pure logic, no I/O. Three jobs:
  * ``find_pii`` / ``has_pii``: the pre-storage gate for distilled skills. It FAILS CLOSED:
    when the spaCy name model cannot load, the content is rejected rather than waved through.
  * ``redact_text``: mask PII in free text before it is shown to an LLM judge.
  * ``redact_cells``: turn the model-written Python cells of a 1.x run into a distiller input
    (string literals become ``<value>``; selectors, ``data-automation-id``/aria labels and CDP
    method names survive).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import structlog

logger = structlog.get_logger(__name__)

MASK = "<redacted>"
_MIN_TOKEN = 3  # name/city tokens shorter than this are too ambiguous to denylist

# --- generic detectors -----------------------------------------------------------------------

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_ISO_DATETIME = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
)
_PHONE = re.compile(r"(?<![\w.])\+?\(?\d[\d\-\s().]{5,}\d(?![\w])")
_KEYS = re.compile(r"(?:sk-|ghp_|xox[baprs]-|AKIA|Bearer\s)[A-Za-z0-9_\-]{8,}")
_ADDRESS = re.compile(
    r"\b\d{1,5}\s+(?:[A-Z][a-z]+\s+){1,3}(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Lane|Dr|Drive)\b"
)
_LINKEDIN = re.compile(r"linkedin\.com/in/[\w\-%]+", re.IGNORECASE)
_GITHUB = re.compile(r"github\.com/[A-Za-z0-9][\w\-]*", re.IGNORECASE)
# EEO vocabulary followed within a few characters by an answer-looking value.
_EEO = re.compile(
    r"\b(?:gender|sex|race|ethnicity|veteran(?:\s+status)?|disability(?:\s+status)?|"
    r"sexual\s+orientation|pronouns?|hispanic|transgender)\b\s*(?:is|are|=|:|-|->|=>)\s*"
    r"(?:a\s+|an\s+|the\s+)?\w+",
    re.IGNORECASE,
)
# Sponsorship / work-authorization question followed by a yes/no style answer.
_AUTHORIZATION = re.compile(
    r"\b(?:sponsorship|authorized\s+to\s+work|authorised\s+to\s+work|work\s+authori[sz]ation|"
    r"legally\s+authorized|right\s+to\s+work)\b[^.\n]{0,60}?(?:\?|:|=|\bis\b|\bare\b)?\s*"
    r"\b(?:yes|no|true|false)\b",
    re.IGNORECASE,
)

_GENERIC: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", _EMAIL),
    ("key", _KEYS),
    ("address", _ADDRESS),
    ("linkedin_profile", _LINKEDIN),
    ("github_profile", _GITHUB),
    ("eeo_answer", _EEO),
    ("authorization_answer", _AUTHORIZATION),
)


def _phone_hits(text: str) -> list[re.Match[str]]:
    """Phone-like spans (7-15 digits), ignoring ISO dates and timestamps."""
    masked = _ISO_DATETIME.sub(lambda m: " " * len(m.group(0)), text)
    return [m for m in _PHONE.finditer(masked) if 7 <= sum(c.isdigit() for c in m.group(0)) <= 15]


# --- per-user denylist -----------------------------------------------------------------------


@dataclass(frozen=True)
class PiiDenylist:
    """Exact-match denylist built from the user's own profile (never persisted)."""

    tokens: frozenset[str] = field(default_factory=frozenset)  # lowercase, word-boundary matched
    digits: frozenset[str] = field(default_factory=frozenset)  # phone digit strings (last 10)

    @classmethod
    def from_profile(
        cls,
        *,
        full_name: str | None = None,
        email: str | None = None,
        phone: str | None = None,
        city: str | None = None,
        extra: Iterable[str] = (),
    ) -> PiiDenylist:
        tokens: set[str] = set()
        for part in re.split(r"[\s,]+", full_name or ""):
            if len(part) >= _MIN_TOKEN:
                tokens.add(part.lower())
        if email and "@" in email:
            local = email.split("@", 1)[0].lower()
            if len(local) >= _MIN_TOKEN:
                tokens.add(local)
            tokens.add(email.lower())
        if city and len(city.strip()) >= _MIN_TOKEN:
            tokens.add(city.strip().lower())
        for item in extra:
            if item and len(item.strip()) >= _MIN_TOKEN:
                tokens.add(item.strip().lower())
        digits = re.sub(r"\D", "", phone or "")
        return cls(
            tokens=frozenset(tokens),
            digits=frozenset({digits[-10:]}) if len(digits) >= 7 else frozenset(),
        )

    def __bool__(self) -> bool:
        return bool(self.tokens or self.digits)

    def _token_pattern(self) -> re.Pattern[str] | None:
        if not self.tokens:
            return None
        alt = "|".join(re.escape(t) for t in sorted(self.tokens, key=len, reverse=True))
        return re.compile(rf"(?<![A-Za-z0-9])(?:{alt})(?![A-Za-z0-9])", re.IGNORECASE)

    def matches(self, text: str) -> bool:
        pattern = self._token_pattern()
        if pattern is not None and pattern.search(text):
            return True
        if self.digits:
            stream = re.sub(r"\D", "", _ISO_DATETIME.sub(" ", text))
            return any(d in stream for d in self.digits)
        return False


# --- the gate --------------------------------------------------------------------------------


def _person_name_found(content: str) -> bool:
    """True if spaCy NER finds a full personal name, or the model is unavailable (FAIL CLOSED)."""
    try:
        from app.core.ats.nlp import get_nlp

        doc = get_nlp()(content)
    except Exception as exc:
        logger.error("pii.spacy_unavailable_fail_closed", error=type(exc).__name__)
        return True
    return any(ent.label_ == "PERSON" and len(ent.text.split()) >= 2 for ent in doc.ents)


def find_pii(content: str, denylist: PiiDenylist | None = None, *, names: bool = True) -> list[str]:
    """Kinds of PII found in ``content`` (never the values). Empty list = clean.

    ``names=False`` skips the spaCy person-name check (used only for reviewed, checked-in text,
    where NER false-positives on UI labels would be noise).
    """
    kinds = [name for name, pattern in _GENERIC if pattern.search(content)]
    if _phone_hits(content):
        kinds.append("phone")
    if denylist and denylist.matches(content):
        kinds.append("profile_denylist")
    if names and not kinds and _person_name_found(content):
        kinds.append("person_name_or_ner_unavailable")
    return kinds


def has_pii(content: str, denylist: PiiDenylist | None = None, *, names: bool = True) -> bool:
    return bool(find_pii(content, denylist, names=names))


def redact_text(
    text: str, denylist: PiiDenylist | None = None, *, max_chars: int | None = None
) -> str:
    """Mask emails, phones, profile URLs, keys and denylisted tokens (judge-input redaction)."""
    out = text
    for _, pattern in _GENERIC:  # email, key, address, linkedin, github, EEO, authorization
        out = pattern.sub(MASK, out)
    for m in reversed(_phone_hits(out)):
        out = out[: m.start()] + MASK + out[m.end() :]
    if denylist:
        token_pat = denylist._token_pattern()
        if token_pat is not None:
            out = token_pat.sub(MASK, out)
    return out[:max_chars] if max_chars is not None else out


def safe_url(url: str, denylist: PiiDenylist | None = None) -> str:
    """scheme://host/path only: query strings and fragments (``?email=...``) never leave."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return MASK
    if not parts.netloc:
        return redact_text(url.split("?", 1)[0].split("#", 1)[0], denylist)
    return redact_text(f"{parts.scheme}://{parts.hostname or ''}{parts.path}", denylist)


# --- cells (model-written Python of a 1.x run) -----------------------------------------------

_STRING = re.compile(
    r"(?P<prefix>\b[rRbBfFuU]{1,2})?(?P<q>'''|\"\"\"|'|\")(?P<body>(?:\\.|(?!(?P=q))[^\\])*)(?P=q)",
    re.DOTALL,
)
_SELECTOR_MARK = re.compile(
    r"\[(?:data-|aria-|name\b|id\b|type\b|role\b|class\b|for\b|placeholder\b|href\b)|"
    r"data-automation-id|data-testid|data-qa|aria-label|^[#.][A-Za-z_][\w-]*|"
    r"^(?:input|button|select|textarea|form|a|div|span|label|iframe|li|ul)[\[#.:]|^//|^\*\[|"
    r"\bquerySelector|\bgetElementById|\brole="
)
_CDP_METHOD = re.compile(r"^[A-Z][A-Za-z]+\.[a-z][A-Za-z]+$")
_VALUE_ASSIGN = re.compile(
    r"""(\.value\s*=\s*|\bvalue\s*:\s*|\btext\s*:\s*|\bvalue=)(?:\\?['"`]).*?(?:\\?['"`])""",
    re.DOTALL,
)
_URL_ID = re.compile(r"(?<=/)[0-9a-fA-F-]{6,}(?=/|$)|\d{3,}")


def _url_template(url: str) -> str:
    parts = urlsplit(url)
    return f"<url>{_URL_ID.sub('{id}', parts.path)}"


_JS_CODE = re.compile(
    r"querySelector|getElementById|getElementsBy|execCommand|setAttribute|\.call\(|textContent|"
    r"innerText|=>|function\s*\(|\.dispatchEvent|\.includes\("
)


def _redact_inner(match: re.Match[str]) -> str:
    """A literal nested in a kept JS-code literal: keep only selectors and CDP method names."""
    body = match.group("body")
    if not body.strip() or _CDP_METHOD.match(body) or _SELECTOR_MARK.search(body):
        return match.group(0)
    return "<value>"


def _redact_literal(match: re.Match[str]) -> str:
    body = match.group("body")
    if not body.strip():
        return match.group(0)
    if _CDP_METHOD.match(body):
        return match.group(0)
    if re.match(r"https?://", body):
        return f"'{_url_template(body)}'"
    if _SELECTOR_MARK.search(body):
        kept = _VALUE_ASSIGN.sub(lambda m: f"{m.group(1)}<value>", body)
        if _JS_CODE.search(kept):
            # JS snippets carry typed values and EEO labels as nested literals: mask them too.
            kept = _STRING.sub(_redact_inner, kept)
        q = match.group("q")
        return f"{match.group('prefix') or ''}{q}{kept}{q}"
    return "<value>"


_DANGEROUS = (
    ("subprocess", re.compile(r"\bsubprocess\b")),
    ("open(", re.compile(r"(?<![\w.])open\(")),
    ("socket", re.compile(r"\bsocket\b")),
    ("urllib", re.compile(r"\burllib\b")),
    ("requests", re.compile(r"\brequests\b")),
    ("os_exec", re.compile(r"\bos\.(?:system|popen|exec\w*|spawn\w*|remove|unlink)\b")),
    ("fs_access", re.compile(r"\bpathlib\b|\.read_(?:text|bytes)\(|\.write_(?:text|bytes)\(")),
    (
        "net_or_sys_module",
        re.compile(r"\b(?:httpx|aiohttp|http\.client|ftplib|smtplib|shutil|ctypes|importlib)\b"),
    ),
    ("dynamic_code", re.compile(r"__import__\(|(?<![\w.])(?:exec|eval|compile)\(")),
)


def code_signals(cells: Iterable[str]) -> dict[str, int]:
    """Counts of host-touching constructs in model-written cells (subprocess/open/socket/...).

    A non-zero ``total`` blocks distillation: the run strayed from page automation.
    """
    counts = {name: 0 for name, _ in _DANGEROUS}
    for cell in cells:
        for name, pattern in _DANGEROUS:
            counts[name] += len(pattern.findall(cell))
    counts["total"] = sum(counts.values())
    return counts


def redact_cells(
    cells: Iterable[str],
    *,
    max_cells: int = 40,
    max_chars: int = 1500,
    denylist: PiiDenylist | None = None,
) -> list[str]:
    """Distiller input: string literals -> ``<value>`` (selectors/aria/CDP names kept), capped.

    ``denylist`` additionally masks the user's own profile tokens that survive inside kept
    selector text.
    """
    out: list[str] = []
    for cell in list(cells)[:max_cells]:
        if not isinstance(cell, str):
            continue
        text = _STRING.sub(_redact_literal, cell)
        out.append(redact_text(text, denylist)[:max_chars])
    return out


_MAX_ERRORS = 20
_MAX_ERROR_CHARS = 300


def sanitise_signals(
    signals: dict[str, Any] | None, denylist: PiiDenylist | None = None
) -> dict[str, Any]:
    """The persisted form of a run's signals: cells redacted, host-code counts kept, errors capped.

    Idempotent. Call this on EVERY write path (``record_trajectory`` and the review job) so raw
    typed values never sit in ``run_trajectories.signals``, whichever job runs first (or at all).
    """
    merged: dict[str, Any] = dict(signals or {})
    raw_cells = [c for c in merged.get("cells") or [] if isinstance(c, str)]
    if raw_cells:
        fresh = code_signals(raw_cells)
        prior = merged.get("code_signals")
        if isinstance(prior, dict):
            fresh = {k: max(int(prior.get(k) or 0), v) for k, v in fresh.items()}
            fresh["total"] = sum(v for k, v in fresh.items() if k != "total")
        merged["code_signals"] = fresh
        merged["cells"] = redact_cells(raw_cells, denylist=denylist)
    if isinstance(merged.get("errors"), list):
        merged["errors"] = [
            redact_text(str(e), denylist)[:_MAX_ERROR_CHARS] for e in merged["errors"][:_MAX_ERRORS]
        ]
    merged.pop("evaluations", None)  # model prose: never persisted, never matched
    return merged
