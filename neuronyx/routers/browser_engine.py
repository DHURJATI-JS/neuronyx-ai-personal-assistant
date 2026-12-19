"""Built-in browser, live view: the ``/ws/browser`` socket (screencast frames out; mouse, keys, text, dialogs in) and
the REST around the Chromium engine - reader view from the rendered DOM, screenshots, page helpers (element picker,
videos), the ad / component blocker and website dark-mode settings, and the picture-in-picture media proxy.

Socket protocol (JSON text frames; screencast frames are binary: 1 byte id length, the tab id, then a JPEG):
  -> {"t":"hello","csrf","dark"}                         first frame, CSRF-checked (cookie + Origin checked first)
  -> {"t":"open","req","target","private","w","h","dpr"}  <- {"t":"opened","req","tab",...state}
  -> {"t":"attach","tab","w","h","role":"view"|"pip"}     <- state + the last frame;  {"t":"detach","tab"}
  -> {"t":"nav","tab","target"} | {"t":"back"|"forward"|"reload"|"stop"|"close","tab"}
  -> {"t":"mouse","tab","e":"move|down|up|wheel","x","y","b","n","m","dx","dy"} | {"t":"key","tab","e","key"} | {"t":"text","tab","text"}
  -> {"t":"size","tab","w","h"} | {"t":"dialog","tab","id","accept","text"} | {"t":"theme","dark"}
  -> {"t":"fill","tab","origin","username","password"} (password manager; never logged) | {"t":"type","tab","text"}
  -> {"t":"video","tab","index","cmd","value"} | {"t":"track","tab","index"}
  <- {"t":"state"|"popup"|"dialog"|"download"|"notice"|"refused"|"blocked"|"login"|"videobox"|"closed"|"error", ...}
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit
from ..security import csrf
from ..security.auth import api_user
from ..security.ratelimit import hit
from ..security.sessions import load_session
from ..services import browser as browser_service
from ..services import browser_blocker as blocker
from ..services import browser_downloads as downloads
from ..services import browser_translate as translate
from ..services.browser_engine import ENGINE, EngineError, Subscriber, rendered_page

router = APIRouter()
log = logging.getLogger("neuronyx.browser.live")
ENGINE.hooks["download"] = downloads.adopt_engine_download
ENGINE.hooks["translate"] = translate.on_more


async def _limit(bucket: str, limit: int) -> None:
    result = await hit(bucket, limit=limit, window_s=60)
    if not result.allowed:
        raise HTTPException(429, "Too many requests - wait a moment.", headers={"Retry-After": str(result.reset_in)})


def _engine_http(exc: EngineError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


async def resolve_target(target: str) -> str:
    """An address or search words -> the URL to open live (checked against the address rules and the ad blocker)."""
    await blocker.load()
    kind, value = browser_service.interpret(target.strip())
    if kind == "search":
        return blocker.search_url(value)[1]
    checked = await browser_service.check_url(value)
    rule = blocker.blocks_page(checked.host)
    if rule:
        raise browser_service.BrowseError(f"the ad blocker blocks this address ({rule}) - allow ads on this site to open it", 403, "adblock")
    return checked.url


# ------------------------------------------------------------------ socket
class Viewer:
    """One /ws/browser connection: engine messages arrive on the engine thread and are handed to this loop."""

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.loop = asyncio.get_running_loop()
        self.queue: list[Any] = []
        self.frames: dict[bytes, bytes] = {}
        self.wake = asyncio.Event()
        self.subs: dict[str, Subscriber] = {}
        self.closed = False

    def deliver(self, message: Any) -> None:  # engine thread
        if not self.closed:
            self.loop.call_soon_threadsafe(self._push, message)

    def _push(self, message: Any) -> None:
        if isinstance(message, bytes):
            self.frames[message[1:1 + message[0]]] = message  # only the newest frame per tab waits to be sent
        elif len(self.queue) < 500:
            self.queue.append(message)
        self.wake.set()

    def send(self, message: dict) -> None:
        self._push(message)

    async def writer(self) -> None:
        while not self.closed:
            await self.wake.wait()
            self.wake.clear()
            queue, self.queue = self.queue, []
            frames, self.frames = self.frames, {}
            for message in queue:
                await self.ws.send_text(json.dumps(message, separators=(",", ":")))
            for frame in frames.values():
                await self.ws.send_bytes(frame)

    def sub(self, tab_id: str, role: str) -> Subscriber:
        sub = self.subs.get(tab_id)
        if sub is None or sub.role != role:
            sub = Subscriber(self.deliver, role)
            self.subs[tab_id] = sub
        return sub


async def _handle(viewer: Viewer, message: dict) -> None:
    kind = message.get("t")
    tab = str(message.get("tab") or "")
    if kind == "open":
        try:
            url = await resolve_target(str(message.get("target") or ""))
        except browser_service.BrowseError as exc:
            viewer.send({"t": "error", "req": message.get("req"), "message": str(exc), "kind": exc.kind})
            return
        state = await ENGINE.call(ENGINE.open, url, private=bool(message.get("private")), width=message.get("w") or 1280,
                                  height=message.get("h") or 800, dpr=message.get("dpr") or 1)
        sub = viewer.sub(state["tab"], "view")
        await ENGINE.call(ENGINE.attach, state["tab"], sub)
        viewer.send({**state, "t": "opened", "req": message.get("req")})
    elif kind == "attach":
        role = "pip" if message.get("role") == "pip" else "view"
        try:
            state = await ENGINE.call(ENGINE.attach, tab, viewer.sub(tab, role), int(message.get("w") or 0), int(message.get("h") or 0))
            viewer.send(state)
        except EngineError:
            viewer.send({"t": "gone", "tab": tab})
    elif kind == "detach":
        sub = viewer.subs.pop(tab, None)
        if sub is not None:
            await ENGINE.call(ENGINE.detach, tab, sub)
    elif kind == "nav":
        try:
            url = await resolve_target(str(message.get("target") or ""))
        except browser_service.BrowseError as exc:
            viewer.send({"t": "notice", "tab": tab, "kind": exc.kind, "text": str(exc)})
            return
        viewer.send(await ENGINE.call(ENGINE.navigate, tab, url, timeout=90))
    elif kind in ("back", "forward", "reload", "stop"):
        viewer.send(await ENGINE.call(ENGINE.history, tab, kind, timeout=60))
    elif kind == "close":
        viewer.subs.pop(tab, None)
        await ENGINE.call(ENGINE.close, tab)
    elif kind == "mouse":
        ENGINE.post(ENGINE.mouse, tab, message)
    elif kind == "key":
        ENGINE.post(ENGINE.key, tab, message)
    elif kind == "text":
        ENGINE.post(ENGINE.text, tab, str(message.get("text") or ""))
    elif kind == "size":
        ENGINE.post(ENGINE.resize, tab, int(message.get("w") or 0), int(message.get("h") or 0))
    elif kind == "dialog":
        await ENGINE.call(ENGINE.answer, tab, str(message.get("id") or ""), bool(message.get("accept")), str(message.get("text") or ""))
    elif kind == "theme":
        ENGINE.set_app_dark(bool(message.get("dark")))
        if ENGINE.loop is not None:
            await ENGINE.call(ENGINE.apply_dark_all)
    elif kind == "fill":
        result = await ENGINE.call(ENGINE.fill, tab, str(message.get("origin") or ""), str(message.get("username") or ""),
                                   str(message.get("password") or ""))
        viewer.send({"t": "filled", "tab": tab, **result})
    elif kind == "type":
        await ENGINE.call(ENGINE.type_into_focus, tab, str(message.get("text") or ""))
        viewer.send({"t": "typed", "tab": tab})
    elif kind == "video":
        await ENGINE.call(ENGINE.helper, tab, "videoCmd", int(message.get("index") or 0), str(message.get("cmd") or ""), message.get("value"))
    elif kind == "track":
        await ENGINE.call(ENGINE.helper, tab, "trackVideo", int(message.get("index") or 0))


@router.websocket("/ws/browser")
async def browser_socket(ws: WebSocket) -> None:
    session = await load_session(ws)
    if session is None:
        await ws.close(code=4401)
        return
    if not ws.headers.get("origin") or not csrf.origin_allowed(ws):
        await ws.close(code=4403)
        return
    await ws.accept()
    try:
        hello = json.loads(await asyncio.wait_for(ws.receive_text(), timeout=15))
    except (asyncio.TimeoutError, WebSocketDisconnect, ValueError, KeyError, RuntimeError):
        with contextlib.suppress(Exception):
            await ws.close(code=4400)
        return
    token = str(hello.get("csrf", "")) if isinstance(hello, dict) else ""
    if not isinstance(hello, dict) or hello.get("t") != "hello" or not hmac.compare_digest(token.encode(), session.csrf.encode()):
        with contextlib.suppress(Exception):
            await ws.close(code=4403)
        return
    await blocker.load()
    ENGINE.set_app_dark(bool(hello.get("dark", True)))
    viewer = Viewer(ws)
    viewer.send({"t": "ready", **ENGINE.status()})
    writer = asyncio.create_task(viewer.writer())
    try:
        while True:
            raw = await ws.receive_text()
            if len(raw) > 64 * 1024:
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            try:
                await _handle(viewer, message)
            except EngineError as exc:
                viewer.send({"t": "error", "req": message.get("req"), "tab": message.get("tab"), "message": str(exc), "status": exc.status})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        viewer.closed = True
        writer.cancel()
        for tab_id, sub in list(viewer.subs.items()):
            with contextlib.suppress(Exception):
                await ENGINE.call(ENGINE.detach, tab_id, sub)


# -------------------------------------------------------------------- REST
@router.get("/api/browser/engine")
async def engine_status(session=Depends(api_user)):
    return ENGINE.status()


@router.post("/api/browser/engine/tabs/{tab_id}/reader")
async def live_reader(tab_id: str, session=Depends(api_user)):
    await _limit("browser", 90)
    try:
        return await rendered_page(tab_id)
    except EngineError as exc:
        raise _engine_http(exc) from exc


class ShotIn(BaseModel):
    mode: Literal["visible", "full", "region", "element"] = "visible"
    x: float = 0
    y: float = 0
    width: float = 0
    height: float = 0
    selector: str = Field(default="", max_length=300)


@router.post("/api/browser/engine/tabs/{tab_id}/screenshot")
async def live_screenshot(tab_id: str, body: ShotIn, session=Depends(api_user)):
    await _limit("browser-shot", 30)
    if body.mode == "element" and not blocker.selector_ok(body.selector):
        raise HTTPException(400, "pick an element first")
    try:
        png = await ENGINE.call(ENGINE.screenshot, tab_id, body.mode,
                                {"x": body.x, "y": body.y, "width": body.width, "height": body.height}, body.selector, timeout=60)
    except EngineError as exc:
        raise _engine_http(exc) from exc
    return Response(png, media_type="image/png", headers={"cache-control": "no-store"})


class HelperIn(BaseModel):
    args: list[Any] = Field(default_factory=list, max_length=4)


PUBLIC_HELPERS = {"pickAt", "wider", "narrower", "mark", "count", "zap", "elementAt", "videos", "box"}


@router.post("/api/browser/engine/tabs/{tab_id}/helper/{name}")
async def live_helper(tab_id: str, name: str, body: HelperIn, session=Depends(api_user)):
    if name not in PUBLIC_HELPERS:
        raise HTTPException(404, "unknown helper")
    await _limit("browser-live", 900)
    if name in ("mark", "count", "zap", "box") and body.args and not blocker.selector_ok(str(body.args[0] or "")) and str(body.args[0] or ""):
        raise HTTPException(400, "that selector cannot be used (too long, or it contains { } < @ ; \\ or comments)")
    try:
        return {"result": await ENGINE.call(ENGINE.helper, tab_id, name, *body.args)}
    except EngineError as exc:
        raise _engine_http(exc) from exc


@router.get("/api/browser/engine/tabs/{tab_id}/blocked")
async def live_blocked(tab_id: str, session=Depends(api_user)):
    try:
        return await ENGINE.call(ENGINE.blocked, tab_id)
    except EngineError as exc:
        raise _engine_http(exc) from exc


# ------------------------------------------------------------ prefs + sites
class PrefsIn(BaseModel):
    adblock: bool | None = None
    dark_mode: Literal["off", "prefer", "force", "app"] | None = None
    search_engine: str | None = Field(default=None, max_length=20)
    search_template: str | None = Field(default=None, max_length=500)
    translate_to: str | None = Field(default=None, max_length=40)
    auto_translate: list[str] | None = Field(default=None, max_length=30)
    lists: dict[str, bool] | None = None


@router.get("/api/browser/prefs")
async def get_prefs(session=Depends(api_user)):
    await blocker.load()
    return blocker.prefs_json()


@router.patch("/api/browser/prefs")
async def patch_prefs(body: PrefsIn, session=Depends(api_user)):
    await _limit("browser-write", 120)
    changes = body.model_dump(exclude_none=True)
    try:
        result = await blocker.update_prefs(changes)
    except blocker.BlockerError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if ENGINE.browser is not None and ENGINE.loop is not None:
        if "adblock" in changes or "lists" in changes:
            await ENGINE.call(ENGINE.refresh_rules, True)
        if "dark_mode" in changes:
            await ENGINE.call(ENGINE.apply_dark_all)
    return result


def _host(value: str) -> str:
    try:
        return browser_service.clean_host(value)
    except browser_service.BrowseError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/browser/sites/{host}")
async def get_site(host: str, session=Depends(api_user)):
    return await blocker.site_json(_host(host))


@router.get("/api/browser/sites/{host}/components")
async def get_components(host: str, limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    return await blocker.list_components(_host(host), limit=limit, cursor=cursor)


class SiteIn(BaseModel):
    allow_ads: bool | None = None
    dark: Literal["", "light", "dark"] | None = None


@router.patch("/api/browser/sites/{host}")
async def patch_site(host: str, body: SiteIn, session=Depends(api_user)):
    await _limit("browser-write", 120)
    host = _host(host)
    result = await blocker.set_site(host, allow_ads=body.allow_ads, dark=body.dark)
    if ENGINE.browser is not None and ENGINE.loop is not None:
        if body.allow_ads is not None:
            await ENGINE.call(ENGINE.refresh_rules, True, host)
        if body.dark is not None:
            await ENGINE.call(ENGINE.apply_dark_all)
    return result


class ComponentIn(BaseModel):
    selector: str = Field(min_length=1, max_length=300)
    note: str = Field(default="", max_length=200)


@router.post("/api/browser/sites/{host}/components")
async def add_component(host: str, body: ComponentIn, session=Depends(api_user)):
    await _limit("browser-write", 120)
    host = _host(host)
    try:
        result = await blocker.add_component(host, body.selector, body.note)
    except blocker.BlockerError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if ENGINE.browser is not None and ENGINE.loop is not None:
        await ENGINE.call(ENGINE.refresh_rules, True, host)
    return result


@router.delete("/api/browser/sites/{host}/components")
async def clear_components(host: str, session=Depends(api_user)):
    await _limit("browser-write", 120)
    host = _host(host)
    result = await blocker.remove_components(host)
    if ENGINE.browser is not None and ENGINE.loop is not None:
        await ENGINE.call(ENGINE.refresh_rules, True, host)
    return result


@router.delete("/api/browser/sites/{host}/components/{component_id}")
async def remove_component(host: str, component_id: int, session=Depends(api_user)):
    await _limit("browser-write", 120)
    host = _host(host)
    result = await blocker.remove_components(host, [component_id])
    if ENGINE.browser is not None and ENGINE.loop is not None:
        await ENGINE.call(ENGINE.refresh_rules, True, host)
    return result


class FiltersIn(BaseModel):
    lists: list[Literal["easylist", "easyprivacy"]] = Field(default_factory=lambda: ["easylist", "easyprivacy"], max_length=2)


@router.post("/api/browser/filters/update")
async def update_filters(body: FiltersIn, session=Depends(api_user)):
    await _limit("browser-write", 20)
    from ..core.jobs import enqueue

    job_id = await enqueue("browser.filters", {"lists": body.lists}, title="update ad-blocker lists", notify=True, max_attempts=1)
    return {"job_id": job_id}


@router.get("/api/browser/blocker/export")
async def export_blocker(session=Depends(api_user)):
    data = json.dumps(await blocker.export_settings(), indent=2)
    return Response(data, media_type="application/json", headers={"content-disposition": 'attachment; filename="neuronyx-blocker.json"',
                                                                  "cache-control": "no-store"})


@router.post("/api/browser/blocker/import")
async def import_blocker(file: UploadFile = File(...), session=Depends(api_user)):
    await _limit("browser-write", 20)
    raw = await file.read(2 * 1024 * 1024 + 1)
    await file.close()
    if len(raw) > 2 * 1024 * 1024:
        raise HTTPException(413, "that file is too big")
    try:
        result = await blocker.import_settings(json.loads(raw.decode("utf-8", errors="replace")))
    except (ValueError, blocker.BlockerError) as exc:
        raise HTTPException(400, str(exc) if isinstance(exc, blocker.BlockerError) else "that is not a JSON file") from exc
    if ENGINE.browser is not None and ENGINE.loop is not None:
        await ENGINE.call(ENGINE.refresh_rules, True)
    return result


# --------------------------------------------------------- media (PiP tier 1)
@router.get("/api/browser/media")
async def media_proxy(request: Request, url: str = Query(min_length=8, max_length=2048), session=Depends(api_user)):
    """A page's direct video file, streamed for picture-in-picture: same-origin (CSP media-src 'self'), Range passed
    through for seeking, the same address rules / pinning / ad blocker as everything else, video and audio only."""
    await _limit("browser-media", 600)
    try:
        client, response = await browser_service.open_media(url, request.headers.get("range", ""))
    except browser_service.BrowseError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    headers = {"accept-ranges": "bytes", "cache-control": "private, no-store", "x-content-type-options": "nosniff"}
    for name in ("content-range", "content-length"):
        if response.headers.get(name):
            headers[name] = response.headers[name]

    async def body():
        try:
            async for chunk in response.aiter_raw(65536):
                yield chunk
        finally:
            await response.aclose()
            await client.aclose()

    return StreamingResponse(body(), status_code=response.status_code if response.status_code in (200, 206) else 200,
                             media_type=response.headers.get("content-type", "video/mp4").split(";")[0], headers=headers)


_ = urlsplit


# ---------------------------------------------------------------- translate
class TranslateIn(BaseModel):
    to: str = Field(default="en", min_length=2, max_length=40)
    url: str = Field(default="", max_length=2048)
    item_id: int | None = Field(default=None, ge=1)  # a reading-list item's saved copy
    tab: str | None = Field(default=None, max_length=40)  # a live tab: its rendered page
    private: bool = False


async def _translate_source(body: TranslateIn) -> tuple[dict[str, Any], dict[str, Any]]:
    """(page, job payload) for a translation: a live tab's snapshot, a saved copy, or the page in reader mode."""
    from ..services import browser_engine as engine_service
    from ..services import browser_reading as reading

    if body.tab:
        try:
            page, key = await engine_service.snapshot_for_job(body.tab)
        except EngineError as exc:
            raise _engine_http(exc) from exc
        return page, {"url": page["url"], "snapshot": key, "private": body.private}
    if body.item_id is not None:
        try:
            item = await reading.get_item(body.item_id)
        except reading.LibraryError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        return {**item, "text": item.get("markdown", "")}, {"url": item["url"], "item_id": body.item_id}
    if not body.url.startswith(("http://", "https://")):
        raise HTTPException(400, "give an address, a reading-list item or a live tab")
    try:
        page = await browser_service.load(body.url, private=body.private)
    except browser_service.BrowseError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return page, {"url": page["url"], "private": body.private}


