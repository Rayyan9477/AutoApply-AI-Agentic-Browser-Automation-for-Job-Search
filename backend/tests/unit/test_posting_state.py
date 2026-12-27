"""The single definition of 'the posting says it is closed' (shared by preflight + engine)."""

import pytest

from app.core.automation import preflight
from app.core.automation.posting_state import says_closed

_TRUE = [
    "This job is no longer accepting applications. The position has been filled.",
    "This Job Is No Longer Accepting Applications",
    "The position has been filled.",
    "Sorry, this posting has expired.",
    "Applications for this role are closed",
    "This vacancy has been removed",
    "We are no longer taking candidates",
]
_FALSE = [
    "Closed Co Careers Support Engineer Apply now",
    "Our office is closed on public holidays.",
    "Applications close on 15 January 2027.",
    "We are no longer accepting applications by email; please use the form below.",
    "Closed captions are available",
    "Senior Engineer, Closed-Loop Controls",
    "This job is closed to agencies; direct applicants welcome",
    "We will contact shortlisted candidates once applications have closed.",
    "Interviews will be scheduled after applications have closed on 30 January.",
    "If this position has been filled, we will keep your CV on file.",
    "This role was filled internally last year; we are hiring again.",
    "",
]


@pytest.mark.parametrize("text", _TRUE)
def test_closed_phrases_match(text: str) -> None:
    assert says_closed(text) is True


@pytest.mark.parametrize("text", _FALSE)
def test_open_pages_do_not_match(text: str) -> None:
    assert says_closed(text) is False


def test_generic_phrases_count_only_in_headlines() -> None:
    assert says_closed("this listing has expired for reasons") is False
    assert says_closed("body text", headlines="Job expired") is True


@pytest.mark.parametrize("text", _TRUE + _FALSE)
def test_preflight_parity(text: str) -> None:
    assert preflight._closed_text(f"<html><body><p>{text}</p></body></html>") == says_closed(text)
