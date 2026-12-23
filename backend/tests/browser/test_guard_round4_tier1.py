"""Tier-1 twins (real Chrome, no LLM, $0) of the round-4 end-of-run ambiguity rule.

Round 4 reads, at the end of the run, any request that may be the submit (not only the first key)
so an upload or an event POST that took the first key cannot hide a 5xx / pending application POST
(D3). These twins drive the production ``EngineCdp`` in a real Chrome against a test-local server
and pin, in both directions, what only unit tests covered: the intended catch (for a press of any
label), the next page's traffic staying neutral, a click handler's tracker cancelled by the form
post staying neutral, and the accepted cost (an SPA follow-up POST past the halt window that fails
makes a healthy run ``submitted_unconfirmed``: a "check the site" outcome, never a duplicate).
Each catch has a negative control. Run this file on its own (one Chrome per test).
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from app.core.automation.runtime.cdp import EngineCdp
from tests.browser.test_guard_twins_tier1 import (
    Site,
    attempts,
    browser,
    html,
    open_page,
    reply,
    run,
    settle,
    trusted_click,
    until,
)
from tests.unit.engine_support import requires_chrome

pytestmark = [pytest.mark.browser, requires_chrome]


def slow(code: int, delay: float, body: str = "ok") -> Any:
    def route(h: Any) -> None:
        time.sleep(delay)
        reply(h, code, body)

    return route


def redirect(to: str) -> Any:
    return lambda h: reply(h, 303, "", "text/plain", {"Location": to})


async def answered(cdp: EngineCdp, key: str, timeout: float) -> bool:
    """The guard saw the answer to ``key`` (``METHOD /path``): a status, or a settled result (a 2xx
    whose body the page never reads stays ``pending`` until ``finalize``)."""
    return await until(
        lambda: any(
            a["key"] == key and (a["status"] is not None or a["result"] != "pending")
            for a in attempts(cdp)
        ),
        timeout,
    )


def verdict(cdp: EngineCdp) -> dict[str, Any]:
    """What the engine reads at the end of the run (``finalize`` first, as engine.py does)."""
    cdp.submit_guard.finalize()
    return cdp.submit_guard.to_signals()


# --------------------------------------------------------------------------------------------
# the intended catch: an upload takes the first key, the application POST goes out > 5 s later
# --------------------------------------------------------------------------------------------
UPLOAD_FIRST = """<!doctype html><html><body><h1>Apply</h1><button id="go">LABEL</button>
<div id="out"></div><script>
document.getElementById('go').addEventListener('click', () => {
  fetch('/s3/upload', {method:'POST', body:'resume-bytes'}).then(() =>
    fetch('/api/apply', {method:'POST', body:'a=1'})).then(r => {
      document.getElementById('out').textContent = 'status ' + r.status; });
});
</script></body></html>"""


class TestAnUploadTakesTheKey:
    @pytest.mark.parametrize(
        ("label", "code"),
        [("Submit application", 503), ("Envoyer", 503), ("Envoyer", 201)],
    )
    def test_the_late_application_post_decides_the_run(self, label: str, code: int) -> None:
        """The press uploads the resume for 6 s (the upload takes the first key), then posts the
        application past the 5 s halt window. A 503 on it ends ambiguous whatever the button's
        label (round-4 fix R4-B: 'Envoyer' is not a strict label); a 201 stays confirmable. No
        mid-run halt either way (the rule is end-of-run only)."""

        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(UPLOAD_FIRST.replace("LABEL", label)),
                    ("POST", "/s3/upload"): slow(204, 6.0, ""),
                    ("POST", "/api/apply"): slow(code, 0.1),
                }
            )
            try:
                async with browser(site) as cdp:
                    seen: list[str] = []
                    cdp.submit_guard.on_ambiguous = seen.append
                    sid = await open_page(cdp)
                    await cdp.arm_submit_guard()
                    await trusted_click(cdp, sid, "#go")
                    assert await answered(cdp, "POST /api/apply", 15), attempts(cdp)
                    sig = verdict(cdp)
                    assert seen == []
                    assert (site.count("POST", "/s3/upload"), site.count("POST", "/api/apply")) == (
                        1,
                        1,
                    )
                    if code == 503:
                        assert sig["ambiguous"] is True, sig
                        assert (sig["ambiguous_by"], sig["ambiguous_on"]) == (
                            "may_be_submit",
                            "POST /api/apply",
                        )
                    else:
                        assert sig["ambiguous"] is False, sig
            finally:
                site.close()

        run(go)


# --------------------------------------------------------------------------------------------
# neutral: the next page's traffic after a classic form post, and a tracker the post cancelled
# --------------------------------------------------------------------------------------------
FORM = """<!doctype html><html><body><h1>Apply</h1>
<form method="post" action="/apply"><input name="a" value="1">
<button id="go" type="submit">Submit application</button></form>
<script>
document.getElementById('go').addEventListener('click', () => {
  TRACKER
});
</script></body></html>"""
THANKS_POSTS = """<!doctype html><html><body><h1>Thank you for applying</h1><script>
setTimeout(() => fetch('/api/recommendations', {method:'POST', body:'x=1'}), DELAY);
</script></body></html>"""
THANKS = "<!doctype html><html><body><h1>Thank you for applying</h1></body></html>"


class TestTheNextPagesTraffic:
    @pytest.mark.parametrize("delay_ms", [0, 6500])
    def test_a_failing_post_from_the_thank_you_page_stays_confirmable(self, delay_ms: int) -> None:
        """Post/Redirect/Get: the form post is answered 303, and the thank-you page POSTs (at once,
        or 6.5 s later: past the halt window, inside the 20 s tail) and gets a 503. That page is
        not the submit's: the run stays confirmable."""

        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(FORM.replace("TRACKER", "")),
                    ("POST", "/apply"): redirect("/thanks"),
                    ("GET", "/thanks"): html(THANKS_POSTS.replace("DELAY", str(delay_ms))),
                    ("POST", "/api/recommendations"): slow(503, 0.1),
                }
            )
            try:
                async with browser(site) as cdp:
                    sid = await open_page(cdp)
                    await cdp.arm_submit_guard()
                    await trusted_click(cdp, sid, "#go")
                    key = "POST /api/recommendations"
                    assert await answered(cdp, key, 15), attempts(cdp)
                    sig = verdict(cdp)
                    # the guard saw the failing POST (the assertion below cannot pass unseen)
                    assert any(a["key"] == key and a["status"] == 503 for a in sig["attempts"])
                    assert sig["ambiguous"] is False, sig
                    assert site.count("POST", "/apply") == 1
            finally:
                site.close()

        run(go)

    @pytest.mark.parametrize("keepalive", ["true", "false"])
    def test_a_click_trackers_post_the_form_post_cancelled_stays_neutral(
        self, keepalive: str
    ) -> None:
        """The submit button's click handler fires a slow tracker POST, then the form posts and
        navigates while it is in flight: the run stays confirmable."""
        tracker = (
            f"fetch('/api/events', {{method:'POST', body:'e=click', keepalive: {keepalive}}});"
        )

        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(FORM.replace("TRACKER", tracker)),
                    ("POST", "/api/events"): slow(200, 2.0),
                    ("POST", "/apply"): redirect("/thanks"),
                    ("GET", "/thanks"): html(THANKS),
                }
            )
            try:
                async with browser(site) as cdp:
                    sid = await open_page(cdp)
                    await cdp.arm_submit_guard()
                    await trusted_click(cdp, sid, "#go")
                    assert await until(lambda: site.count("GET", "/thanks") >= 1, 10)
                    await settle(3.0)  # the tracker is answered (or cancelled) by now
                    sig = verdict(cdp)
                    assert any(a["key"] == "POST /api/events" for a in sig["attempts"]), sig
                    assert sig["ambiguous"] is False, sig
                    assert site.count("POST", "/apply") == 1
            finally:
                site.close()

        run(go)


