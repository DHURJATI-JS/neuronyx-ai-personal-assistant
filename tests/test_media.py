"""Media library: rights gate, streamed upload + scanning, Range streaming, AI DJ, actions, recycle bin."""

from __future__ import annotations

import uuid

import pytest

from neuronyx.core.audio import synth_tone
from neuronyx.core.scanner import EICAR
from tests.helpers import queries, wait_until

pytestmark = pytest.mark.asyncio

FAKE_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 4000


async def upload(client, data: bytes, filename: str, **meta):
    body = {"filename": filename, "size": len(data), "title": "Test track", "category": "testcat", "moods": ["neutral"],
            "rights_confirmed": True, **meta}
    init = await client.post("/api/media/uploads", json=body)
    if init.status_code != 200:
        return init
    return await client.put(f"/api/media/uploads/{init.json()['upload_id']}", content=data,
                            headers={"content-type": "application/octet-stream"})


async def test_rights_and_details_are_required(client):
    base = {"filename": "a.wav", "size": 100, "title": "t", "category": "c", "moods": ["calm"]}
    resp = await client.post("/api/media/uploads", json=base)
    assert resp.status_code == 422 and "rights" in resp.json()["detail"]
    resp = await client.post("/api/media/uploads", json={**base, "rights_confirmed": True, "category": "", "moods": []})
    assert resp.status_code == 422 and "required" in resp.json()["detail"]


async def test_upload_wav_and_metadata(client):
    data = synth_tone(seconds=1.0, freq=330)
    resp = await upload(client, data, "my song.wav", title="Morning tone", artist="Me", moods=["Velvet", "neon", "velvet"], tags="Sunrise, Night")
    assert resp.status_code == 200, resp.text
    item = resp.json()
    assert item["kind"] == "audio" and item["mime"] == "audio/wav"
    assert item["moods"] == ["velvet", "neon"] and item["tags"] == ["sunrise", "night"]
    assert item["duration_s"] and 0.9 < item["duration_s"] < 1.1
    assert item["stream_url"] == f"/api/media/{item['id']}/stream" and item["scan_status"] == "clean"


async def test_malware_and_fakes_are_rejected(client, mock, data_dir):
    before = len((await client.get("/api/media")).json()["items"])
    resp = await upload(client, EICAR + b"\n", "free-song.mp3")
    assert resp.status_code == 422 and "malware" in resp.json()["detail"].lower()
    assert (await mock.log())["clam_scans"] >= 1, "ClamAV must be consulted"
    assert any((data_dir / ".quarantine").iterdir()), "rejected uploads are quarantined, not deleted silently"
    resp = await upload(client, b"MZ" + b"\x00" * 200, "song.mp3")
    assert resp.status_code == 422
    resp = await upload(client, b"definitely just text, not audio", "song.mp3")
    assert resp.status_code == 422
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    resp = await upload(client, png, "cover.png")
    assert resp.status_code == 415
    assert len((await client.get("/api/media")).json()["items"]) == before, "rejected files never reach the library"


async def test_size_limits_and_incomplete_uploads(client):
    from neuronyx.config import get_settings

    settings = get_settings()
    previous = settings.max_media_upload_mb
    settings.max_media_upload_mb = 1
    try:
        too_big = await client.post("/api/media/uploads", json={"filename": "big.wav", "size": 2 * 1024 * 1024, "title": "t",
                                                                "category": "c", "moods": ["calm"], "rights_confirmed": True})
        assert too_big.status_code == 413
        init = (await client.post("/api/media/uploads", json={"filename": "liar.wav", "size": 900_000, "title": "t", "category": "c",
                                                              "moods": ["calm"], "rights_confirmed": True})).json()
        resp = await client.put(f"/api/media/uploads/{init['upload_id']}", content=b"\x00" * (1024 * 1024 + 10))
        assert resp.status_code == 413
    finally:
        settings.max_media_upload_mb = previous
    init = (await client.post("/api/media/uploads", json={"filename": "short.wav", "size": 5000, "title": "t", "category": "c",
                                                          "moods": ["calm"], "rights_confirmed": True})).json()
    resp = await client.put(f"/api/media/uploads/{init['upload_id']}", content=synth_tone(0.05))
    assert resp.status_code == 400 and "incomplete" in resp.json()["detail"]
    assert (await client.put(f"/api/media/uploads/{uuid.uuid4().hex}", content=b"x")).status_code == 404


