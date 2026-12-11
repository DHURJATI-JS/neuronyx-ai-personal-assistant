"""Chromium engine for the built-in browser's live view (Playwright, headless).

* One Chromium, started lazily and stopped when idle, in its OWN thread and event loop (Proactor on Windows), so it
  works whatever loop the web server uses and heavy CDP traffic never stalls requests. The engine never touches the
  database or Redis: the web side passes in what it needs (prefs, rules) and gets results back.
* An isolated incognito BrowserContext per tab (popups share their opener's context, so sign-in pop-ups work);
  service workers blocked; at most NYX_BROWSER_ENGINE_TABS live tabs, idle ones closed (never while a
  picture-in-picture viewer watches them).
* Network: every context gets its own port on the forward proxy (browser_proxy) with <-loopback> proxied too. Chromium
  is started so nothing bypasses it: Chromium's own DNS resolver maps every name to NOTFOUND (only the proxy resolves),
  WebRTC may not use non-proxied UDP, QUIC / DNS prefetch / background networking are off. Non-web schemes (file:,
  chrome:, devtools: ...) are refused through CDP Fetch with scheme-only patterns (Playwright's route() would switch
  off Chromium's HTTP cache).
* Live view: CDP screencast JPEG frames to subscribers; mouse, keyboard (keys + IME text), wheel and viewport from the
  user; JS dialogs shown in our UI; popups become tabs in our strip; file choosers refused; downloads go into the
  scanned workspace/downloads pipeline. No stealth: Chromium keeps its own identity.
* Helpers run in an isolated world ("nyx", browser_world.js): ad / component hiding, login detection for the password
  manager, element picker, video discovery for picture-in-picture, live translation. No regex.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import secrets
import shutil
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..config import get_settings
from ..core.paths import get_paths
from . import browser, browser_blocker
from .browser_proxy import Proxy

log = logging.getLogger("neuronyx.browser.engine")

WORLD = "nyx"
WORLD_JS = (Path(__file__).with_name("browser_world.js")).read_text(encoding="utf-8")
BLOCKED_SCHEMES = ("file:*", "chrome:*", "chrome-extension:*", "chrome-untrusted:*", "devtools:*", "view-source:*", "ftp:*",
                   "filesystem:*", "jar:*", "ws+unix:*", "gopher:*")
MAX_DIM = 4096
FULL_PAGE_CAP = 16000
DIALOG_TIMEOUT = 60.0


class EngineError(RuntimeError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def proxy_settings(port: int) -> dict[str, str]:
    """Everything through our proxy - loopback too. Chromium skips the proxy for localhost / 127.0.0.1 / [::1] unless
    the bypass list says <-loopback>; Playwright adds it on its own, but not when PLAYWRIGHT_DISABLE_FORCED_CHROMIUM_
    PROXIED_LOOPBACK is set, so say it explicitly (a page must never reach the gateway, Redis or this app)."""
    return {"server": f"http://127.0.0.1:{port}", "bypass": "<-loopback>"}


def chromium_args(audio_local: bool) -> list[str]:
    return [
        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",  # Chromium resolves no names itself: the proxy does
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--enforce-webrtc-ip-permission-check",
        "--dns-prefetch-disable",
        "--disable-quic",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-domain-reliability",
        "--disable-sync",
        "--no-pings",
        "--no-first-run",
        "--disable-client-side-phishing-detection",
        "--disable-features=DnsOverHttps,MediaRouter,OptimizationHints,AutofillServerCommunication,Translate,"
        "InterestFeedContentSuggestions,CertificateTransparencyComponentUpdater,AcceptCHFrame",
        "--autoplay-policy=no-user-gesture-required",
    ]


@dataclass(eq=False)
class Subscriber:
    """A viewer of a tab (the browser page or a picture-in-picture window), living on the web server's loop."""

    deliver: Callable[[Any], None]  # thread-safe: called from the engine thread
    role: str = "view"


@dataclass(eq=False)
class Ctx:
    key: str
    context: Any
    port: int
    private: bool
    tabs: list[str] = field(default_factory=list)


@dataclass(eq=False)
class Tab:
    id: str
    ctx: Ctx
    page: Any
    cdp: Any
    private: bool
    width: int
    height: int
    dpr: float
    url: str = ""
    title: str = ""
    loading: bool = False
    can_back: bool = False
    can_forward: bool = False
    opener: str = ""
    subscribers: set[Subscriber] = field(default_factory=set)
    last_seen: float = field(default_factory=time.monotonic)
    blocked: int = 0
    blocked_hosts: deque = field(default_factory=lambda: deque(maxlen=200))
    refused: deque = field(default_factory=lambda: deque(maxlen=50))
    dialogs: dict[str, Any] = field(default_factory=dict)
    worlds: dict[str, int] = field(default_factory=dict)  # frame id -> isolated world context id
    main_frame: str = ""
    screencast: bool = False
    frame: bytes = b""
    dark: tuple[bool, bool] | None = None
    script_id: str = ""
    generation: int = -1
    crashed: bool = False
    inputs: asyncio.Queue | None = None  # mouse / keys / text, handled strictly in order
    worker: asyncio.Task | None = None

    def state(self) -> dict[str, Any]:
        return {"t": "state", "tab": self.id, "url": self.url, "title": self.title, "loading": self.loading, "back": self.can_back,
                "forward": self.can_forward, "blocked": self.blocked, "private": self.private, "dark": list(self.dark or (False, False)),
                "w": self.width, "h": self.height}