# --------------------------------------------------------------------------------------------
# the accepted cost: an SPA follow-up POST past the halt window that fails
# --------------------------------------------------------------------------------------------
SPA = """<!doctype html><html><body><h1>Apply</h1><button id="go">Submit application</button>
<div id="out"></div><script>
document.getElementById('go').addEventListener('click', () => {
  fetch('/api/apply', {method:'POST', body:'a=1'}).then(r => {
    document.getElementById('out').textContent = 'Application received';
    setTimeout(() => fetch('/api/recommendations', {method:'POST', body:'x=1'}), 6500);
  });
});
</script></body></html>"""


class TestTheAcceptedCost:
    @pytest.mark.parametrize("code", [503, 200])
    def test_an_spa_follow_up_past_the_halt_window_decides_the_run(self, code: int) -> None:
        """D3 trade-off, pinned: the SPA submit got 200, then the confirmation view POSTs 6.5 s
        after the press. Nothing in the request tells it from a delayed real submit, so its 503
        makes the healthy run ``submitted_unconfirmed`` (the user checks the site), and the
        signals name the request. A 200 stays confirmable."""

        async def go() -> None:
            site = Site(
                {
                    ("GET", "/"): html(SPA),
                    ("POST", "/api/apply"): slow(200, 0.1),
                    ("POST", "/api/recommendations"): slow(code, 0.1),
                }
            )
            try:
                async with browser(site) as cdp:
                    seen: list[str] = []
                    cdp.submit_guard.on_ambiguous = seen.append
                    sid = await open_page(cdp)
                    await cdp.arm_submit_guard()
                    await trusted_click(cdp, sid, "#go")
                    assert await answered(cdp, "POST /api/recommendations", 15), attempts(cdp)
                    sig = verdict(cdp)
                    assert seen == []
                    if code == 503:
                        assert (sig["ambiguous_by"], sig["ambiguous_on"]) == (
                            "may_be_submit",
                            "POST /api/recommendations",
                        ), sig
                    else:
                        assert sig["ambiguous"] is False, sig
            finally:
                site.close()

        run(go)
