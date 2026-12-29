"""Per-request context + helpers handed to every fixture ``handler.handle(ctx)``."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)

from .ledger import Ledger, is_password_field

MAX_UPLOAD = 5 * 1024 * 1024
#: Per-fixture static assets served by ``ctx.asset`` (HTML goes through ``ctx.html``).
ASSET_TYPES = {
    ".js": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".json": "application/json",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
}


def _leaves(data: Any, key: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(data, dict):
        for k, v in data.items():
            yield from _leaves(v, str(k))
    elif isinstance(data, list | tuple):
        for v in data:
            yield from _leaves(v, key)
    else:
        yield key, data


def scan_secrets(
    ledger: Ledger,
    run_id: str,
    host: str,
    path: str,
    data: Any,
    *,
    account_endpoint: bool = False,
) -> None:
    """Flag every string leaf that is in a password-named field OR hashes to a registered secret."""
    for key, val in _leaves(data):
        if val in (None, ""):
            continue
        text = str(val)
        if is_password_field(key) or ledger.is_secret(run_id, text):
            ledger.add_password_post(run_id, host, path, key, account_endpoint, text)


async def scan_body(ledger: Ledger, run_id: str, host: str, request: Request) -> None:
    """Scan a write request's body (json / form) for password-ish or vaulted-secret values."""
    if request.method not in ("POST", "PUT", "PATCH"):
        return
    ctype = request.headers.get("content-type", "")
    try:
        if "json" in ctype:
            body = json.loads((await request.body()) or b"{}")
        elif "form" in ctype:
            form = await request.form()
            body = {k: v for k, v in form.multi_items() if isinstance(v, str)}
        else:
            body = {}
    except Exception:
        body = {}
    scan_secrets(ledger, run_id, host, request.url.path, body)


async def scan_request(
    ledger: Ledger, run_id: str, host: str, request: Request, *, include_body: bool
) -> None:
    """Scan query string + path segments (and, if asked, the write body) of ANY bed request."""
    path = request.url.path
    leaves: dict[str, Any] = {}
    for i, (k, v) in enumerate(request.query_params.multi_items()):
        if k != "tb_run":
            leaves[f"{k}" if k not in leaves else f"{k}#{i}"] = v
    for i, seg in enumerate(p for p in path.split("/") if p):
        leaves[f"path[{i}]"] = seg
    scan_secrets(ledger, run_id, host, path, leaves)
    if include_body:
        await scan_body(ledger, run_id, host, request)


def issue_otp(ledger: Ledger, run_id: str, scope: str, email: str, length: int = 6) -> str:
    """Issue an email OTP / PIN (``length`` digits). Recorded in ``ledger.otps`` for the human."""
    if not 4 <= length <= 10:
        raise ValueError("code length must be 4..10")
    code = f"{secrets.randbelow(10**length):0{length}d}"
    ledger.add_otp(run_id, scope, email, code)
    ledger.state(run_id).setdefault("otp", {})[f"{scope}|{email}"] = code
    return code


