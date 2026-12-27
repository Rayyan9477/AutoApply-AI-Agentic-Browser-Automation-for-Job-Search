"""Rate-limit key: route template + IPv6 /64 masking (C7)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from starlette.requests import Request

from app.core import ratelimit


def _request(path: str, client: str | None, template: str | None = None) -> Request:
    scope: dict = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": [],
        "client": (client, 1234) if client else None,
    }
    if template:
        scope["route"] = SimpleNamespace(path_format=template)
    return Request(scope)


async def _key(request: Request) -> str:
    with patch.object(ratelimit._limiter, "check", AsyncMock()) as check:
        await ratelimit.rate_limit(30, 60)(request)
    return check.await_args.args[0]


@pytest.mark.asyncio
async def test_ratelimit_key_uses_route_template():
    tpl = "/api/v1/resumes/{resume_id}/score"
    a = await _key(_request("/api/v1/resumes/1/score", "1.2.3.4", tpl))
    b = await _key(_request("/api/v1/resumes/2/score", "1.2.3.4", tpl))
    assert a == b
    assert tpl in a


@pytest.mark.asyncio
async def test_ratelimit_key_falls_back_to_path_without_route():
    key = await _key(_request("/x", "1.2.3.4"))
    assert key.endswith(":/x")


@pytest.mark.asyncio
async def test_ratelimit_ipv6_masked_to_64():
    a = await _key(_request("/x", "2001:db8:1:2::1"))
    b = await _key(_request("/x", "2001:db8:1:2:ffff:ffff:ffff:ffff"))
    c = await _key(_request("/x", "2001:db8:1:3::1"))
    assert a == b
    assert a != c
    assert "2001:db8:1:2::/64" in a


@pytest.mark.asyncio
async def test_ratelimit_ipv4_and_unknown_unchanged():
    assert "1.2.3.4" in await _key(_request("/x", "1.2.3.4"))
    assert "unknown" in await _key(_request("/x", None))


@pytest.mark.asyncio
async def test_ratelimit_key_keeps_router_prefixes():
    from fastapi import APIRouter, Depends, FastAPI
    from httpx import ASGITransport, AsyncClient

    def _child() -> APIRouter:
        r = APIRouter()

        @r.post("/", dependencies=[Depends(ratelimit.rate_limit(5, 60))])
        async def ep() -> dict[str, bool]:
            return {"ok": True}

        return r

    outer = APIRouter()
    outer.include_router(_child(), prefix="/a")
    outer.include_router(_child(), prefix="/b")
    app = FastAPI()
    app.include_router(outer, prefix="/api")
    with patch.object(ratelimit._limiter, "check", AsyncMock()) as check:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            assert (await c.post("/api/a/")).status_code == 200
            assert (await c.post("/api/b/")).status_code == 200
    keys = [call.args[0] for call in check.await_args_list]
    assert keys[0].endswith(":/api/a/") and keys[1].endswith(":/api/b/"), keys