class Engine:
    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.app_loop: asyncio.AbstractEventLoop | None = None
        self.pw = None
        self.browser = None
        self.proxy: Proxy | None = None
        self.tabs: dict[str, Tab] = {}
        self.contexts: dict[str, Ctx] = {}
        self.start_lock: asyncio.Lock | None = None
        self.failure = ""
        self.failed_at = 0.0
        self.app_dark = True
        self.hooks: dict[str, Callable[..., Coroutine]] = {}  # web-side callbacks: download, login, translate-more
        self.reaper: asyncio.Task | None = None
        self.last_used = time.monotonic()

    # ------------------------------------------------------------- plumbing
    def enabled(self) -> tuple[bool, str]:
        settings = get_settings()
        if settings.browser_engine != "chromium":
            return False, "the Chromium engine is switched off (NYX_BROWSER_ENGINE=reader)"
        if self.failure and time.monotonic() - self.failed_at < 60:
            return False, self.failure
        return True, ""

    def _ensure_thread(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        ready = threading.Event()

        def run() -> None:
            loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.loop = loop
            self.start_lock = asyncio.Lock()
            ready.set()
            loop.run_forever()

        self.thread = threading.Thread(target=run, name="nyx-browser-engine", daemon=True)
        self.thread.start()
        ready.wait(10)

    async def call(self, fn: Callable[..., Coroutine], *args: Any, timeout: float = 60.0, **kwargs: Any) -> Any:
        """Run an engine coroutine on the engine thread and await it from the web server's loop."""
        ok, why = self.enabled()
        if not ok:
            raise EngineError(why, 503)
        self.app_loop = asyncio.get_running_loop()
        self._ensure_thread()
        future = asyncio.run_coroutine_threadsafe(fn(*args, **kwargs), self.loop)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout)
        except asyncio.TimeoutError as exc:
            future.cancel()
            raise EngineError("the browser engine did not answer in time", 504) from exc

    def post(self, fn: Callable[..., Coroutine], tab_id: str, *args: Any) -> None:
        """Input from the web loop: queued per tab and handled strictly in the order it was sent."""
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._queue_input, fn, tab_id, args)

    def _queue_input(self, fn, tab_id: str, args: tuple) -> None:
        tab = self.tabs.get(tab_id)
        if tab is None:
            return
        if tab.inputs is None:
            tab.inputs = asyncio.Queue(maxsize=2000)
            tab.worker = asyncio.ensure_future(self._input_worker(tab))
        with contextlib.suppress(asyncio.QueueFull):
            tab.inputs.put_nowait((fn, args))

    async def _input_worker(self, tab: Tab) -> None:
        while tab.id in self.tabs:
            fn, args = await tab.inputs.get()
            if fn is self.mouse and args and isinstance(args[0], dict) and args[0].get("e") == "move" and not tab.inputs.empty():
                continue  # a newer position is already waiting: skip this one
            try:
                await fn(tab.id, *args)
            except Exception as exc:  # noqa: BLE001 - input on a closing page must never break the socket
                log.debug("engine input failed: %s", type(exc).__name__)

    async def _app(self, coro: Coroutine) -> Any:
        """Run a coroutine on the web server's loop (database, Redis, jobs) from the engine thread."""
        if self.app_loop is None:
            coro.close()
            return None
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self.app_loop))

    def notify(self, tab_id: str, message: dict) -> None:
        """Send a message to a tab's viewers from any thread."""
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._notify, tab_id, message)

    def _notify(self, tab_id: str, message: dict) -> None:
        tab = self.tabs.get(tab_id)
        if tab is not None:
            self._emit(tab, message)

    def _emit(self, tab: Tab, message: Any) -> None:
        for sub in list(tab.subscribers):
            try:
                sub.deliver(message)
            except Exception:  # noqa: BLE001
                tab.subscribers.discard(sub)

    # -------------------------------------------------------------- startup
    async def _ensure_browser(self) -> None:
        async with self.start_lock:
            if self.browser is not None and self.browser.is_connected():
                return
            settings = get_settings()
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:
                self.failure = "Playwright is not installed"
                self.failed_at = time.monotonic()
                raise EngineError(self.failure, 503) from exc
            self.proxy = self.proxy or Proxy(self._ad_check, self._report)
            global_port = await self.proxy.listen("global")
            downloads = get_paths().tmp / "browser-engine"
            downloads.mkdir(parents=True, exist_ok=True)
            self.pw = await async_playwright().start()
            options: dict[str, Any] = {
                "headless": True, "args": chromium_args(settings.browser_audio == "local"),
                "proxy": proxy_settings(global_port), "downloads_path": str(downloads),
            }
            if settings.browser_audio == "local":
                options["ignore_default_args"] = ["--mute-audio"]
            try:
                self.browser = await self.pw.chromium.launch(**options)
            except Exception as exc:
                await self.pw.stop()
                self.pw = None
                self.failure = ("Chromium is not installed: run  python -m playwright install chromium" if "Executable doesn't exist" in str(exc)
                                else f"Chromium could not start ({type(exc).__name__})")
                self.failed_at = time.monotonic()
                raise EngineError(self.failure, 503) from exc
            self.failure = ""
            if self.reaper is None or self.reaper.done():
                self.reaper = asyncio.ensure_future(self._reap())
            log.info("browser engine started")

    async def _reap(self) -> None:
        """Close tabs nobody has looked at for a while; stop Chromium when no tab is left."""
        settings = get_settings()
        while True:
            await asyncio.sleep(15)
            now = time.monotonic()
            for tab in list(self.tabs.values()):
                watched = any(s.role in ("view", "pip") for s in tab.subscribers)
                if not watched and now - tab.last_seen > settings.browser_engine_idle_s:
                    await self._close(tab.id, reason="idle")
            if not self.tabs and self.browser is not None and now - self.last_used > settings.browser_engine_stop_s:
                await self._shutdown()
                return

    async def _shutdown(self) -> None:
        for tab_id in list(self.tabs):
            await self._close(tab_id, reason="stopped")
        with contextlib.suppress(Exception):
            if self.browser is not None:
                await self.browser.close()
        with contextlib.suppress(Exception):
            if self.pw is not None:
                await self.pw.stop()
        if self.proxy is not None:
            await self.proxy.close_all()
        self.browser = self.pw = None
        shutil.rmtree(get_paths().tmp / "browser-engine", ignore_errors=True)
        log.info("browser engine stopped")

    # ------------------------------------------------------------- policy
    def _ctx_hosts(self, key: str) -> list[str]:
        ctx = self.contexts.get(key)
        if ctx is None:
            return []
        hosts = []
        for tab_id in ctx.tabs:
            tab = self.tabs.get(tab_id)
            if tab and tab.url:
                hosts.append(urlsplit(tab.url).hostname or "")
        return [h for h in hosts if h]

    def _ad_check(self, key: str, host: str, port: int) -> str | None:
        hosts = self._ctx_hosts(key)
        if not hosts:
            return browser_blocker.decide(host, None)
        same = next((h for h in hosts if browser_blocker.site_of(h) == browser_blocker.site_of(host)), None)
        return browser_blocker.decide(host, same or hosts[0])

    def _report(self, key: str, info: dict) -> None:
        ctx = self.contexts.get(key)
        if ctx is None:
            return
        for tab_id in ctx.tabs[:1]:
            tab = self.tabs.get(tab_id)
            if tab is None:
                continue
            if info.get("kind") == "adblock":
                tab.blocked += 1
                tab.blocked_hosts.append({"host": info["host"], "rule": info.get("reason", ""), "at": time.time()})
                self._emit(tab, {"t": "blocked", "tab": tab.id, "count": tab.blocked, "host": info["host"]})
            else:
                tab.refused.append({"host": info["host"], "reason": info.get("reason", ""), "at": time.time()})
                self._emit(tab, {"t": "refused", "tab": tab.id, "host": info["host"], "reason": info.get("reason", "")})

    # --------------------------------------------------------------- tabs
    async def open(self, url: str, *, private: bool, width: int, height: int, dpr: float) -> dict[str, Any]:
        await self._ensure_browser()
        settings = get_settings()
        if len(self.tabs) >= settings.browser_engine_tabs:
            raise EngineError(f"at most {settings.browser_engine_tabs} live tabs - close one (or use reader mode)", 429)
        key = secrets.token_urlsafe(9)
        port = await self.proxy.listen(key)
        try:
            context = await self.browser.new_context(
                proxy=proxy_settings(port), service_workers="block", accept_downloads=True,
                viewport={"width": _dim(width, 1280), "height": _dim(height, 800)}, device_scale_factor=_dpr(dpr),
                permissions=[], locale="en-US", java_script_enabled=True,
            )
        except Exception:
            await self.proxy.close(key)
            raise
        ctx = Ctx(key, context, port, private)
        self.contexts[key] = ctx
        page = await context.new_page()
        tab = await self._adopt(ctx, page, width, height, dpr)
        context.on("page", lambda p: asyncio.ensure_future(self._popup(ctx, p, tab)))
        if url:
            await self._goto(tab, url)
        return tab.state()

    async def _adopt(self, ctx: Ctx, page: Any, width: int, height: int, dpr: float, opener: str = "") -> Tab:
        cdp = await ctx.context.new_cdp_session(page)
        tab = Tab(id=secrets.token_urlsafe(9), ctx=ctx, page=page, cdp=cdp, private=ctx.private, width=_dim(width, 1280),
                  height=_dim(height, 800), dpr=_dpr(dpr), opener=opener)
        self.tabs[tab.id] = tab
        ctx.tabs.append(tab.id)
        self.last_used = time.monotonic()
        cdp.on("Runtime.executionContextCreated", lambda e: self._world_created(tab, e))
        cdp.on("Runtime.executionContextDestroyed", lambda e: self._world_gone(tab, e))
        cdp.on("Runtime.executionContextsCleared", lambda e: tab.worlds.clear())
        cdp.on("Runtime.bindingCalled", lambda e: asyncio.ensure_future(self._binding(tab, e)))
        cdp.on("Page.screencastFrame", lambda e: self._frame(tab, e))
        cdp.on("Page.frameStartedLoading", lambda e: self._loading(tab, e, True))
        cdp.on("Page.frameStoppedLoading", lambda e: self._loading(tab, e, False))
        cdp.on("Fetch.requestPaused", lambda e: asyncio.ensure_future(self._refuse_scheme(tab, e)))
        await cdp.send("Page.enable")
        await cdp.send("Runtime.enable")
        await cdp.send("Runtime.addBinding", {"name": "nyxSend", "executionContextName": WORLD})
        await cdp.send("Fetch.enable", {"patterns": [{"urlPattern": p} for p in BLOCKED_SCHEMES]})
        await self._install_world(tab)
        tree = await cdp.send("Page.getFrameTree")
        tab.main_frame = tree["frameTree"]["frame"]["id"]
        page.on("framenavigated", lambda frame: asyncio.ensure_future(self._navigated(tab, frame)))
        page.on("load", lambda _p: asyncio.ensure_future(self._titled(tab)))
        page.on("domcontentloaded", lambda _p: asyncio.ensure_future(self._titled(tab)))
        page.on("dialog", lambda d: asyncio.ensure_future(self._dialog(tab, d)))
        page.on("download", lambda d: asyncio.ensure_future(self._download(tab, d)))
        page.on("filechooser", lambda _fc: self._emit(tab, {"t": "notice", "tab": tab.id, "kind": "upload",
                                                             "text": "uploading files from this computer is not available in the built-in browser"}))
        page.on("crash", lambda _p: self._crashed(tab))
        page.on("close", lambda _p: asyncio.ensure_future(self._closed(tab)))
        await self._apply_dark(tab)
        return tab

    async def _install_world(self, tab: Tab) -> None:
        generic, _specific = browser_blocker.cosmetic_for("")
        source = WORLD_JS.replace("const GENERIC = [];", f"const GENERIC = {json.dumps(generic)};", 1)
        if tab.script_id:
            with contextlib.suppress(Exception):
                await tab.cdp.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": tab.script_id})
        result = await tab.cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": source, "worldName": WORLD, "runImmediately": True})
        tab.script_id = result["identifier"]
        tab.generation = browser_blocker.STATE.generation

    async def _popup(self, ctx: Ctx, page: Any, opener_tab: Tab) -> None:
        if any(t.page is page for t in self.tabs.values()):
            return
        settings = get_settings()
        if len(self.tabs) >= settings.browser_engine_tabs:
            with contextlib.suppress(Exception):
                await page.close()
            self._emit(opener_tab, {"t": "notice", "tab": opener_tab.id, "kind": "popup", "text": "a pop-up was closed: too many live tabs"})
            return
        tab = await self._adopt(ctx, page, opener_tab.width, opener_tab.height, opener_tab.dpr, opener=opener_tab.id)
        tab.url = page.url
        await self._navigated(tab, page.main_frame)  # it may have loaded before our listeners were there
        await self._titled(tab)
        self._emit(opener_tab, {"t": "popup", "tab": tab.id, "opener": opener_tab.id, "url": page.url, "private": tab.private})

    def _crashed(self, tab: Tab) -> None:
        tab.crashed = True
        self._emit(tab, {"t": "notice", "tab": tab.id, "kind": "crash", "text": "this page crashed - reload it"})

    async def _closed(self, tab: Tab) -> None:
        if tab.id in self.tabs:
            await self._close(tab.id, reason="closed by the page", close_page=False)

    async def _close(self, tab_id: str, reason: str = "", close_page: bool = True) -> None:
        tab = self.tabs.pop(tab_id, None)
        if tab is None:
            return
        if tab.worker is not None:
            tab.worker.cancel()
        self._emit(tab, {"t": "closed", "tab": tab.id, "reason": reason})
        tab.subscribers.clear()
        for dialog in tab.dialogs.values():
            with contextlib.suppress(Exception):
                await dialog.dismiss()
        ctx = tab.ctx
        if tab.id in ctx.tabs:
            ctx.tabs.remove(tab.id)
        if close_page:
            with contextlib.suppress(Exception):
                await tab.page.close()
        if not ctx.tabs:
            self.contexts.pop(ctx.key, None)
            with contextlib.suppress(Exception):
                await ctx.context.close()
            await self.proxy.close(ctx.key)
        self.last_used = time.monotonic()

    def _tab(self, tab_id: str) -> Tab:
        tab = self.tabs.get(tab_id)
        if tab is None:
            raise EngineError("that live tab is gone (closed after a while without a viewer) - open it again", 404)
        tab.last_seen = time.monotonic()
        self.last_used = tab.last_seen
        return tab

    # ---------------------------------------------------------- navigation
    async def _goto(self, tab: Tab, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https"):
            raise EngineError("only http:// and https:// pages can be opened", 400)
        tab.url = url  # the proxy's first-party site for this navigation
        if tab.generation != browser_blocker.STATE.generation:
            await self._install_world(tab)
        try:
            await tab.page.goto(url, wait_until="commit", timeout=get_settings().browser_timeout_s * 1000 * 2)
        except Exception as exc:  # noqa: BLE001 - the error page itself is shown in the live view
            self._emit(tab, {"t": "notice", "tab": tab.id, "kind": "navigation", "text": _nav_error(str(exc), url)})

    async def navigate(self, tab_id: str, url: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        await self._goto(tab, url)
        return tab.state()

    async def history(self, tab_id: str, action: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        with contextlib.suppress(Exception):
            if action == "back":
                if not tab.can_back:
                    return tab.state()
                await tab.page.go_back(wait_until="commit", timeout=20000)
            elif action == "forward":
                await tab.page.go_forward(wait_until="commit", timeout=20000)
            elif action == "reload":
                if tab.generation != browser_blocker.STATE.generation:
                    await self._install_world(tab)
                await tab.page.reload(wait_until="commit", timeout=30000)
            elif action == "stop":
                await tab.cdp.send("Page.stopLoading")
        return tab.state()

    async def close(self, tab_id: str) -> None:
        await self._close(tab_id, reason="closed")

    async def _navigated(self, tab: Tab, frame: Any) -> None:
        if frame != tab.page.main_frame:
            return
        tab.url = frame.url
        with contextlib.suppress(Exception):
            history = await tab.cdp.send("Page.getNavigationHistory")
            entries, index = history["entries"], history["currentIndex"]
            first = 1 if entries and entries[0].get("url") == "about:blank" else 0  # the new tab's blank start page
            tab.can_back = index > first
            tab.can_forward = index < len(entries) - 1
        await self._apply_dark(tab)
        self._emit(tab, tab.state())

    async def _titled(self, tab: Tab) -> None:
        with contextlib.suppress(Exception):
            tab.title = (await tab.page.title())[:300]
        self._emit(tab, tab.state())

    def _loading(self, tab: Tab, event: dict, loading: bool) -> None:
        if event.get("frameId") == tab.main_frame:
            tab.loading = loading
            self._emit(tab, tab.state())

    async def _refuse_scheme(self, tab: Tab, event: dict) -> None:
        url = event.get("request", {}).get("url", "")
        with contextlib.suppress(Exception):
            await tab.cdp.send("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "AccessDenied"})
        tab.refused.append({"host": url.split(":", 1)[0] + ":", "reason": "not a web address", "at": time.time()})
        self._emit(tab, {"t": "refused", "tab": tab.id, "host": url[:80], "reason": "only http(s) pages, data: and blob: are allowed"})

    # ------------------------------------------------------------ the world
    def _world_created(self, tab: Tab, event: dict) -> None:
        context = event.get("context", {})
        if context.get("name") == WORLD:
            tab.worlds[context.get("auxData", {}).get("frameId", "")] = context["id"]

    def _world_gone(self, tab: Tab, event: dict) -> None:
        gone = event.get("executionContextId")
        for frame_id, context_id in list(tab.worlds.items()):
            if context_id == gone:
                tab.worlds.pop(frame_id, None)

    async def _binding(self, tab: Tab, event: dict) -> None:
        if event.get("name") != "nyxSend":
            return
        try:
            message = json.loads(event.get("payload") or "{}")
        except ValueError:
            return
        kind = message.get("t")
        context_id = event.get("executionContextId")
        if kind == "hello":
            _generic, specific = browser_blocker.cosmetic_for(str(message.get("host") or ""))
            if specific and context_id:
                with contextlib.suppress(Exception):
                    await tab.cdp.send("Runtime.evaluate", {"expression": f"window.__nyx && window.__nyx.setSite({json.dumps(specific)})",
                                                            "contextId": context_id})
        elif kind == "login" and context_id == tab.worlds.get(tab.main_frame):
            # credentials go to the viewer only (it offers to save them in the encrypted vault); never logged or stored here
            origin = str(message.get("origin") or "")
            if origin and tab.url.startswith(origin):
                self._emit(tab, {"t": "login", "tab": tab.id, "origin": origin, "username": str(message.get("username") or "")[:300],
                                 "password": str(message.get("password") or "")[:500]})
        elif kind == "videobox":
            self._emit(tab, {"t": "videobox", "tab": tab.id, **{k: message.get(k) for k in ("index", "box", "paused", "muted", "time", "duration")}})
        elif kind in ("translate-more", "translate-cap"):
            hook = self.hooks.get("translate")
            if hook is not None:
                asyncio.ensure_future(self._app(hook(tab.id, message)))

    async def _eval(self, tab: Tab, expression: str, *, wait: float = 3.0) -> Any:
        deadline = time.monotonic() + wait
        while True:
            while tab.main_frame not in tab.worlds:
                if time.monotonic() > deadline:
                    raise EngineError("this page is not ready (or it is a browser error page)", 409)
                await asyncio.sleep(0.05)
            context_id = tab.worlds[tab.main_frame]
            try:
                result = await tab.cdp.send("Runtime.evaluate", {"expression": expression, "contextId": context_id,
                                                                 "returnByValue": True, "awaitPromise": True})
                break
            except Exception as exc:  # noqa: BLE001 - the page navigated meanwhile: wait for its new helper world
                if tab.worlds.get(tab.main_frame) == context_id:
                    tab.worlds.pop(tab.main_frame, None)
                if time.monotonic() > deadline or "context" not in str(exc).lower():
                    raise EngineError("the page changed while it was being read - try again", 409) from exc
        if "exceptionDetails" in result:
            raise EngineError("the page helper failed: " + str(result["exceptionDetails"].get("text", ""))[:200], 409)
        return result.get("result", {}).get("value")

    async def helper(self, tab_id: str, name: str, *args: Any) -> Any:
        """Call one window.__nyx function (whitelisted names only) with JSON arguments."""
        if name not in HELPERS:
            raise EngineError("unknown helper", 400)
        tab = self._tab(tab_id)
        return await self._eval(tab, f"window.__nyx.{name}({', '.join(json.dumps(a) for a in args)})")

    # ------------------------------------------------------------- viewing
    async def attach(self, tab_id: str, sub: Subscriber, width: int = 0, height: int = 0) -> dict[str, Any]:
        tab = self._tab(tab_id)
        tab.subscribers.add(sub)
        if sub.role == "view" and width and height:
            await self._resize(tab, width, height)
        if not tab.screencast:
            await self._screencast(tab)
        if tab.frame:
            sub.deliver(_frame_message(tab.id, tab.frame))
        with contextlib.suppress(Exception):
            tab.url = tab.page.main_frame.url or tab.url
            tab.title = (await tab.page.title())[:300] or tab.title
        return tab.state()

    async def detach(self, tab_id: str, sub: Subscriber) -> None:
        tab = self.tabs.get(tab_id)
        if tab is None:
            return
        tab.subscribers.discard(sub)
        tab.last_seen = time.monotonic()
        if not tab.subscribers and tab.screencast:
            tab.screencast = False
            with contextlib.suppress(Exception):
                await tab.cdp.send("Page.stopScreencast")

    async def drop(self, sub: Subscriber) -> None:
        for tab_id in [t.id for t in self.tabs.values() if sub in t.subscribers]:
            await self.detach(tab_id, sub)

    async def _screencast(self, tab: Tab) -> None:
        tab.screencast = True
        await tab.cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 72, "maxWidth": int(tab.width * tab.dpr),
                                                     "maxHeight": int(tab.height * tab.dpr), "everyNthFrame": 1})

    def _frame(self, tab: Tab, event: dict) -> None:
        asyncio.ensure_future(tab.cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]}))
        tab.frame = base64.b64decode(event["data"])
        self._emit(tab, _frame_message(tab.id, tab.frame))

    async def _resize(self, tab: Tab, width: int, height: int) -> None:
        width, height = _dim(width, tab.width), _dim(height, tab.height)
        if (width, height) == (tab.width, tab.height):
            return
        tab.width, tab.height = width, height
        await tab.page.set_viewport_size({"width": width, "height": height})
        if tab.screencast:
            with contextlib.suppress(Exception):
                await tab.cdp.send("Page.stopScreencast")
            await self._screencast(tab)

    async def resize(self, tab_id: str, width: int, height: int) -> None:
        await self._resize(self._tab(tab_id), width, height)

    # --------------------------------------------------------------- input
    async def mouse(self, tab_id: str, event: dict) -> None:
        tab = self._tab(tab_id)
        x, y = float(event.get("x", 0)), float(event.get("y", 0))
        kind = event.get("e")
        button = {0: "left", 1: "middle", 2: "right"}.get(int(event.get("b", 0)), "left")
        mods = [m for m in ("Alt", "Control", "Meta", "Shift") if m in (event.get("m") or [])]
        mouse, keyboard = tab.page.mouse, tab.page.keyboard
        if kind == "move":
            await mouse.move(x, y)
        elif kind in ("down", "up"):
            await mouse.move(x, y)
            for m in mods:
                await keyboard.down(m)
            try:
                if kind == "down":
                    await mouse.down(button=button, click_count=max(1, min(3, int(event.get("n", 1)))))
                else:
                    await mouse.up(button=button, click_count=max(1, min(3, int(event.get("n", 1)))))
            finally:
                for m in reversed(mods):
                    await keyboard.up(m)
        elif kind == "wheel":
            await mouse.move(x, y)
            await mouse.wheel(float(event.get("dx", 0)), float(event.get("dy", 0)))

    async def key(self, tab_id: str, event: dict) -> None:
        tab = self._tab(tab_id)
        key = str(event.get("key") or "")
        if not key or len(key) > 24 or key in ("Unidentified", "Dead", "Process"):
            return
        try:
            if event.get("e") == "down":
                await tab.page.keyboard.down(key)
            else:
                await tab.page.keyboard.up(key)
        except Exception:  # noqa: BLE001 - an unknown key name
            pass

    async def text(self, tab_id: str, text: str) -> None:
        tab = self._tab(tab_id)
        if text:
            await tab.page.keyboard.insert_text(text[:10000])

    # ------------------------------------------------------------- dialogs
    async def _dialog(self, tab: Tab, dialog: Any) -> None:
        if not tab.subscribers:
            with contextlib.suppress(Exception):
                await (dialog.accept() if dialog.type == "beforeunload" else dialog.dismiss())
            return
        dialog_id = uuid.uuid4().hex[:10]
        tab.dialogs[dialog_id] = dialog
        self._emit(tab, {"t": "dialog", "tab": tab.id, "id": dialog_id, "kind": dialog.type, "message": dialog.message[:2000],
                         "default": dialog.default_value[:500]})

        async def expire() -> None:
            await asyncio.sleep(DIALOG_TIMEOUT)
            if tab.dialogs.pop(dialog_id, None) is not None:
                with contextlib.suppress(Exception):
                    await dialog.dismiss()
        asyncio.ensure_future(expire())

    async def answer(self, tab_id: str, dialog_id: str, accept: bool, text: str = "") -> None:
        tab = self._tab(tab_id)
        dialog = tab.dialogs.pop(dialog_id, None)
        if dialog is None:
            return
        with contextlib.suppress(Exception):
            if accept:
                await dialog.accept(text[:2000]) if dialog.type == "prompt" else await dialog.accept()
            else:
                await dialog.dismiss()

    # ----------------------------------------------------------- downloads
    async def _download(self, tab: Tab, download: Any) -> None:
        settings = get_settings()
        name = download.suggested_filename or "download"
        url = download.url if download.url.startswith(("http://", "https://")) else tab.url
        self._emit(tab, {"t": "download", "tab": tab.id, "name": name, "state": "started"})
        cap = settings.browser_download_max_mb * 1024 * 1024
        folder = get_paths().tmp / "browser-engine"
        started = time.time()

        async def watch() -> None:  # Chromium writes the partial file into our downloads folder: stop it at the cap
            while True:
                await asyncio.sleep(0.5)
                for item in folder.iterdir() if folder.exists() else []:
                    with contextlib.suppress(OSError):
                        stat = item.stat()
                        if stat.st_mtime >= started - 1 and stat.st_size > cap:
                            await download.cancel()
                            return

        watcher = asyncio.ensure_future(watch())
        try:
            path = await asyncio.wait_for(download.path(), settings.browser_download_timeout_s)
            failure = await download.failure()
            if failure or path is None:
                raise EngineError(f"the download failed ({failure or 'no file'})")
            source = Path(path)
            if source.stat().st_size > cap:
                raise EngineError(f"bigger than {settings.browser_download_max_mb} MB")
            staging = get_paths().tmp / "downloads"
            staging.mkdir(parents=True, exist_ok=True)
            staged = staging / uuid.uuid4().hex
            await asyncio.to_thread(shutil.move, str(source), str(staged))
            hook = self.hooks.get("download")
            row = await self._app(hook(url, name, str(staged))) if hook else None
            self._emit(tab, {"t": "download", "tab": tab.id, "name": name, "state": "scanning", "id": (row or {}).get("id")})
        except (asyncio.TimeoutError, EngineError, Exception) as exc:  # noqa: BLE001
            with contextlib.suppress(Exception):
                await download.cancel()
            text = str(exc) if isinstance(exc, EngineError) else "the download timed out" if isinstance(exc, asyncio.TimeoutError) else "the download failed"
            self._emit(tab, {"t": "download", "tab": tab.id, "name": name, "state": "failed", "error": text})
        finally:
            watcher.cancel()

    # ----------------------------------------------------------- dark mode
    def set_app_dark(self, dark: bool) -> None:
        self.app_dark = bool(dark)

    async def apply_dark_all(self) -> None:
        for tab in list(self.tabs.values()):
            tab.dark = None
            await self._apply_dark(tab)
            self._emit(tab, tab.state())

    async def _apply_dark(self, tab: Tab) -> None:
        mode = browser_blocker.dark_for(urlsplit(tab.url).hostname or "")
        if mode == "app":
            wanted = (self.app_dark, self.app_dark)
        elif mode in ("dark", "force"):
            wanted = (True, True)
        elif mode == "prefer":
            wanted = (True, False)
        else:  # off / light
            wanted = (False, False)
        if tab.dark == wanted:
            return
        tab.dark = wanted
        with contextlib.suppress(Exception):
            await tab.page.emulate_media(color_scheme="dark" if wanted[0] else "light")
            await tab.cdp.send("Emulation.setAutoDarkModeOverride", {"enabled": True} if wanted[1] else {"enabled": False})

    # ---------------------------------------------------- snapshots, shots
    async def snapshot(self, tab_id: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        host = urlsplit(tab.url).hostname or ""
        selectors = browser_blocker.reader_selectors(host)
        result = await self._eval(tab, f"window.__nyx.snapshot({json.dumps(selectors)})", wait=8)
        return {**(result or {}), "tab": tab.id, "private": tab.private}

    async def screenshot(self, tab_id: str, mode: str, clip: dict | None = None, selector: str = "") -> bytes:
        tab = self._tab(tab_id)
        page = tab.page
        if mode == "visible":
            return await page.screenshot(type="png")
        if mode == "full":
            size = await page.evaluate("() => ({w: Math.max(document.documentElement.scrollWidth, innerWidth), h: Math.max(document.documentElement.scrollHeight, innerHeight)})")
            width = min(int(size["w"]), MAX_DIM)
            height = min(int(size["h"]), FULL_PAGE_CAP)
            return await page.screenshot(type="png", full_page=True, clip={"x": 0, "y": 0, "width": width, "height": height})
        if mode == "region" and clip:
            box = {k: float(clip.get(k, 0)) for k in ("x", "y", "width", "height")}
            if box["width"] < 2 or box["height"] < 2:
                raise EngineError("that region is empty")
            box["x"] = max(0.0, box["x"])
            box["y"] = max(0.0, box["y"])
            box["width"] = min(box["width"], tab.width - box["x"])
            box["height"] = min(box["height"], tab.height - box["y"])
            return await page.screenshot(type="png", clip=box)
        if mode == "element" and selector:
            box = await self._eval(tab, f"window.__nyx.box({json.dumps(selector)})")
            if not box or box["w"] < 1 or box["h"] < 1:
                raise EngineError("that element is not on the page any more")
            return await page.screenshot(type="png", full_page=True, clip={"x": box["x"], "y": box["y"], "width": min(box["w"], MAX_DIM),
                                                                           "height": min(box["h"], FULL_PAGE_CAP)})
        raise EngineError("screenshot mode must be visible, full, region or element")

    # ------------------------------------------------------------ cosmetic
    async def refresh_rules(self, reload: bool = True, host: str = "") -> None:
        """The blocker changed: new init scripts everywhere, and reload the affected tabs."""
        for tab in list(self.tabs.values()):
            await self._install_world(tab)
            if reload and (not host or browser_blocker.site_of(urlsplit(tab.url).hostname or "") == browser_blocker.site_of(host)):
                with contextlib.suppress(Exception):
                    await tab.page.reload(wait_until="commit", timeout=30000)

    async def blocked(self, tab_id: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        hosts: dict[str, int] = {}
        for item in tab.blocked_hosts:
            hosts[item["host"]] = hosts.get(item["host"], 0) + 1
        return {"count": tab.blocked, "hosts": [{"host": h, "count": n} for h, n in sorted(hosts.items(), key=lambda x: -x[1])],
                "refused": list(tab.refused)[-20:]}

    # ------------------------------------------------------------- logins
    async def fill(self, tab_id: str, origin: str, username: str, password: str) -> dict[str, Any]:
        """Type a login into the top-level frame - only when the page is exactly that origin, never http for https.
        Each value goes in through ONE helper-world call (typeInto) that checks the page's own origin, focuses the
        field, confirms the focus stayed there and inserts the text. Typing into "whatever has focus" after separate
        calls would let the page act in between: a navigation (_eval even retries in the NEW document) or a focus
        move into another frame could receive the password."""
        tab = self._tab(tab_id)
        page_origin = _origin(tab.page.main_frame.url)
        if not page_origin or page_origin != origin:
            raise EngineError("this login belongs to another site (the address must match exactly)", 403)
        filled = []
        for kind, value in (("username", username), ("password", password)):
            if value and await self._eval(tab, f"window.__nyx.typeInto({json.dumps(origin)}, {json.dumps(kind)}, {json.dumps(value)})"):
                filled.append(kind)
        return {"filled": filled}

    async def type_into_focus(self, tab_id: str, text: str) -> bool:
        tab = self._tab(tab_id)
        if not await self._eval(tab, "window.__nyx.focusedEditable()"):
            raise EngineError("click into a field on the page first", 409)
        await tab.page.keyboard.insert_text(text[:500])
        return True

    def status(self) -> dict[str, Any]:
        ok, why = self.enabled()
        settings = get_settings()
        return {"available": ok, "reason": why, "running": self.browser is not None, "tabs": len(self.tabs),
                "max_tabs": settings.browser_engine_tabs, "audio": settings.browser_audio}


HELPERS = {"pickAt", "wider", "narrower", "mark", "count", "zap", "box", "elementAt", "videos", "videoCmd", "trackVideo",
           "collectText", "applyText", "restoreText", "translated", "focusedEditable"}


def _dim(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(200, min(MAX_DIM, number)) if number else default


def _dpr(value: Any) -> float:
    try:
        return max(1.0, min(2.0, round(float(value) * 4) / 4))
    except (TypeError, ValueError):
        return 1.0


def _origin(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    default = 443 if parts.scheme == "https" else 80
    port = parts.port or default
    host = parts.hostname if ":" not in parts.hostname else f"[{parts.hostname}]"
    return f"{parts.scheme}://{host}" + ("" if port == default else f":{port}")


def _frame_message(tab_id: str, data: bytes) -> bytes:
    ident = tab_id.encode("ascii")
    return bytes([len(ident)]) + ident + data


def _nav_error(text: str, url: str) -> str:
    for marker, message in (("ERR_TUNNEL_CONNECTION_FAILED", "NEURONYX refused that address (blocked)"),
                            ("ERR_NAME_NOT_RESOLVED", "that site could not be found"),
                            ("ERR_CONNECTION_REFUSED", "the site refused the connection"),
                            ("Timeout", "the page took too long to answer")):
        if marker in text:
            return message
    return "the page could not be opened"


ENGINE = Engine()


def available() -> tuple[bool, str]:
    settings = get_settings()
    if settings.browser_engine != "chromium":
        return False, "reader mode only (NYX_BROWSER_ENGINE=reader)"
    if ENGINE.failure:
        return False, ENGINE.failure
    path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    return True, path or ""


async def rendered_page(tab_id: str) -> dict[str, Any]:
    """The reader view of what a live tab shows - extracted from the RENDERED DOM, so JavaScript sites work. Runs on
    the web server's loop; caches it like any page unless the tab is private."""
    from datetime import UTC, datetime

    from ..redisx import set_json
    from . import webreader

    snap = await ENGINE.call(ENGINE.snapshot, tab_id)
    url = str(snap.get("url") or "")
    if not url.startswith(("http://", "https://")):
        raise EngineError("this tab is not showing a web page", 409)
    page = await asyncio.to_thread(webreader.read_html, snap.get("html") or "", url)
    page.update(kind="page", url=url, requested=url, status=200, mime="text/html", rendered=True, engine_tab=tab_id,
                fetched_at=datetime.now(UTC).isoformat(), from_cache=False, private=bool(snap.get("private")))
    if not snap.get("private"):
        await set_json(browser._cache_key("web", url), page, ttl=get_settings().browser_cache_s)
    return page


async def snapshot_for_job(tab_id: str) -> tuple[dict[str, Any], str]:
    """A rendered snapshot parked in Redis for a summarize / ask job (30 minutes); returns (page, key)."""
    from ..redisx import set_json

    page = await rendered_page(tab_id)
    key = f"nyx:websnap:{secrets.token_urlsafe(12)}"
    await set_json(key, page, ttl=1800)
    return page, key
