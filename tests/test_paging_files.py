"""Paging of files, recycle bin, quarantine, media, office documents + versions and characters: complete, in order, cheap."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, insert, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from neuronyx.core.audio import synth_tone
from neuronyx.core.paging import encode_cursor
from neuronyx.models import Character, FileVersion, MediaItem, RecycleItem, ScanReport, WorkspaceFile
from tests.helpers import queries

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
LONG = "a long story " * 300  # 3,900 characters


def at(i: int) -> datetime:
    return NOW - timedelta(minutes=i // 3)  # three rows share every timestamp


@pytest.fixture
async def maker(app_url):
    engine = create_async_engine(os.environ["NYX_DATABASE_URL"])
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(scope="module", autouse=True)
async def leave_nothing_behind(app_url):
    yield
    engine = create_async_engine(os.environ["NYX_DATABASE_URL"])
    async with engine.begin() as conn:
        for model in (MediaItem, RecycleItem, ScanReport):
            await conn.execute(delete(model))
        await conn.execute(delete(WorkspaceFile).where(WorkspaceFile.rel_path.startswith("docs/")))
    await engine.dispose()


async def seed(maker, model, rows: list[dict], *, wipe: bool = True) -> list[int]:
    async with maker() as db:
        if wipe:
            await db.execute(delete(model))
        ids = list((await db.execute(insert(model).returning(model.id, sort_by_parameter_order=True), rows)).scalars())
        await db.commit()
    return ids


async def walk(client, url: str, key: str, limit: int, /, **params) -> list[dict]:
    items, cursor, pages = [], None, 0
    while True:
        resp = await client.get(url, params={**params, "limit": limit, **({"cursor": cursor} if cursor else {})})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert 0 < len(data[key]) <= limit or not pages
        items += data[key]
        pages += 1
        cursor = data["next_cursor"]
        if cursor is None:
            return items
        assert pages < 200, "the cursor does not advance"


# ------------------------------------------------------------------- folders
@pytest.fixture(scope="module")
def big_folder(data_dir):
    name = f"big-{uuid.uuid4().hex[:8]}"
    root = data_dir / "workspace" / name
    for sub in ("Zeta", "alpha", "beta.d"):
        (root / sub).mkdir(parents=True)
    for i in range(230):
        (root / f"{'File' if i % 2 else 'file'}-{i:03}.txt").write_text(f"text {i}")
    (root / ".hidden").write_text("never listed")
    return name


async def test_a_folder_with_more_than_200_files(client, maker, big_folder):
    await seed(maker, WorkspaceFile, [
        {"rel_path": f"{big_folder}/{'File' if i % 2 else 'file'}-{i:03}.txt", "kind": "text", "scan_status": "clean", "scan_detail": LONG, "current_version": 0}
        for i in (3, 99, 100, 215)], wipe=False)
    for limit in (200, 64, 7):
        items = await walk(client, "/api/files", "items", limit, path=big_folder)
        assert [i["name"] for i in items[:3]] == ["alpha", "beta.d", "Zeta"] and all(i["is_dir"] for i in items[:3])
        assert [i["name"].lower() for i in items[3:]] == [f"file-{i:03}.txt" for i in range(230)], "every file once, in order"
    by_name = {i["name"]: i for i in items}
    assert by_name["File-215.txt"]["id"] and by_name["File-215.txt"]["ai_access"] is True, "a later page knows its files too"
    assert len(by_name["File-215.txt"]["scan_detail"]) == 300
    assert by_name["file-214.txt"]["scan_status"] == "unregistered" and by_name["file-214.txt"]["size"] == len("text 214")
    first = (await client.get("/api/files", params={"path": big_folder})).json()
    assert len(first["items"]) == 50 and first["path"] == big_folder and first["breadcrumbs"][-1]["name"] == big_folder


async def test_folder_pages_cost_the_same_and_survive_changes(client, big_folder, data_dir):
    root = data_dir / "workspace" / big_folder
    small = await client.get("/api/files", params={"path": big_folder, "limit": 5})
    page = small.json()
    large = await client.get("/api/files", params={"path": big_folder, "limit": 200})
    deep = await client.get("/api/files", params={"path": big_folder, "limit": 5, "cursor": page["next_cursor"]})
    assert queries(small) == queries(large) == queries(deep) <= 3
    assert [i["name"] for i in deep.json()["items"]][0] == "file-002.txt"
    last = page["items"][-1]["name"]
    (root / last).unlink()  # the row the cursor points at disappears, a new one lands on the page already read
    (root / "aaa.txt").write_text("new")
    try:
        again = (await client.get("/api/files", params={"path": big_folder, "limit": 5, "cursor": page["next_cursor"]})).json()
        assert again["items"] == deep.json()["items"], "nothing skipped, nothing repeated"
    finally:
        (root / "aaa.txt").unlink()
        (root / last).write_text("text 1")


async def test_a_cursor_can_hold_the_longest_file_name(client, big_folder):
    name = "file-228" + "字" * 245
    cursor = encode_cursor([True, name, name], "files")
    assert len(cursor) > 1200
    resp = await client.get("/api/files", params={"path": big_folder, "cursor": cursor})
    assert resp.status_code == 200 and [i["name"].lower() for i in resp.json()["items"]] == ["file-229.txt"]


# --------------------------------------------------------------- recycle bin
async def test_bin_pages_totals_and_emptying_in_batches(client, maker, db, data_dir):
    bin_dir = data_dir / ".recycle"
    rows, files, media = [], [], []
    for i in range(450):
        stored = f"{uuid.uuid4().hex[:12]}__item-{i}"
        row = {"original_path": f"docs/item-{i}.txt", "stored_name": stored, "size": 10, "kind": "workspace", "meta": {}, "deleted_at": at(i)}
        if i % 90 == 0:  # a folder with two registered files
            (bin_dir / stored).mkdir()
            (bin_dir / stored / "inner.txt").write_text("x")
            row["meta"] = {"folder": True}
            files += [{"rel_path": f"~trash/{stored}/inner-{n}.txt", "trashed": True} for n in range(2)]
        elif i % 90 == 1:
            media.append({"kind": "audio", "title": f"old song {i}", "file_name": stored, "mime": "audio/wav", "trashed": True})
            row["kind"] = "media"
        elif i % 3 == 0:
            (bin_dir / stored).write_text("x")
        rows.append(row)
    await seed(maker, WorkspaceFile, files, wipe=False)
    media_ids = await seed(maker, MediaItem, media)
    for row, media_id in zip([r for r in rows if r["kind"] == "media"], media_ids):
        row["meta"] = {"media_id": media_id}
    kept = (await seed(maker, WorkspaceFile, [{"rel_path": f"keep-{uuid.uuid4().hex}.txt", "trashed": False}], wipe=False))[0]
    gone = (await seed(maker, WorkspaceFile, [{"rel_path": f"~trash/{rows[2]['stored_name']}", "trashed": True}], wipe=False))[0]
    rows[2]["meta"], rows[4]["meta"] = {"file_id": gone}, {"file_id": kept}  # restored meanwhile: its record stays
    ids = await seed(maker, RecycleItem, rows)

    items = await walk(client, "/api/recycle", "items", 200)
    expected = sorted(range(450), key=lambda i: (at(i), ids[i]), reverse=True)
    assert [i["id"] for i in items] == [ids[i] for i in expected] == [i["id"] for i in await walk(client, "/api/recycle", "items", 37)]
    assert sum(i["folder"] for i in items) == 5
    small, large = await client.get("/api/recycle?limit=1"), await client.get("/api/recycle?limit=200")
    assert queries(small) == queries(large) <= 3
    assert small.json()["total"] == 450 and small.json()["total_size"] == 4500, "the count is right whatever the page holds"
    assert "total" not in (await client.get("/api/recycle", params={"cursor": small.json()["next_cursor"]})).json()

    assert (await client.post("/api/recycle/empty", json={"confirm": "delete"})).status_code == 400
    assert (await client.get("/api/recycle?limit=1")).json()["total"] == 450, "nothing happens without the typed word"
    emptied = await client.post("/api/recycle/empty", json={"confirm": "DELETE"})
    assert emptied.json() == {"removed": 450}
    assert queries(emptied) < 30, "batches, not a handful of queries per item"
    after = (await client.get("/api/recycle")).json()
    assert after["items"] == [] and after["next_cursor"] is None and after["total"] == 0 and after["total_size"] == 0
    assert not any((bin_dir / row["stored_name"]).exists() for row in rows)
    assert await db.fetchval("SELECT count(*) FROM workspace_files WHERE trashed") == 0
    assert await db.fetchval("SELECT count(*) FROM media_items WHERE trashed") == 0
    assert await db.fetchval("SELECT count(*) FROM workspace_files WHERE id = $1", kept) == 1


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to delete an open file")
async def test_a_file_in_use_stays_in_the_bin(client, maker, data_dir):
    names = [f"{uuid.uuid4().hex[:12]}__busy-{i}" for i in range(3)]
    ids = await seed(maker, RecycleItem, [{"original_path": n, "stored_name": n, "size": 1} for n in names])
    for name in names:
        (data_dir / ".recycle" / name).write_text("x")
    with (data_dir / ".recycle" / names[1]).open("rb"):
        assert (await client.post("/api/recycle/empty", json={"confirm": "DELETE"})).json() == {"removed": 2}
        assert [i["id"] for i in (await client.get("/api/recycle")).json()["items"]] == [ids[1]]
        assert (await client.post(f"/api/recycle/{ids[1]}/purge", json={"confirm": "DELETE"})).status_code == 409
    assert (await client.post(f"/api/recycle/{ids[1]}/purge", json={"confirm": "DELETE"})).status_code == 200
    assert (await client.post(f"/api/recycle/{ids[1]}/purge", json={"confirm": "DELETE"})).status_code == 404


# ---------------------------------------------------------------- quarantine
async def test_quarantine_pages_and_files_gone_from_disk(client, maker, data_dir):
    rows = [{"target": f"quarantine/{uuid.uuid4().hex[:12]}__bad-{i}.docx", "engine": "heuristics", "verdict": "suspicious", "scanned_at": at(i),
             "detail": f'{{"name": "bad-{i}.docx", "findings": ["macro"], "intended": "bad-{i}.docx", "releasable": true, "size": 5}}'} for i in range(120)]
    others = [{"target": f"upload:fine-{i}.txt", "engine": "clamav", "verdict": "clean", "scanned_at": at(i)} for i in range(40)]
    for row in rows[1:]:
        (data_dir / ".quarantine" / row["target"].removeprefix("quarantine/")).write_text("bytes")
    ids = await seed(maker, ScanReport, rows + others)
    items = await walk(client, "/api/files/quarantine", "items", 50)
    expected = sorted(range(120), key=lambda i: (at(i), ids[i]), reverse=True)
    assert [i["id"] for i in items] == [ids[i] for i in expected]
    small, large = await client.get("/api/files/quarantine?limit=1"), await client.get("/api/files/quarantine?limit=200")
    assert small.json()["total"] == 120 and queries(small) == queries(large) <= 3
    missing = next(i for i in items if i["missing"])
    assert missing["id"] == ids[0] and missing["releasable"] is False and sum(i["missing"] for i in items) == 1
    assert (await client.post(f"/api/files/quarantine/{ids[0]}/release", json={"confirm": "RELEASE"})).status_code == 404
    assert (await client.post(f"/api/files/quarantine/{ids[0]}/delete", json={"confirm": "DELETE"})).status_code == 200
    assert (await client.get("/api/files/quarantine?limit=1")).json()["total"] == 119


async def test_a_report_with_thousands_of_findings_stays_readable(client):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for i in range(400):
            archive.writestr(f"{'folder ' * 8}{i}.exe", "x")
    resp = await client.post("/api/files/upload", files={"files": ("tools.zip", buf.getvalue(), "application/zip")})
    assert resp.json()["results"][0]["status"] == "quarantined"
    item = next(i for i in (await client.get("/api/files/quarantine")).json()["items"] if i["name"] == "tools.zip")
    assert item["releasable"] is True and item["findings"][-1] == "... and 340 more"


# --------------------------------------------------------------------- media
async def test_media_filters_and_search_across_pages(client, maker):
    ids = await seed(maker, MediaItem, [
        {"kind": "video" if i % 10 == 0 else "audio", "title": f"Song {i:03}", "file_name": f"{i}.mp3", "mime": "audio/mpeg", "created_at": at(i),
         "category": "Rock" if i % 2 else "jazz", "moods": ["calm"] if i % 4 == 0 else ["party"], "description": ("needle " if i % 5 == 0 else "") + LONG,
         "trashed": i % 13 == 0} for i in range(260)])
    live = sorted((i for i in range(260) if i % 13), key=lambda i: (at(i), ids[i]), reverse=True)
    cases = [
        ({}, lambda i: True), ({"kind": "audio"}, lambda i: i % 10), ({"category": "ROCK"}, lambda i: i % 2),
        ({"mood": "calm"}, lambda i: i % 4 == 0), ({"q": "needle"}, lambda i: i % 5 == 0),
        ({"kind": "audio", "category": "jazz", "mood": "calm", "q": "song"}, lambda i: i % 10 and i % 2 == 0 and i % 4 == 0),
    ]
    for params, wanted in cases:
        items = await walk(client, "/api/media", "items", 20, **params)
        assert [i["id"] for i in items] == [ids[i] for i in live if wanted(i)], params
    assert len(items[0]["description"]) == 300, "two lines on a card, not the whole text"
    assert (await client.get(f"/api/media/{items[0]['id']}")).json()["description"].endswith(LONG)
    small, large = await client.get("/api/media?limit=1"), await client.get("/api/media?limit=200")
    assert queries(small) == queries(large) <= 2


async def test_facets_are_bounded(client, maker):
    await seed(maker, MediaItem, [{"kind": "audio", "title": f"t{i}", "file_name": f"{i}.mp3", "mime": "audio/mpeg",
                                   "category": "big" if i < 5 else f"cat {i:03}", "moods": ["common", f"mood {i:03}"]} for i in range(180)])
    facets = (await client.get("/api/media/facets?kind=audio")).json()
    assert len(facets["categories"]) == 100 and facets["categories"][0] == {"name": "big", "count": 5}
    assert len(facets["moods"]) == 60 and facets["moods"][0] == {"name": "common", "count": 180}
    assert [c["name"] for c in facets["categories"][1:4]] == ["cat 005", "cat 006", "cat 007"], "ties have a fixed order"


# -------------------------------------------------------------------- office
async def test_recent_documents_page(client, maker):
    kinds = ["docx", "xlsx", "csv", "pptx", "image", "text"]
    ids = await seed(maker, WorkspaceFile, [
        {"rel_path": f"docs/{uuid.uuid4().hex}-{i}", "kind": kinds[i % 6], "updated_at": at(i), "trashed": i % 11 == 0, "scan_status": "clean", "scan_detail": LONG}
        for i in range(400)])
    live = sorted((i for i in range(400) if i % 11), key=lambda i: (at(i), ids[i]), reverse=True)
    for kind, wanted in (("all", {"docx", "xlsx", "csv", "pptx"}), ("xlsx", {"xlsx", "csv"}), ("docx", {"docx"}), ("image", {"image"})):
        files = await walk(client, "/api/office/recent", "files", 23, kind=kind)
        assert [f["id"] for f in files] == [ids[i] for i in live if kinds[i % 6] in wanted], kind
    small, large = await client.get("/api/office/recent?limit=1"), await client.get("/api/office/recent?limit=200")
    assert queries(small) == queries(large) <= 2 and len(large.json()["files"][0]["scan_detail"]) == 300


async def test_document_versions_page(client, maker):
    file_id = (await client.post("/api/office/new", json={"kind": "docx", "filename": "many versions"})).json()["file"]["id"]
    async with maker() as db:
        await db.execute(insert(FileVersion), [{"file_id": file_id, "version_no": n, "content": b"x" * 5000, "sha256": "0" * 64, "size": 5000, "note": f"edit {n}"}
                                               for n in range(2, 131)])
        await db.execute(update(WorkspaceFile).where(WorkspaceFile.id == file_id).values(current_version=130))
        await db.commit()
    path = f"/api/office/files/{file_id}/versions"
    assert [v["version"] for v in await walk(client, path, "versions", 50)] == list(range(130, 0, -1))
    opened = (await client.get(f"/api/office/files/{file_id}")).json()
    assert [v["version"] for v in opened["versions"]] == list(range(130, 80, -1)), "opening a document brings the newest ones"
    rest = (await client.get(path, params={"cursor": opened["versions_next_cursor"]})).json()
    assert rest["versions"][0]["version"] == 80
    assert queries(await client.get(f"{path}?limit=1")) == queries(await client.get(f"{path}?limit=200")) <= 3


# ---------------------------------------------------------------- characters
async def test_characters_page_and_the_active_one_is_always_known(client, maker):
    builtin = (await client.get("/api/characters")).json()["active_id"]
    ids = await seed(maker, Character, [{"name": f"Person {i}", "persona": LONG, "greeting": "hi", "created_at": at(i)} for i in range(120)], wipe=False)
    try:
        assert (await client.post(f"/api/characters/{ids[0]}/activate")).status_code == 200  # the newest: on the last page
        people = await walk(client, "/api/characters", "characters", 25)
        assert people[0]["is_builtin"] and [p["id"] for p in people if p["id"] in set(ids)] == [ids[i] for i in sorted(range(120), key=lambda i: (at(i), ids[i]))]
        first = await client.get("/api/characters?limit=5")
        assert first.json()["active_id"] == ids[0] and ids[0] not in [c["id"] for c in first.json()["characters"]]
        assert queries(first) == queries(await client.get("/api/characters?limit=200")) <= 4
        assert len(people[-1]["persona"]) == 400, "the list shortens it ..."
        assert (await client.get(f"/api/characters/{ids[0]}")).json()["persona"] == LONG, "... the editor gets all of it"
        assert (await client.get("/api/characters/999999999")).status_code == 404
        status = (await client.get("/api/speech/status")).json()
        assert status["characters"] == len(people) and status["active_character_id"] == ids[0]
    finally:
        async with maker() as db:
            await db.execute(delete(Character).where(Character.id.in_(ids)))
            await db.commit()
    try:
        assert (await client.get("/api/characters")).json()["active_id"] == builtin, "the chosen one is gone: back to the built-in"
    finally:
        assert (await client.post(f"/api/characters/{builtin}/activate")).status_code == 200


# ------------------------------------------------------------- bad requests
@pytest.mark.parametrize("path", ["/api/files", "/api/recycle", "/api/files/quarantine", "/api/media", "/api/office/recent", "/api/characters"])
async def test_broken_cursors_and_limits(client, maker, path, data_dir):
    (data_dir / "workspace" / "something.txt").write_text("x")
    for params, status in (({"cursor": "garbage"}, 400), ({"cursor": encode_cursor(["x"], "other")}, 400), ({"limit": 0}, 422), ({"limit": 201}, 422),
                           ({"cursor": "A" * 5000}, 422), ({"limit": 200}, 200)):
        assert (await client.get(path, params=params)).status_code == status, (path, params)


# ---------------------------------------------------------------- a browser
IGNORED = ("img.icons8.com", "favicon")


@pytest.fixture(scope="module")
async def browser():
    api = pytest.importorskip("playwright.async_api")
    pw = await api.async_playwright().start()
    try:
        chromium = await pw.chromium.launch()
    except Exception as exc:  # browsers not installed
        await pw.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    yield chromium
    await chromium.close()
    await pw.stop()


@pytest.fixture
async def page(browser, client, app_url):
    context = await browser.new_context(viewport={"width": 1440, "height": 900}, base_url=app_url)
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    tab = await context.new_page()
    problems: list[str] = []
    tab.on("console", lambda msg: problems.append(f"console: {msg.text}") if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    tab.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    tab.problems = problems
    yield tab
    await context.close()
    assert not problems, problems


async def wheel_to_the_end(tab, over: str, rows: str, count: int) -> None:
    """Scroll like a person until the list holds ``count`` rows."""
    from playwright.async_api import expect

    await tab.locator(over).first.hover()
    for _ in range(60):
        if await tab.locator(rows).count() >= count:
            break
        await tab.mouse.wheel(0, 3000)
        await tab.wait_for_timeout(120)
    await expect(tab.locator(rows)).to_have_count(count)


@pytest.mark.e2e
async def test_scrolling_the_files_page_reaches_every_file(page, client, data_dir):
    from playwright.async_api import expect

    name = f"scroll-{uuid.uuid4().hex[:6]}"
    root = data_dir / "workspace" / name
    root.mkdir()
    for i in range(230):
        (root / f"doc-{i:03}.txt").write_text(f"text {i}")
    row = lambda i: page.locator(f"#file-rows tr[data-path='{name}/doc-{i:03}.txt']")  # noqa: E731
    rows = page.locator("#file-rows tr[data-path]")
    await page.goto(f"/files?path={name}")
    await expect(rows).to_have_count(100)
    await expect(row(150)).to_have_count(0)

    # the keyboard walks off the end of the page into the next one
    await row(99).focus()
    await page.keyboard.press("ArrowDown")
    await expect(row(100)).to_be_focused()
    await wheel_to_the_end(page, "#file-rows", "#file-rows tr[data-path]", 230)
    await expect(page.locator("[data-panel='workspace'] .nyx-pager")).to_be_hidden()

    # menu and shortcuts work on a row of the last page, and a change leaves you where you were
    await row(225).scroll_into_view_if_needed()
    await page.wait_for_timeout(400)  # a menu closes when the page scrolls
    await row(225).click(button="right")
    await expect(page.locator(".nyx-menu").get_by_role("menuitem", name="copy path")).to_be_visible()
    await page.keyboard.press("Escape")
    await row(222).focus()
    await page.keyboard.press("F2")
    await page.locator(".nyx-modal input").fill("doc-222-renamed.txt")
    await page.keyboard.press("Enter")
    await expect(page.locator(f"tr[data-path='{name}/doc-222-renamed.txt']")).to_be_in_viewport()
    await expect(rows).to_have_count(230)
    await row(220).focus()
    await page.keyboard.press("Delete")
    await expect(row(220)).to_have_count(0)
    await expect(rows).to_have_count(229)
    await expect(row(221)).to_be_in_viewport()
    await page.keyboard.press("ArrowDown")
    await expect(row(221)).to_be_focused()

    # the bin: its count is the whole bin, not the page
    total = (await client.get("/api/recycle?limit=1")).json()["total"]
    await expect(page.locator("#bin-count")).to_have_text(f"({total})")
    await page.click("[data-tab='recycle']")
    await expect(page.locator("#bin-total")).to_contain_text(f"{total} item(s)")

    # a folder that no longer exists falls back to the workspace root
    assert not page.problems, page.problems
    await page.goto(f"/files?path={name}/nowhere")
    await expect(page.locator("#crumbs button")).to_have_count(1)
    await expect(page.locator(f"#file-rows tr[data-path='{name}']")).to_have_count(1)
    page.problems.clear()  # the browser logs that 404


@pytest.mark.e2e
async def test_the_player_goes_on_past_the_loaded_page(page, maker, data_dir):
    from playwright.async_api import expect

    (data_dir / "media" / "tone.wav").write_bytes(synth_tone(2.0, 330))
    await seed(maker, MediaItem, [{"kind": "audio", "title": f"track {i:03}", "file_name": "tone.wav", "mime": "audio/wav", "created_at": NOW - timedelta(minutes=i),
                                   "category": "loop", "moods": ["calm"], "description": LONG, "scan_status": "clean", "size": 10} for i in range(120)])
    await page.goto("/media")
    cards = page.locator("#media-grid article")
    await expect(cards).to_have_count(50)
    await expect(page.locator("#media-count")).to_have_text("50+ track(s)")

    # the list shows a shortened description, the editor the whole one (saving must not cut it)
    await cards.nth(3).get_by_role("button", name="edit details").click()
    assert await page.locator(".nyx-modal input[name=description]").input_value() == LONG
    await page.keyboard.press("Escape")

    title = page.locator(".nyx-player .font-bold")
    await page.get_by_role("button", name="play track 049").click()
    await expect(title).to_have_text("track 049")
    await page.wait_for_timeout(400)
    await page.evaluate("document.activeElement.blur()")
    await page.keyboard.press("n")
    await expect(title).to_have_text("track 050")
    assert await cards.count() <= 100, "the last tracks were never on screen"

    # also after leaving the page, the queue grows until the whole list was played
    await page.locator("#nyx-sidebar a[data-nav='/files']").click()
    await page.wait_for_url("**/files")
    following = page.locator(".nyx-player").get_by_role("button", name="Next")
    for i in range(51, 120):
        await following.click()
        await expect(title).to_have_text(f"track {i:03}")
    await following.click()
    await expect(page.locator(".nyx-toast", has_text="end of queue")).to_be_visible()


@pytest.mark.e2e
async def test_office_characters_and_pickers_reach_everything(page, client, maker):
    from playwright.async_api import expect

    file_id = (await client.post("/api/office/new", json={"kind": "docx", "filename": "open me"})).json()["file"]["id"]
    async with maker() as db:
        await db.execute(delete(WorkspaceFile).where(WorkspaceFile.id != file_id))
        await db.execute(insert(FileVersion), [{"file_id": file_id, "version_no": n, "content": b"x", "sha256": "0" * 64, "size": 1} for n in range(2, 61)])
        await db.execute(update(WorkspaceFile).where(WorkspaceFile.id == file_id).values(current_version=60))
        await db.commit()
    await seed(maker, WorkspaceFile, [{"rel_path": f"docs/report-{i:03}.docx", "kind": "docx", "updated_at": at(i)} for i in range(120)], wipe=False)
    await page.goto(f"/office/word/{file_id}")
    files = page.locator("#file-list li")
    await expect(files).to_have_count(50)
    versions = page.locator("#versions li")
    await expect(versions).to_have_count(50)
    await page.get_by_role("button", name="older versions").click()
    await expect(versions).to_have_count(60)
    await wheel_to_the_end(page, "#file-list", "#file-list li", 121)

    await seed(maker, WorkspaceFile, [{"rel_path": f"docs/photo-{i:03}.png", "kind": "image", "updated_at": at(i)} for i in range(70)], wipe=False)
    await page.locator("#doc-design").click()
    await page.get_by_role("button", name="attach image").click()
    await page.get_by_role("tab", name="attach image").click()
    await wheel_to_the_end(page, ".nyx-pick-grid [title^='docs/photo-']", ".nyx-pick-grid [title^='docs/photo-']", 70)
    await page.locator(".nyx-pick-grid [title^='docs/photo-']").last.click()
    await page.get_by_role("button", name="use this picture").click()
    await expect(page.locator(".nyx-modal")).to_contain_text("attached: photo-")
    page.problems.clear()  # these pictures are rows without a file: their previews are 404s

    await page.goto("/office")
    await expect(page.locator("#recent li")).to_have_count(20)
    await page.locator("#recent + .nyx-pager button").click()
    await expect(page.locator("#recent li")).to_have_count(40)

    ids = await seed(maker, Character, [{"name": f"Person {i:03}", "persona": LONG, "created_at": NOW + timedelta(days=400, minutes=i)} for i in range(230)], wipe=False)
    try:
        await page.goto("/characters")
        await expect(page.locator("#char-grid article")).to_have_count(50)
        await page.get_by_role("button", name="more characters").click()
        await expect(page.locator("#char-grid article")).to_have_count(100)
        await page.get_by_role("button", name="edit Person 003").click()
        await expect(page.locator("#char-form-title")).to_contain_text("Editing Person 003")
        assert await page.locator("#char-form textarea[name=persona]").input_value() == LONG, "saving must not cut the persona"
        await page.goto(f"/live?character={ids[229]}")
        await expect(page.locator("#live-character option")).to_have_count(
            (await client.get("/api/speech/status")).json()["characters"])
        assert await page.locator("#live-character").input_value() == str(ids[229])
    finally:
        async with maker() as db:
            await db.execute(delete(Character).where(Character.id.in_(ids)))
            await db.commit()