async def test_range_streaming(client):
    data = synth_tone(seconds=0.5, freq=550)
    item = (await upload(client, data, "range.wav", title="Range test")).json()
    url = item["stream_url"]
    full = await client.get(url)
    assert full.status_code == 200 and full.content == data
    assert full.headers["accept-ranges"] == "bytes" and "nosniff" in full.headers["x-content-type-options"]
    part = await client.get(url, headers={"Range": "bytes=0-99"})
    assert part.status_code == 206 and part.headers["content-range"] == f"bytes 0-99/{len(data)}"
    assert part.content == data[:100]
    tail = await client.get(url, headers={"Range": "bytes=-10"})
    assert tail.status_code == 206 and tail.content == data[-10:]
    bad = await client.get(url, headers={"Range": f"bytes={len(data) + 5}-"})
    assert bad.status_code == 416 and bad.headers["content-range"] == f"bytes */{len(data)}"
    assert (await client.post(f"/api/media/{item['id']}/played")).status_code == 200
    assert (await client.get(f"/api/media/{item['id']}")).json()["play_count"] == 1


async def test_listing_filters_facets_and_queries(client):
    before = await client.get("/api/media?kind=audio")
    for index in range(6):
        resp = await upload(client, synth_tone(0.2, 200 + index * 37), f"bulk{index}.wav", title=f"Bulk {index}", category="bulkcat",
                            moods=["bulkmood"])
        assert resp.status_code == 200
    after = await client.get("/api/media?kind=audio")
    assert queries(after) == queries(before)
    filtered = (await client.get("/api/media?kind=audio&category=BULKCAT&mood=bulkmood")).json()["items"]
    assert len(filtered) == 6
    assert len((await client.get("/api/media?q=Bulk 3")).json()["items"]) == 1
    facets = (await client.get("/api/media/facets?kind=audio")).json()
    assert {"name": "bulkcat", "count": 6} in facets["categories"]
    assert any(m["name"] == "bulkmood" and m["count"] == 6 for m in facets["moods"])


@pytest.fixture(scope="module")
async def dj_library(client):
    items = {}
    for title, category, moods, tags, freq in [
        ("Rain Lofi", "lo-fi", ["calm", "focus"], ["study", "rain"], 261),
        ("Thunder Rock", "rock", ["energetic"], ["gym"], 392),
        ("Blue Piano", "classical", ["sad"], ["piano"], 174),
    ]:
        resp = await upload(client, synth_tone(0.3, freq), f"{title}.wav", title=title, category=category, moods=moods, tags=tags)
        items[title] = resp.json()
    video = await upload(client, FAKE_MP4, "standup.mp4", title="Standup Special", category="comedy", moods=["funny"], kind="video")
    items["Standup Special"] = video.json()
    return items


async def test_dj_picks_by_mood_and_category(client, dj_library):
    calm = (await client.post("/api/media/pick", json={"text": "play something calm for studying"})).json()
    assert calm["item"]["title"] == "Rain Lofi", calm
    assert "calm" in calm["reason"] and "tags study" in calm["reason"], "'studying' must match the 'study' tag"
    rock = (await client.post("/api/media/pick", json={"text": "some energetic rock please"})).json()
    assert rock["item"]["title"] == "Thunder Rock"
    sad = (await client.post("/api/media/pick", json={"text": "I feel sad, play piano"})).json()
    assert sad["item"]["title"] == "Blue Piano"
    video = (await client.post("/api/media/pick", json={"text": "a funny movie"})).json()
    assert video["item"]["kind"] == "video" and video["item"]["title"] == "Standup Special"
    assert dj_library["Standup Special"]["kind"] == "video"


async def test_media_play_action(client, dj_library):
    created = (await client.post("/api/actions/propose", json={"text": "play some energetic rock music"})).json()["actions"]
    assert created and created[0]["kind"] == "media.play"
    action_id = created[0]["id"]

    async def ready():
        action = (await client.get(f"/api/actions/{action_id}")).json()
        return action if action["status"] == "proposed" else None

    action = await wait_until(ready, timeout=30)
    assert action["preview"]["item"]["title"] == "Thunder Rock"
    assert action["preview"]["reason"]
    before = (await client.get(f"/api/media/{action['preview']['item']['id']}")).json()["play_count"]
    accepted = (await client.post(f"/api/actions/{action_id}/accept", json={})).json()
    assert accepted["status"] == "accepted" and accepted["result"]["play"]["id"] == action["preview"]["item"]["id"]
    after = (await client.get(f"/api/media/{action['preview']['item']['id']}")).json()["play_count"]
    assert after == before + 1


async def test_edit_metadata_reembeds(client, db):
    item = (await upload(client, synth_tone(0.2, 610), "edit.wav", title="Edit me")).json()
    first = await wait_until(lambda: _vector(db, item["id"]), timeout=20)
    patched = (await client.patch(f"/api/media/{item['id']}", json={"title": "Edited sunrise anthem", "moods": ["Happy", "uplifting"]})).json()
    assert patched["title"] == "Edited sunrise anthem" and patched["moods"] == ["happy", "uplifting"]

    async def changed():
        vector = await _vector(db, item["id"])
        return vector if vector and vector != first else None

    await wait_until(changed, timeout=20)
    assert (await client.patch(f"/api/media/{item['id']}", json={"moods": []})).status_code == 422


async def _vector(db, media_id):
    return await db.fetchval("SELECT embedding::text FROM media_items WHERE id = $1", media_id)


