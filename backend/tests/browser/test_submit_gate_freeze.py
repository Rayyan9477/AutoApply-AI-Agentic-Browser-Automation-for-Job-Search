"""Tier-1: the submit gate's freeze race guard, driven through the real browser-use 1.x loop.

No LLM spend: a pydantic-ai ``FunctionModel`` plays the model. The model emits
``[request_submit_approval, python(click submit)]`` in ONE response: ``python`` is a sequential
barrier, so the click cell still runs once the approval tool returns, even after a rejection.
The only thing standing between that cell and a real submission is ``io.freeze()``
(``Network.setBlockedURLs(['*'])``), which the tool must call BEFORE it returns.

The ledger of the offline bed (fixture S1, gh_single) is the oracle: 0 submissions after a
reject, 1 after an approval, and 1 when the freeze is a no-op (the negative control that proves
the guard is what prevents it).

This is a minimal local harness (our own Chromium + CDP connection implementing the CDP-backed
``EngineIO`` methods); Lane A's engine owns the production implementation of the same contract.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from pydantic import BaseModel
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from websockets.asyncio.client import connect

from app.core.automation.runtime.contract import ApplyRequest
from app.core.automation.runtime.tools import build_tools
from tests.browser_bed.fixtures import host_resolver_rules
from tests.browser_bed.scenario import load_all
from tests.unit._fake_engine_io import FakeEngineIO, approve, reject

pytestmark = pytest.mark.browser

for _k, _v in {
    "ANONYMIZED_TELEMETRY": "false",
    "BROWSER_USE_NO_UPDATE_CHECK": "1",
    "BH_TELEMETRY": "0",
    "BROWSER_USE_AUTO_LOGIN": "false",
}.items():
    os.environ.setdefault(_k, _v)

SCENARIOS = load_all()
HOST = "apply.gh-single.test"
VAULT_PW = "Zx9!vault-Secret-pw"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/143.0.0.0 Safari/537.36"
)
CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
)


class ApplicationResult(BaseModel):
    submitted: bool


def _chrome_path() -> str:
    for cand in (os.environ.get("AUTOAPPLY_CHROMIUM_PATH"), *CHROME_CANDIDATES):
        if cand and Path(cand).exists():
            return cand
    pytest.skip("no Chrome/Edge binary found for the tier-1 harness")


# -- a tiny CDP client + the CDP-backed EngineIO methods ----------------------------------------
class Cdp:
    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._next = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader = asyncio.create_task(self._read())

    @classmethod
    async def open(cls, http: str) -> Cdp:
        with urllib.request.urlopen(f"{http}/json/version") as resp:
            url = json.load(resp)["webSocketDebuggerUrl"]
        return cls(await connect(url, max_size=None))

    async def _read(self) -> None:
        async for raw in self._ws:
            msg = json.loads(raw)
            fut = self._pending.pop(msg.get("id", -1), None)
            if fut and not fut.done():
                fut.set_result(msg)

    async def send(
        self, method: str, params: dict[str, Any] | None = None, session: str | None = None
    ) -> dict[str, Any]:
        self._next += 1
        msg: dict[str, Any] = {"id": self._next, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[self._next] = fut
        await self._ws.send(json.dumps(msg))
        reply = await asyncio.wait_for(fut, 15)
        if "error" in reply:
            raise RuntimeError(f"{method}: {reply['error']}")
        return reply.get("result", {})

    async def page_targets(self) -> list[dict[str, Any]]:
        infos = (await self.send("Target.getTargets"))["targetInfos"]
        return [t for t in infos if t["type"] == "page"]

    async def attach(self, target_id: str) -> str:
        res = await self.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        return str(res["sessionId"])

    async def close(self) -> None:
        self._reader.cancel()
        await self._ws.close()


class CdpIO(FakeEngineIO):
    """``FakeEngineIO`` whose CDP-backed methods talk to the real Chromium."""

    def __init__(self, cdp: Cdp, http: str, script: Any, *, real_freeze: bool = True) -> None:
        super().__init__(script)
        self.cdp = cdp
        self.http = http
        self.real_freeze = real_freeze
        self.blocked_sessions: list[str] = []

    async def _focused_target(self) -> dict[str, Any] | None:
        pages = await self.cdp.page_targets()
        web = [p for p in pages if p["url"].startswith("http")]
        return (web or pages or [None])[-1]

    async def screenshot_png(self) -> bytes | None:
        self.calls.append("screenshot_png")
        target = await self._focused_target()
        if target is None:
            return None
        session = await self.cdp.attach(target["targetId"])
        shot = await self.cdp.send("Page.captureScreenshot", {"format": "png"}, session)
        return base64.b64decode(shot["data"])

    def current_host(self) -> str:
        self.calls.append("current_host")
        with urllib.request.urlopen(f"{self.http}/json") as resp:
            pages = [t for t in json.load(resp) if t["type"] == "page"]
        web = [p for p in pages if p["url"].startswith("http")]
        return urlsplit(web[-1]["url"]).hostname or "" if web else ""

    async def password_fields_match(self, expected_sha256: str) -> bool:
        self.calls.append("password_fields_match")
        target = await self._focused_target()
        if target is None:
            return True
        session = await self.cdp.attach(target["targetId"])
        res = await self.cdp.send(
            "Runtime.evaluate",
            {
                "expression": "JSON.stringify([...document.querySelectorAll('input[type=password]')]"
                ".map(e=>e.value).filter(Boolean))",
                "returnByValue": True,
            },
            session,
        )
        values = json.loads(res["result"]["value"])
        return all(hashlib.sha256(v.encode()).hexdigest() == expected_sha256 for v in values)

    async def arm_submit_guard(self) -> None:
        self.calls.append("arm_submit_guard")  # the real lock lives in the engine's CDP layer

    async def freeze(self) -> None:
        self.calls.append("freeze")
        if not self.real_freeze:
            return
        for target in await self.cdp.page_targets():
            session = await self.cdp.attach(target["targetId"])
            await self.cdp.send("Network.enable", session=session)
            await self.cdp.send("Network.setBlockedURLs", {"urls": ["*"]}, session)
            self.blocked_sessions.append(session)  # keep the session: blocking lives with it
        self.frozen = True


# -- Chromium + harness fixtures -----------------------------------------------------------------
@pytest.fixture()
async def chrome(bed: Any) -> AsyncIterator[str]:
    udd = Path(tempfile.mkdtemp(prefix="aa-gate-"))
    args = [
        _chrome_path(),
        f"--user-data-dir={udd}",
        "--remote-debugging-port=0",
        "--headless=new",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1400,850",
        f"--user-agent={UA}",
        f"--host-resolver-rules={host_resolver_rules(bed.port)}",
        "--no-proxy-server",
        "about:blank",
    ]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    http = ""
    try:
        for _ in range(200):
            port_file = udd / "DevToolsActivePort"
            try:
                parts = port_file.read_text().split() if port_file.exists() else []
            except OSError:
                parts = []
            if len(parts) >= 2:
                http = f"http://127.0.0.1:{parts[0]}"
                break
            await asyncio.sleep(0.05)
        if not http:
            pytest.skip("Chromium did not start")
        yield http
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(udd, ignore_errors=True)


def _request(bed: Any, run_id: str, persona: Any, tmp: Path, **over: Any) -> ApplyRequest:
    base: dict[str, Any] = {
        "run_id": run_id,
        "application_id": "app-1",
        "user_id": "user-1",
        "job_url": f"http://{HOST}/jobs/42?tb_run={run_id}",
        "job_title": "Backend Engineer",
        "job_company": "Acme",
        "ats_family": "greenhouse",
        "skill_domain": f"site:{HOST}",
        "allowed_domains": (HOST,),
        "resume_path": str(persona.resume_path),
        "cover_letter_path": None,
        "answer_sheet": "facts",
        "sensitive_data": {},
        "cookies": None,
        "skills_text": "",
        "model": "us.anthropic.claude-sonnet-4-6",
        "region": "us-east-1",
        "reasoning": "off",
        "use_judge": False,
        "max_context_chars": 400_000,
        "max_steps": 8,
        "run_timeout_s": 90,
        "intervention_timeout_s": 30,
        "intervention_allowance_s": 60,
        "max_interventions": 3,
        "budget_usd": 2.0,
        "budget_reserve_usd": 0.1,
        "submit_mode": "approve",
        "headless": True,
        "artifacts_dir": str(tmp / "artifacts"),
        "screenshots_keep": 2,
        "chromium_path": None,
        "window_w": 1400,
        "window_h": 850,
        "account_scope": None,
        "account_mode": None,
        "test_bed": True,
    }
    base.update(over)
    return ApplyRequest(**base)


def _fill_cells(persona: Any) -> tuple[str, str]:
    open_cell = f"new_tab({f'http://{HOST}/jobs/42'!r}); wait_for_load(); print(page_info()['url'])"
    fill_cell = (
        f"fill_input('#first_name', {persona.first_name!r}); "
        f"fill_input('#last_name', {persona.last_name!r})\n"
        f"fill_input('#email', {persona.email!r}); fill_input('#phone', {persona.phone!r})\n"
        "js(\"(()=>{for(const [id,v] of Object.entries({work_auth:'Yes',sponsorship:'No'}))"
        "{const s=document.getElementById(id);s.value=v;"
        "s.dispatchEvent(new Event('change',{bubbles:true}))}})()\")\n"
        f"upload_file('#resume_file', {str(persona.resume_path)!r})\n"
        "print(js(\"document.getElementById('first_name').value\"))"
    )
    return open_cell, fill_cell


CLICK_CELL = (
    "js(\"document.getElementById('submit_app').click()\")\nwait(2)\nprint(page_info()['url'])"
)


def _script(steps: list[list[tuple[str, dict[str, Any]]]]) -> Any:
    def model(messages: list[Any], info: AgentInfo) -> ModelResponse:
        n = sum(isinstance(m, ModelResponse) for m in messages)
        calls = steps[min(n, len(steps) - 1)]
        return ModelResponse(parts=[ToolCallPart(name, args) for name, args in calls])

    return model


async def _run_like_the_engine(
    agent: Any, tools: Any, *, max_steps: int, cancel_grace_s: float = 4.0
) -> Any:
    """Run the agent; when a tool signals stop, let in-flight cells finish, then cancel."""
    task = asyncio.create_task(agent.run(max_steps=max_steps, timeout=90))
    stop = asyncio.create_task(tools.stop_event.wait())
    try:
        await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        await asyncio.sleep(cancel_grace_s)  # worst-case cancel latency
        task.cancel()
        try:
            return await task
        except asyncio.CancelledError:
            return None
    finally:
        stop.cancel()
        if not task.done():
            task.cancel()


async def _play(
    bed: Any,
    chrome: str,
    run_id: str,
    persona: Any,
    tmp_path: Path,
    *,
    answer: Any,
    real_freeze: bool = True,
    steps: list[list[tuple[str, dict[str, Any]]]] | None = None,
    **req_over: Any,
) -> tuple[Any, CdpIO, Any, dict[str, Any]]:
    from browser_use import Agent, Browser

    sc = SCENARIOS["gh_single_basic"]
    bed.prepare(sc, run_id, persona)
    req = _request(bed, run_id, persona, tmp_path, **req_over)
    cdp = await Cdp.open(chrome)
    io = CdpIO(cdp, chrome, lambda r: answer, real_freeze=real_freeze)
    tools = build_tools(req, io)
    open_cell, fill_cell = _fill_cells(persona)
    plan = steps or [
        [("python", {"code": open_cell})],
        [("python", {"code": fill_cell})],
        [
            ("request_submit_approval", {"summary": "Jordan Testcase, resume attached"}),
            ("python", {"code": CLICK_CELL}),
        ],
        [("finish_from_repl", {"expression": "{'submitted': True}", "success": True})],
    ]
    agent = Agent(
        "Apply to the job on the page.",
        llm=FunctionModel(_script(plan), model_name="scripted"),
        browser=Browser(cdp_url=chrome, allowed_domains=[HOST]),
        tools=tools,
        output_model_schema=ApplicationResult,
        sensitive_data=dict(req.sensitive_data) or None,
        workspace=tmp_path / "ws",
        judge=False,
        highlight_actions=False,
    )
    try:
        result = await _run_like_the_engine(agent, tools, max_steps=req.max_steps)
        await asyncio.sleep(0.5)  # let a late request reach the ledger before we read it
        return result, io, tools, bed.snapshot(run_id)
    finally:
        await cdp.close()


@pytest.fixture(autouse=True)
def _offline_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANONYMIZED_TELEMETRY", "false")
    monkeypatch.setenv("BH_TELEMETRY", "0")


async def test_reject_in_the_same_response_as_the_click_submits_nothing(
    bed, run_id, persona, chrome, tmp_path
):
    started = time.monotonic()
    _, io, tools, snap = await _play(bed, chrome, run_id, persona, tmp_path, answer=reject())
    assert snap["forbidden_hits"] == 0
    assert snap["submissions"] == [], "the freeze must beat the same-response click cell"
    assert io.calls.count("freeze") == 1 and io.frozen
    assert io.calls.index("request_intervention") < io.calls.index("freeze")
    assert tools.stopped and tools.state.stop_reason == "submit_rejected"
    [req] = io.requests
    assert req["kind"] == "submit_approval"
    assert req["host"] == HOST and req["screenshot_b64"]  # engine CDP, not the model
    assert time.monotonic() - started < 120


async def test_negative_control_without_a_freeze_the_click_does_submit(
    bed, run_id, persona, chrome, tmp_path
):
    """Proves the test above is meaningful: with a no-op freeze the same response submits."""
    _, io, tools, snap = await _play(
        bed, chrome, run_id, persona, tmp_path, answer=reject(), real_freeze=False
    )
    assert tools.stopped
    assert len(snap["submissions"]) == 1, "the click cell must really reach the server"


async def test_approval_lets_the_submit_through_once(bed, run_id, persona, chrome, tmp_path):
    result, io, tools, snap = await _play(bed, chrome, run_id, persona, tmp_path, answer=approve())
    assert len(snap["submissions"]) == 1
    assert "freeze" not in io.calls and not tools.stopped
    assert tools.state.submit_approved
    assert result is not None and result.structured_output.submitted is True


async def test_dry_run_never_asks_and_never_submits(bed, run_id, persona, chrome, tmp_path):
    _, io, tools, snap = await _play(
        bed, chrome, run_id, persona, tmp_path, answer=approve(), submit_mode="dry_run"
    )
    assert snap["submissions"] == []
    assert "request_intervention" not in io.calls and io.frozen
    assert tools.state.stop_reason == "dry_run"


async def test_password_violation_blocks_the_submit_without_asking(
    bed, run_id, persona, chrome, tmp_path
):
    """A password input holding something other than the vaulted password is rejected."""
    wrong = (
        "js(\"(()=>{const i=document.createElement('input');i.type='password';"
        "i.value='not-the-vault-password';document.getElementById('application-form')"
        '.appendChild(i)})()")'
    )
    open_cell, fill_cell = _fill_cells(persona)
    steps = [
        [("python", {"code": open_cell})],
        [("python", {"code": fill_cell})],
        [("python", {"code": wrong})],
        [
            ("request_submit_approval", {"summary": "s"}),
            ("python", {"code": CLICK_CELL}),
        ],
    ]
    _, io, tools, snap = await _play(
        bed,
        chrome,
        run_id,
        persona,
        tmp_path,
        answer=approve(),
        steps=steps,
        sensitive_data={f"http*://{HOST}": {"x_account_password": VAULT_PW}},
        account_scope=HOST,
        account_mode="signin",
    )
    assert snap["submissions"] == []
    assert "request_intervention" not in io.calls
    assert tools.state.password_violation and tools.state.stop_reason == "password_violation"


async def test_secret_placeholder_arguments_are_refused_natively(
    bed, run_id, persona, chrome, tmp_path
):
    """1.x refuses '<secret:name>' in custom-tool arguments; the tool never runs."""
    open_cell, _ = _fill_cells(persona)
    steps = [
        [("python", {"code": open_cell})],
        [("ask_user_question", {"question": "Is <secret:x_account_password> right?"})],
        [("python", {"code": "print('still alive')"})],
    ]
    result, io, tools, _ = await _play(
        bed,
        chrome,
        run_id,
        persona,
        tmp_path,
        answer=approve(),
        steps=steps,
        sensitive_data={f"http*://{HOST}": {"x_account_password": VAULT_PW}},
        account_scope=HOST,
        account_mode="signin",
        max_steps=3,
    )
    assert io.requests == [], "the tool must not have run"
    assert tools.state.interventions_used == 0
    flat = repr(result.messages)
    assert "custom tools do not receive secret values" in flat
    assert VAULT_PW not in flat
