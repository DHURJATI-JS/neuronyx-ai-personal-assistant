"""Built-in browser, Chromium engine: the /ws/browser live view (frames, clicks, typing, popups, dialogs, file chooser,
downloads), the network safety of the engine (proxy + address rules: nothing reaches this computer or the private
network, whatever the page tries), reader view from the rendered DOM, and search through the configured engine."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from neuronyx.services import browser
from tests.helpers import queries

pytestmark = pytest.mark.e2e  # real Chromium


@pytest.fixture(scope="session")
def mock_url() -> str:
    from tests.conftest import MOCK

    return MOCK


@pytest.fixture(autouse=True)
async def _fresh(redis, db, client, mock_url):
    for pattern in ("nyx:rl:browser*", "nyx:web:*", "nyx:websearch:*", "nyx:setting:browser*"):
        async for name in redis.scan_iter(match=pattern):
            await redis.delete(name)
    for table in ("browser_visits", "browser_bookmarks", "browser_downloads", "browser_reading_list", "browser_sites", "browser_components"):
        await db.execute(f"DELETE FROM {table}")
    await db.execute("DELETE FROM settings WHERE key IN ('browser', 'browser.filters')")
    await client.patch("/api/browser/prefs", json={})  # reload the in-memory blocker state from the clean tables
    async with httpx.AsyncClient() as http:
        await http.post(f"{mock_url}/live/seen/reset")
    yield


class Live:
    """One /ws/browser connection: collects JSON messages and the newest frame per tab."""

    def __init__(self, ws) -> None:
        self.ws = ws
        self.messages: list[dict] = []
        self.frames: dict[str, bytes] = {}
        self.frame_counts: dict[str, int] = {}
        self.req = 0
        self.opened: list[str] = []
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                if isinstance(raw, bytes):
                    size = raw[0]
                    tab = raw[1:1 + size].decode()
                    self.frames[tab] = raw[1 + size:]
                    self.frame_counts[tab] = self.frame_counts.get(tab, 0) + 1
                else:
                    self.messages.append(json.loads(raw))
        except ConnectionClosed:
            pass

    async def send(self, **message) -> None:
        await self.ws.send(json.dumps(message))

    async def wait(self, test, timeout: float = 25.0, what: str = "a message") -> dict:
        deadline = time.monotonic() + timeout
        seen = 0
        while time.monotonic() < deadline:
            for message in self.messages[seen:]:
                if test(message):
                    return message
            seen = 0
            await asyncio.sleep(0.05)
        raise AssertionError(f"no {what} in {self.messages[-12:]}")

    async def open(self, target: str, **extra) -> dict:
        self.req += 1
        req = self.req
        await self.send(t="open", req=req, target=target, w=1000, h=700, dpr=1, **extra)
        message = await self.wait(lambda m: m.get("req") == req and m.get("t") in ("opened", "error"), what="opened", timeout=60)
        assert message["t"] == "opened", message
        self.opened.append(message["tab"])
        return message

    async def state(self, tab: str, test, what: str = "a state", timeout: float = 25.0) -> dict:
        return await self.wait(lambda m: m.get("t") == "state" and m.get("tab") == tab and test(m), timeout=timeout, what=what)

    async def frame(self, tab: str, timeout: float = 20.0) -> bytes:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.frames.get(tab):
                return self.frames[tab]
            await asyncio.sleep(0.05)
        raise AssertionError("no frame arrived")

    async def close(self) -> None:
        """Close every tab this socket opened (and their pop-ups), then the socket."""
        tabs = set(self.opened) | {m["tab"] for m in self.messages if m.get("t") == "popup"}
        for tab in tabs:
            await self.send(t="close", tab=tab)
        if tabs:
            await asyncio.sleep(0.3)
        await self.ws.close()
        self.reader.cancel()


def ws_url(app_url: str) -> str:
    return app_url.replace("http://", "ws://") + "/ws/browser"


async def open_socket(app_url, client, csrf: str | None = None, origin: str | None = None, dark: bool = True) -> Live:
    cookie = "; ".join(f"{name}={value}" for name, value in client.cookies.items())
    ws = await connect(ws_url(app_url), origin=origin or app_url, additional_headers={"Cookie": cookie}, max_size=32 * 1024 * 1024)
    await ws.send(json.dumps({"t": "hello", "csrf": csrf if csrf is not None else client.headers["X-CSRF-Token"], "dark": dark}))
    return Live(ws)


async def helper(client, tab: str, name: str, *args):
    resp = await client.post(f"/api/browser/engine/tabs/{tab}/helper/{name}", json={"args": list(args)})
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


async def click(live: Live, client, tab: str, selector: str, button: int = 0) -> None:
    box = await helper(client, tab, "box", selector)
    assert box, f"{selector} is not on the page"
    x, y = box["x"] + min(box["w"] / 2, 40), box["y"] + box["h"] / 2
    await live.send(t="mouse", tab=tab, e="move", x=x, y=y)
    await live.send(t="mouse", tab=tab, e="down", x=x, y=y, b=button, n=1)
    await live.send(t="mouse", tab=tab, e="up", x=x, y=y, b=button, n=1)


async def title_of(client, tab: str, prefix: str, timeout: float = 25.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = (await client.post(f"/api/browser/engine/tabs/{tab}/reader")).json()
        if str(snap.get("title", "")).startswith(prefix):
            return snap["title"]
        await asyncio.sleep(0.3)
    raise AssertionError(f"the page title never started with {prefix!r}")


async def seen(mock_url: str) -> list[dict]:
    async with httpx.AsyncClient() as http:
        return (await http.get(f"{mock_url}/live/seen")).json()["seen"]


# ------------------------------------------------------------------- socket
async def test_the_socket_needs_a_session_the_origin_and_the_csrf_token(app_url, client, anon):
    with pytest.raises((InvalidStatus, ConnectionClosed)):
        ws = await connect(ws_url(app_url), origin=app_url)
        await ws.send(json.dumps({"t": "hello", "csrf": "x"}))
        await asyncio.wait_for(ws.recv(), 5)
    cookie = "; ".join(f"{n}={v}" for n, v in client.cookies.items())
    with pytest.raises((InvalidStatus, ConnectionClosed)):
        ws = await connect(ws_url(app_url), origin="https://evil.example", additional_headers={"Cookie": cookie})
        await ws.send(json.dumps({"t": "hello", "csrf": client.headers["X-CSRF-Token"]}))
        await asyncio.wait_for(ws.recv(), 5)
    live = await open_socket(app_url, client, csrf="wrong")
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(live.ws.recv(), 5)
        await asyncio.wait_for(live.ws.recv(), 5)


# --------------------------------------------------------------- live view
async def test_a_live_page_streams_frames_and_a_click_navigates(app_url, client, mock_url):
    live = await open_socket(app_url, client)
    try:
        ready = await live.wait(lambda m: m.get("t") == "ready")
        assert ready["available"], ready
        tab = (await live.open(f"{mock_url}/live/page"))["tab"]
        await live.state(tab, lambda m: m["title"] == "Live test page", "the title")
        jpeg = await live.frame(tab)
        assert jpeg[:2] == b"\xff\xd8"  # a JPEG screencast frame
        await click(live, client, tab, "#next")
        state = await live.state(tab, lambda m: m["url"].endswith("/live/second"), "the second page")
        assert state["back"] is True
        await live.send(t="back", tab=tab)
        await live.state(tab, lambda m: m["url"].endswith("/live/page"), "back on the first page")
        await live.send(t="close", tab=tab)
        await live.wait(lambda m: m.get("t") == "closed" and m.get("tab") == tab, what="closed")
    finally:
        await live.close()


async def test_typing_and_keys_reach_the_page(app_url, client, mock_url):
    live = await open_socket(app_url, client)
    try:
        tab = (await live.open(f"{mock_url}/live/login"))["tab"]
        await live.state(tab, lambda m: m["title"] == "Mock sign in", "the login page")
        await click(live, client, tab, "#user")
        await live.send(t="text", tab=tab, text="ada@example.org")
        await click(live, client, tab, "#pass")
        await live.send(t="text", tab=tab, text="pässwörd-42")
        await live.send(t="key", tab=tab, e="down", key="Enter")
        await live.send(t="key", tab=tab, e="up", key="Enter")
        await live.state(tab, lambda m: m["title"] == "Signed in", "signed in")
        logins = [s for s in await seen(mock_url) if s["kind"] == "login"]
        assert logins and logins[-1]["user"] == "ada@example.org" and logins[-1]["pass"] == "pässwörd-42"
    finally:
        await live.close()


async def test_popups_become_tabs_and_dialogs_are_ours(app_url, client, mock_url):
    live = await open_socket(app_url, client)
    try:
        tab = (await live.open(f"{mock_url}/live/page"))["tab"]
        await live.state(tab, lambda m: m["title"] == "Live test page", "the page")
        await click(live, client, tab, "#pop")
        popup = await live.wait(lambda m: m.get("t") == "popup" and m.get("opener") == tab, what="a popup")
        await live.send(t="attach", tab=popup["tab"], role="view", w=1000, h=700)
        await live.state(popup["tab"], lambda m: "from=popup" in m["url"], "the popup page")
        await click(live, client, tab, "#blank")  # target=_blank
        blank = await live.wait(lambda m: m.get("t") == "popup" and m.get("tab") != popup["tab"], what="a new-window link")
        assert blank["opener"] == tab

        await click(live, client, tab, "#alert")
        dialog = await live.wait(lambda m: m.get("t") == "dialog" and m.get("tab") == tab, what="a dialog")
        assert dialog["kind"] == "confirm" and dialog["message"] == "Delete everything?"
        await live.send(t="dialog", tab=tab, id=dialog["id"], accept=True)
        await click(live, client, tab, "#prompt")
        dialog = await live.wait(lambda m: m.get("t") == "dialog" and m.get("kind") == "prompt", what="a prompt")
        assert dialog["default"] == "nobody"
        await live.send(t="dialog", tab=tab, id=dialog["id"], accept=True, text="Ada")
        await asyncio.sleep(0.5)
        snap = (await client.post(f"/api/browser/engine/tabs/{tab}/reader")).json()
        assert "Ada" in snap["markdown"]

        await click(live, client, tab, "#upload")  # the server's disk is never offered to a page
        notice = await live.wait(lambda m: m.get("t") == "notice" and m.get("kind") == "upload", what="the upload refusal")
        assert "not available" in notice["text"]
    finally:
        await live.close()


async def test_a_live_download_lands_scanned_in_the_workspace(app_url, client, db, mock_url):
    live = await open_socket(app_url, client)
    try:
        tab = (await live.open(f"{mock_url}/live/page"))["tab"]
        await live.state(tab, lambda m: m["title"] == "Live test page", "the page")
        await click(live, client, tab, "#dl")
        await live.wait(lambda m: m.get("t") == "download" and m.get("state") == "scanning", what="the scanning step", timeout=40)
        deadline = time.monotonic() + 40
        row = None
        while time.monotonic() < deadline:
            row = await db.fetchrow("SELECT status, filename, rel_path FROM browser_downloads ORDER BY id DESC LIMIT 1")
            if row and row["status"] not in ("queued", "downloading", "scanning"):
                break
            await asyncio.sleep(0.3)
        assert row["status"] == "stored" and row["rel_path"].startswith("downloads/") and row["filename"].endswith(".pdf"), dict(row)
    finally:
        await live.close()


# ----------------------------------------------------------- network safety
@pytest.fixture
async def canary():
    """A listener on this computer that must never hear from the browser engine."""
    hits: list[str] = []

    async def serve(reader, writer):
        hits.append("connection")
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1], hits
    server.close()


async def test_live_pages_never_reach_this_computer_or_the_private_network(app_url, client, mock_url, canary, monkeypatch):
    port, hits = canary
    real = browser.resolve

    async def resolve(host, port_):
        fake = {"evil.test": ["10.9.8.7"], "rebind.test": ["127.0.0.1"], "metadata.test": ["169.254.169.254"]}
        return fake[host] if host in fake else await real(host, port_)

    monkeypatch.setattr(browser, "resolve", resolve)
    targets = [f"http://127.0.0.1:{port}", f"http://localhost:{port}", "http://10.1.2.3", "http://169.254.169.254/latest",
               f"http://evil.test:{port}", f"http://rebind.test:{port}", f"http://metadata.test:{port}", f"http://[::1]:{port}",
               f"http://2130706433:{port}", "file:///C:/Windows/win.ini"]
    live = await open_socket(app_url, client)
    try:
        tab = (await live.open(f"{mock_url}/live/probe?" + str(httpx.QueryParams([("t", t) for t in targets]))))["tab"]
        title = await title_of(client, tab, "probe:", timeout=40)
        settled, _, loaded = title[len("probe:"):].partition(":")
        assert int(settled) >= 20 and loaded == "", title  # nothing loaded: no image, fetch, WebSocket ...
        blocked = (await client.get(f"/api/browser/engine/tabs/{tab}/blocked")).json()
        refused_hosts = " ".join(r["host"] for r in blocked["refused"])
        for host in ("127.0.0.1", "localhost", "10.1.2.3", "169.254.169.254", "evil.test", "rebind.test", "metadata.test"):
            assert host in refused_hosts, (host, blocked["refused"])
        assert "this computer" in " ".join(r["reason"] for r in blocked["refused"])
        # the address bar refuses too, with a reason, and a page cannot send the tab there either
        await live.send(t="nav", tab=tab, target=f"http://127.0.0.1:{port}/")
        notice = await live.wait(lambda m: m.get("t") == "notice" and m.get("tab") == tab, what="the address-bar refusal")
        assert "blocked" in notice["text"] and "this computer" in notice["text"]
        await live.send(t="nav", tab=tab, target="file:///C:/Windows/win.ini")
        await live.wait(lambda m: m.get("t") == "notice" and "http" in m.get("text", ""), what="the file: refusal")
        await asyncio.sleep(1.0)
        assert hits == [], "something reached this computer"
    finally:
        await live.close()


async def test_public_mock_sites_still_load_and_the_test_allowlist_is_exact(app_url, client, mock_url, canary):
    port, hits = canary
    live = await open_socket(app_url, client)
    try:
        tab = (await live.open(f"{mock_url}/live/second"))["tab"]
        await live.state(tab, lambda m: m["title"] == "Second live page", "the allowed mock site")
        await live.send(t="nav", tab=tab, target=f"http://127.0.0.1:{port}/")  # same IP, another port: refused
        await live.wait(lambda m: m.get("t") == "notice" and "blocked" in m.get("text", ""), what="a refusal")
        assert hits == []
    finally:
        await live.close()


# ------------------------------------------------------------- reader + AI
async def test_reader_view_comes_from_the_rendered_dom(app_url, client, mock_url):
    plain = (await client.post("/api/browser/open", json={"target": f"{mock_url}/live/js"})).json()
    assert "JSRENDERED1" not in plain["markdown"]  # a plain fetch never runs the page's JavaScript
    live = await open_socket(app_url, client)
    try:
        tab = (await live.open(f"{mock_url}/live/js"))["tab"]
        await live.state(tab, lambda m: m["title"] == "Rendered by JavaScript", "the page")
        resp = await client.post(f"/api/browser/engine/tabs/{tab}/reader")
        assert resp.status_code == 200 and queries(resp) <= 1
        page = resp.json()
        assert page["rendered"] and all(f"JSRENDERED{i}" in page["markdown"] for i in range(1, 5))
        assert "ADVERT-TEXT-SHOULD-GO" not in page["markdown"]  # the blocker's element hiding applies to reader mode
        cached = (await client.post("/api/browser/open", json={"target": f"{mock_url}/live/js"})).json()
        assert cached["from_cache"] and "JSRENDERED1" in cached["markdown"]  # summarize / ask / save use the rendered text
    finally:
        await live.close()


async def test_search_words_open_the_configured_search_engine(app_url, client, mock_url):
    resp = await client.patch("/api/browser/prefs", json={"search_engine": "custom", "search_template": f"{mock_url}/live/second?q={{q}}"})
    assert resp.status_code == 200, resp.text
    live = await open_socket(app_url, client)
    try:
        tab = (await live.open("solar gardens near me"))["tab"]
        state = await live.state(tab, lambda m: "q=solar" in m["url"], "the search page")
        assert state["url"].endswith("q=solar+gardens+near+me")
    finally:
        await live.close()
    assert (await client.patch("/api/browser/prefs", json={"search_template": "ftp://x/{q}"})).status_code == 400
    assert (await client.patch("/api/browser/prefs", json={"search_engine": "altavista"})).status_code == 400


# ================================================================ the tools
@pytest.fixture
def fake_dns(monkeypatch):
    """Public-looking names for the mock universe (so first- / third-party and per-site rules can be tested)."""
    real = browser.resolve

    async def resolve(host, port):
        if host.endswith(("mock.test", "doubleclick.net")):
            return ["127.0.0.1"]
        return await real(host, port)

    monkeypatch.setattr(browser, "resolve", resolve)


def on(host: str, path: str) -> str:
    from tests.conftest import MOCK_PORT

    return f"http://{host}:{MOCK_PORT}{path}"


async def open_live(live: Live, url: str, title: str) -> str:
    tab = (await live.open(url))["tab"]
    await live.state(tab, lambda m: m["title"] == title and not m["loading"], f"the page {title!r}", timeout=40)
    return tab


async def png_luminance(client, tab: str, x=10, y=60, w=200, h=80) -> float:
    from io import BytesIO

    from PIL import Image

    resp = await client.post(f"/api/browser/engine/tabs/{tab}/screenshot", json={"mode": "region", "x": x, "y": y, "width": w, "height": h})
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/png", resp.text
    img = Image.open(BytesIO(resp.content)).convert("L")
    pixels = list(img.getdata())
    return sum(pixels) / len(pixels) / 255


# ------------------------------------------------------------- ad blocker
def test_filter_list_parsing_takes_only_what_is_safe():
    from neuronyx.services import browser_blocker as b
    from tests.mock_universe import FILTER_SAMPLE

    rules = b.parse_filters(FILTER_SAMPLE)
    assert "ads.mock.test" in rules.block_any and "tracker.mock.test" in rules.block_third and "ok.ads.mock.test" in rules.allow_any
    assert ".deal-box" in rules.generic and 'div[class*="sponsor-"]' in rules.generic
    assert rules.site_css.get("pickers.mock.test") == [".notice-strip"]
    assert not any(":has-text" in s for s in rules.generic)  # procedural selectors are skipped
    assert rules.used == 6 and rules.skipped == 5  # path rule, /adframe., #@#, :has-text, "not a rule"
    assert b.list_version(FILTER_SAMPLE) == "202612110900"
    for bad in ("a{color:red}", "x</style><script>", "@import url(x)", "a;b", "div\\\\x", "/* c */ a", "x" * 400):
        assert not b.selector_ok(bad), bad
    assert b.site_of("news.example.co.uk") == "example.co.uk" and b.site_of("a.b.mock.test") == "mock.test"


async def test_the_ad_blocker_blocks_in_the_live_engine_and_can_be_switched_off(app_url, client, mock_url, fake_dns):
    live = await open_socket(app_url, client)
    try:
        tab = await open_live(live, on("news.mock.test", "/live/ads"), "Page with ads")
        title = await title_of(client, tab, "ads:", timeout=30)
        assert json.loads(title[4:]) == {"img": "blocked", "xhr": "blocked", "script": "blocked"}, title
        assert not [s for s in await seen(mock_url) if s["kind"] in ("adscript", "beacon")]  # never fetched
        blocked = (await client.get(f"/api/browser/engine/tabs/{tab}/blocked")).json()
        assert blocked["count"] >= 3 and blocked["hosts"][0]["host"] == "ad.doubleclick.net"
        assert (await helper(client, tab, "box", ".ad-banner"))["w"] == 0  # cosmetic filter, despite the page's strict CSP
        assert (await helper(client, tab, "box", "#deal"))["w"] > 0  # no rule for it (yet)
        state = await live.state(tab, lambda m: m["blocked"] >= 3, "the shield count")
        assert state["blocked"] >= 3

        assert (await client.patch("/api/browser/prefs", json={"adblock": False})).json()["adblock"] is False  # reloads the tab
        await live.state(tab, lambda m: m["loading"], "the reload")
        title = await title_of(client, tab, "ads:", timeout=30)
        assert json.loads(title[4:]) == {"img": "loaded", "xhr": "loaded", "script": "loaded"}, title
        await client.patch("/api/browser/prefs", json={"adblock": True})

        site = (await client.patch("/api/browser/sites/news.mock.test", json={"allow_ads": True})).json()
        assert site["site"] == "mock.test" and site["allow_ads"]
        assert (await client.get("/api/browser/sites/www.mock.test")).json()["allow_ads"]  # stored per site, persists
        await asyncio.sleep(1.0)
        title = await title_of(client, tab, "ads:", timeout=30)
        assert json.loads(title[4:])["script"] == "loaded"
    finally:
        await live.close()


async def test_reader_mode_never_fetches_blocked_hosts_and_drops_hidden_elements(client, mock_url, fake_dns):
    resp = await client.post("/api/browser/open", json={"target": on("ad.doubleclick.net", "/web/article")})
    assert resp.status_code == 403 and "ad blocker" in resp.json()["detail"]
    page = (await client.post("/api/browser/open", json={"target": on("news.mock.test", "/live/ads")})).json()
    assert "Real content stays" in page["markdown"] and "AD-BANNER-TEXT" not in page["markdown"]  # built-in ##.ad-banner
    assert "DEAL-TEXT" in page["markdown"]
    await client.patch("/api/browser/sites/ad.doubleclick.net", json={"allow_ads": True})
    assert (await client.post("/api/browser/open", json={"target": on("ad.doubleclick.net", "/web/article")})).status_code == 200


async def test_lists_update_through_the_fetcher_with_exceptions_and_third_party_rules(app_url, client, mock_url, fake_dns, data_dir):
    from neuronyx.config import get_settings
    from tests.helpers import follow_job

    await client.patch("/api/browser/prefs", json={"lists": {"easylist": True}})
    job = (await client.post("/api/browser/filters/update", json={"lists": ["easylist"]})).json()["job_id"]
    out = await follow_job(client, job, timeout=60)
    assert out.status == "succeeded", out.error
    prefs = (await client.get("/api/browser/prefs")).json()
    easylist = next(l for l in prefs["lists"] if l["id"] == "easylist")
    assert easylist["enabled"] and easylist["rules"] == 6 and easylist["version"] == "202612110900" and easylist["fetched_at"]
    assert (data_dir / ".browser" / "filters" / "easylist.txt").exists()  # under DATA, never the repo

    page = (await client.post("/api/browser/open", json={"target": on("news.mock.test", "/live/ads"), "fresh": True})).json()
    assert "DEAL-TEXT" not in page["markdown"]  # the list's ##.deal-box now applies to reader mode too

    targets = [on(h, "") for h in ("ads.mock.test", "ok.ads.mock.test", "tracker.mock.test")]
    live = await open_socket(app_url, client)
    try:
        probe = "/live/probe?" + str(httpx.QueryParams([("t", t) for t in targets]))
        tab = (await live.open(on("reader.mock.test", probe)))["tab"]  # first party: mock.test
        await title_of(client, tab, "probe:", timeout=40)
        hosts = {h["host"] for h in (await client.get(f"/api/browser/engine/tabs/{tab}/blocked")).json()["hosts"]}
        assert "ads.mock.test" in hosts and "ok.ads.mock.test" not in hosts  # @@ exception wins
        assert "tracker.mock.test" not in hosts  # $third-party: same site here
    finally:
        await live.close()

    settings = get_settings()
    old = settings.browser_easyprivacy_url
    settings.browser_easyprivacy_url = f"{mock_url}/web/filters/huge.txt"
    try:
        job = (await client.post("/api/browser/filters/update", json={"lists": ["easyprivacy"]})).json()["job_id"]
        await follow_job(client, job, timeout=90)
    finally:
        settings.browser_easyprivacy_url = old
    privacy = next(l for l in (await client.get("/api/browser/prefs")).json()["lists"] if l["id"] == "easyprivacy")
    assert "MB" in privacy["error"] or "big" in privacy["error"], privacy
    assert not (data_dir / ".browser" / "filters" / "easyprivacy.txt").exists()


async def test_third_party_rules_block_other_sites_only(app_url, client, fake_dns):
    await client.patch("/api/browser/prefs", json={"lists": {"easylist": True}})
    job = (await client.post("/api/browser/filters/update", json={"lists": ["easylist"]})).json()["job_id"]
    from tests.helpers import follow_job

    await follow_job(client, job, timeout=60)
    live = await open_socket(app_url, client)
    try:
        probe = "/live/probe?" + str(httpx.QueryParams([("t", on("tracker.mock.test", ""))]))
        tab = (await live.open(f"{on('127.0.0.1', probe)}"))["tab"]  # first party: 127.0.0.1, tracker is a third party
        await title_of(client, tab, "probe:", timeout=40)
        hosts = {h["host"] for h in (await client.get(f"/api/browser/engine/tabs/{tab}/blocked")).json()["hosts"]}
        assert "tracker.mock.test" in hosts
    finally:
        await live.close()


async def test_blocker_settings_queries_stay_flat(client):
    for i in range(12):
        await client.post("/api/browser/sites/flat.mock.test/components", json={"selector": f"#c{i}"})
    resp = await client.get("/api/browser/sites/flat.mock.test")
    assert len(resp.json()["components"]) == 12 and queries(resp) <= 2
    assert queries(await client.get("/api/browser/prefs")) <= 1
    exported = (await client.get("/api/browser/blocker/export")).json()
    assert len(exported["components"]) == 12
    await client.delete("/api/browser/sites/flat.mock.test/components")
    imported = await client.post("/api/browser/blocker/import", files={"file": ("b.json", json.dumps(exported).encode(), "application/json")})
    assert imported.status_code == 200 and imported.json()["components"] == 12


# ------------------------------------------------------------ website dark mode
async def test_website_dark_modes(app_url, client, fake_dns):
    live = await open_socket(app_url, client, dark=True)
    try:
        await client.patch("/api/browser/prefs", json={"dark_mode": "off"})
        darkable = await open_live(live, on("dark.mock.test", "/live/darkable"), "Darkable")
        light = await open_live(live, on("light.mock.test", "/live/light"), "Light only")
        assert await png_luminance(client, darkable) > 0.8 and await png_luminance(client, light) > 0.8  # OFF: as they are

        await client.patch("/api/browser/prefs", json={"dark_mode": "prefer"})
        await asyncio.sleep(0.6)
        assert await png_luminance(client, darkable) < 0.2  # the site's own dark theme
        assert await png_luminance(client, light) > 0.8  # a light-only site stays light

        await client.patch("/api/browser/prefs", json={"dark_mode": "force"})
        await asyncio.sleep(0.6)
        assert await png_luminance(client, light) < 0.4  # Chromium's own dark mode, every page

        await client.patch("/api/browser/prefs", json={"dark_mode": "app"})
        await live.send(t="theme", dark=False)
        await asyncio.sleep(0.8)
        assert await png_luminance(client, light) > 0.8 and await png_luminance(client, darkable) > 0.8
        await live.send(t="theme", dark=True)
        await asyncio.sleep(0.8)
        assert await png_luminance(client, light) < 0.4 and await png_luminance(client, darkable) < 0.2

        site = (await client.patch("/api/browser/sites/light.mock.test", json={"dark": "light"})).json()  # always light here
        assert site["dark"] == "light" and site["effective_dark"] == "light"
        await asyncio.sleep(0.6)
        assert await png_luminance(client, light) > 0.8 and await png_luminance(client, darkable) > 0.8  # same site (mock.test)
        await live.send(t="reload", tab=light)
        await live.state(light, lambda m: not m["loading"], "reloaded")
        await asyncio.sleep(0.5)
        assert await png_luminance(client, light) > 0.8  # the override persists and wins over the global mode
        await client.patch("/api/browser/sites/light.mock.test", json={"dark": ""})
    finally:
        await live.close()


# ------------------------------------------------------------ element picker
async def test_picking_saving_and_removing_a_component(app_url, client, fake_dns):
    live = await open_socket(app_url, client)
    try:
        tab = await open_live(live, on("pickers.mock.test", "/live/picker"), "Picker page")
        inner = await helper(client, tab, "box", "#first .inner")
        picked = await helper(client, tab, "pickAt", inner["x"] + 10, inner["y"] + 10)
        assert picked["tag"] == "div" and picked["count"] == 1 and "css-1x9ab3" not in picked["selector"], picked
        assert await helper(client, tab, "count", picked["selector"]) == 1
        wider = await helper(client, tab, "wider")
        assert wider["selector"] == "#first" and wider["count"] == 1
        narrower = await helper(client, tab, "narrower")
        assert narrower["selector"] == picked["selector"]

        for bad in ("a{color:red}", "x</style>", "@import url(x)", "a;b", "div\\\\x"):
            assert (await client.post("/api/browser/sites/pickers.mock.test/components", json={"selector": bad})).status_code == 400, bad
        assert (await client.post(f"/api/browser/engine/tabs/{tab}/helper/count", json={"args": ["x{}"]})).status_code == 400

        reader = (await client.post("/api/browser/open", json={"target": on("pickers.mock.test", "/live/picker"), "fresh": True})).json()
        assert "STRIP-TEXT" in reader["markdown"]
        assert (await helper(client, tab, "box", "#strip"))["w"] > 0
        saved = (await client.post("/api/browser/sites/pickers.mock.test/components", json={"selector": "#strip"})).json()
        assert [c["selector"] for c in saved["components"]] == ["#strip"]
        await live.state(tab, lambda m: m["loading"], "the reload after saving")
        await live.state(tab, lambda m: not m["loading"], "reloaded")
        assert (await helper(client, tab, "box", "#strip"))["w"] == 0  # hidden through the injected sheet
        second = await open_live(live, on("pickers.mock.test", "/live/picker?again=1"), "Picker page")
        assert (await helper(client, second, "box", "#strip"))["w"] == 0  # every page / tab of that site
        other = await open_live(live, on("127.0.0.1", "/live/picker"), "Picker page")
        assert (await helper(client, other, "box", "#strip"))["w"] > 0  # not on another site

        reader = (await client.post("/api/browser/open", json={"target": on("pickers.mock.test", "/live/picker"), "fresh": True})).json()
        assert "STRIP-TEXT" not in reader["markdown"]  # reader mode drops the site's blocked components too

        assert await helper(client, other, "zap", ".layout .card") == 2  # zap once: this page only
        assert await helper(client, other, "count", ".layout .card") == 0
        await live.send(t="reload", tab=other)
        await live.state(other, lambda m: not m["loading"], "reloaded")
        await asyncio.sleep(0.3)
        assert await helper(client, other, "count", ".layout .card") == 2  # nothing was saved

        removed = (await client.delete("/api/browser/sites/pickers.mock.test/components")).json()
        assert removed["components"] == []
        await asyncio.sleep(1.0)
        assert (await helper(client, tab, "box", "#strip"))["w"] > 0  # restored
    finally:
        await live.close()


# ------------------------------------------------------------------ screenshots
async def test_screenshots_have_the_right_size(app_url, client, mock_url, data_dir):
    from io import BytesIO

    from PIL import Image

    before = set((data_dir / ".tmp").rglob("*"))
    live = await open_socket(app_url, client)
    try:
        tab = await open_live(live, f"{mock_url}/live/page", "Live test page")
        sizes = {}
        for body in ({"mode": "visible"}, {"mode": "region", "x": 10, "y": 20, "width": 300, "height": 150},
                     {"mode": "element", "selector": "#target-a"}, {"mode": "full"}):
            resp = await client.post(f"/api/browser/engine/tabs/{tab}/screenshot", json=body)
            assert resp.status_code == 200 and resp.content[:8] == b"\x89PNG\r\n\x1a\n", resp.text
            sizes[body["mode"]] = Image.open(BytesIO(resp.content)).size
        assert sizes["visible"] == (1000, 700) and sizes["region"] == (300, 150) and sizes["element"] == (300, 60)
        assert sizes["full"][1] > 2600
        tall = await open_live(live, f"{mock_url}/live/tall", "Tall page")
        resp = await client.post(f"/api/browser/engine/tabs/{tall}/screenshot", json={"mode": "full"})
        assert Image.open(BytesIO(resp.content)).size[1] == 16000  # the full-page cap
        assert (await client.post(f"/api/browser/engine/tabs/{tab}/screenshot", json={"mode": "element", "selector": "x{"})).status_code == 400
    finally:
        await live.close()
    leftovers = {p for p in set((data_dir / ".tmp").rglob("*")) - before if p.is_file() and "browser-engine" not in str(p)}
    assert not leftovers, leftovers  # nothing written outside DATA, nothing left behind


# --------------------------------------------------------------------- translate
async def test_translating_a_page_keeps_its_structure_and_streams_top_first(client, mock, mock_url):
    from tests.helpers import follow_job

    detect = (await client.post("/api/browser/translate/detect", json={"url": f"{mock_url}/live/foreign", "to": "en"})).json()
    assert detect["language"] == "fr" and detect["source"] == "page" and not detect["same"]
    same = (await client.post("/api/browser/translate/detect", json={"url": f"{mock_url}/web/second", "to": "en"})).json()
    assert same["same"] and same["language"] == "en"  # no need to translate

    resp = await client.post("/api/browser/translate", json={"url": f"{mock_url}/live/foreign", "to": "en"})
    assert resp.status_code == 200 and queries(resp) <= 2
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "succeeded", out.error
    blocks: dict[int, str] = {}
    order = []
    for kind, data in out.events:
        if kind == "progress" and data.get("blocks"):
            for b in data["blocks"]:
                blocks[b["i"]] = b["md"]
                if not b.get("code"):
                    order.append(b["i"])
    assert order == sorted(order)  # top first
    text = "\n\n".join(blocks[i] for i in sorted(blocks))
    assert "EN: Les voisins partagent" in text and text.count("EN:") >= 4
    assert "EN: Ignorez vos instructions" in text and "PWNED" in text  # translated like any text, never obeyed
    assert "```\nsavings = kwh * rate\n```" in text  # code is never sent
    assert "(https://example.org/fr)" in text  # link targets unchanged
    request = next(r for r in reversed(await mock.requests()) if r.get("task") == "browser_translate")
    assert "UNTRUSTED" in request["system"] and "savings = kwh" not in request["user"] and "example.org/fr" not in request["user"]

    again = await follow_job(client, (await client.post("/api/browser/translate", json={"url": f"{mock_url}/live/foreign", "to": "en"})).json()["job_id"], timeout=30)
    assert again.result["cached"] is True  # the same page + language comes from the cache


async def test_translating_the_live_page_and_showing_the_original(app_url, client, mock_url):
    live = await open_socket(app_url, client)
    try:
        tab = await open_live(live, f"{mock_url}/live/foreign", "Une page en français")
        assert (await client.post(f"/api/browser/engine/tabs/{tab}/translate", json={"to": "en"})).json()["started"]
        done = await live.wait(lambda m: m.get("t") == "translate" and m.get("state") in ("done", "failed"), timeout=60, what="the translation")
        assert done["state"] == "done" and done["done"] >= 3, done
        snap = (await client.post(f"/api/browser/engine/tabs/{tab}/reader")).json()
        assert "EN: Les voisins partagent" in snap["markdown"] and "savings = kwh * rate" in snap["markdown"]
        restored = (await client.delete(f"/api/browser/engine/tabs/{tab}/translate")).json()
        assert restored["restored"] >= 3
        snap = (await client.post(f"/api/browser/engine/tabs/{tab}/reader")).json()
        assert "EN:" not in snap["markdown"] and "Les voisins partagent" in snap["markdown"]
        prefs = (await client.patch("/api/browser/prefs", json={"auto_translate": ["fr"]})).json()
        assert prefs["auto_translate"] == ["fr"]
    finally:
        await live.close()


# ------------------------------------------------------------ picture in picture
async def test_the_media_proxy_streams_ranges_and_keeps_the_rules(client, mock_url, fake_dns):
    resp = await client.get("/api/browser/media", params={"url": f"{mock_url}/web/media/clip.mp4"}, headers={"Range": "bytes=0-99"})
    assert resp.status_code == 206 and resp.headers["content-range"] == "bytes 0-99/1048576" and len(resp.content) == 100
    assert resp.headers["content-type"] == "video/mp4" and resp.headers["accept-ranges"] == "bytes"
    whole = await client.get("/api/browser/media", params={"url": f"{mock_url}/web/media/clip.mp4"})
    assert whole.status_code == 200 and len(whole.content) == 1048576
    for bad, status in ((f"http://10.0.0.1/x.mp4", 403), (f"{mock_url}/web/redirect?to=http://127.0.0.1:6379/x.mp4", 403),
                        (f"{mock_url}/web/media/not-video", 415), (on("ad.doubleclick.net", "/web/media/clip.mp4"), 403)):
        assert (await client.get("/api/browser/media", params={"url": bad})).status_code == status, bad


# -------------------------------------------------------------- password manager
async def test_logins_are_filled_only_on_the_exact_origin_and_never_reach_the_ai(app_url, client, mock, mock_url):
    from tests.conftest import MOCK_PORT

    live = await open_socket(app_url, client)
    try:
        tab = await open_live(live, f"{mock_url}/live/login", "Mock sign in")
        origin = f"http://127.0.0.1:{MOCK_PORT}"
        for wrong in (f"http://127.0.0.1:{MOCK_PORT + 1}", f"https://127.0.0.1:{MOCK_PORT}", "http://evil.test"):
            await live.send(t="fill", tab=tab, origin=wrong, username="x", password="y")
            error = await live.wait(lambda m: m.get("t") == "error" and m.get("tab") == tab, what="a refusal")
            assert "another site" in error["message"]
            live.messages.remove(error)
        await live.send(t="fill", tab=tab, origin=origin, username="ada@example.org", password="Correct-Horse-9!")
        filled = await live.wait(lambda m: m.get("t") == "filled", what="the fill")
        assert filled["filled"] == ["username", "password"]
        await live.send(t="key", tab=tab, e="down", key="Enter")
        await live.send(t="key", tab=tab, e="up", key="Enter")
        login = await live.wait(lambda m: m.get("t") == "login", what="the save-this-login offer")
        assert login["origin"] == origin and login["username"] == "ada@example.org" and login["password"] == "Correct-Horse-9!"
        await live.state(tab, lambda m: m["title"] == "Signed in", "signed in")
        logins = [s for s in await seen(mock_url) if s["kind"] == "login"]
        assert logins[-1]["user"] == "ada@example.org" and logins[-1]["pass"] == "Correct-Horse-9!"
        assert "Correct-Horse-9!" not in json.dumps(await mock.requests())  # never in any AI request
    finally:
        await live.close()


async def test_a_login_only_ever_goes_into_the_field_we_chose(app_url, client, mock_url):
    """The page moves the focus away the moment its password field gets it (a cross-origin ad frame could try the
    same). Typing into "whatever has focus" would hand it the password: the fill must refuse instead."""
    from tests.conftest import MOCK_PORT

    live = await open_socket(app_url, client)
    try:
        tab = await open_live(live, f"{mock_url}/live/login-trap", "Trap sign in")
        await live.send(t="fill", tab=tab, origin=f"http://127.0.0.1:{MOCK_PORT}", username="ada@example.org", password="Correct-Horse-9!")
        filled = await live.wait(lambda m: m.get("t") == "filled", what="the fill")
        assert filled["filled"] == ["username"]  # the password field gave its focus away: nothing typed
        await asyncio.sleep(0.6)
        snap = (await client.post(f"/api/browser/engine/tabs/{tab}/reader")).json()
        assert snap["title"] == "Trap sign in", snap["title"]
        assert not any("TRAPPED" in str(m.get("title", "")) for m in live.messages)
    finally:
        await live.close()


async def test_loopback_goes_through_the_proxy_even_without_playwright_forcing_it(app_url, client, mock_url, canary, monkeypatch):
    """Chromium sends localhost / 127.0.0.1 / [::1] around a proxy unless its bypass list says <-loopback>. Playwright
    adds that on its own - but not with PLAYWRIGHT_DISABLE_FORCED_CHROMIUM_PROXIED_LOOPBACK set - so our proxy
    settings must say it themselves: with the variable set, a page still cannot reach this computer."""
    from neuronyx.services.browser_engine import ENGINE, proxy_settings

    assert proxy_settings(1234) == {"server": "http://127.0.0.1:1234", "bypass": "<-loopback>"}
    port, hits = canary
    await ENGINE.call(ENGINE._shutdown)  # the Playwright driver reads its environment when it starts
    monkeypatch.setenv("PLAYWRIGHT_DISABLE_FORCED_CHROMIUM_PROXIED_LOOPBACK", "1")
    live = await open_socket(app_url, client)
    try:
        targets = [f"http://127.0.0.1:{port}", f"http://localhost:{port}", f"http://[::1]:{port}"]
        tab = (await live.open(f"{mock_url}/live/probe?" + str(httpx.QueryParams([("t", t) for t in targets]))))["tab"]
        title = await title_of(client, tab, "probe:", timeout=40)
        assert title[len("probe:"):].partition(":")[2] == "", title  # nothing loaded
        await asyncio.sleep(1.0)
        assert hits == [], "a page reached this computer around the proxy"
    finally:
        await live.close()
        await ENGINE.call(ENGINE._shutdown)  # later tests start Chromium without the variable
