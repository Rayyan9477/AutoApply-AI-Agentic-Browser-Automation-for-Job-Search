"""The ONE definition of "this job posting says it is closed" (pure, regex only, no I/O).

Shared by the static preflight (zero-LLM short-circuit) and the engine's confirmation detector
(the page the agent actually ended on), so both paths classify the same wording the same way.
"""

import re

# "... by email" and friends describe HOW to apply, not that the posting is closed.
_NOT_BY = r"(?!\s+(?:by|via|through|over|on)\s+(?:e-?mail|post|mail|phone|fax|paper)\b)"
# "closed to agencies" is a sourcing note, not a closed posting.
_NOT_TO = r"(?!\s+to\s+(?:agencies|recruiters|third[- ]part))"
# Specific enough to trust anywhere in the VISIBLE text. Expects LOWERCASED input.
CLOSED_BODY = re.compile(
    r"no longer (?:accepting|taking) (?:applications|candidates)" + _NOT_BY
    + r"|(?<!if )this (?:job|position|role|posting|vacancy) (?:is|has been|was) "
    + r"(?:no longer (?:available|open)|closed" + _NOT_TO + r"|removed)"
    + r"|(?<!if )this (?:job|position|role|posting|vacancy) (?:is|has been) filled"
    + r"|this (?:job )?posting has expired"
    + r"|(?<!if )(?<!if this )(?:position|job|role|vacancy) has been filled"
    + r"|(?<!once )(?<!after )(?<!when )(?<!if )(?<!until )"
    + r"applications? (?:for this (?:job|position|role) )?(?:is|are|has|have) closed"
)  # fmt: skip
# Generic phrases that also occur in prose: trusted only in the page's title or headings.
CLOSED_HEADLINE = re.compile(
    r"not accepting (?:any )?applications|(?:job|position|role|posting)(?: is)? closed|"
    r"no longer available|expired"
)


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def says_closed(visible: str, headlines: str = "") -> bool:
    """True when the page text says the posting is closed. Lowercases/collapses its input
    (the patterns are case-sensitive); the generic phrases count only in ``headlines``."""
    v, h = _norm(visible), _norm(headlines)
    return bool(CLOSED_BODY.search(v) or CLOSED_BODY.search(h) or CLOSED_HEADLINE.search(h))
