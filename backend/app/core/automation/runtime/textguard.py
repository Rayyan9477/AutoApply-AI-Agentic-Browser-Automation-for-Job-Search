"""Pure text guards shared by the in-process tools and the isolation parent (stdlib only).

The parent must never import ``browser_use``, so the intervention gates it applies to untrusted
child frames live here (``tools.py`` keeps its own copies; a parity test pins them together).
"""

from __future__ import annotations

import fnmatch
import re
import unicodedata
from collections.abc import Sequence


def norm(text: str) -> str:
    """NFKD, casefold, strip combining marks and format chars."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(
        c for c in decomposed if not unicodedata.combining(c) and unicodedata.category(c) != "Cf"
    )


_PASSWORD_STEMS = (
    r"password|passwd|passphrase|pass[\s_-]*(?:word|wd|phrase)|contrasena|mot de passe|mdp|"
    r"passwort|kennwort|senha|parola d.ordine|wachtwoord|sifre|пароль|كلمة المرور|كلمة السر|"
    "密码|パスワード|暗証|비밀번호|पासवर्ड"
)
_PASSWORD = re.compile(norm(_PASSWORD_STEMS))
_TWO_FACTOR_PHRASES = re.compile(
    norm(
        r"(?:one[\s-]*time|temporary|single[\s-]*use|verification|security)\s+"
        r"(?:password|passcode|code)|\b(?:t?otp)\b|mot de passe à usage unique|"
        r"einmalpasswort|contraseña de un solo uso|contraseña temporal"
    )
)


APPROVAL_NEUTRAL_PROMPT = (
    "The form is complete and ready to submit. Review the page in the screenshot before approving."
)


def mentions_password(kind: str, prompt: str) -> bool:
    text = norm(prompt)
    if kind in {"2fa", "verification"}:
        text = _TWO_FACTOR_PHRASES.sub(" ", text)
    return _PASSWORD.search(text) is not None


def host_allowed(host: str, patterns: Sequence[str]) -> bool:
    """True when ``host`` matches an allowed-domain pattern (scheme and port are ignored).

    ``*.x.y`` matches ``x.y`` and every subdomain; a bare ``x.y`` matches exactly; an optional
    ``http://`` / ``https://`` / ``http*://`` prefix and a ``:port`` are stripped first.
    """
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    for raw in patterns:
        p = raw.strip().lower()
        if "://" in p:
            p = p.split("://", 1)[1]
        p = p.partition("/")[0].partition(":")[0]
        if not p:
            continue
        if p in ("*", h):
            return True
        if p.startswith("*.") and "*" not in p[2:]:
            if h == p[2:] or h.endswith(p[1:]):
                return True
        elif p.count("*") == 1 and not p.endswith(".*") and fnmatch.fnmatchcase(h, p):
            return True
    return False
