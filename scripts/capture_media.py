"""Capture README media with Playwright: PNG screenshots, animated GIF demos and webm screen recordings.

    uv run python scripts/capture_media.py --url http://127.0.0.1:8770 --user admin --password ... [--only chat,terminal]

Output: docs/media/screens/*.png, docs/media/gifs/*.gif, docs/media/videos/*.webm
Every step is isolated: a failing step is reported and the run continues.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from PIL import Image
from playwright.async_api import BrowserContext, Page, async_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "media"
VIEW = {"width": 1440, "height": 900}


async def settle(page: Page, ms: int = 900) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    await page.wait_for_timeout(ms)


async def login(page: Page, url: str, user: str, password: str) -> None:
    await page.goto(url + "/login")
    await page.fill("input[name=username]", user)
    await page.fill("input[name=password]", password)
    await page.click("button[type=submit]")
    await page.wait_for_url(lambda u: "/login" not in u, timeout=15000)
    if "/legal/accept" in page.url:
        for box in await page.query_selector_all("#legal-form input[type=checkbox]"):
            await box.check()
        await page.click("#legal-accept")
        await page.wait_for_url(lambda u: "/legal" not in u, timeout=15000)


class Gif:
    """Collect screenshots at a steady cadence and write an optimised looping GIF."""

    def __init__(self, page: Page, name: str, width: int = 960, interval: float = 0.25) -> None:
        self.page, self.name, self.width, self.interval = page, name, width, interval
        self.frames: list[Image.Image] = []
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            started = time.perf_counter()
            try:
                png = await self.page.screenshot(type="png")
                frame = Image.open(io.BytesIO(png)).convert("RGB")
                ratio = self.width / frame.width
                self.frames.append(frame.resize((self.width, int(frame.height * ratio)), Image.LANCZOS))
            except Exception:
                pass
            await asyncio.sleep(max(0.0, self.interval - (time.perf_counter() - started)))

    async def __aenter__(self) -> "Gif":
        self._task = asyncio.create_task(self._loop())
        return self

    async def __aexit__(self, *exc) -> None:
        self._stop.set()
        if self._task:
            await self._task
        if len(self.frames) < 2:
            return
        target = OUT / "gifs" / f"{self.name}.gif"
        target.parent.mkdir(parents=True, exist_ok=True)
        palette = self.frames[len(self.frames) // 2].quantize(colors=96, method=Image.Quantize.MEDIANCUT)
        frames = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in self.frames]
        durations = [int(self.interval * 1000)] * (len(frames) - 1) + [2200]
        frames[0].save(target, save_all=True, append_images=frames[1:], duration=durations, loop=0, optimize=True, disposal=1)
        print(f"  gif  {target.relative_to(ROOT)}  ({len(frames)} frames, {target.stat().st_size / 1024:.0f} KiB)")


Step = Callable[[Page, str], Awaitable[None]]


async def shot(page: Page, name: str, full: bool = False) -> None:
    target = OUT / "screens" / f"{name}.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(target), full_page=full)
    print(f"  png  {target.relative_to(ROOT)}")


async def type_slow(page: Page, selector: str, text: str, delay: int = 28) -> None:
    await page.focus(selector)
    await page.keyboard.type(text, delay=delay)


# ----------------------------------------------------------------------------- steps
async def s_login(page: Page, url: str) -> None:
    ctx = page.context
    fresh = await ctx.browser.new_page(viewport=VIEW)
    await fresh.goto(url + "/login")
    await settle(fresh, 1200)
    await shot(fresh, "01-login")
    await fresh.close()


async def s_pages(page: Page, url: str) -> None:
    for index, (path, name) in enumerate([
        ("/", "02-dashboard"), ("/chat", "03-chat"), ("/live", "04-live"), ("/immersive", "05-immersive"),
        ("/terminal", "06-terminal"), ("/office", "07-office"), ("/office/word", "08-word"), ("/office/excel", "09-excel"),
        ("/office/slides", "10-slides"), ("/media", "11-media"), ("/mail", "12-mail"), ("/files", "13-files"),
        ("/tasks", "14-tasks"), ("/planner", "15-planner"), ("/search?q=trip", "16-search"), ("/characters", "17-characters"),
        ("/jobs", "18-jobs"), ("/settings", "19-settings"), ("/legal", "20-legal"),
    ]):
        await page.goto(url + path)
        await settle(page, 1600 if path in ("/live", "/immersive") else 1000)
        await shot(page, name)


async def api(page: Page, method: str, path: str, body: dict | None = None):
    return await page.evaluate(
        """async ([method, path, body]) => {
          const csrf = document.querySelector('meta[name=csrf-token]').content;
          const init = {method, headers: {'Accept': 'application/json', 'X-CSRF-Token': csrf}, credentials: 'same-origin'};
          if (body) { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(body); }
          const resp = await fetch(path, init);
          return resp.json();
        }""",
        [method, path, body],
    )


async def s_details(page: Page, url: str) -> None:
    """Richer captures with real content open (overwrites the plain page shots)."""
    await page.goto(url + "/")
    await settle(page)
    pending = await api(page, "GET", "/api/actions/pending")
    for action in pending.get("actions", []):
        if action["status"] == "proposed":
            await api(page, "POST", f"/api/actions/{action['id']}/accept", {"edits": {}})
    await page.goto(url + "/")
    await settle(page, 1500)
    await shot(page, "02-dashboard")
    convs = (await api(page, "GET", "/api/conversations?limit=100"))["conversations"]
    for needle, name in (("Kyoto", "03-chat"), ("IPv4", "03c-chat-code")):
        conv = next((c for c in convs if needle.lower() in c["title"].lower()), None)
        if conv:
            await page.goto(f"{url}/chat/{conv['id']}")
            await settle(page, 1500)
            await shot(page, name)
    files = (await api(page, "GET", "/api/office/recent?limit=50"))["files"]
    by_kind = {}
    for item in files:
        by_kind.setdefault(item.get("kind"), item)
    for kind, route, name in (("docx", "word", "08-word"), ("pptx", "slides", "10-slides"), ("xlsx", "excel", "09-excel")):
        item = by_kind.get(kind)
        if not item:
            continue
        await page.goto(f"{url}/office/{route}/{item['id']}")
        await settle(page, 1800)
        if kind == "xlsx" and await page.query_selector("#sheet-analyze"):
            await page.click("#sheet-analyze")
            await page.wait_for_timeout(9000)
            await shot(page, "09b-excel-analysis", full=True)
        await shot(page, name)
    await page.goto(url + "/media")
    await settle(page)
    if await page.query_selector("#media-upload-toggle"):
        await page.click("#media-upload-toggle")
        await page.wait_for_timeout(700)
        await shot(page, "11b-media-upload-warning")
    await page.goto(url + "/planner")
    await settle(page)
    first = await page.query_selector("#plan-history a, #plan-history button, #plan-history li")
    if first:
        await first.click()
        await page.wait_for_timeout(2000)
    await shot(page, "15-planner")
    await page.goto(url + "/mail")
    await settle(page)
    if await page.query_selector("#mail-compose"):
        await page.click("#mail-compose")
        await page.wait_for_timeout(1500)
    await shot(page, "12-mail")
    await page.goto(url + "/files")
    await settle(page)
    await shot(page, "13-files")
    for tab, name in (("quarantine", "13b-quarantine"), ("recycle", "13c-recycle-bin")):
        if await page.query_selector(f"[data-tab='{tab}']"):
            await page.click(f"[data-tab='{tab}']")
            await page.wait_for_timeout(1200)
            await shot(page, name)
    await page.goto(url + "/settings")
    await settle(page)
    if await page.query_selector("#tab-apikeys"):
        await page.click("#tab-apikeys")
        await page.wait_for_timeout(1200)
        await shot(page, "19b-api-keys")
    await page.goto(url + "/search?q=temples%20and%20tea%20in%20Kyoto")
    await settle(page, 2500)
    await shot(page, "16-search")


async def s_chat_gif(page: Page, url: str) -> None:
    await page.goto(url + "/chat")
    await settle(page)
    async with Gif(page, "chat-streaming"):
        await type_slow(page, "#chat-input", "In three short bullet points: how do I keep a sourdough starter alive?")
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(9000)
    await shot(page, "03b-chat-answer")


async def s_terminal_gif(page: Page, url: str) -> None:
    await page.goto(url + "/terminal")
    await settle(page)
    prompt = "#term-input"
    async with Gif(page, "terminal"):
        for command, wait in (("neofetch", 1500), ("todo add pack the VR headset for the trip", 1200), ("todo ls", 1200),
                              ("status", 2000), ("ask what is the capital of Japan? one word", 5000)):
            await type_slow(page, prompt, command, delay=35)
            await page.keyboard.press("Enter")
            await page.wait_for_timeout(wait)


async def s_jobs_gif(page: Page, url: str) -> None:
    await page.goto(url + "/jobs")
    await settle(page)
    async with Gif(page, "parallel-jobs", interval=0.3):
        await page.evaluate("""async () => {
          const csrf = document.querySelector('meta[name=csrf-token]').content;
          await fetch('/api/jobs/selftest', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
            body: JSON.stringify({count: 8, seconds: 4})});
        }""")
        await page.wait_for_timeout(7000)


async def s_live_gif(page: Page, url: str) -> None:
    await page.goto(url + "/live")
    await settle(page, 1500)
    async with Gif(page, "live-talk", interval=0.3):
        if await page.query_selector("#live-start"):
            await page.click("#live-start")
        await page.wait_for_timeout(2500)
        typed = await page.query_selector("#live-text")
        if typed:
            await typed.fill("Hey NYX, give me one tiny tip for a calmer evening.")
            await typed.press("Enter")
            await page.wait_for_timeout(9000)
            await typed.fill("make a 4 slide presentation about saving energy at home")
            await typed.press("Enter")
        await page.wait_for_timeout(30000)
    await shot(page, "04b-live-proposal")


STEPS: dict[str, Step] = {
    "login": s_login,
    "pages": s_pages,
    "details": s_details,
    "chat": s_chat_gif,
    "terminal": s_terminal_gif,
    "jobs": s_jobs_gif,
    "live": s_live_gif,
}


async def run(args: argparse.Namespace) -> None:
    only = [s for s in args.only.split(",") if s] or list(STEPS)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                                                 "--autoplay-policy=no-user-gesture-required"])
        video_dir = OUT / "videos" / "_raw"
        context: BrowserContext = await browser.new_context(viewport=VIEW, record_video_dir=str(video_dir) if args.video else None,
                                                            record_video_size={"width": 1280, "height": 800})
        page = await context.new_page()
        problems: list[str] = []
        page.on("pageerror", lambda e: problems.append(str(e)))
        await login(page, args.url, args.user, args.password)
        for name in only:
            print(f"[{name}]")
            try:
                await STEPS[name](page, args.url)
            except Exception as exc:  # keep going; report at the end
                problems.append(f"step {name}: {type(exc).__name__}: {exc}")
                print(f"  !! {name} failed: {exc}")
        await context.close()
        await browser.close()
        if args.video and video_dir.exists():
            for index, raw in enumerate(sorted(video_dir.glob("*.webm"))):
                target = OUT / "videos" / f"tour-{index + 1}.webm"
                shutil.move(str(raw), target)
                print(f"  webm {target.relative_to(ROOT)} ({target.stat().st_size / 1024 / 1024:.1f} MiB)")
            shutil.rmtree(video_dir, ignore_errors=True)
        if problems:
            print("\nproblems:")
            for item in problems:
                print("  -", item[:300])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8770")
    parser.add_argument("--user", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--only", default="")
    parser.add_argument("--video", action="store_true", help="also record a webm screen recording of the whole run")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
