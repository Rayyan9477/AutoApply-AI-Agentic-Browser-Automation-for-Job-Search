"""Preflight alias lookup (Workable ``/j/<code>``): OFF in production (``RESOLVE_HANDOFF_ALIASES``).

Resolving a handed-off alias would PIN its root, and the engine denies an alias request that is not
a redirect hop (``tenant.decide`` R3): the careers page's alias iframe / link could then never load
and the form would be unreachable. So by default nothing is fetched, the alias stays, and the root
is dropped from the PII scope (unpinned, the form loads with no PII in scope).

The resolver is kept for an engine path that admits exactly the resolved alias, and is tested here
with the switch on: ONE bounded no-follow request, and only a Location naming the same reviewed
root, a valid tenant key and the same shape is accepted. Everything else fails closed. No network,
no browser."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from app.core.automation import preflight as pf
from app.core.automation.runtime import tenant
from app.core.automation.runtime.targets import resolve_apply_target
from app.models.job import Job

ALIAS = "https://apply.workable.com/j/ABC123DEF4"
RESOLVED = "https://apply.workable.com/acme-co/j/ABC123DEF4/"
CAREERS = "https://careers.acme.com/jobs/1"
PAGE = f'<html><body><iframe src="{ALIAS}"></iframe></body></html>'
LINK_PAGE = f'<html><body><a href="{ALIAS}">Apply</a></body></html>'


async def _public(host: str) -> list[str]:
    return ["93.184.216.34"]


def _job(url: str = CAREERS) -> Job:
    return Job(user_id="u", platform="exa", platform_job_id="j", title="t", company="c", url=url)


@pytest.fixture
def lookup_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dormant resolver, switched on (``raising=False``: the switch is new)."""
    monkeypatch.setattr(pf, "RESOLVE_HANDOFF_ALIASES", True, raising=False)


class Spy:
    def __init__(self, alias_response, page: str = PAGE) -> None:
        self.alias_response = alias_response
        self.page = page
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.host == "apply.workable.com":
            if isinstance(self.alias_response, Exception):
                raise self.alias_response
            return (
                self.alias_response(request)
                if callable(self.alias_response)
                else (self.alias_response)
            )
        return httpx.Response(200, text=self.page)

    def alias_calls(self) -> list[httpx.Request]:
        return [r for r in self.seen if r.url.host == "apply.workable.com"]


def _redirect(location: str | None, status: int = 302):
    headers = {} if location is None else {"location": location}
    return httpx.Response(status, headers=headers)


async def _run(spy: Spy, url: str = CAREERS, resolver=_public) -> pf.PreflightResult:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(spy), follow_redirects=False
    ) as client:
        return await pf.run_preflight(url, client=client, resolver=resolver)


def _scope(pre: pf.PreflightResult):
    return resolve_apply_target(
        _job(),
        final_host=pre.final_host,
        handoff_hosts=pre.handoff_hosts,
        final_url=pre.final_url,
        handoff_urls=pre.handoff_urls,
        handoff_linked=pre.handoff_linked,
    )


# --- production default: no lookup, the alias stays, no pin, the form still loads ----------------


@pytest.mark.parametrize("page", [PAGE, LINK_PAGE], ids=["iframe", "link"])
async def test_by_default_an_alias_is_not_fetched_and_the_form_still_loads(page):
    spy = Spy(_redirect(RESOLVED), page=page)
    pre = await _run(spy)
    assert pre.ok and pre.handoff_urls == (ALIAS,)
    assert spy.alias_calls() == []  # no outbound lookup at dispatch
    target = _scope(pre)
    assert target.tenant_pins == () and "apply.workable.com" not in target.pii_domains
    assert target.tenant_dropped == ("apply.workable.com",)
    # unpinned, the engine lets the careers page load the alias (iframe or link), PII out of scope
    pins = dict(target.tenant_pins)
    for frame in (CAREERS, None):
        assert not tenant.decide(ALIAS, pins, frame_url=frame, chain_ok=False).deny


def test_the_lookup_stays_off_while_the_engine_denies_a_first_hop_alias():
    """A resolved alias pins its root; with that pin R3 refuses the alias as a first hop, so the
    form would never load. The switch may only go on together with an engine path for it."""
    pinned = {"workable.com": "acme-co"}
    first_hop_denied = tenant.decide(ALIAS, pinned, frame_url=CAREERS, chain_ok=False).deny
    assert not (pf.RESOLVE_HANDOFF_ALIASES and first_hop_denied)


