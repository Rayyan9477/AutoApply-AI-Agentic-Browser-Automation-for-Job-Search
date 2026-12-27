"""The test-bed egress ALLOWLIST (owner decision D2): ``egress_allowed`` reuses browser-use's own
``DomainRules`` (lazy import) so it can never drift from the Guard's matching, keeps the private /
metadata denylist first, and is only ever consulted in a test-bed run (see test_cdp_egress_gate)."""

from __future__ import annotations

import pytest

from app.core.automation.runtime.egress import egress_allowed

ALLOWED = ("*.northgate.test", "*.gh-hosted.test")


@pytest.mark.parametrize(
    "url",
    [
        "http://jobs.northgate.test:55449/out/88",
        "http://northgate.test/",  # the apex of '*.d'
        "http://job-boards.gh-hosted.test:1/_tb/tb.js",
        "data:text/plain,x",
        "blob:http://jobs.northgate.test/0b1c",
        "about:blank",
        "chrome-error://chromewebdata/",
    ],
)
def test_allowlisted_and_hostless_schemes_pass(url: str) -> None:
    assert egress_allowed(url, ALLOWED, test_bed=True)


@pytest.mark.parametrize(
    "url",
    [
        "http://tracker.adnet.test:55449/px?e=page_view",
        "http://evilnorthgate.test/",  # label boundary, not a suffix match
        "http://northgate.test.evil.test/",
        "http://127.0.0.1:9/x",
        "http://169.254.170.2/v2/credentials",  # link-local stays denied even in the bed
        "file:///etc/passwd",
        "javascript:alert(1)",
        "",
    ],
)
def test_everything_else_is_denied(url: str) -> None:
    assert not egress_allowed(url, ALLOWED, test_bed=True)


def test_the_private_denylist_beats_a_permissive_pattern() -> None:
    assert not egress_allowed("http://169.254.170.2/", ("*",), test_bed=True)
    assert not egress_allowed("http://10.0.0.5/", ("10.0.0.5",), test_bed=False)
    assert not egress_allowed("http://metadata.google.internal/", ("*.internal",), test_bed=False)


def test_it_matches_exactly_as_browser_use_does() -> None:
    from browser_use.domains import DomainRules

    rules = DomainRules.of(ALLOWED, None, False)
    for url in (
        "http://jobs.northgate.test:55449/a",
        "https://northgate.test/",
        "http://evilnorthgate.test/",
        "http://tracker.adnet.test/px",
        "http://job-boards.gh-hosted.test/x",
    ):
        assert egress_allowed(url, ALLOWED, test_bed=True) == (rules.blocked(url) is None), url


def test_a_scheme_or_port_in_a_pattern_is_honoured_like_the_guard() -> None:
    patterns = ("https://*.northgate.test",)
    assert egress_allowed("https://jobs.northgate.test/a", patterns, test_bed=True)
    assert not egress_allowed("http://jobs.northgate.test/a", patterns, test_bed=True)