async def test_delete_goes_to_recycle_bin_and_restores(client, db, data_dir):
    item = (await upload(client, synth_tone(0.2, 720), "bin.wav", title="Binned")).json()
    resp = (await client.delete(f"/api/media/{item['id']}")).json()
    assert resp["ok"] and resp["recycle_id"]
    assert all(i["id"] != item["id"] for i in (await client.get("/api/media")).json()["items"])
    assert (await client.get(item["stream_url"])).status_code == 404
    row = await db.fetchrow("SELECT kind, stored_name FROM recycle_bin WHERE id = $1", resp["recycle_id"])
    assert row["kind"] == "media" and (data_dir / ".recycle" / row["stored_name"]).exists()
    restored = (await client.post(f"/api/media/{item['id']}/restore")).json()
    assert restored["id"] == item["id"]
    assert (await client.get(item["stream_url"])).status_code == 200
    assert await db.fetchval("SELECT count(*) FROM recycle_bin WHERE id = $1", resp["recycle_id"]) == 0


async def test_media_page_shows_liability_warning(client):
    resp = await client.get("/media?tab=video")
    assert resp.status_code == 200
    assert "NO LIABILITY" in resp.text and "nyx-warning-red" in resp.text
    assert "own this content or have the legal right" in resp.text


@pytest.mark.e2e
async def test_mail_media_planner_pages_in_a_real_browser(client, app_url, dj_library):
    """Drive the three pages in headless Chromium: no JS errors, no CSP / Trusted Types violations."""
    playwright = pytest.importorskip("playwright.async_api")
    expect = playwright.expect
    problems: list[str] = []

    async def value_contains(page, selector: str, needle: str, timeout: float = 30.0) -> None:
        import asyncio
        import time

        deadline = time.monotonic() + timeout
        while needle not in await page.input_value(selector):
            if time.monotonic() > deadline:
                raise AssertionError(f"{selector} never contained {needle!r}")
            await asyncio.sleep(0.2)

    async with playwright.async_playwright() as pw:
        try:
            browser = await pw.chromium.launch()
        except Exception as exc:  # browsers not installed
            pytest.skip(f"chromium unavailable: {exc}")
        import os

        shots = os.environ.get("NYX_SHOTS_DIR")

        async def shot(name: str) -> None:
            if shots:
                await page.wait_for_load_state("networkidle")
                await page.screenshot(path=os.path.join(shots, f"{name}.png"), full_page=False)

        context = await browser.new_context(viewport={"width": 1440, "height": 900})
        await context.add_cookies([{"name": "nyx_sid", "value": client.cookies.get("nyx_sid"), "url": app_url}])
        await context.add_init_script(
            "document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective + ' ' + e.blockedURI))"
        )
        page = await context.new_page()
        page.on("console", lambda msg: problems.append(f"console: {msg.text}") if msg.type == "error" and "Failed to load resource" not in msg.text else None)
        page.on("pageerror", lambda exc: problems.append(f"pageerror: {exc}"))
        page.on("response", lambda resp: problems.append(f"HTTP {resp.status} {resp.url}") if resp.url.startswith(app_url) and resp.status >= 400 else None)

        await page.goto(f"{app_url}/media")
        await page.wait_for_selector("#media-grid article")
        await page.fill("#media-dj input[name=text]", "something calm for studying")
        await page.click("#media-dj button[type=submit]")
        await expect(page.locator("#media-dj-reason")).to_contain_text("Rain Lofi")
        await page.wait_for_selector(".nyx-player:not([hidden])")
        await shot("media")
        await page.click("#media-upload-toggle")
        assert await page.is_visible("#media-upload .nyx-warning-red")
        await page.locator("#media-upload").scroll_into_view_if_needed()
        await shot("media-upload")

        await page.goto(f"{app_url}/planner")
        await page.fill("form[data-form=trip] input[name=destination]", "Bergen")
        await page.fill("form[data-form=trip] input[name=days]", "2")
        await page.click("form[data-form=trip] button[type=submit]")
        await expect(page.locator("#plan-output")).to_contain_text("Day 2", timeout=30000)
        await expect(page.locator("#plan-status")).to_have_text("done", timeout=30000)
        await shot("planner")

        await page.goto(f"{app_url}/mail")
        await page.click("#mail-compose")
        await page.wait_for_selector("#mail-suggestions button")
        await page.fill("#mail-composer input[name=to]", "tom@example.com")
        await page.fill("#mail-ai-prompt", "ask Tom for the slides from Monday")
        await page.click("#mail-ai-draft")
        await value_contains(page, "#mail-composer textarea[name=body]", "slides from Monday")
        assert await page.is_visible(".nyx-player"), "the player keeps playing across page changes"
        await page.locator("#mail-send").click(trial=True, timeout=5000)  # not covered by the player bar
        await shot("mail")
        await browser.close()
    assert not problems, "\n".join(problems)