@router.post("/api/browser/translate/detect")
async def detect_language(body: TranslateIn, session=Depends(api_user)):
    await _limit("browser-ai", 60)
    page, _payload = await _translate_source(body)
    found = await translate.detect(page)
    target = translate.normalize(body.to)
    return {**found, "to": target, "to_name": translate.language_name(target), "name": translate.language_name(found["language"]),
            "same": bool(found["language"]) and found["language"] == target, "voice_ok": target in translate.KOKORO}


@router.post("/api/browser/translate")
async def translate_page(body: TranslateIn, session=Depends(api_user)):
    await _limit("browser-ai", 30)
    page, payload = await _translate_source(body)
    target = translate.normalize(body.to)
    from ..core.jobs import enqueue

    job_id = await enqueue("browser.translate", {**payload, "to": target}, notify=False, max_attempts=1,
                           title="translate a private page" if body.private else f"translate {urlsplit(page['url']).hostname or 'a page'}")
    return {"job_id": job_id, "to": target, "to_name": translate.language_name(target)}


class LiveTranslateIn(BaseModel):
    to: str = Field(default="en", min_length=2, max_length=40)


@router.post("/api/browser/engine/tabs/{tab_id}/translate")
async def translate_live_page(tab_id: str, body: LiveTranslateIn, session=Depends(api_user)):
    await _limit("browser-ai", 30)
    if tab_id not in ENGINE.tabs:
        raise HTTPException(404, "that live tab is gone")
    translate.start_live(tab_id, body.to)
    return {"started": True, "to": translate.normalize(body.to)}


@router.delete("/api/browser/engine/tabs/{tab_id}/translate")
async def restore_live_page(tab_id: str, session=Depends(api_user)):
    translate.stop_live(tab_id)
    try:
        restored = await ENGINE.call(ENGINE.helper, tab_id, "restoreText")
    except EngineError as exc:
        raise _engine_http(exc) from exc
    return {"restored": restored}
