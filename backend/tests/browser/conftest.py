"""Tier-1 browser tests: marker registration + bed/Chromium fixtures."""

from __future__ import annotations


def pytest_configure(config):
    config.addinivalue_line("markers", "browser: tier-1 real-Chromium test against the offline bed")
    config.addinivalue_line(
        "markers", "live_llm: tier-2 live-LLM eval (opt-in AUTOAPPLY_LIVE_EVAL=1)"
    )


import pytest  # noqa: E402

from tests.browser_bed.fixtures import (  # noqa: E402,F401  (re-exported fixtures)
    browser_instance,
    persona,
    persona_eeo,
    run_id,
    start_bed,
)
from tests.browser_bed.sites._template import handler as _template_site  # noqa: E402


@pytest.fixture(scope="session")
def bed(tmp_path_factory):
    """Session bed + the self-test ``template.test`` fixture (used to test generic bed features)."""
    srv = start_bed(tmp_path_factory.mktemp("bed") / "ledger.jsonl", extra_sites=[_template_site])
    yield srv
    srv.stop()


@pytest.fixture(autouse=True)
def _bed_hygiene(request):
    """Finalizer (runs even when the test fails): the shared session bed must not carry a test's
    unattributed 'default' hits or its active run into the next test."""
    yield
    if "bed" in request.fixturenames:
        bed = request.getfixturevalue("bed")
        bed.set_active_run(None)
        bed.reset("default")
