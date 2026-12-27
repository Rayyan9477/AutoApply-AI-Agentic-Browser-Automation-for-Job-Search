"""Egress block list: patterns for Network.setBlockedURLs + a pure-Python mirror."""

from __future__ import annotations

import re

import pytest

from app.core.automation.runtime.egress import egress_block_patterns, host_of, is_blocked_host


def _glob(pattern: str) -> re.Pattern[str]:
    """Chrome's setBlockedURLs syntax: ``*`` is the only wildcard ('[' is a literal)."""
    return re.compile("^" + ".*".join(re.escape(p) for p in pattern.split("*")) + "$")


def _blocked_by_patterns(url: str, *, test_bed: bool = False) -> bool:
    return any(_glob(p).match(url) for p in egress_block_patterns(test_bed=test_bed))


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.170.2/v2/credentials/abc",
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8000/",
        "http://localhost/admin",
        "http://localhost:5432",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://172.31.255.1/x",
        "http://redis.internal/",
        "http://redis.internal:6379/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://printer.local/",
        "http://[::1]:8080/",
        "http://[fd00:ec2::254]/latest/",
        "http://100.100.100.200/latest/",
    ],
)
def test_patterns_block_internal_targets(url: str) -> None:
    assert _blocked_by_patterns(url)
    assert _blocked_by_patterns(url, test_bed=True)


@pytest.mark.parametrize(
    "url",
    [
        "https://boards.greenhouse.io/acme/jobs/1",
        "https://acme.wd5.myworkdayjobs.com/en-US/x",
        "http://172.32.0.1/",  # public range
        "http://172.15.0.1/",
        "https://internalfoo.com/",
        "https://localhosting.example.com/",
        "https://www.local-news.com/",
    ],
)
def test_patterns_allow_public_sites(url: str) -> None:
    assert not _blocked_by_patterns(url)


@pytest.mark.parametrize(
    "url",
    ["http://apply.gh-single.test:54321/jobs/42", "http://boards.gh-like.test/", "http://evil.test/"],
)
def test_bed_hostnames_are_never_blocked(url: str) -> None:
    assert not _blocked_by_patterns(url, test_bed=True)
    assert not _blocked_by_patterns(url)


def test_link_local_and_metadata_blocked_even_in_test_bed() -> None:
    for url in ("http://169.254.170.2/", "http://metadata.google.internal/"):
        assert _blocked_by_patterns(url, test_bed=True)


def test_patterns_are_unique_and_stable() -> None:
    pats = egress_block_patterns()
    assert len(pats) == len(set(pats))
    assert pats == egress_block_patterns()
    assert len([p for p in pats if p.startswith("*://172.")]) == 16


@pytest.mark.parametrize(
    ("host", "blocked"),
    [
        ("169.254.170.2", True), ("127.0.0.1", True), ("10.1.2.3", True), ("192.168.0.9", True),
        ("172.20.1.1", True), ("localhost", True), ("db.internal", True), ("x.local", True),
        ("::1", True), ("fe80::1", True), ("8.8.8.8", False), ("boards.greenhouse.io", False),
        ("", False), ("apply.gh-single.test", False),
    ],
)
def test_is_blocked_host(host: str, blocked: bool) -> None:
    assert is_blocked_host(host, test_bed=host.endswith(".test")) is blocked


def test_host_of() -> None:
    assert host_of("HTTP://Apply.Acme.TEST:8080/x") == "apply.acme.test"
    assert host_of("about:blank") == ""
    assert host_of("http://[::1/") == ""


@pytest.mark.parametrize(
    "url",
    [
        "http://[::ffff:127.0.0.1]:8000/",  # as typed
        "http://[::ffff:7f00:1]:8000/",  # as Chrome canonicalises it
        "http://[::ffff:a9fe:aa02]/v2/credentials",  # 169.254.170.2
        "http://[::ffff:a9fe:a9fe]/latest/meta-data/",  # IMDS
        "http://[64:ff9b::a9fe:a9fe]/",  # NAT64 -> IMDS
        "http://[fd12:3456::1]/",
        "http://[fc00::1]:80/",
        "http://localhost./admin",
        "http://localhost.:8080/",
        "http://metadata.google.internal./computeMetadata/v1/",
        "http://db.internal.:5432/",
        "http://printer.local./",
        "http://api.localhost./x",
    ],
)
def test_alternative_spellings_are_blocked(url: str) -> None:
    assert _blocked_by_patterns(url)
    assert _blocked_by_patterns(url, test_bed=True)
    host = host_of(url.replace("[::ffff:127.0.0.1]", "[::ffff:7f00:1]"))
    assert is_blocked_host(host)


@pytest.mark.parametrize(
    ("host", "blocked"),
    [
        ("::ffff:127.0.0.1", True), ("::ffff:7f00:1", True), ("[::ffff:a9fe:aa02]", True),
        ("64:ff9b::a9fe:a9fe", True), ("fd00::1", True), ("localhost.", True),
        ("metadata.google.internal.", True), ("x.local.", True), ("127.1", True),
        ("2130706433", True), ("0x7f.0.0.1", True), ("::ffff:8.8.8.8", False),
        ("64:ff9b::808:808", False), ("boards.greenhouse.io.", False),
    ],
)
def test_is_blocked_host_normalises_spellings(host: str, blocked: bool) -> None:
    assert is_blocked_host(host) is blocked