# --- the dormant resolver (switch on) ------------------------------------------------------------


@pytest.mark.usefixtures("lookup_on")
async def test_success_pins_the_resolved_tenant_and_keeps_the_pii_scope():
    spy = Spy(_redirect("/acme-co/j/ABC123DEF4/", 301))
    pre = await _run(spy)
    assert pre.ok and pre.handoff_hosts == ("apply.workable.com",)
    assert pre.handoff_urls == (RESOLVED,)
    alias_calls = spy.alias_calls()
    assert len(alias_calls) == 1  # ONE request; the Location is never fetched
    req = alias_calls[0]
    assert req.method == "GET" and "cookie" not in req.headers
    assert "authorization" not in req.headers
    target = _scope(pre)
    assert target.tenant_pins == (("workable.com", "acme-co"),)
    assert "apply.workable.com" in target.pii_domains
    assert target.tenant_dropped == ()


@pytest.mark.usefixtures("lookup_on")
async def test_single_link_fallback_resolves_too():
    spy = Spy(_redirect(RESOLVED, 302), page=LINK_PAGE)
    pre = await _run(spy)
    assert pre.handoff_linked and pre.handoff_urls == (RESOLVED,)
    assert _scope(pre).tenant_pins == (("workable.com", "acme-co"),)


@pytest.mark.usefixtures("lookup_on")
async def test_an_explicit_default_port_is_fine():
    alias = "https://apply.workable.com:443/j/ABC123DEF4"
    location = "https://apply.workable.com:443/acme-co/j/ABC123DEF4/"
    spy = Spy(_redirect(location), page=f'<iframe src="{alias}"></iframe>')
    pre = await _run(spy)
    assert len(spy.alias_calls()) == 1
    assert _scope(pre).tenant_pins == (("workable.com", "acme-co"),)


@pytest.mark.usefixtures("lookup_on")
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404),
        httpx.Response(200, text="<html>no redirect</html>"),
        httpx.Response(500),
        httpx.ConnectTimeout("slow"),
        httpx.ReadTimeout("slow"),
        _redirect(None),  # redirect status, no Location
        _redirect(""),
        _redirect("https://evil.example/acme-co/j/ABC123DEF4/"),  # another host
        _redirect("https://jobs.lever.co/acme-co/j/ABC123DEF4/"),  # another reviewed root
        _redirect("https://www.workable.com/acme-co/j/ABC123DEF4/"),  # vendor host, no tenants
        _redirect("http://apply.workable.com/acme-co/j/ABC123DEF4/"),  # downgrade
        _redirect("//evil.example/acme-co/j/ABC123DEF4/"),
        _redirect("/acme-co/j/OTHERCODE00/"),  # another posting: not the alias we were handed
        _redirect("/acme-co/apply/ABC123DEF4/"),  # not the reviewed /<slug>/j/<code> shape
        _redirect("/x/acme-co/j/ABC123DEF4/"),
        _redirect("/j/ABC123DEF4"),  # still an alias: no key
        _redirect("/acme%2fco/j/ABC123DEF4/"),  # encoded separators
        _redirect("/acme%2Fother%2F..%2Facme-co/j/ABC123DEF4/"),
        _redirect("/acme%252fco/j/ABC123DEF4/"),  # double encoding
        _redirect("/acme-co/..%2f/j/ABC123DEF4/"),
        _redirect("/acme-co;x/j/ABC123DEF4/"),  # not in the key charset
        _redirect("/login/j/ABC123DEF4/"),  # reserved vendor page, never a tenant
        _redirect("/api/j/ABC123DEF4/"),
        _redirect("/oops/j/ABC123DEF4/"),
        # the vendor picks no port and no userinfo for us (review alias-3)
        _redirect("https://apply.workable.com:8443/acme-co/j/ABC123DEF4/"),
        _redirect("https://apply.workable.com:99999/acme-co/j/ABC123DEF4/"),  # malformed port
        _redirect("https://u:p@apply.workable.com/acme-co/j/ABC123DEF4/"),
        _redirect("https://@apply.workable.com/acme-co/j/ABC123DEF4/"),
        # a browser reads ``/\\acme-co/...`` as the HOST acme-co; urljoin keeps the workable host
        _redirect("/\\acme-co/j/ABC123DEF4/"),
    ],
    ids=lambda r: repr(getattr(r, "headers", r))[:70] if not isinstance(r, Exception) else repr(r),
)
async def test_every_failure_keeps_todays_behaviour(response):
    spy = Spy(response)
    pre = await _run(spy)
    assert pre.ok  # the careers page itself is unaffected
    assert pre.handoff_urls == (ALIAS,)  # the alias stays; no resolved URL was added
    target = _scope(pre)
    assert target.tenant_pins == ()
    assert "apply.workable.com" not in target.pii_domains
    assert len(spy.alias_calls()) == 1  # it did try, once


