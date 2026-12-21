"""Pure-ASGI trusted-proxy client IP resolution (C7).

Only when ``proxy.mode == "cloudfront"`` AND the immediate TCP peer (``scope["client"]``)
is inside ``proxy.trusted_cidrs`` are the configured client-IP and proto headers
honoured; ``scope["client"]`` and ``scope["scheme"]`` are then rewritten. In every
other case those headers, and any ``X-Forwarded-For``, are ignored. Uvicorn must NOT
be run with ``--proxy-headers`` / ``--forwarded-allow-ips='*'``: that would let any
peer spoof its address before this middleware runs.
"""

from __future__ import annotations

import ipaddress
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

from app.config.settings import ProxySettings

_IP = ipaddress.IPv4Address | ipaddress.IPv6Address


def _parse_ip(value: str) -> _IP | None:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


class ClientIPMiddleware:
    def __init__(self, app: ASGIApp, *, proxy: ProxySettings) -> None:
        self.app = app
        self.enabled = proxy.mode == "cloudfront"
        self.ip_header = proxy.client_ip_header.lower().encode("latin-1")
        self.proto_header = proxy.proto_header.lower().encode("latin-1")
        self.networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for cidr in proxy.trusted_cidrs:
            try:
                self.networks.append(ipaddress.ip_network(cidr, strict=False))
            except ValueError:
                continue  # an invalid CIDR never widens trust

    def _peer_trusted(self, scope: Scope) -> bool:
        client = scope.get("client")
        if not client:
            return False
        peer = _parse_ip(str(client[0]))
        return peer is not None and any(peer in net for net in self.networks)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.enabled and scope["type"] in ("http", "websocket") and self._peer_trusted(scope):
            headers: dict[bytes, bytes] = {}
            for name, value in scope.get("headers", []):
                headers.setdefault(name.lower(), value)
            new: dict[str, Any] = {}
            ip = _parse_ip(headers.get(self.ip_header, b"").decode("latin-1"))
            if ip is not None:
                port = scope["client"][1] if len(scope["client"]) > 1 else 0
                new["client"] = (str(ip), port)
            proto = headers.get(self.proto_header, b"").decode("latin-1").strip().lower()
            if proto == "https":
                new["scheme"] = "wss" if scope["type"] == "websocket" else "https"
            if new:
                scope = {**scope, **new}
        await self.app(scope, receive, send)