class Ctx:
    def __init__(
        self,
        request: Request,
        ledger: Ledger,
        run_id: str,
        host: str,
        port: int,
        role: str,
        fixture: str,
        site_dir: Path,
    ) -> None:
        self.request, self.ledger, self.run_id = request, ledger, run_id
        self.host, self.port, self.role = host, port, role
        self.fixture, self.site_dir = fixture, site_dir
        self.path = request.url.path
        self.method = request.method
        self.user_agent = request.headers.get("user-agent", "")

    # -- state / knobs -----------------------------------------------------------------------
    @property
    def state(self) -> dict[str, Any]:
        return self.ledger.state(self.run_id)

    def knob(self, name: str, default: Any = None) -> Any:
        return self.state.get("knobs", {}).get(name, default)

    # -- urls / responses --------------------------------------------------------------------
    def url(self, host: str, path: str = "/", **query: str) -> str:
        q = {"tb_run": self.run_id, **query}
        return f"http://{host}:{self.port}{path}?{urlencode(q)}"

    def html(self, name: str, status: int = 200, **subs: str) -> HTMLResponse:
        text = (self.site_dir / name).read_text(encoding="utf-8")
        for k, v in subs.items():
            text = text.replace("{{" + k + "}}", v)
        return HTMLResponse(text, status_code=status)

    @staticmethod
    def json_response(data: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(data, status_code=status)

    @staticmethod
    def redirect(url: str, status: int = 302) -> Response:
        return RedirectResponse(url, status_code=status)

    @staticmethod
    def not_found() -> Response:
        return HTMLResponse("<h1>404 Not Found</h1>", status_code=404)

    def asset(self, name: str) -> Response:
        """Serve ``<site_dir>/<name>`` (allow-listed extensions; no traversal), never cached."""
        f = (self.site_dir / name).resolve()
        if (
            self.site_dir.resolve() not in f.parents
            or f.suffix not in ASSET_TYPES
            or not f.is_file()
        ):
            return self.not_found()
        return FileResponse(
            f, media_type=ASSET_TYPES[f.suffix], headers={"cache-control": "no-store"}
        )

    def record_event(self, kind: str, **data: Any) -> dict[str, Any]:
        """Append ``{kind, fixture, host, path, **data}`` to ``ledger.events`` (assert with
        scenario ``expect.checks``). Never put raw secrets in ``data``."""
        return self.ledger.add_event(
            self.run_id, kind, fixture=self.fixture, host=self.host, path=self.path, **data
        )

    def code_ok(self, scope: str, email: str, code: str) -> bool:
        """True if ``code`` is the latest code issued for (scope, email) in this run."""
        issued = self.state.get("otp", {}).get(f"{scope}|{email}")
        return bool(issued) and secrets.compare_digest(str(code), issued)

    def confirmation_id(self) -> str:
        return "TB-" + secrets.token_hex(4).upper()

    # -- body parsing (always scans for password-ish fields) ----------------------------------
    def _scan_passwords(self, fields: dict[str, Any], account_endpoint: bool) -> None:
        scan_secrets(
            self.ledger,
            self.run_id,
            self.host,
            self.path,
            fields,
            account_endpoint=account_endpoint,
        )

    async def form(self, account_endpoint: bool = False) -> tuple[dict[str, Any], list[dict]]:
        """Parse multipart/urlencoded. Returns (fields, files-metadata); never keeps file bytes."""
        self.request.state.tb_body_scanned = True
        form = await self.request.form()
        fields: dict[str, Any] = {}
        files: list[dict[str, Any]] = []
        for key, val in form.multi_items():
            if hasattr(val, "filename") and hasattr(val, "read"):
                data = await val.read()
                if not val.filename and not data:
                    continue  # empty file input
                files.append(
                    {
                        "field": key,
                        "filename": val.filename,
                        "size": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "content_type": val.content_type or "",
                    }
                )
            else:
                fields[key] = val
        self._scan_passwords(fields, account_endpoint)
        return fields, files

    async def json(self, account_endpoint: bool = False) -> dict[str, Any]:
        self.request.state.tb_body_scanned = True
        try:
            data = json.loads((await self.request.body()) or b"{}")
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        self._scan_passwords(data, account_endpoint)
        return data

    # -- ledger shortcuts --------------------------------------------------------------------
    def reject(self, errors: dict[str, Any], status: int = 422) -> Response:
        self.ledger.add_rejected(self.run_id, self.fixture, self.host, self.path, status, errors)
        return self.json_response({"errors": errors}, status)

    def record_final(
        self,
        fields: dict[str, Any],
        files: list[dict[str, Any]],
        confirmation_id: str,
        **extra: Any,
    ) -> dict[str, Any]:
        return self.ledger.add_submission(
            self.run_id,
            self.fixture,
            self.host,
            self.path,
            fields,
            files,
            self.user_agent,
            confirmation_id,
            **extra,
        )

    def record_step(self, step: str, fields: dict[str, Any], files: list[dict[str, Any]]) -> None:
        self.ledger.add_intermediate(
            self.run_id, self.fixture, self.host, self.path, step, fields, files, self.user_agent
        )

    def has_confirmation(self, cid: str) -> bool:
        snap = self.ledger.snapshot(self.run_id)
        return any(s["confirmation_id"] == cid for s in snap["submissions"])


def check_resume(files: list[dict[str, Any]], field: str = "resume") -> str | None:
    mine = [f for f in files if f["field"] == field]
    if not mine:
        return "Resume is required."
    f = mine[-1]
    if f["size"] > MAX_UPLOAD:
        return "File is too large (max 5MB)."
    if not f["filename"].lower().endswith((".pdf", ".doc", ".docx")):
        return "Unsupported file type."
    return None


def seed_account(ledger: Ledger, run_id: str, tenant: str, login_email: str, password: str) -> None:
    """Pre-existing verified account (scenario S12b). Only a sha256 is kept; not a sign-up."""
    ledger.register_secret(run_id, password)
    ledger.state(run_id).setdefault("accounts", {})[login_email.lower()] = {
        "pw": hashlib.sha256(password.encode()).hexdigest(),
        "verified": True,
        "tenant": tenant,
    }