@pytest.mark.usefixtures("lookup_on")
@pytest.mark.parametrize(
    "alias",
    [
        "https://apply.workable.com:6379/j/ABC123DEF4",  # the page picks the port (review alias-3)
        "https://apply.workable.com:8443/j/ABC123DEF4",
        "https://u:p@apply.workable.com/j/ABC123DEF4",  # userinfo
    ],
)
async def test_an_alias_with_a_port_or_userinfo_is_never_fetched(alias):
    spy = Spy(_redirect(RESOLVED), page=f'<iframe src="{alias}"></iframe>')
    pre = await _run(spy)
    assert pre.ok and spy.alias_calls() == []
    assert _scope(pre).tenant_pins == ()


@pytest.mark.usefixtures("lookup_on")
async def test_the_lookup_uses_its_own_short_timeout_on_the_owned_client(monkeypatch):
    """Review alias-2: the request inherited the owned client's TIMEOUT_S (10 s per phase)."""
    seen: dict[str, dict[str, float]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "apply.workable.com":
            seen["alias"] = dict(request.extensions["timeout"])
            return _redirect(RESOLVED)
        return httpx.Response(200, text=PAGE)

    monkeypatch.setattr(pf, "_PinnedTransport", lambda pins: httpx.MockTransport(handler))
    pre = await pf.run_preflight(CAREERS, resolver=_public)  # the OWNED (production) client
    assert pre.handoff_urls == (RESOLVED,)
    assert set(seen["alias"].values()) == {pf.ALIAS_TIMEOUT_S}


@pytest.mark.usefixtures("lookup_on")
async def test_the_lookup_has_a_total_deadline(monkeypatch):
    """A vendor that never answers costs at most ``ALIAS_TIMEOUT_S`` in all, then fails closed."""
    monkeypatch.setattr(pf, "ALIAS_TIMEOUT_S", 0.2)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "apply.workable.com":
            await asyncio.sleep(3)  # stalled: no per-phase timeout fires on a mock transport
            return _redirect(RESOLVED)
        return httpx.Response(200, text=PAGE)

    started = time.monotonic()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        pre = await pf.run_preflight(CAREERS, client=client, resolver=_public)
    assert pre.ok and pre.handoff_urls == (ALIAS,)
    assert time.monotonic() - started < 1.5


@pytest.mark.usefixtures("lookup_on")
async def test_a_redirect_to_another_host_is_never_followed():
    spy = Spy(_redirect("https://evil.example/acme-co/j/ABC123DEF4/"))
    await _run(spy)
    assert {r.url.host for r in spy.seen} == {"careers.acme.com", "apply.workable.com"}


@pytest.mark.usefixtures("lookup_on")
async def test_the_lookup_obeys_the_ssrf_rules_and_sends_nothing_to_a_private_host():
    async def resolver(host: str) -> list[str]:
        return ["10.0.0.7"] if host == "apply.workable.com" else ["93.184.216.34"]

    spy = Spy(_redirect(RESOLVED))
    pre = await _run(spy, resolver=resolver)
    assert pre.ok and pre.handoff_urls == (ALIAS,)
    assert spy.alias_calls() == []


@pytest.mark.usefixtures("lookup_on")
async def test_dns_failure_in_the_lookup_fails_closed():
    async def resolver(host: str) -> list[str]:
        if host == "apply.workable.com":
            raise OSError("nxdomain")
        return ["93.184.216.34"]

    pre = await _run(Spy(_redirect(RESOLVED)), resolver=resolver)
    assert pre.ok and pre.handoff_urls == (ALIAS,)


@pytest.mark.usefixtures("lookup_on")
async def test_cookies_of_earlier_responses_are_not_sent_to_the_alias():
    def page(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=PAGE, headers={"set-cookie": "sid=1; Domain=workable.com; Path=/"}
        )

    spy = Spy(_redirect(RESOLVED))

    def handler(request: httpx.Request) -> httpx.Response:
        return page(request) if request.url.host != "apply.workable.com" else spy(request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False
    ) as client:
        client.cookies.set("sid", "1", domain="apply.workable.com")
        pre = await pf.run_preflight(CAREERS, client=client, resolver=_public)
    assert pre.handoff_urls == (RESOLVED,)
    assert all("cookie" not in r.headers for r in spy.seen)


@pytest.mark.usefixtures("lookup_on")
async def test_two_aliases_resolving_to_different_tenants_fail_closed():
    other = "https://apply.workable.com/j/ZZZ999"
    page = f'<iframe src="{ALIAS}"></iframe><iframe src="{other}"></iframe>'

    def alias(request: httpx.Request) -> httpx.Response:
        code = request.url.path.rsplit("/", 1)[-1]
        slug = "acme-co" if code == "ABC123DEF4" else "other-co"
        return _redirect(f"/{slug}/j/{code}/")

    pre = await _run(Spy(alias, page=page))
    target = _scope(pre)
    assert target.tenant_pins == () and "apply.workable.com" not in target.pii_domains


@pytest.mark.usefixtures("lookup_on")
async def test_lookups_are_capped():
    n = pf.MAX_HANDOFF_HOSTS + 3
    page = "".join(
        f'<iframe src="https://apply.workable.com/j/C{i:08d}"></iframe>' for i in range(n)
    )

    def alias(request: httpx.Request) -> httpx.Response:
        code = request.url.path.rsplit("/", 1)[-1]
        return _redirect(f"/acme-co/j/{code}/")

    spy = Spy(alias, page=page)
    await _run(spy)
    assert len(spy.alias_calls()) <= pf.MAX_ALIAS_LOOKUPS


@pytest.mark.usefixtures("lookup_on")
async def test_non_alias_and_unreviewed_handoffs_are_never_fetched():
    page = (
        '<iframe src="https://boards.greenhouse.io/embed/job_app?token=1"></iframe>'
        '<iframe src="https://apply.workable.com/acme-co/j/ABC123DEF4/"></iframe>'
    )
    spy = Spy(httpx.Response(200), page=page)
    pre = await _run(spy)
    assert pre.ok
    assert {r.url.host for r in spy.seen} == {"careers.acme.com"}


# --- independent of the switch -------------------------------------------------------------------


async def test_first_hop_alias_follows_the_vendor_redirect_in_the_main_loop():
    spy = Spy(_redirect("/acme-co/j/ABC123DEF4/", 301))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/j/ABC123DEF4/"):
            return httpx.Response(200, text="<html>apply</html>")
        return spy(request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False
    ) as client:
        pre = await pf.run_preflight(ALIAS, client=client, resolver=_public)
    assert pre.ok and pre.final_url == RESOLVED
    assert tenant.tenant_ref(pre.final_url) == tenant.TenantRef("workable.com", "acme-co")
    target = resolve_apply_target(_job(ALIAS), final_host=pre.final_host, final_url=pre.final_url)
    assert target.tenant_pins == (("workable.com", "acme-co"),)


def test_engine_treats_the_alias_as_unchained_denied_and_the_resolved_url_as_allowed():
    pins = {"workable.com": "acme-co"}
    for frame in (None, RESOLVED, CAREERS):
        v = tenant.decide(ALIAS, pins, frame_url=frame, chain_ok=False)
        assert v.deny and v.reason == "alias_unchained"
    assert not tenant.decide(ALIAS, pins, frame_url=None, chain_ok=True).deny  # a redirect hop
    assert not tenant.decide(RESOLVED, pins, frame_url=None, chain_ok=False).deny
    # a tenant-less vendor URL (not an alias) from the pinned frame stays allowed (R4)
    assert not tenant.decide(
        "https://apply.workable.com/oops", pins, frame_url=RESOLVED, chain_ok=False
    ).deny


def test_alias_root_only_for_reviewed_alias_shapes():
    assert tenant.alias_root(ALIAS) == "workable.com"
    assert tenant.alias_root(RESOLVED) is None
    assert tenant.alias_root("https://www.workable.com/j/ABC") is None
    assert tenant.alias_root("https://evil.example/j/ABC") is None
    assert tenant.alias_root("https://boards.greenhouse.io/embed/job_app?token=1") == (
        "greenhouse.io"
    )
