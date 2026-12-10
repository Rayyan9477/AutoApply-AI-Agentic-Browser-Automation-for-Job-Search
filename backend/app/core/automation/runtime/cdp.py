"""The engine's OWN Chrome DevTools connection (adoption plan 2.5, rows 3.3 / 3.8 / 3.9 / 3.13).

browser-use 1.x drives the page through its REPL and daemon; it gives us no hooks. Everything the
engine must guarantee independent of the model therefore goes over a second, engine-owned
websocket to the browser:

* ``Target.setAutoAttach(flatten, waitForDebuggerOnStart)`` so EVERY page, cross-origin (OOPIF)
  iframe and worker gets, before its first request: ``Network.setBlockedURLs`` (egress list), the
  ``SubmissionWatcher`` feed, the URL timeline and a click/submit hook (a runtime binding in an
  ISOLATED world of every frame, re-installed after ``document.open()``);
* CAPTCHA detection, observe only: the hook's pointer / key reports
  (``captcha_guard.captcha_touch``, the frame resolved here from the binding's execution
  context) and the top-level document of every page (``captcha_guard.classify_interstitial``;
  ``Network`` events only, never Fetch: research doc 1.2);
* the ``Fetch`` domain (``Fetch.enable`` + ``failRequest(BlockedByClient)``) on every page / iframe
  target: ``Network.setBlockedURLs`` never applies to DOCUMENT requests (navigations, iframes,
  classic ``<form method=post>`` submits), so the egress list and ``freeze()`` use Fetch for them;
* a TEST-BED run (``test_bed`` + ``allowed_domains``, owner decision D2) also gets a strict
  browser-wide egress allowlist: a SESSION-LESS ``Fetch.enable('*')`` pauses every request of
  every target of any resource type (a popup or worker that does not exist yet included) before it
  leaves the browser. A WebSocket handshake is the exception: Fetch cannot pause it, the
  resolver rules contain it and ``Network.webSocketCreated`` records an off-list one in
  ``egress_denied``. Production keeps the private / metadata denylist only (no bare ``'*'``);
* the TENANT PIN (``tenant_pins``, ``runtime.tenant``): on a path-tenant ATS host
  (``jobs.lever.co/<slug>``) browser-use can only scope secrets and navigation by HOST, so every
  employer on the host would be typable. Every DOCUMENT request under a pinned root (any frame,
  any method) is judged by ``tenant.decide`` and failed with ``BlockedByClient`` unless it is the
  pinned tenant, a vendor alias / tenant-less page reached from it (a tenant-less non-GET only at
  a reviewed submit endpoint). A non-GET fetch / XHR / beacon there addressed to ANOTHER tenant
  (``tenant.write_off_pin``) is failed too: injected JS must not post the typed form to another
  employer, while the vendor's own one-segment endpoints (``/parseResume``) keep working.
  The per-target patterns are in force before a target runs, and (production) a SESSION-LESS
  ``Fetch.enable`` with the same patterns catches a popup's first navigation and a worker's
  requests; a bed run's ``'*'`` gate already does. Commits Fetch never sees (pushState routing,
  bfcache) are caught by ``Page.frameNavigated`` / ``Page.navigatedWithinDocument`` on EVERY frame
  -> ``on_tenant_violation``. A refused non-GET request, or such a commit, halts the run
  (``tenant_violation``);
* the submit lock (owner decision D3):``arm_submit_guard()`` at the submit gate adds
  ``XHR`` / ``Fetch`` / ``Document`` / ``Ping`` Fetch patterns to every page / non-vendor iframe
  target (and every shared worker; a CAPTCHA vendor frame is never paused by the lock), and
  ``Fetch.requestPaused`` is answered by ``SubmitGuard`` (a repeat of a spent submit request is
  failed with ``BlockedByClient``) while the ``Network`` events feed its result tracking;
* target setup is PIPELINED: every command is written, the resume last, and only then are the
  replies awaited (a paused popup answers renderer-side commands only once it runs);
* ``Browser.setDownloadBehavior(deny)``;
* cookies (``Storage.setCookies`` / ``getCookies``), evidence capture (text of every frame through
  an ISOLATED world, so page scripts cannot spoof it), the final screenshot, ``freeze()`` and the
  vaulted-password check (values never leave this module).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.core.automation.runtime import tenant
from app.core.automation.runtime.captcha_guard import (
    Interstitial,
    InterstitialAction,
    captcha_answer_patterns,
    captcha_touch,
    classify_interstitial,
    halt_selector_pairs,
    interstitial_needs_body,
    is_vendor_host,
    is_vendor_host_frame,
    matches_pattern,
    vendor_frame_js_source,
)
from app.core.automation.runtime.egress import (
    egress_allowed,
    egress_block_patterns,
    host_of,
    is_blocked_host,
)
from app.core.automation.runtime.evidence import SubmissionWatcher, SubmitGuard

logger = structlog.get_logger(__name__)

BINDING_NAME = "__aa_e7c1"  # obscure on purpose: page scripts get no reason to touch it
# The hook's ISOLATED world (Page.addScriptToEvaluateOnNewDocument worldName + Runtime.addBinding
# executionContextName): the page's main world can neither call the binding, read the hook's
# state, see its listeners nor patch the prototypes it uses.
HOOK_WORLD = "aa-hook"
# Binding kinds that are CAPTCHA signals ONLY (never submit signals): 'ptr' = a pointer event
# (pointerdown / click, trusted or not), 'kbd' = a TRUSTED keyboard activation or text entry (see
# the hook). The labelled 'key' (Enter) / 'click' / 'submit' kinds feed the SubmissionWatcher only.
_CAPTCHA_TOUCH_KINDS = frozenset({"ptr", "kbd"})
# Keyboard events on the same element closer together than this are ONE burst and report ONE
# 'kbd' (the burst's first event, at once): a typed answer is one interaction, not one per key.
KBD_BURST_MS = 1000
_INSTRUMENTED = frozenset({"page", "iframe"})
_NETWORKED = frozenset({"page", "iframe", "worker", "service_worker", "shared_worker"})
# Worker targets that get the submit lock's Fetch patterns once armed (ONE session per target).
# A service worker that answers a page's submit with respondWith(fetch(request)) sends it from its
# own target, where the page's Fetch pause never sees it (round 2, finding #19). Fail OPEN: a
# failure to enable is recorded in ``setup_failures``, never raised.
_WORKER_GUARDED = frozenset({"service_worker"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_MAX_FRAME_TEXT = 20_000
_MAX_TRACKED_REQUESTS = 4000
_HARNESS_MARKER = "\U0001f434"  # browser-harness prefixes the title of the tabs it owns with this
# A self-clearing challenge (Cloudflare / Vercel managed or non-interactive, the reCAPTCHA WAF
# page) gets this long on the run's current page before the engine treats it as a CAPTCHA wall.
# A module constant (owner decision D6); tests patch it.
INTERSTITIAL_GRACE_S = 20.0
_MAX_EGRESS_DENIED = 200  # requests the test-bed allowlist refused, kept for the run's signals
# Resource types the submit lock pauses once armed (never a bare '*': Turnstile and friends).
_GUARD_RESOURCE_TYPES = ("XHR", "Fetch", "Document", "Ping")
# Besides Documents, the requests a page script can send the form's data with (fetch, XHR,
# sendBeacon): under a pinned root, a non-GET one addressed to another tenant is refused.
_TENANT_WRITE_TYPES = ("XHR", "Fetch", "Ping")
_MAX_BODY_CHECKS = 64  # top-level 403 documents whose body is still to be read
_MAX_BODY_BYTES = 512 * 1024
_MAX_WAIT_KINDS = 8
_MAX_FRAME_DEPTH = 8

# The page hook, in the isolated world HOOK_WORLD of every frame, reporting through the binding:
# * 'click' (+ label of the clicked button-like element), 'submit' (+ label of the submitter),
#   'key' (Enter, + label of the focused control): submit signals for the SubmissionWatcher,
#   never CAPTCHA ones;
# * 'ptr' (pointerdown, click; trusted or not) and 'kbd': CAPTCHA signals, label-free. 'kbd' is
#   a TRUSTED (UA-generated: CDP Input.*, a real keyboard, execCommand) keyboard event that can
#   operate something: Enter / Space by key, code OR keyCode (raw CDP input may carry no DOM
#   key; Space on a plain link only scrolls, so it is exempt) on any focused element; a typing
#   key on an editable target; an arrow / Home / End / PageUp / PageDown on a slider-like
#   widget; or text entry with no key event (beforeinput, a text-edit 'input', paste). Tab /
#   Shift+Tab, modifiers, Escape and focus moves never report (no focus / blur listener). A page
#   script's synthetic keyboard event never reports (owner decision 2026-12-09; a synthetic
#   CLICK still does, through 'ptr'). One 'kbd' per burst per element (KBD_BURST_MS), on the
#   leading edge;
# * 'ptr' / 'key' / 'kbd' also carry w = the CAPTCHA_HALT_SELECTORS vendor whose element is on the
#   event's composedPath() (or, in a same-origin child frame such as the PerimeterX about:blank
#   iframe, on its frameElement chain) and t = isTrusted. The FRAME an event fired in is resolved
#   engine-side (binding call -> execution context -> frame), never reported by the page.
# A TRUSTED pointer / text-input / non-navigation key event inside such a widget, or anywhere in a
# CAPTCHA vendor document (``VD``: the hook's own document URL matches a vendor frame pattern; the
# URL is only used for this local decision and is never reported), is also swallowed
# (stopImmediatePropagation + preventDefault): the run halts on it anyway, and the widget never
# sees the input even while the network freeze is still in flight.
# The natives it calls (JSON.stringify, the binding, performance.now, matches / closest /
# composedPath) are captured when it installs. Re-armable without global state: a live copy marks
# the '@B_p' ping Event itself. document.open() erases every listener (the ping's too), so a
# re-injection then installs a fresh copy. Evaluates to true when it installed itself, false when
# a live copy was already there.
_HOOK_TEMPLATE = (
    "(()=>{const p=new Event('@B_p');try{dispatchEvent(p)}catch(x){}if(p.@B_ok)return false;"
    "addEventListener('@B_p',e=>{e.@B_ok=1},true);"
    "const J=JSON.stringify,B=window.@B,now=performance.now.bind(performance),"
    "M=Element.prototype.matches,C=Element.prototype.closest,CP=Event.prototype.composedPath;"
    "const W=@W;let VD=false;try{VD=new RegExp(@V,'i').test(location.href)}catch(x){}"
    "const wid=e=>{try{for(const n of CP.call(e)){"
    "if(n&&n.nodeType===1)for(const[k,s]of W)if(M.call(n,s))return k}"
    "let w=window;for(let i=0;i<8&&w!==w.parent;i++){const f=w.frameElement;if(!f)break;"
    "for(const[k,s]of W)if(C.call(f,s))return k;w=w.parent}}catch(x){}return ''};"
    "const send=(k,l,e,w)=>{try{const d={k:k,l:String(l||'').slice(0,80)};"
    "if(e){d.w=w;d.t=e.isTrusted?1:0}(B||window.@B)(J(d))}catch(x){}};"
    "const lab=(el)=>{const b=el&&el.closest&&el.closest("
    "'button,a,input[type=submit],input[type=button],[role=button]');"
    "return b?String(b.innerText||b.value||b.getAttribute('aria-label')||b.id||'').trim():''};"
    "const NAV={__proto__:null,Tab:1,Shift:1,Control:1,Alt:1,Meta:1,CapsLock:1};"
    "const on=(t,f,key)=>addEventListener(t,e=>{let w='';try{w=wid(e)}catch(x){}"
    "try{if(f)f(e,w)}catch(x){}"
    "if((w||VD)&&e.isTrusted&&!(key&&(e.key in NAV))){"
    "try{e.stopImmediatePropagation();e.preventDefault()}catch(x){}}},true);"
    # ---- CAPTCHA keyboard signal 'kbd' (label-free; see the comment block above) ----
    # One report per burst per target element, on the leading edge; a NaN clock starts a burst.
    "let kt=-1e9,kel=null;"
    "const kbd=(e,t,w)=>{const n=now(),q=t!==kel||!(n-kt<=@Q);kt=n;kel=t;"
    "if(q)send('kbd','',e,w)};"
    "const tg=e=>{try{const p=CP.call(e);if(p&&p[0])return p[0]}catch(x){}return e.target};"
    "const OPK={__proto__:null,ArrowUp:1,ArrowDown:1,ArrowLeft:1,ArrowRight:1,Home:1,End:1,"
    "PageUp:1,PageDown:1};"
    "const ED='input,textarea,select,[role=textbox],[role=searchbox],[role=combobox],"
    "[role=spinbutton]';"
    "const OP='[role=slider],[role=spinbutton],[role=radio],input[type=range]';"
    "const kd=(e,w)=>{if(!e.isTrusted)return;let k='',c='',kc=0,t=null;"
    "try{k=''+(e.key||'')}catch(x){}try{c=''+(e.code||'')}catch(x){}"
    "try{kc=e.keyCode||e.charCode||0}catch(x){}try{t=tg(e)}catch(x){}"
    # activation: Enter / Space by key, code OR keyCode (raw CDP input may carry no DOM key)
    "const sp=k===' '||k==='Spacebar'||c==='Space'||kc===32;"
    "let a=sp||k==='Enter'||c==='Enter'||c==='NumpadEnter'||kc===13;"
    # Space on a plain link scrolls, it never activates it (if the check throws: still counts)
    "if(a&&sp&&k!=='Enter'&&kc!==13){try{if(t&&t.nodeType===1&&M.call(t,'a[href]:not([role])'))"
    "a=false}catch(x){}}"
    # typing keys only on an editable target; value keys only on a slider-like widget
    "if(!a&&t&&t.nodeType===1){try{const m=e.ctrlKey||e.metaKey||e.altKey;"
    "a=(!m&&(k.length===1||k==='Backspace'||k==='Delete'||k===''||k==='Unidentified')"
    "&&(t.isContentEditable||M.call(t,ED)))||((k in OPK)&&!!C.call(t,OP))}catch(x){a=false}}"
    "if(a)kbd(e,t,w)};"
    # text entry with no key event (Input.insertText, IME, paste, execCommand). An 'input' counts
    # only as a text edit (inputType set): a checkbox / select 'input' is not keyboard entry.
    "const ti=(e,i,w)=>{if(!e.isTrusted)return;if(i){let y='';try{y=''+(e.inputType||'')}"
    "catch(x){}if(!y)return}let t=null;try{t=tg(e)}catch(x){}kbd(e,t,w)};"
    # ---- listeners ----
    # A click on a button-like control is ALWAYS reported, even with an empty label (an icon-only
    # button): the guard treats '' as a broad gesture. The target comes from the composed path, so a
    # button inside an open shadow root is found too.
    "on('click',(e,w)=>{let t=null,b=false;try{t=tg(e);b=!!(t&&t.nodeType===1&&C.call(t,"
    "'button,a,input[type=submit],input[type=button],input[type=image],[role=button]'))}"
    "catch(x){}if(b)send('click',lab(t));send('ptr','',e,w)});"
    "on('pointerdown',(e,w)=>send('ptr','',e,w));"
    # the submitter's label lets the watcher tell a final submit from Continue / Sign in / Search
    "addEventListener('submit',e=>{let l='';try{l=lab(e.submitter)}catch(x){}"
    "send('submit',l)},true);"
    # Enter keeps its labelled 'key' event: the SUBMIT watcher's signal only (never a CAPTCHA one).
    "on('keydown',(e,w)=>{if(e.key==='Enter')send('key',lab(document.activeElement),e,w);"
    "kd(e,w)},1);"
    "on('keypress',kd,1);"
    "on('beforeinput',(e,w)=>ti(e,0,w));"
    "addEventListener('input',e=>{let w='';try{w=wid(e)}catch(x){}ti(e,1,w)},true);"
    "on('paste',(e,w)=>ti(e,0,w));"
    "for(const t of['pointerup','mousedown','mouseup','dblclick','auxclick','contextmenu',"
    "'touchstart','touchend'])on(t,null);"
    "on('keyup',null,1);"
    "return true})()"
)


@functools.lru_cache(maxsize=2)
def hook_js(test_bed: bool = False) -> str:
    """The page hook for one run (``test_bed`` adds the bed's vendor-frame URLs to the swallow)."""
    return (
        _HOOK_TEMPLATE.replace("@W", json.dumps(halt_selector_pairs(), separators=(",", ":")))
        .replace("@V", json.dumps(vendor_frame_js_source(test_bed=test_bed)))
        .replace("@B", BINDING_NAME)
        .replace("@Q", str(KBD_BURST_MS))
    )


HOOK_JS = hook_js(False)

_TEXT_JS = (
    "(()=>{const t=document.body?document.body.innerText:'';"
    f"return t.length>{_MAX_FRAME_TEXT}?t.slice(0,{_MAX_FRAME_TEXT}):t}})()"
)
_PASSWORDS_JS = (
    "(()=>{const out=[];const walk=(root)=>{"
    "for(const el of root.querySelectorAll('input')){"
    "if(String(el.type||'').toLowerCase()==='password'&&el.value)out.push(el.value)}"
    "for(const el of root.querySelectorAll('*')){if(el.shadowRoot)walk(el.shadowRoot)}};"
    "walk(document);return out})()"
)
_FOCUS_JS = "document.visibilityState==='visible'&&document.hasFocus()"


class CdpError(RuntimeError):
    """A CDP command failed or the connection closed."""

    def __init__(self, message: str, *, method: str = "", code: int | None = None) -> None:
        super().__init__(message)
        self.method = method
        self.code = code


def _target_gone(exc: CdpError) -> bool:
    msg = str(exc).lower()
    needles = ("target closed", "no session", "session with given id", "not found")
    return any(t in msg for t in needles)


def _retrieve(fut: asyncio.Future[Any]) -> None:
    """Done-callback: mark a reply nobody awaited as retrieved (no "never retrieved" noise)."""
    if not fut.cancelled():
        fut.exception()


EventHandler = Callable[[str, dict[str, Any], str | None], Awaitable[None] | None]


class CdpConnection:
    """Minimal async CDP client over one websocket (flat sessions)."""

    def __init__(self, ws_url: str, on_event: EventHandler) -> None:
        self._url = ws_url
        self._on_event = on_event
        self._ws: Any = None
        self._ids = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self.closed = False

    async def connect(self) -> None:
        from websockets.asyncio.client import connect

        self._ws = await connect(
            self._url, max_size=None, open_timeout=15, ping_interval=None, compression=None
        )
        self._reader = asyncio.create_task(self._read_loop(), name="cdp-reader")

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                    continue
                result = self._on_event(
                    msg.get("method", ""), msg.get("params") or {}, msg.get("sessionId")
                )
                if asyncio.iscoroutine(result):
                    task = asyncio.create_task(result)
                    self._tasks.add(task)
                    task.add_done_callback(self._task_done)
        except Exception as exc:  # connection dropped: fail every waiter
            logger.debug("cdp.reader_stopped", error=str(exc))
        finally:
            self.closed = True
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(CdpError("CDP connection closed"))
            self._pending.clear()

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.warning("cdp.event_handler_failed", error=repr(exc))

    async def post(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> asyncio.Future[dict[str, Any]]:
        """WRITE a command now and return the unawaited reply future (``result`` awaits it).

        Frames leave in call order, so a caller can write a batch of commands, then a final one,
        before waiting for any answer (a paused target answers renderer-side commands only once it
        runs)."""
        if self.closed or self._ws is None:
            raise CdpError("CDP connection closed", method=method)
        self._ids += 1
        mid = self._ids
        payload: dict[str, Any] = {"id": mid, "method": method, "params": dict(params or {})}
        if session_id:
            payload["sessionId"] = session_id
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        try:
            await self._ws.send(json.dumps(payload))
        except Exception as exc:
            self._pending.pop(mid, None)
            raise CdpError(f"{method} failed: {exc}", method=method) from exc
        return fut

    async def result(
        self, fut: asyncio.Future[dict[str, Any]], method: str, *, timeout: float = 20.0
    ) -> dict[str, Any]:
        """The reply of a ``post``: the command's result, or a ``CdpError`` (error / timeout)."""
        try:
            msg = await asyncio.wait_for(fut, timeout)
        except TimeoutError as exc:
            raise CdpError(f"{method} timed out after {timeout}s", method=method) from exc
        except CdpError:
            raise
        except Exception as exc:
            raise CdpError(f"{method} failed: {exc}", method=method) from exc
        finally:
            for mid in [k for k, v in self._pending.items() if v is fut]:
                self._pending.pop(mid, None)
        if "error" in msg:
            err = msg["error"]
            raise CdpError(str(err.get("message", err)), method=method, code=err.get("code"))
        return msg.get("result") or {}

    async def send(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        fut = await self.post(method, params, session_id=session_id)
        return await self.result(fut, method, timeout=timeout)

    async def close(self) -> None:
        self.closed = True
        for task in list(self._tasks):
            task.cancel()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._ws.close(), 3)
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader


@dataclass
class _Session:
    session_id: str
    target_id: str
    type: str
    url: str = ""
    main_frame_id: str | None = None
    dead: bool = False
    subtype: str = ""  # targetInfo.subtype: "prerender" pages are never classified
    loader_id: str = ""  # loaderId of the document the main frame committed last


@dataclass(eq=False)
class _Wall:
    """The anti-bot document a page's main frame is on (one per tab). ``since`` is the first
    response of this challenge episode, so a challenge that reloads itself keeps one clock."""

    kind: str
    action: InterstitialAction
    url: str
    loader_id: str
    since: float
    committed: bool = False  # the main frame committed this document (Page.frameNavigated)
    raised: bool = False  # it halted the run


@dataclass(frozen=True)
class BlockedRequest:
    """A request the browser refused (``Network.loadingFailed`` with a block reason)."""

    url: str
    method: str
    resource_type: str
    reason: str
    session_id: str = ""


@dataclass(frozen=True)
class TimelineEntry:
    t: float
    session_id: str
    target_id: str
    url: str


@dataclass
class EngineCdp:
    """Everything the engine does over its own CDP connection."""

    ws_url: str
    watcher: SubmissionWatcher
    test_bed: bool = False
    user_agent_override: str | None = None
    extra_block_patterns: Sequence[str] = ()
    # The run's allowed domains. ENFORCED browser-wide (every resource type) only in a test-bed run
    # (owner decision D2); production keeps the private / metadata denylist until the owner approves
    # a per-ATS infrastructure list.
    allowed_domains: Sequence[str] = ()
    # ``{root: key}``: the path-tenant ATS roots whose Documents are pinned to one tenant. Comes
    # only from the parent's preflight data, never learned from the page (a pin learned from the
    # first page that shows up could be poisoned).
    tenant_pins: Mapping[str, str] = field(default_factory=dict)
    # called (root) when a refused request or a commit is a HALT-worthy tenant violation: a
    # refused non-GET Document or write (another company's form was POSTed), or a document /
    # same-document commit on another tenant. A refused GET navigation alone is only recorded.
    on_tenant_violation: Callable[[str], None] | None = None
    on_ui_event: Callable[[str, str], None] | None = None
    # called (url of the CAPTCHA frame or page) when a pointer event or a TRUSTED keyboard
    # activation / text entry lands inside a CAPTCHA (a vendor document, an in-process vendor
    # frame or an in-page widget; trusted events only for the latter two): the agent is touching
    # a challenge it must never touch (the engine halts the run). Keyboard focus passing through
    # never calls it.
    on_captcha_interaction: Callable[[str], None] | None = None
    # called (interstitial kind, page url) when the page the run is on IS a CAPTCHA page (no agent
    # fault; the engine halts the run). At most once per run, never after disarm_interstitials().
    on_captcha_interstitial: Callable[[str, str], None] | None = None
    interstitial_grace_s: float = field(default_factory=lambda: INTERSTITIAL_GRACE_S)

    conn: CdpConnection = field(init=False)
    sessions: dict[str, _Session] = field(default_factory=dict)
    timeline: list[TimelineEntry] = field(default_factory=list)
    frozen: bool = False
    downloads_denied: int = 0
    downloads_completed: int = 0
    post_freeze_requests: int = 0
    tainted: bool = False  # a target could not be instrumented (egress/watcher) and was not resumed
    setup_failures: list[str] = field(default_factory=list)
    blocked_log: list[BlockedRequest] = field(default_factory=list)
    # requests the test-bed egress allowlist failed (bounded; the run's ``egress_denied`` signals)
    egress_denied: list[BlockedRequest] = field(default_factory=list)
    # tenant-pin refusals (bounded; ``url`` is ``tenant:<root>``, never a URL: it can hold tokens)
    tenant_denied: list[BlockedRequest] = field(default_factory=list)
    tenant_denied_total: int = 0
    # the submit lock (D3): inert until ``arm_submit_guard()`` at the submit gate
    submit_guard: SubmitGuard = field(default_factory=lambda: SubmitGuard(gesture_feed=True))
    captcha_interactions: int = 0
    # untrusted events in an in-process vendor frame / in-page widget: observe only, never a halt
    captcha_synthetic_touches: int = 0
    captcha_interstitial: str | None = None  # the interstitial kind that halted the run
    captcha_waits: list[str] = field(default_factory=list)  # anti-bot pages that did not halt
    submit_interstitial: str | None = None  # an interstitial answered a non-GET request
    hook_reinstalls: int = 0  # the hook re-installed itself after document.open()
    _walls: dict[str, _Wall] = field(default_factory=dict)  # page session -> its anti-bot doc
    _walls_armed: bool = True
    _wall_timer: asyncio.TimerHandle | None = None
    _body_checks: dict[tuple[str, str], tuple[str, int, str]] = field(default_factory=dict)
    _ctx_frame: dict[tuple[str, int], str] = field(default_factory=dict)  # (sid, ctx) -> frame
    _frames: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)  # -> parent, url
    _requests: dict[tuple[str, str], tuple[str, str, str]] = field(default_factory=dict)
    _frozen_pending: dict[tuple[str, str], tuple[str, str, str]] = field(default_factory=dict)
    _titles: dict[str, str] = field(default_factory=dict)
    _focus_sid: str | None = None
    _setups: set[asyncio.Task[None]] = field(default_factory=set)
    _blocked: list[str] = field(default_factory=list)
    _captcha_patterns: list[str] = field(default_factory=list)
    _worker_guard: dict[str, str] = field(default_factory=dict)  # worker target -> guarded session
    # Fetch request ids the tenant pin allowed (a redirect hop's ``redirectedRequestId`` names its
    # predecessor), the network ids it already counted as denied, and the non-GET Documents under
    # a pinned root whose feed to the SubmissionWatcher waits for the request to resolve
    _tenant_allowed: dict[tuple[str, str], None] = field(default_factory=dict)
    _tenant_seen: dict[str, None] = field(default_factory=dict)
    _tenant_pending: dict[tuple[str, str], tuple[str, str, str]] = field(default_factory=dict)

    async def start(self) -> None:
        # The CAPTCHA answer gate stays CLOSED for the whole run (v1: a human solves out of band).
        self._captcha_patterns = captcha_answer_patterns(test_bed=self.test_bed)
        self._blocked = [
            *egress_block_patterns(test_bed=self.test_bed),
            *self.extra_block_patterns,
            *self._captcha_patterns,
        ]
        self.conn = CdpConnection(self.ws_url, self._handle_event)
        await self.conn.connect()
        await self.conn.send(
            "Browser.setDownloadBehavior", {"behavior": "deny", "eventsEnabled": True}
        )
        if self._gate_active:
            # Browser-wide egress gate (D2): a SESSION-LESS Fetch.enable pauses every request of
            # every target (a popup / OOPIF / worker that does not exist yet included, whatever the
            # auto-attach timing) of any resource type before it leaves the browser. A failure
            # aborts start(): no test-bed run without its gate.
            await self.conn.send(
                "Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]}
            )
        elif self.tenant_pins:
            # Production: the same browser-wide pause, under the pinned roots only and for the
            # pin's resource types (a popup's first navigation can run before its per-target
            # setup; a worker has none). A failure aborts start(): no pinned run without its pin.
            await self.conn.send("Fetch.enable", {"patterns": self._tenant_patterns()})
        await self.conn.send(
            "Target.setAutoAttach",
            {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
        )
        with contextlib.suppress(CdpError):  # titles: harness marker
            await self.conn.send("Target.setDiscoverTargets", {"discover": True})
        targets = (await self.conn.send("Target.getTargets")).get("targetInfos", [])
        known = {s.target_id for s in self.sessions.values()}
        for info in targets:
            if info.get("type") == "page" and info["targetId"] not in known:
                with contextlib.suppress(CdpError):
                    await self.conn.send(
                        "Target.attachToTarget", {"targetId": info["targetId"], "flatten": True}
                    )
        await self.settled()

    @property
    def _gate_active(self) -> bool:
        """The strict browser-wide egress allowlist is enforced (test-bed runs only, D2)."""
        return self.test_bed and bool(self.allowed_domains)

    async def settled(self, timeout: float = 15.0) -> None:
        """Wait until every in-flight target setup finished (targets are resumed by then)."""
        deadline = time.monotonic() + timeout
        while self._setups and time.monotonic() < deadline:
            await asyncio.wait(set(self._setups), timeout=max(0.05, deadline - time.monotonic()))

    async def close(self) -> None:
        self.disarm_interstitials()
        for task in list(self._setups):
            task.cancel()
        with contextlib.suppress(Exception):
            await self.conn.close()

    # ---- events -------------------------------------------------------------------------
    def _handle_event(
        self, method: str, params: dict[str, Any], session_id: str | None
    ) -> Awaitable[None] | None:
        if method == "Target.attachedToTarget":
            task = asyncio.create_task(self._setup_target(params, session_id))
            self._setups.add(task)
            task.add_done_callback(self._setups.discard)
            return None
        if method == "Target.detachedFromTarget":
            sess = self.sessions.get(params.get("sessionId", ""))
            if sess:
                sess.dead = True
                self._drop_wall(sess.session_id)
                self._evaluate_walls()
                if self._worker_guard.get(sess.target_id) == sess.session_id:
                    del self._worker_guard[sess.target_id]
                    task = asyncio.create_task(self._enable_worker_guard())  # another session
                    self._setups.add(task)
                    task.add_done_callback(self._setups.discard)
        elif method == "Network.requestWillBeSent":
            self._on_request_sent(params, session_id)
        elif method == "Network.webSocketCreated":
            self._on_websocket_created(params, session_id)
        elif method == "Network.loadingFailed":
            self._guard_feed("failed", params, session_id)
            self._on_loading_failed(params, session_id)
        elif method == "Network.responseReceived":
            self._guard_feed("response", params, session_id)
            self._on_request_left(params, session_id)
            self._on_response(params, session_id)
        elif method == "Network.loadingFinished":
            self._guard_feed("finished", params, session_id)
            self._on_request_left(params, session_id)
            return self._on_loading_finished(params, session_id)
        elif method == "Fetch.requestPaused":
            return self._on_request_paused(params, session_id)
        elif method == "Target.targetInfoChanged":
            info = params.get("targetInfo") or {}
            self._titles[info.get("targetId", "")] = str(info.get("title", ""))
            self._on_target_info(info)
        elif method == "Page.frameNavigated":
            self._on_frame_navigated(params, session_id)
        elif method == "Page.navigatedWithinDocument":
            sess = self.sessions.get(session_id or "")
            url = str(params.get("url", ""))
            self._note_frame(  # R4 reads the frame's current URL
                session_id, str(params.get("frameId") or ""), "", url
            )
            self._tenant_commit(url, session_id)  # pushState routing: no Document request at all
            if sess and params.get("frameId") == sess.main_frame_id:
                self._note_url(sess, url)
        elif method == "Page.frameAttached":
            frame_id, parent = params.get("frameId"), params.get("parentFrameId")
            self._note_frame(session_id, str(frame_id or ""), str(parent or ""), None)
        elif method == "Page.frameDetached":
            self._frames.pop((session_id or "", str(params.get("frameId") or "")), None)
        elif method == "Page.documentOpened":
            return self._on_document_opened(params, session_id)
        elif method == "Runtime.executionContextCreated":
            self._on_context_created(params, session_id)
        elif method == "Runtime.executionContextDestroyed":
            self._forget_contexts(session_id, params.get("executionContextId"))
        elif method == "Runtime.executionContextsCleared":
            self._forget_contexts(session_id, None)
        elif method == "Runtime.bindingCalled" and params.get("name") == BINDING_NAME:
            self._on_binding(
                params.get("payload", ""), session_id, params.get("executionContextId")
            )
        elif method == "Browser.downloadWillBegin":
            self.downloads_denied += 1
        elif method == "Browser.downloadProgress" and params.get("state") == "completed":
            self.downloads_completed += 1
        return None

    def _guard_feed(self, event: str, params: dict[str, Any], session_id: str | None) -> None:
        """Feed a ``Network`` event to the submit lock (its result tracking). Never raises: an
        exception here would stop the CDP reader. ``event``: sent, response, finished or failed."""
        sid, rid = session_id or "", str(params.get("requestId", ""))
        guard = self.submit_guard
        try:
            if event == "sent":
                req = params.get("request") or {}
                redirect = params.get("redirectResponse")
                if isinstance(redirect, dict):  # the previous hop answered: the same request id
                    guard.on_response(sid, rid, int(redirect.get("status") or 0))
                guard.on_sent(
                    sid,
                    rid,
                    str(req.get("method", "GET")),
                    str(params.get("type", "")),
                    str(req.get("url", "")),
                    req.get("postData") if isinstance(req.get("postData"), str) else None,
                    bool(req.get("hasPostData")),
                )
            elif event == "response":
                guard.on_response(sid, rid, int((params.get("response") or {}).get("status") or 0))
            elif event == "finished":
                guard.on_finished(sid, rid)
            elif event == "failed":
                guard.on_failed(
                    sid,
                    rid,
                    str(params.get("errorText", "")),
                    str(params.get("blockedReason", "")),
                    bool(params.get("canceled")),
                )
        except Exception as exc:  # a malformed event must never stop the CDP reader
            logger.warning("cdp.submit_guard_feed_failed", error_type=type(exc).__name__)

    def _on_request_sent(self, params: dict[str, Any], session_id: str | None) -> None:
        self._guard_feed("sent", params, session_id)  # ALL traffic, a vendor frame's included
        req = params.get("request") or {}
        method = str(req.get("method", "GET")).upper()
        rtype, url = str(params.get("type", "")), str(req.get("url", ""))
        key = (session_id or "", str(params.get("requestId", "")))
        if len(self._requests) >= _MAX_TRACKED_REQUESTS:
            self._requests.pop(next(iter(self._requests)))
        self._requests[key] = (url, method, rtype)
        if self._from_captcha_frame(session_id, frame_id=str(params.get("frameId") or "")):
            # A vendor widget's own traffic (reCAPTCHA reload/userverify, hCaptcha getcaptcha,
            # Arkose gt2, the bed's /verify) is never the application. Counted, a reload after the
            # page's Submit click (invisible reCAPTCHA is bound to it) turned a CAPTCHA wall into
            # SUBMIT_UNCONFIRMED. Still tracked above: a blocked answer still counts.
            return
        if not self.frozen:
            if self._tenant_defers(method, rtype, url):
                # a non-GET Document on a pinned ATS root (or a write the pin refuses): the tenant
                # pin may refuse it, and a refused POST never left the browser. Fed once the
                # request resolves.
                self._tenant_pending[key] = (url, method, rtype)
            else:
                self.watcher.on_request(method, rtype, url)
        elif method not in ("GET", "HEAD", "OPTIONS"):
            # Keep feeding the watcher AFTER the freeze: the request only stops counting once the
            # browser reports it blocked (a leak must still mark the application as attempted).
            self._frozen_pending[key] = (url, method, rtype)

    def _on_loading_failed(self, params: dict[str, Any], session_id: str | None) -> None:
        key = (session_id or "", str(params.get("requestId", "")))
        known = self._requests.get(key)
        err = str(params.get("errorText", ""))
        reason = str(params.get("blockedReason", ""))
        blocked = bool(reason) or "ERR_BLOCKED_BY_CLIENT" in err
        if known is not None and blocked:
            self.blocked_log.append(
                BlockedRequest(known[0], known[1], known[2], reason or err, key[0])
            )
        deferred = self._tenant_pending.pop(key, None)
        if deferred is not None and not blocked:  # failed for another reason: stay conservative
            self.watcher.on_request(deferred[1], deferred[2], deferred[0])
        pending = self._frozen_pending.pop(key, None)
        if pending is None:
            return
        if blocked:
            self.post_freeze_requests += 1
        else:  # failed for another reason: unknown whether bytes left, stay conservative
            self.watcher.on_request(pending[1], pending[2], pending[0])

    def _on_websocket_created(self, params: dict[str, Any], session_id: str | None) -> None:
        """A WebSocket handshake cannot be paused by Fetch: an off-list one is only RECORDED (the
        resolver rules of a test-bed run already stop it from leaving the box)."""
        url = str(params.get("url", ""))
        http_url = "http" + url[2:] if url[:2].lower() == "ws" else url  # ws(s):// -> http(s)://
        if (
            self._gate_active
            and not self.frozen
            and len(self.egress_denied) < _MAX_EGRESS_DENIED
            and not egress_allowed(http_url, self.allowed_domains, test_bed=self.test_bed)
        ):
            self.egress_denied.append(
                BlockedRequest(url, "GET", "WebSocket", "egress_allowlist", session_id or "")
            )

    def _on_request_left(self, params: dict[str, Any], session_id: str | None) -> None:
        key = (session_id or "", str(params.get("requestId", "")))
        deferred = self._tenant_pending.pop(key, None)
        if deferred is not None:  # a response came back: the tenant pin let it through
            self.watcher.on_request(deferred[1], deferred[2], deferred[0])
        pending = self._frozen_pending.pop(key, None)
        if pending is not None:  # a response came back: the request was NOT blocked
            self.watcher.on_request(pending[1], pending[2], pending[0])

    def resolve_pending(self) -> None:
        """End of run: a post-freeze non-GET request that was never reported blocked counts, and so
        does a pinned-root POST that never resolved (it may have reached the server)."""
        for url, method, rtype in [*self._tenant_pending.values(), *self._frozen_pending.values()]:
            self.watcher.on_request(method, rtype, url)
        self._tenant_pending.clear()
        self._frozen_pending.clear()

    def _on_request_paused(self, params: dict[str, Any], session_id: str | None) -> Awaitable[None]:
        req = params.get("request") or {}
        url = str(req.get("url", ""))
        request_id = params.get("requestId", "")
        # The test-bed allowlist (D2): a request of ANY resource type to a host outside the run's
        # allowed domains. Only a test-bed run enforces it; the denylist below is always on.
        off_list = self._gate_active and not egress_allowed(
            url, self.allowed_domains, test_bed=self.test_bed
        )
        if off_list and not self.frozen and len(self.egress_denied) < _MAX_EGRESS_DENIED:
            self.egress_denied.append(
                BlockedRequest(
                    url,
                    str(req.get("method", "GET")),
                    str(params.get("resourceType", "")),
                    "egress_allowlist",
                    session_id or "",
                )
            )
        # ``Network.setBlockedURLs`` never applies to DOCUMENT requests, so the extra and CAPTCHA
        # answer patterns are enforced here too (navigations, iframes, classic form posts).
        deny = (
            self.frozen
            or off_list
            or is_blocked_host(host_of(url), test_bed=self.test_bed)
            or matches_pattern(url, self.extra_block_patterns)
            or matches_pattern(url, self._captcha_patterns)
        )
        if not deny:
            deny = self._tenant_check(params, session_id)
        if (
            not deny
            and session_id
            and not self._from_captcha_frame(session_id, frame_id=str(params.get("frameId") or ""))
        ):
            # The submit lock. ONLY the per-target pause is consulted: the browser-wide gate
            # (session None) pauses the same request too, and one request must never block itself.
            # A CAPTCHA vendor frame's own traffic (invisible reCAPTCHA /reload, hCaptcha
            # getcaptcha) is never the application: never tracked, never blocked, never "first".
            try:
                main = self._is_main_frame(session_id, str(params.get("frameId") or ""))
                psess = self.sessions.get(session_id)
                loader_id = (
                    psess.loader_id if psess is not None and psess.type == "page" and main else ""
                )
                deny = self.submit_guard.decide_paused(
                    session_id,
                    str(params.get("networkId") or ""),
                    params.get("redirectedRequestId"),
                    str(req.get("method", "GET")),
                    str(params.get("resourceType", "")),
                    url,
                    req.get("postData"),
                    str(request_id),
                    main_frame=main,
                    loader_id=loader_id,
                )
            except Exception as exc:  # fail closed: an unreadable submit is never let through
                logger.warning("cdp.submit_guard_failed", error_type=type(exc).__name__)
                deny = self.submit_guard.armed
        return self._answer_paused(session_id, request_id, deny)

    # ---- tenant pin ---------------------------------------------------------------------------
    def _tenant_defers(self, method: str, rtype: str, url: str) -> bool:
        """A non-GET Document under a pinned root, or a write there the pin refuses: its watcher
        feed waits (see above)."""
        if not self.tenant_pins or method in _SAFE_METHODS:
            return False
        if rtype == "Document":
            return tenant.root_of(tenant.url_host(url), self.tenant_pins) is not None
        return rtype in _TENANT_WRITE_TYPES and bool(self._write_off_pin(url))

    def _write_off_pin(self, url: str) -> str:
        """Root when a non-GET fetch / XHR / beacon is addressed to another tenant of a pinned
        root (``tenant.write_off_pin``), else ''. The page's own vendor calls are not judged."""
        return tenant.write_off_pin(url, self.tenant_pins, test_bed=self.test_bed)

    def _frame_url(self, session_id: str | None, frame_id: str) -> str | None:
        """The URL the frame being navigated currently shows (None when unknown): a page's or an
        out-of-process iframe's root frame from the session, an in-process child from the frame
        records. The browser-wide pause carries no session: frame ids are browser-unique."""
        if not frame_id:
            return None
        sess = self.sessions.get(session_id or "")
        if sess is not None:
            if frame_id == sess.main_frame_id:
                return sess.url or None
            return self._frames.get((sess.session_id, frame_id), ("", ""))[1] or None
        for (_, fid), (_, url) in self._frames.items():
            if fid == frame_id:
                return url or None
        for s in self.sessions.values():
            if s.main_frame_id == frame_id:
                return s.url or None
        return None

    def _tenant_check(self, params: dict[str, Any], session_id: str | None) -> bool:
        """True = refuse this paused request (the tenant pin). Documents under a pinned root are
        judged by ``tenant.decide`` (an allowed one is remembered so a redirect hop can continue its
        chain); a non-GET fetch / XHR / beacon only by ``_write_off_pin``. Any error refuses (fail
        closed)."""
        rtype = str(params.get("resourceType", ""))
        if not self.tenant_pins or rtype not in ("Document", *_TENANT_WRITE_TYPES):
            return False
        req = params.get("request") or {}
        url, method = str(req.get("url", "")), str(req.get("method", "GET")).upper()
        sid, rid = session_id or "", str(params.get("requestId", ""))
        try:
            if rtype != "Document":
                root = "" if method in _SAFE_METHODS else self._write_off_pin(url)
                if not root:
                    return False  # a read, or a write to the pinned tenant / a tenant-less URL
                verdict = tenant.Verdict(True, "write_other_tenant", root)
            else:
                redirected = params.get("redirectedRequestId")
                verdict = tenant.decide(
                    url,
                    self.tenant_pins,
                    frame_url=self._frame_url(session_id, str(params.get("frameId") or "")),
                    chain_ok=(
                        redirected is not None and (sid, str(redirected)) in self._tenant_allowed
                    ),
                    test_bed=self.test_bed,
                    method=method,
                )
        except Exception as exc:  # never let a Document or a write through on an error
            logger.warning("cdp.tenant_verdict_failed", error_type=type(exc).__name__)
            verdict = tenant.Verdict(True, "error")
        if verdict.reason == tenant.ALLOW_UNPINNED.reason:
            return False
        if not verdict.deny:
            if len(self._tenant_allowed) >= _MAX_TRACKED_REQUESTS:
                self._tenant_allowed.pop(next(iter(self._tenant_allowed)))
            self._tenant_allowed[(sid, rid)] = None
            return False
        self._note_tenant_denial(
            str(params.get("networkId") or f"{sid}/{rid}"), verdict, url, method, sid, rtype
        )
        if method not in _SAFE_METHODS and self.on_tenant_violation is not None:
            self._tenant_violation(verdict.root)
        return True

    def _note_tenant_denial(
        self,
        net_id: str,
        verdict: tenant.Verdict,
        url: str,
        method: str,
        sid: str,
        rtype: str = "Document",
    ) -> None:
        """Count a refusal once per request (the session-less and the per-target pause both see
        it). Logs carry the root and a short hash of the tenant key, never a URL or the key."""
        if self.frozen or net_id in self._tenant_seen:
            return
        if len(self._tenant_seen) >= _MAX_TRACKED_REQUESTS:
            self._tenant_seen.pop(next(iter(self._tenant_seen)))
        self._tenant_seen[net_id] = None
        self.tenant_denied_total += 1
        ref = tenant.tenant_ref(url, test_bed=self.test_bed)
        logger.warning(
            "cdp.tenant_denied",
            root=verdict.root,
            reason=verdict.reason,
            method=method,
            key_hash=hashlib.sha256(ref.key.encode()).hexdigest()[:8] if ref else "",
        )
        if len(self.tenant_denied) < _MAX_EGRESS_DENIED:
            self.tenant_denied.append(
                BlockedRequest(f"tenant:{verdict.root}", method, rtype, verdict.reason, sid)
            )

    def _tenant_violation(self, root: str) -> None:
        try:
            if self.on_tenant_violation is not None:
                self.on_tenant_violation(root)
        except Exception as exc:  # the CDP reader must keep running
            logger.warning("cdp.tenant_callback_failed", error_type=type(exc).__name__)

    def _tenant_commit(self, url: str, session_id: str | None) -> None:
        """R5: a document / same-document commit on ANOTHER tenant of a pinned root, in any frame.
        Fetch cannot see pushState routing or a bfcache restore; the tenant-less pages Fetch
        already judged (R4) are not re-judged here."""
        if not self.tenant_pins or self.frozen:
            return
        root = tenant.landed_on_other_tenant(url, self.tenant_pins, test_bed=self.test_bed)
        if not root:
            return
        self.tenant_denied_total += 1
        if len(self.tenant_denied) < _MAX_EGRESS_DENIED:
            self.tenant_denied.append(
                BlockedRequest(f"tenant:{root}", "GET", "Document", "commit", session_id or "")
            )
        logger.warning("cdp.tenant_commit", root=root)
        self._tenant_violation(root)

    def _is_main_frame(self, session_id: str, frame_id: str) -> bool:
        """True when the paused request belongs to the target's main frame (a hidden iframe's
        Document must not become a submit key). Unknown frame or session counts as main."""
        sess = self.sessions.get(session_id)
        if sess is None or not frame_id or sess.main_frame_id is None:
            return True
        return frame_id == sess.main_frame_id

    async def _answer_paused(self, session_id: str | None, request_id: str, deny: bool) -> None:
        method, args = (
            ("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
            if deny
            else ("Fetch.continueRequest", {"requestId": request_id})
        )
        with contextlib.suppress(CdpError):  # the request/target may be gone already
            await self.conn.send(method, args, session_id=session_id, timeout=10)

    def _on_binding(self, payload: str, session_id: str | None = None, ctx_id: Any = None) -> None:
        try:
            data = json.loads(payload)
            kind, label = str(data.get("k", "")), str(data.get("l", ""))
            widget, trusted = str(data.get("w") or "")[:40], data.get("t") == 1
        except (ValueError, AttributeError):
            return
        if kind in _CAPTCHA_TOUCH_KINDS:
            # 'ptr' / 'kbd': CAPTCHA signals only, never submit ones (any label is ignored). The
            # Enter 'key' event is the submit watcher's label channel only: a trusted Enter also
            # sends 'kbd', and a page script's synthetic Enter must never halt a run.
            self._note_captcha_touch(
                session_id, widget=widget, trusted=trusted, ctx_id=ctx_id, via=kind
            )
            return
        if self._from_captcha_frame(session_id, ctx_id=ctx_id):
            return  # a vendor widget's own "Submit" / "Verify" button is never the form's submit
        self.watcher.note_ui_event(kind, label, session_id=session_id or "")
        if kind in ("click", "submit", "key"):
            self.submit_guard.note_gesture(kind, label)
        if self.on_ui_event is not None:
            self.on_ui_event(kind, label)

    def captcha_answers_blocked(self) -> int:
        """Requests to a CAPTCHA answer endpoint the browser refused (covers a JS-only answer
        that fires no pointer event)."""
        return sum(1 for b in self.blocked_log if matches_pattern(b.url, self._captcha_patterns))

    def _from_captcha_frame(
        self, session_id: str | None, *, frame_id: str = "", ctx_id: Any = None
    ) -> bool:
        """True for traffic / UI events of a CAPTCHA vendor frame: never the application.

        Conservative (owner decision D6): only a frame served from a known VENDOR host qualifies
        (``is_vendor_host_frame``), never a medium, host-agnostic pattern match. Covers an
        out-of-process vendor iframe session AND an in-process one (same-site frame, resolved
        from the request's ``frameId`` or the binding's execution context)."""
        sess = self.sessions.get(session_id or "")
        if sess is None:
            return False
        if sess.type == "iframe" and is_vendor_host_frame(sess.url, test_bed=self.test_bed):
            return True
        if frame_id:
            urls = self._frame_chain_of(sess, frame_id)
        elif isinstance(ctx_id, int):
            urls = self._frame_chain(sess, ctx_id)
        else:
            return False
        return any(is_vendor_host_frame(u, test_bed=self.test_bed) for u in urls)

    def _note_captcha_touch(
        self,
        session_id: str | None,
        *,
        widget: str = "",
        trusted: bool = False,
        ctx_id: Any = None,
        via: str = "ptr",
    ) -> None:
        """A pointer / key event came from ``session_id`` (execution context ``ctx_id``): count
        it when it landed in a CAPTCHA (``captcha_guard.captcha_touch``). An in-process child
        frame reports through its parent's session; its URL chain is resolved here."""
        sess = self.sessions.get(session_id or "")
        if sess is None or self.frozen:
            return
        touch = captcha_touch(
            session_type=sess.type,
            session_url=sess.url,
            frame_urls=self._frame_chain(sess, ctx_id),
            widget=widget,
            trusted=trusted,
            test_bed=self.test_bed,
        )
        if touch is None:
            return
        if not touch.halt:  # script-dispatched: page and vendor code do this too
            self.captcha_synthetic_touches += 1
            logger.info(
                "cdp.captcha_synthetic_touch", host=host_of(touch.url), surface=touch.surface
            )
            return
        self.captcha_interactions += 1
        logger.warning(
            "cdp.captcha_interaction", host=host_of(touch.url), surface=touch.surface, via=via
        )
        if self.on_captcha_interaction is not None:
            try:
                self.on_captcha_interaction(touch.url)
            except Exception as exc:  # a broken callback must never break event handling
                logger.warning("cdp.captcha_callback_failed", error_type=type(exc).__name__)

    def _frame_chain(self, sess: _Session, ctx_id: Any) -> tuple[str, ...]:
        """URLs of the in-process CHILD frame a hook event fired in and of its ancestors, up to
        (not including) the session's own document. Empty for that document or an unknown
        context: the page never tells us which frame it is."""
        if not isinstance(ctx_id, int):
            return ()
        return self._frame_chain_of(sess, self._ctx_frame.get((sess.session_id, ctx_id), ""))

    def _frame_chain_of(self, sess: _Session, frame_id: str) -> tuple[str, ...]:
        urls: list[str] = []
        for _ in range(_MAX_FRAME_DEPTH):
            if not frame_id or frame_id == sess.target_id:
                break
            parent, url = self._frames.get((sess.session_id, frame_id), ("", ""))
            urls.append(url)
            frame_id = parent
        return tuple(urls)

    def _note_frame(
        self, session_id: str | None, frame_id: str, parent: str, url: str | None
    ) -> None:
        if not session_id or not frame_id:
            return
        key = (session_id, frame_id)
        if key not in self._frames and len(self._frames) >= _MAX_TRACKED_REQUESTS:
            self._frames.pop(next(iter(self._frames)))
        old_parent, old_url = self._frames.get(key, ("", ""))
        self._frames[key] = (parent or old_parent, old_url if url is None else url)

    def _on_context_created(self, params: dict[str, Any], session_id: str | None) -> None:
        ctx = params.get("context") or {}
        ctx_id, frame_id = ctx.get("id"), str((ctx.get("auxData") or {}).get("frameId") or "")
        if not session_id or not isinstance(ctx_id, int) or not frame_id:
            return
        if len(self._ctx_frame) >= _MAX_TRACKED_REQUESTS:
            self._ctx_frame.pop(next(iter(self._ctx_frame)))
        self._ctx_frame[(session_id, ctx_id)] = frame_id

    def _forget_contexts(self, session_id: str | None, ctx_id: Any) -> None:
        sid = session_id or ""
        if isinstance(ctx_id, int):
            self._ctx_frame.pop((sid, ctx_id), None)
            return
        for key in [k for k in self._ctx_frame if k[0] == sid]:
            del self._ctx_frame[key]

    def _on_document_opened(
        self, params: dict[str, Any], session_id: str | None
    ) -> Awaitable[None] | None:
        """document.open() erased every listener of the frame, the hook's too: install it again
        into the same isolated world (Page.createIsolatedWorld returns the existing one)."""
        frame_id = str((params.get("frame") or {}).get("id") or "")
        sess = self.sessions.get(session_id or "")
        if sess is None or sess.dead or sess.type not in _INSTRUMENTED or not frame_id:
            return None
        return self._reinstall_hook(sess.session_id, frame_id)

    async def _reinstall_hook(self, sid: str, frame_id: str) -> None:
        try:
            world = await self.conn.send(
                "Page.createIsolatedWorld",
                {"frameId": frame_id, "worldName": HOOK_WORLD},
                session_id=sid,
                timeout=5,
            )
            res = await self.conn.send(
                "Runtime.evaluate",
                {
                    "expression": hook_js(self.test_bed),
                    "contextId": world["executionContextId"],
                    "returnByValue": True,
                },
                session_id=sid,
                timeout=5,
            )
        except (CdpError, KeyError, TypeError):
            return  # the frame is gone (or navigated): its next document gets the hook anyway
        if (res.get("result") or {}).get("value") is True:
            self.hook_reinstalls += 1
            logger.info("cdp.hook_reinstalled")

    # ---- layer 3: interstitial responses (observe only, never Fetch: research doc 1.2) -----
    def _on_response(self, params: dict[str, Any], session_id: str | None) -> None:
        """Classify the top-level document of a page (and any response to a non-GET request)."""
        sess = self.sessions.get(session_id or "")
        if sess is None or sess.type not in _INSTRUMENTED:
            return
        try:
            rid = str(params.get("requestId", ""))
            known = self._requests.get((sess.session_id, rid))
            non_get = known is not None and known[1] not in _SAFE_METHODS
            main_doc = (
                sess.type == "page"
                and sess.subtype != "prerender"
                and params.get("type") == "Document"
                and params.get("frameId") == sess.target_id  # a page's main frame id
            )
            if not main_doc and not non_get:
                return
            resp = params.get("response") or {}
            url, headers = str(resp.get("url", "")), resp.get("headers") or {}
            status = int(resp.get("status") or 0)
            hit = classify_interstitial(url if main_doc else "", status, headers)
            if hit is not None and non_get:
                self._note_submit_interstitial(hit.kind, url)
            if not main_doc:
                return
            loader_id = str(params.get("loaderId") or "")
            if hit is None and interstitial_needs_body(status, headers):
                # DataDome / PerimeterX keep the verdict in the body: Network.loadingFinished
                if len(self._body_checks) >= _MAX_BODY_CHECKS:
                    self._body_checks.pop(next(iter(self._body_checks)))
                self._body_checks[(sess.session_id, rid)] = (url, status, loader_id)
            elif hit is not None:
                self._set_wall(sess, hit, url, loader_id)
        except Exception as exc:  # a malformed event must never stop the CDP reader
            logger.warning("cdp.interstitial_check_failed", error_type=type(exc).__name__)

    def _on_loading_finished(
        self, params: dict[str, Any], session_id: str | None
    ) -> Awaitable[None] | None:
        key = (session_id or "", str(params.get("requestId", "")))
        pending = self._body_checks.pop(key, None)
        size = params.get("encodedDataLength")
        if pending is None or not isinstance(size, int | float) or size > _MAX_BODY_BYTES:
            return None
        return self._check_body(key[0], key[1], pending)

    async def _check_body(self, sid: str, request_id: str, doc: tuple[str, int, str]) -> None:
        url, status, loader_id = doc
        try:
            res = await self.conn.send(
                "Network.getResponseBody", {"requestId": request_id}, session_id=sid, timeout=5
            )
            body = str(res.get("body") or "")
            if res.get("base64Encoded"):
                body = base64.b64decode(body).decode("utf-8", "replace")
        except (CdpError, ValueError):
            return  # evicted / gone: unclassified (a miss, never a false halt)
        hit = classify_interstitial(url, status, {}, body)
        sess = self.sessions.get(sid)
        if hit is None or sess is None or sess.dead:
            return
        known = self._requests.get((sid, request_id))
        if known is not None and known[1] not in _SAFE_METHODS:
            self._note_submit_interstitial(hit.kind, url)
        if sess.loader_id == loader_id:  # still the tab's document: never a stale verdict
            self._set_wall(sess, hit, url, loader_id)

    def _note_submit_interstitial(self, kind: str, url: str) -> None:
        if self.submit_interstitial is None:
            self.submit_interstitial = kind
            logger.warning("cdp.submit_interstitial", kind=kind, host=host_of(url))

    def _set_wall(self, sess: _Session, hit: Interstitial, url: str, loader_id: str) -> None:
        prev = self._walls.get(sess.session_id)
        since = time.monotonic()
        if prev is not None and not prev.raised:
            if prev.kind == hit.kind:
                since = prev.since  # the same challenge again (it reloads itself): one clock
            else:
                self._note_wait(prev.kind)
        self._walls[sess.session_id] = _Wall(
            hit.kind, hit.action, url, loader_id, since, committed=sess.loader_id == loader_id
        )
        if hit.action == "wait":
            self._note_wait(hit.kind)
        self._evaluate_walls()

    def _on_main_commit(self, sess: _Session, loader_id: str) -> None:
        """A page's main frame committed a document (a navigation, a back/forward-cache restore,
        an error page after a blocked request): a wall on any other document is left behind."""
        sess.loader_id = loader_id
        wall = self._walls.get(sess.session_id)
        if wall is not None:
            if wall.loader_id == loader_id:
                wall.committed = True
            else:
                self._drop_wall(sess.session_id)
        self._evaluate_walls()

    def _drop_wall(self, sid: str) -> None:
        wall = self._walls.pop(sid, None)
        if wall is not None and not wall.raised:
            self._note_wait(wall.kind)  # served, then left (cleared, navigated away, tab closed)

    def _on_target_info(self, info: Mapping[str, Any]) -> None:
        target_id = str(info.get("targetId", ""))
        for sess in self.sessions.values():
            if sess.target_id == target_id and sess.type == "page":
                sess.subtype = str(info.get("subtype") or "")
        self._evaluate_walls()  # a moved harness tab marker can change the run's current page

    def _evaluate_walls(self) -> None:
        """Halt on the wall of the page the run is working in (``_latest_page``): a CAPTCHA page
        at once, a self-clearing challenge only once its grace is over. A wall on any other tab
        (background, popup, prerender) or on a document not committed yet never halts."""
        if not self._walls_armed or self.frozen or self.captcha_interstitial is not None:
            return
        try:
            sess = self._latest_page()
            wall = self._walls.get(sess.session_id) if sess is not None else None
            if wall is None or not wall.committed or wall.action == "wait":
                return
            left = 0.0
            if wall.action == "grace":
                left = wall.since + self.interstitial_grace_s - time.monotonic()
            if left > 0:
                self._arm_wall_timer(left)
                return
            wall.raised = True
            self._raise_interstitial(wall.kind, wall.url)
        except Exception as exc:  # never break the CDP reader
            logger.warning("cdp.interstitial_eval_failed", error_type=type(exc).__name__)

    def _arm_wall_timer(self, delay: float) -> None:
        if self._wall_timer is not None:
            self._wall_timer.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no loop (a synchronous unit test): re-checked on the next event
            self._wall_timer = None
            return
        self._wall_timer = loop.call_later(delay + 0.01, self._evaluate_walls)

    def _raise_interstitial(self, kind: str, url: str) -> None:
        self.captcha_interstitial = kind
        if self._wall_timer is not None:
            self._wall_timer.cancel()
            self._wall_timer = None
        logger.warning("cdp.captcha_interstitial", kind=kind, host=host_of(url))
        if self.on_captcha_interstitial is not None:
            try:
                self.on_captcha_interstitial(kind, url)
            except Exception as exc:  # a broken callback must never break event handling
                logger.warning("cdp.captcha_callback_failed", error_type=type(exc).__name__)

    def _note_wait(self, kind: str) -> None:
        if kind not in self.captcha_waits and len(self.captcha_waits) < _MAX_WAIT_KINDS:
            self.captcha_waits.append(kind)
            logger.info("cdp.captcha_wait", kind=kind)

    def disarm_interstitials(self) -> Interstitial | None:
        """The agent loop is over: no interstitial may start a halt from now on (evidence capture
        and teardown still await). Returns the wall the run's current page is still on and that
        did not halt it (a challenge within its grace, a device check that never cleared)."""
        self._walls_armed = False
        self.on_captcha_interstitial = None
        if self._wall_timer is not None:
            self._wall_timer.cancel()
            self._wall_timer = None
        sess = self._latest_page()
        current = self._walls.get(sess.session_id) if sess is not None else None
        for wall in self._walls.values():
            if wall is not current and not wall.raised:
                self._note_wait(wall.kind)  # on another tab: it did not stop the run
        if current is None or not current.committed or current.raised:
            return None
        return Interstitial(current.kind, current.action)

    def _on_frame_navigated(self, params: dict[str, Any], session_id: str | None) -> None:
        sess = self.sessions.get(session_id or "")
        frame = params.get("frame") or {}
        if sess is None:
            return
        frame_id, parent = str(frame.get("id") or ""), str(frame.get("parentId") or "")
        url = str(frame.get("url", "")) + str(frame.get("urlFragment") or "")
        self._note_frame(sess.session_id, frame_id, parent, url)  # in-process frame URLs
        self._tenant_commit(url, sess.session_id)  # every frame: the tenant pin's commit backstop
        # An out-of-process iframe's ROOT frame always has a parentId; its id is the target id.
        # Record its URL (the CAPTCHA guard keys on it); any other child frame is ignored.
        if parent and not (sess.type == "iframe" and frame_id == sess.target_id):
            return
        sess.main_frame_id = frame.get("id")
        was_vendor = self._is_vendor_session(sess)
        self._note_url(sess, url)
        if (
            sess.type == "iframe"
            and self.submit_guard.armed
            and not self.frozen
            and was_vendor != self._is_vendor_session(sess)
        ):  # the iframe moved onto / off a vendor URL: its Fetch patterns change
            task = asyncio.create_task(self._resend_patterns(sess))
            self._setups.add(task)
            task.add_done_callback(self._setups.discard)
        if sess.type == "page":
            self._on_main_commit(sess, str(frame.get("loaderId") or ""))
            if not url.startswith("chrome-error:"):  # a blocked navigation never happened
                # a real cross-document navigation closes the click window of THIS tab only
                self.watcher.note_navigation(sess.session_id)

    async def _resend_patterns(self, sess: _Session) -> None:
        with contextlib.suppress(CdpError):
            await self.conn.send(
                "Fetch.enable",
                {"patterns": self._fetch_patterns(sess)},
                session_id=sess.session_id,
                timeout=5,
            )

    def _note_url(self, sess: _Session, url: str) -> None:
        if url.startswith("chrome-error:"):
            return  # a request we blocked: keep the URL of the page the run was really on
        sess.url = url
        if sess.type == "page":
            self.timeline.append(
                TimelineEntry(time.monotonic(), sess.session_id, sess.target_id, url)
            )

    # ---- target setup -------------------------------------------------------------------
    def _is_vendor_session(self, sess: _Session | None) -> bool:
        return (
            sess is not None
            and sess.type == "iframe"
            and is_vendor_host_frame(sess.url, test_bed=self.test_bed)
        )

    def _tenant_patterns(self) -> list[dict[str, str]]:
        """Fetch patterns of the tenant pin: Documents and writes (``_TENANT_WRITE_TYPES``) under
        every pinned root. A paused read is continued at once (``_tenant_check``)."""
        return [
            {"urlPattern": u, "resourceType": t, "requestStage": "Request"}
            for t in ("Document", *_TENANT_WRITE_TYPES)
            for u in tenant.pin_patterns(self.tenant_pins)
        ]

    def _fetch_patterns(self, sess: _Session | None = None) -> list[dict[str, str]]:
        if self.frozen:
            return [{"urlPattern": "*", "requestStage": "Request"}]
        patterns = [{"urlPattern": u, "requestStage": "Request"} for u in self._blocked]
        if self.tenant_pins and sess is not None:  # the pin's requests under a pinned ATS root
            patterns += self._tenant_patterns()
        # a CAPTCHA vendor frame keeps only the block patterns: the lock never pauses its traffic
        # (research 1.2: Turnstile must not run under the typed '*' patterns)
        if self.submit_guard.armed and not self._is_vendor_session(sess):
            # Typed patterns only (never a bare '*'): the submit lock pauses the requests that can
            # carry an application, nothing else.
            patterns += [
                {"urlPattern": "*", "resourceType": t, "requestStage": "Request"}
                for t in _GUARD_RESOURCE_TYPES
            ]
        return patterns

    async def arm_submit_guard(self) -> None:
        """Arm the submit lock (D3) at the submit gate: from now on a repeat of a spent submit
        request is failed at the network layer whatever the model does. Re-sends the Fetch patterns
        to every live page / iframe target (new targets get them in ``_setup_target``) and RAISES
        when any live target could not be enabled: a partial lock must never look like a lock (the
        submit tool then freezes the browser and no click happens). Idempotent: a second approval
        (after a clear 4xx) re-arms and keeps the guard's history."""
        self.submit_guard.arm()
        sessions = self.live(*_INSTRUMENTED, "shared_worker")

        async def one(s: _Session) -> None:
            await self.conn.send(
                "Fetch.enable",
                {"patterns": self._fetch_patterns(s)},
                session_id=s.session_id,
                timeout=5,
            )

        results = await asyncio.gather(*(one(s) for s in sessions), return_exceptions=True)
        failures = [
            f"{s.type}: {res}"
            for s, res in zip(sessions, results, strict=True)
            if isinstance(res, BaseException) and not s.dead
        ]
        if failures:
            logger.warning("cdp.arm_submit_guard_failed", failed=len(failures))
            raise CdpError(f"arming failed on {len(failures)} target(s): {'; '.join(failures)}")
        await self._enable_worker_guard()  # fail open: recorded in setup_failures, never raised

    def _worker_guard_wanted(self, sess: _Session) -> bool:
        """True when ``sess`` (a service worker) should get the lock's patterns: armed, a web
        worker (not an extension's / a CAPTCHA vendor's), and no other live session of the same
        target already carries them (a second pause of one request would block itself)."""
        if sess.type not in _WORKER_GUARDED or sess.dead or not self.submit_guard.armed:
            return False
        if sess.url and not sess.url.startswith(("http://", "https://")):
            return False
        if is_vendor_host(sess.url, test_bed=self.test_bed):
            return False
        held = self.sessions.get(self._worker_guard.get(sess.target_id, ""))
        return held is None or held.dead or held.session_id == sess.session_id

    def _worker_guard_sessions(self) -> list[_Session]:
        """The live worker sessions to enable now (one per target; claims the target)."""
        out: list[_Session] = []
        for s in self.live(*_WORKER_GUARDED):
            if self._worker_guard_wanted(s):
                self._worker_guard[s.target_id] = s.session_id
                out.append(s)
        return out

    def _note_worker_failure(self, sess: _Session, exc: CdpError) -> None:
        if sess.dead or self.conn.closed or _target_gone(exc):
            return
        self._worker_guard.pop(sess.target_id, None)
        entry = f"{sess.type}:{exc.method or 'Fetch.enable'}"
        if entry not in self.setup_failures:
            self.setup_failures.append(entry)
        logger.warning("cdp.worker_guard_failed", type=sess.type, error=str(exc))

    async def _enable_worker_guard(self) -> None:
        async def one(s: _Session) -> None:
            try:
                await self.conn.send(
                    "Fetch.enable",
                    {"patterns": self._fetch_patterns()},
                    session_id=s.session_id,
                    timeout=5,
                )
            except CdpError as exc:
                self._note_worker_failure(s, exc)

        await asyncio.gather(*(one(s) for s in self._worker_guard_sessions()))

    async def _setup_target(self, params: dict[str, Any], _parent: str | None) -> None:
        sid = params["sessionId"]
        info = params.get("targetInfo") or {}
        sess = _Session(sid, info.get("targetId", ""), info.get("type", ""), info.get("url", ""))
        sess.subtype = str(info.get("subtype") or "")
        self.sessions[sid] = sess
        self._titles[sess.target_id] = str(info.get("title", ""))
        if sess.type == "page":
            self.timeline.append(TimelineEntry(time.monotonic(), sid, sess.target_id, sess.url))
        # (method, params, required): written in THIS order, then the resume, before any reply is
        # awaited. CDP runs one session's commands in order, so all are in force before the target
        # runs; a paused noopener popup answers renderer-side commands only once it runs, so
        # awaiting them first deadlocked (L2 redirect_newtab: "Network.enable timed out after
        # 10s", popup closed). Egress does not rest on this ordering alone: a test-bed run's
        # browser-wide gate (``start``) already holds every request of the new target.
        cmds: list[tuple[str, dict[str, Any] | None, bool]] = []
        if sess.type in _NETWORKED:
            urls = ["*"] if self.frozen else self._blocked
            cmds += [
                ("Network.enable", None, True),
                ("Network.setBlockedURLs", {"urls": urls}, True),
            ]
            if sess.type in _INSTRUMENTED:  # documents (navigations, iframes, form posts)
                cmds.append(("Fetch.enable", {"patterns": self._fetch_patterns(sess)}, True))
            elif sess.type == "shared_worker":
                # Fetch.enable on an ALREADY running shared worker does not intercept: it must be
                # in force before the worker runs (and is re-sent at arm time)
                cmds.append(
                    ("Fetch.enable", {"patterns": self._fetch_patterns()}, self.submit_guard.armed)
                )
            elif self._worker_guard_wanted(sess):
                # a service worker born after arming: its patterns are in force before it runs
                self._worker_guard[sess.target_id] = sid
                cmds.append(("Fetch.enable", {"patterns": self._fetch_patterns()}, False))
            if self.user_agent_override:
                ua = {"userAgent": self.user_agent_override}
                cmds.append(("Emulation.setUserAgentOverride", ua, False))
        if sess.type in _INSTRUMENTED:
            cmds += [
                ("Page.enable", None, True),
                ("Runtime.enable", None, True),
                # exposed ONLY in the hook's isolated world, never to page scripts
                (
                    "Runtime.addBinding",
                    {"name": BINDING_NAME, "executionContextName": HOOK_WORLD},
                    True,
                ),
                # every frame of the target, in-process children included
                (
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": hook_js(self.test_bed),
                        "runImmediately": True,
                        "worldName": HOOK_WORLD,
                    },
                    True,
                ),
                (
                    "Target.setAutoAttach",
                    {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                    True,
                ),
            ]
        if params.get("waitingForDebugger"):
            cmds.append(("Runtime.runIfWaitingForDebugger", None, False))
        posted: list[tuple[str, asyncio.Future[dict[str, Any]], bool]] = []
        try:
            for method, args, required in cmds:
                fut = await self.conn.post(method, args, session_id=sid)
                posted.append((method, fut, required))
            try:
                for method, fut, required in posted:
                    try:
                        await self.conn.result(fut, method, timeout=10)
                    except CdpError as exc:
                        if required:
                            raise
                        if (
                            method == "Fetch.enable"
                            and self._worker_guard.get(sess.target_id) == sid
                        ):
                            self._note_worker_failure(sess, exc)  # fail open, but on record
            finally:
                for _, fut, _ in posted:  # a reply nobody awaits must not log "never retrieved"
                    fut.add_done_callback(_retrieve)
            if sess.type in _INSTRUMENTED:
                await self._read_frame_tree(sess)
        except CdpError as exc:
            if sess.dead or self.conn.closed or _target_gone(exc):
                return  # the target vanished mid-setup: nothing to protect
            await self._fail_closed(sess, exc)

    async def _read_frame_tree(self, sess: _Session) -> None:
        """Initial main frame id / loader / URL from ``Page.getFrameTree``, read AFTER the resume:
        a reply that lost the race against ``Page.frameNavigated`` (it already named the frame) is
        stale and never applied, and a blank tree URL records nothing."""
        with contextlib.suppress(CdpError, KeyError):
            tree = (
                await self.conn.send("Page.getFrameTree", session_id=sess.session_id, timeout=10)
            )["frameTree"]["frame"]
            if sess.main_frame_id is not None:
                return
            sess.main_frame_id = tree.get("id")
            sess.loader_id = str(tree.get("loaderId") or "")
            url = str(tree.get("url") or "")
            if not url or url.startswith("about:blank"):
                return
            if sess.type == "page":
                self._note_url(sess, url)
            else:
                sess.url = url

    async def _fail_closed(self, sess: _Session, exc: CdpError) -> None:
        """Setup failed for a live target: it stays paused and (when closable) is closed."""
        self.tainted = True
        self.setup_failures.append(f"{sess.type}:{exc.method or 'setup'}")
        logger.warning("cdp.target_setup_failed", type=sess.type, error=str(exc))
        if sess.target_id:
            with contextlib.suppress(CdpError):
                await self.conn.send("Target.closeTarget", {"targetId": sess.target_id}, timeout=5)

    # ---- queries ------------------------------------------------------------------------
    def live(self, *types: str) -> list[_Session]:
        return [s for s in self.sessions.values() if not s.dead and (not types or s.type in types)]

    def _owned_pages(self) -> list[_Session]:
        pages = self.live("page")
        owned = [p for p in pages if self._titles.get(p.target_id, "").startswith(_HARNESS_MARKER)]
        return owned or pages

    def _latest_page(self) -> _Session | None:
        """The page the run is working in: the most recently navigated live page (preferring the
        tabs browser-harness marked as its own). Chrome's visible tab is NOT used: harness tabs are
        created in the background, so in a headful run the original tab can keep the focus."""
        cands = {p.session_id: p for p in self._owned_pages()}
        for entry in reversed(self.timeline):
            sess = cands.get(entry.session_id)
            if sess is not None and entry.url and not entry.url.startswith("about:blank"):
                return sess
        return next(iter(reversed(list(cands.values()))), None)

    def current_url(self) -> str:
        sess = self._latest_page()
        if sess is not None and sess.url:
            return sess.url
        alive = {s.session_id for s in self.live("page")}
        for entry in reversed(self.timeline):
            if entry.session_id in alive and entry.url and not entry.url.startswith("about:blank"):
                return entry.url
        return ""

    def current_host(self) -> str:
        return host_of(self.current_url())

    async def refresh_focus(self) -> None:
        """Pick the page the run is on; Chrome's focus only breaks a tie between marked tabs."""
        sess = self._latest_page()
        cands = self._owned_pages()
        if sess is None:
            self._focus_sid = None
            return
        self._focus_sid = sess.session_id
        if len(cands) <= 1 or any(e.session_id == sess.session_id for e in self.timeline):
            return

        async def probe(s: _Session) -> bool:
            r = await self.conn.send(
                "Runtime.evaluate",
                {"expression": _FOCUS_JS, "returnByValue": True},
                session_id=s.session_id,
                timeout=2,
            )
            return bool((r.get("result") or {}).get("value"))

        results = await asyncio.gather(*(probe(s) for s in cands), return_exceptions=True)
        hits = [s for s, ok in zip(cands, results, strict=True) if ok is True]
        if hits:
            self._focus_sid = hits[-1].session_id

    async def navigate(self, url: str, *, timeout: float = 20.0) -> None:
        pages = self.live("page")
        if not pages:
            raise CdpError("no page target to navigate")
        sid = pages[0].session_id
        res = await self.conn.send("Page.navigate", {"url": url}, session_id=sid, timeout=timeout)
        if res.get("errorText"):
            raise CdpError(
                f"navigation to the job URL failed: {res['errorText']}", method="Page.navigate"
            )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                r = await self.conn.send(
                    "Runtime.evaluate",
                    {"expression": "document.readyState", "returnByValue": True},
                    session_id=sid,
                    timeout=3,
                )
                if (r.get("result") or {}).get("value") in ("interactive", "complete"):
                    return
            except CdpError:
                pass
            await asyncio.sleep(0.1)

    async def set_cookies(self, cookies: Sequence[Mapping[str, Any]]) -> None:
        if cookies:
            await self.conn.send("Storage.setCookies", {"cookies": [dict(c) for c in cookies]})

    async def get_cookies(self) -> list[dict[str, Any]]:
        try:
            return list((await self.conn.send("Storage.getCookies")).get("cookies", []))
        except CdpError:
            return []

    async def _eval_in_frames(
        self, expression: str, *, timeout: float = 6.0
    ) -> list[tuple[bool, Any]]:
        """Evaluate in an isolated world of EVERY frame of every page/iframe target.

        Returns ``(ok, value)`` per frame; a frame that raised yields ``(False, None)``.
        """

        async def one(sid: str, frame_id: str) -> tuple[bool, Any]:
            try:
                w = await self.conn.send(
                    "Page.createIsolatedWorld",
                    {"frameId": frame_id, "worldName": "aa-evidence"},
                    session_id=sid,
                    timeout=timeout,
                )
                r = await self.conn.send(
                    "Runtime.evaluate",
                    {
                        "expression": expression,
                        "contextId": w["executionContextId"],
                        "returnByValue": True,
                    },
                    session_id=sid,
                    timeout=timeout,
                )
                return ("exceptionDetails" not in r), (r.get("result") or {}).get("value")
            except (CdpError, KeyError):
                return False, None

        async def frames_of(sess: _Session) -> list[tuple[bool, Any]]:
            try:
                tree = (
                    await self.conn.send(
                        "Page.getFrameTree", session_id=sess.session_id, timeout=timeout
                    )
                )["frameTree"]
            except (CdpError, KeyError):
                return [(False, None)]
            ids: list[str] = []

            def walk(node: dict[str, Any]) -> None:
                ids.append(node["frame"]["id"])
                for child in node.get("childFrames", []):
                    walk(child)

            walk(tree)
            res = await asyncio.gather(*(one(sess.session_id, i) for i in ids))
            # OOPIF children are listed by the parent but belong to their own session: skip those
            # failures when the child has a session of its own (it is evaluated there).
            oopif = {s.main_frame_id for s in self.live("iframe") if s.main_frame_id}
            return [r for r, fid in zip(res, ids, strict=True) if r[0] or fid not in oopif]

        sessions = self.live(*_INSTRUMENTED)
        groups = await asyncio.gather(*(frames_of(s) for s in sessions), return_exceptions=True)
        out: list[tuple[bool, Any]] = []
        for g in groups:
            out.extend(g if isinstance(g, list) else [(False, None)])
        return out

    async def shows_document(self, session_id: str, loader_id: str) -> bool:
        """True while a frame of the target ``session_id`` (its main frame, an in-process child
        frame, or the OOPIF root) is still on the document ``loader_id`` committed (for a Document
        request the networkId IS that loaderId)."""
        sess = self.sessions.get(session_id)
        if not loader_id or sess is None or sess.dead:
            return False
        try:
            tree = (await self.conn.send("Page.getFrameTree", session_id=session_id, timeout=5))[
                "frameTree"
            ]
        except (CdpError, KeyError):
            return False
        stack = [tree]
        while stack:
            node = stack.pop()
            if (node.get("frame") or {}).get("loaderId") == loader_id:
                return True
            stack.extend(node.get("childFrames") or [])
        return False

    async def frames_text(self) -> list[str]:
        """Visible text of every frame (isolated world: page scripts cannot spoof it)."""
        return [str(v) for ok, v in await self._eval_in_frames(_TEXT_JS) if ok and v]

    async def password_fields_match(self, expected_sha256: str) -> bool:
        """True iff every non-empty password input on every frame equals the vaulted password.

        Fails closed: a frame that cannot be inspected counts as a mismatch. Values stay in this
        function; only the verdict is returned.
        """
        expected = expected_sha256.strip().lower()
        for ok, values in await self._eval_in_frames(_PASSWORDS_JS):
            if not ok:
                return False
            for value in values or []:
                if hashlib.sha256(str(value).encode("utf-8")).hexdigest() != expected:
                    return False
        return True

    async def screenshot_png(self) -> bytes | None:
        import base64

        with contextlib.suppress(Exception):
            await self.refresh_focus()
        sess = self.sessions.get(self._focus_sid or "")
        if sess is None or sess.dead:
            pages = self.live("page")
            if not pages:
                return None
            sess = pages[-1]
        try:
            res = await self.conn.send(
                "Page.captureScreenshot", {"format": "png"}, session_id=sess.session_id, timeout=15
            )
            return base64.b64decode(res["data"])
        except (CdpError, KeyError, ValueError):
            return None

    async def freeze(self) -> None:
        """Block ALL network on every target and every target created from now on.

        ``Network.setBlockedURLs('*')`` stops sub-resources (fetch / XHR / images) but not document
        requests, so every page / iframe target also gets ``Fetch.enable('*')`` (answered with
        ``BlockedByClient``), which does stop a classic ``<form method=post>`` submit.
        """
        self.frozen = True
        sessions = self.live(*_NETWORKED)

        async def one(s: _Session) -> None:
            await self.conn.send(
                "Network.setBlockedURLs", {"urls": ["*"]}, session_id=s.session_id, timeout=5
            )
            if s.type in _INSTRUMENTED or self._worker_guard.get(s.target_id) == s.session_id:
                await self.conn.send(
                    "Fetch.enable",
                    {"patterns": self._fetch_patterns()},
                    session_id=s.session_id,
                    timeout=5,
                )

        results = await asyncio.gather(*(one(s) for s in sessions), return_exceptions=True)
        failures: list[str] = []
        for s, res in zip(sessions, results, strict=True):
            if isinstance(res, BaseException) and not s.dead:
                logger.warning("cdp.freeze_failed", type=s.type, error=str(res))
                failures.append(f"{s.type}: {res}")
        if failures:  # a partial freeze must never look like a freeze: the caller holds the run
            raise CdpError(f"freeze failed on {len(failures)} target(s): {'; '.join(failures)}")
