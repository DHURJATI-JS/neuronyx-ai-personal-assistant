"""Office design + structure: themes, background colours, FLUX / attached background pictures (optional
image model), AI design ops, Excel row/column inserts that keep formulas right, and the images API."""

from __future__ import annotations

import io

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from pptx import Presentation

from neuronyx.services.office import OpError, appearance, excel, ppt, word
from tests.helpers import follow_job, queries
from tests.mock_universe import gradient_png

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@pytest.fixture(autouse=True)
async def _ai_budget(redis):
    """These tests start many AI office / FLUX jobs: start with, and give back, an empty rate-limit budget so
    no later suite is throttled (the limiter itself is tested elsewhere)."""
    async def reset():
        for pattern in ("nyx:rl:office-ai*", "nyx:rl:images*"):
            async for name in redis.scan_iter(match=pattern):
                await redis.delete(name)

    await reset()
    yield
    await reset()


# ----------------------------------------------------------------- helpers
async def new_file(client, kind: str, name: str) -> dict:
    resp = await client.post("/api/office/new", json={"kind": kind, "filename": name})
    assert resp.status_code == 200, resp.text
    return resp.json()["file"]


async def office_file(client, file_id: int) -> dict:
    resp = await client.get(f"/api/office/files/{file_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def file_bytes(client, file_id: int) -> bytes:
    resp = await client.get(f"/api/office/files/{file_id}/download")
    assert resp.status_code == 200
    return resp.content


async def design(client, file_id: int, **body) -> dict:
    resp = await client.post(f"/api/office/files/{file_id}/appearance", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def upload(client, name: str, data: bytes, folder: str = "") -> dict:
    resp = await client.post(f"/api/files/upload?folder={folder}", files={"files": (name, data, "application/octet-stream")})
    return resp.json()["results"][0]


async def paint(client, count: int = 2, aspect: str = "slide", prompt: str = "calm abstract waves"):
    resp = await client.post("/api/images/generate", json={"prompt": prompt, "count": count, "aspect": aspect})
    assert resp.status_code == 200, resp.text
    return await follow_job(client, resp.json()["job_id"], timeout=60)


def slide_backgrounds(data: bytes) -> list[str]:
    prs = Presentation(io.BytesIO(data))
    return [str(slide.background.fill.fore_color.rgb) for slide in prs.slides]


def bg_pictures(data: bytes) -> list[bool]:
    prs = Presentation(io.BytesIO(data))
    return [any(shape.name == appearance.BG_SHAPE for shape in slide.shapes) for slide in prs.slides]


# ------------------------------------------------------------------ units
def test_palette_for_custom_background_picks_readable_text():
    dark = appearance.Appearance("pptx", "paper", background="101820").palette()
    light = appearance.Appearance("pptx", "midnight", background="FFF7ED").palette()
    assert dark["dark"] is True and appearance.contrast(dark["body"], dark["bg"]) >= 7
    assert light["dark"] is False and appearance.contrast(light["body"], light["bg"]) >= 7
    # the accent stays visible on a background where the theme accent would vanish
    pal = appearance.Appearance("pptx", "arch-dark", background="1793D1").palette()
    assert appearance.contrast(pal["accent"], pal["bg"]) >= 2.4


def test_paper_theme_reproduces_the_default_word_colours():
    pal = appearance.Appearance.default("docx").palette()
    assert (pal["accent"], pal["code_fill"], pal["header_fill"], pal["code_ink"], pal["ink"]) == ("1793D1", "EEF2F6", "DCEEF8", "0E6A99", "1C2430")


def test_meta_round_trip_and_255_char_limit():
    look = appearance.Appearance("pptx", "ocean", "102030", "F97316", True, 0.3, "title", "x" * 400)
    text = look.to_meta()
    assert text.startswith("nyx:") and len(text) <= 250
    back = appearance.Appearance.from_meta("pptx", text)
    assert (back.theme, back.background, back.accent, back.image, back.fade, back.scope) == ("ocean", "102030", "F97316", True, 0.3, "title")
    assert appearance.Appearance.from_meta("pptx", "someone else's category").stored is False
    assert appearance.Appearance.from_meta("docx", "nyx:{broken").theme == "paper"


def test_change_validates_everything_at_once():
    look = appearance.Appearance.default("pptx")
    with pytest.raises(OpError) as err:
        appearance.change(look, {"theme": "neon", "background": "#12", "fade": "lots", "scope": "half"})
    assert len(err.value.problems) == 4
    changed = appearance.change(look, {"theme": "forest", "background": "#abc"})
    assert changed.theme == "forest" and changed.background == "AABBCC" and changed.stored


def test_prepared_picture_is_not_re_encoded_on_every_edit():
    once = appearance.prepare_picture(gradient_png(1024, 576, 5), "pptx")
    assert appearance.prepare_picture(once, "pptx") is once  # identical object: no generational JPEG loss


def test_pptx_theme_and_picture_follow_new_slides():
    deck = ppt.build_presentation({"title": "T", "slides": [{"title": "A", "bullets": ["x", "  y"]}]})
    themed, look = appearance.restyle("pptx", deck, {"theme": "sunset", "scope": "all"}, gradient_png(1024, 576, 9))
    assert look.image and slide_backgrounds(themed) == ["2B1320", "2B1320"]
    edited, _log = ppt.apply_ops(themed, [{"op": "add_slide", "after": 2, "title": "N", "bullets": ["z"]}])
    again = appearance.reapply("pptx", edited)
    assert slide_backgrounds(again) == ["2B1320"] * 3 and bg_pictures(again) == [True] * 3
    prs = Presentation(io.BytesIO(again))
    media = [p for p in prs.part.package.iter_parts() if str(p.partname).startswith("/ppt/media")]
    assert len(media) == 1  # one picture shared by every slide
    title = next(s for s in prs.slides[2].shapes if s.name == "nyx-title")
    assert str(title.text_frame.paragraphs[0].runs[0].font.color.rgb) == "FFF1E8"
    pic = next(s for s in prs.slides[0].shapes if s.name == appearance.BG_SHAPE)
    xml = pic._element.xml
    assert 'amt="55000"' in xml and 'noSelect="1"' in xml


def test_docx_design_survives_a_markdown_rebuild_and_keeps_the_original_picture():
    doc = word.markdown_to_docx("# Title\n\nText with `code` and a [link](https://example.com)\n\n| A | B |\n|---|---|\n| 1 | 2 |\n")
    themed, _look = appearance.restyle("docx", doc, {"theme": "midnight"}, gradient_png(768, 1088, 2))
    original, kept = appearance.picture_source("docx", themed)
    assert kept and original
    rebuilt = appearance.reapply("docx", word.markdown_to_docx("# Title\n\nNew text\n"), themed)
    look = appearance.read("docx", rebuilt)
    assert look.theme == "midnight" and look.image
    d = Document(io.BytesIO(rebuilt))
    assert str(d.styles["Normal"].font.color.rgb) == "D6DAF5"
    assert d.element.find(f"{W}background").get(f"{W}color") == "0B1026"
    assert d.settings.element.find(f"{W}displayBackgroundShape") is not None
    removed, look2 = appearance.restyle("docx", rebuilt, {}, None, remove_picture=True)
    assert not look2.image and appearance.background_picture("docx", removed) is None
    word.validate_docx(removed)


@pytest.mark.parametrize(("formula", "axis", "at", "delta", "expected"), [
    ("=SUM(B2:B9)", "row", 5, 1, "=SUM(B2:B10)"),
    ("=SUM(B2:B9)+B12", "row", 10, 2, "=SUM(B2:B9)+B14"),
    ("=SUM($B$2:$B$9)", "row", 2, 1, "=SUM($B$3:$B$10)"),
    ("=SUM(B2:B9)", "row", 5, -2, "=SUM(B2:B7)"),
    ("=B5+B6", "row", 5, -1, "=#REF!+B5"),
    ("=SUM(B5:B6)", "row", 5, -2, "=SUM(#REF!)"),
    ("=SUM(C2:E2)", "col", 4, 1, "=SUM(C2:F2)"),
    ("=SUM(A1:C1)", "col", 2, -1, "=SUM(A1:B1)"),
    ("=SUM(B:B)+Total", "row", 2, 5, "=SUM(B:B)+Total"),
])
def test_formula_references_follow_inserted_and_deleted_cells(formula, axis, at, delta, expected):
    assert excel.shift_formula(formula, home="S", target="S", axis=axis, at=at, delta=delta) == expected


def test_formula_shift_respects_sheet_names():
    assert excel.shift_formula("=Sales!B2*2", home="Other", target="Sales", axis="row", at=2, delta=3) == "=Sales!B5*2"
    assert excel.shift_formula("='My Sheet'!A1:A4", home="X", target="My Sheet", axis="row", at=3, delta=1) == "='My Sheet'!A1:A5"
    assert excel.shift_formula("=B2", home="Other", target="Sales", axis="row", at=2, delta=3) == "=B2"


# ------------------------------------------------------------- themes API
async def test_themes_endpoint(client):
    data = (await client.get("/api/office/themes")).json()
    names = [t["name"] for t in data["themes"]]
    assert {"arch-dark", "paper", "midnight", "forest", "sunset", "ocean", "rose", "mono"} <= set(names)
    assert data["defaults"] == {"pptx": "arch-dark", "docx": "paper"}


async def test_pptx_theme_and_colour_persist_through_slide_edits(client, db):
    deck = await new_file(client, "pptx", "design deck")
    out = await design(client, deck["id"], theme="midnight", expect_version=deck["versions"])
    assert out["version"] == 2 and out["appearance"]["theme"] == "midnight" and out["appearance"]["custom"]
    preview = (await office_file(client, deck["id"]))["preview"]
    assert preview["appearance"]["palette"]["bg"].upper() == "#0B1026"
    resp = await client.post(f"/api/office/files/{deck['id']}/ops", json={"ops": [{"op": "add_slide", "after": 2, "title": "Later", "bullets": ["x"]}]})
    assert resp.status_code == 200, resp.text
    data = await file_bytes(client, deck["id"])
    assert set(slide_backgrounds(data)) == {"0B1026"}
    light = await design(client, deck["id"], background="#fff7ed")
    assert light["appearance"]["dark"] is False and light["appearance"]["palette"]["ink"].upper() == "#141B24"
    notes = await db.fetch("SELECT note FROM file_versions WHERE file_id = $1 ORDER BY version_no", deck["id"])
    assert any("theme midnight" in r["note"] for r in notes)


async def test_docx_theme_survives_the_markdown_editor(client):
    doc = await new_file(client, "docx", "design doc")
    await design(client, doc["id"], theme="forest")
    resp = await client.post(f"/api/office/files/{doc['id']}/markdown", json={"markdown": "# Hello\n\nrebuilt from markdown\n"})
    assert resp.status_code == 200, resp.text
    look = (await office_file(client, doc["id"]))["preview"]["appearance"]
    assert look["theme"] == "forest"
    d = Document(io.BytesIO(await file_bytes(client, doc["id"])))
    assert d.element.find(f"{W}background").get(f"{W}color") == "0F1F17"


async def test_design_ops_are_all_or_nothing(client, db):
    deck = await new_file(client, "pptx", "atomic design")
    before = await db.fetchval("SELECT count(*) FROM file_versions WHERE file_id = $1", deck["id"])
    resp = await client.post(f"/api/office/files/{deck['id']}/ops", json={"ops": [{"op": "set_title", "slide": 1, "text": "ok"}, {"op": "set_theme", "theme": "neon"}]})
    assert resp.status_code == 422 and "neon" in resp.text
    assert await db.fetchval("SELECT count(*) FROM file_versions WHERE file_id = $1", deck["id"]) == before
    # painting needs a background job (it can take a while) - the synchronous route refuses it
    resp = await client.post(f"/api/office/files/{deck['id']}/ops", json={"ops": [{"op": "generate_background", "prompt": "waves"}]})
    assert resp.status_code == 422 and "background job" in resp.text
    sheet = await new_file(client, "xlsx", "no design here")
    resp = await client.post(f"/api/office/files/{sheet['id']}/ops", json={"ops": [{"op": "set_theme", "theme": "ocean"}]})
    assert resp.status_code == 422 and "no design" in resp.text


async def test_appearance_validation(client):
    deck = await new_file(client, "pptx", "validation deck")
    assert (await client.post(f"/api/office/files/{deck['id']}/appearance", json={"theme": "neon"})).status_code == 422
    assert (await client.post(f"/api/office/files/{deck['id']}/appearance", json={"background": "#zzzzzz"})).status_code == 422
    assert (await client.post(f"/api/office/files/{deck['id']}/appearance", json={"fade": 2})).status_code == 422
    assert (await client.post(f"/api/office/files/{deck['id']}/appearance", json={"image_token": "nope"})).status_code == 400
    missing = "ab" * 16 + ":0"
    assert (await client.post(f"/api/office/files/{deck['id']}/appearance", json={"image_token": missing})).status_code == 410
    stale = await client.post(f"/api/office/files/{deck['id']}/appearance", json={"theme": "rose", "expect_version": 99})
    assert stale.status_code == 409
    sheet = await new_file(client, "xlsx", "sheet design")
    assert (await client.post(f"/api/office/files/{sheet['id']}/appearance", json={"theme": "rose"})).status_code == 415
    assert (await client.get(f"/api/office/files/{deck['id']}/background")).status_code == 404


# ------------------------------------------------------------- FLUX + pictures
async def test_flux_candidates_stream_and_apply_as_background(client, mock):
    status = (await client.get("/api/images/status")).json()
    assert status["available"] is True and status["managed"] is False
    out = await paint(client, count=3)
    assert out.status == "succeeded", out.error
    images = [data for etype, data in out.events if etype == "image"]
    assert [i["index"] for i in images] == [0, 1, 2] and len(out.result["images"]) == 3
    picture = await client.get(images[1]["url"])
    assert picture.status_code == 200 and picture.headers["content-type"] == "image/png"
    assert picture.headers.get("x-content-type-options") == "nosniff"
    calls = (await mock.log())["images"]
    assert len(calls) == 3 and {(c["width"], c["height"]) for c in calls} == {(1024, 576)}
    assert all(c["auth"] == "Bearer mock-image" for c in calls) and len({c["seed"] for c in calls}) == 3
    assert "no text" in calls[0]["prompt"]

    deck = await new_file(client, "pptx", "flux deck")
    done = await design(client, deck["id"], image_token=images[1]["token"], prompt="calm abstract waves", theme="ocean")
    look = done["appearance"]
    assert look["image"] and look["prompt"] == "calm abstract waves" and look["image_url"].endswith(f"v={done['version']}")
    bg = await client.get(look["image_url"])
    assert bg.status_code == 200 and bg.headers["content-type"] == "image/jpeg"
    data = await file_bytes(client, deck["id"])
    assert all(bg_pictures(data))
    titled = await design(client, deck["id"], scope="title", fade=0.2)
    assert bg_pictures(await file_bytes(client, deck["id"])) == [True, False] and titled["appearance"]["fade"] == 0.2
    pic = next(s for s in Presentation(io.BytesIO(await file_bytes(client, deck["id"]))).slides[0].shapes if s.name == appearance.BG_SHAPE)
    assert 'amt="80000"' in pic._element.xml
    gone = await design(client, deck["id"], remove_image=True)
    assert not gone["appearance"]["image"] and not any(bg_pictures(await file_bytes(client, deck["id"])))


async def test_flux_partial_failure_keeps_finished_pictures(client, mock):
    await mock.set("image", "partial")
    out = await paint(client, count=4)
    assert out.status == "succeeded", out.error
    assert len(out.result["images"]) == 2 and "image_error" in out.types()


async def test_flux_garbage_answer_fails_cleanly(client, mock):
    await mock.set("image", "garbage")
    out = await paint(client, count=1)
    assert out.status == "failed" and "not an image" in str(out.error)


async def test_without_flux_generation_is_disabled_but_attaching_works(client, mock):
    await mock.set("image", "down")
    status = (await client.get("/api/images/status")).json()
    assert status["available"] is False and "NYX_SD_SERVER_EXE" in status["detail"]
    resp = await client.post("/api/images/generate", json={"prompt": "waves", "count": 1})
    assert resp.status_code == 503
    await client.post("/api/files/mkdir", json={"path": "backgrounds"})  # what the picker does (409 if it exists)
    pic = await upload(client, "my-photo.png", gradient_png(800, 600, 4), folder="backgrounds")
    assert pic["status"] == "stored"
    listed = (await client.get("/api/office/recent?kind=image")).json()["files"]
    assert any(f["id"] == pic["file_id"] for f in listed)
    doc = await new_file(client, "docx", "attached doc")
    out = await design(client, doc["id"], image_file_id=pic["file_id"])
    assert out["appearance"]["image"] and out["appearance"]["prompt"] == ""
    page = await client.get(out["appearance"]["image_url"])
    assert page.status_code == 200 and page.headers["content-type"] == "image/jpeg"
    not_a_picture = await new_file(client, "docx", "not a picture")
    resp = await client.post(f"/api/office/files/{doc['id']}/appearance", json={"image_file_id": not_a_picture["id"]})
    assert resp.status_code == 415
    both = await client.post(f"/api/office/files/{doc['id']}/appearance", json={"image_file_id": pic["file_id"], "image_token": "ab" * 16 + ":0"})
    assert both.status_code == 400


async def test_ai_edit_paints_a_background_when_flux_is_available(client, mock):
    deck = await new_file(client, "pptx", "ai design deck")
    resp = await client.post(f"/api/office/files/{deck['id']}/modify", json={"instruction": "use the ocean theme and a background picture"})
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "succeeded", out.error
    assert any("theme ocean" in c for c in out.result["changes"]) and any("FLUX background" in c for c in out.result["changes"])
    look = (await office_file(client, deck["id"]))["preview"]["appearance"]
    assert look["theme"] == "ocean" and look["image"] and look["prompt"]
    assert (await mock.log())["images"], "FLUX was not called"


async def test_ai_edit_without_flux_only_changes_the_theme(client, mock):
    await mock.set("image", "down")
    deck = await new_file(client, "pptx", "ai design no flux")
    resp = await client.post(f"/api/office/files/{deck['id']}/modify", json={"instruction": "use the forest theme and a background picture"})
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "succeeded", out.error
    look = (await office_file(client, deck["id"]))["preview"]["appearance"]
    assert look["theme"] == "forest" and not look["image"]
    assert not (await mock.log())["images"]
    system = next(r["system"] for r in await mock.requests() if r["task"] == "slides_modify")
    assert "generate_background" not in system and "remove_background_image" in system


async def test_generated_deck_gets_an_ai_design_with_a_flux_background(client, mock):
    resp = await client.post("/api/office/generate", json={"kind": "pptx", "request": "a short deck about ocean conservation with a background picture", "slides": 3})
    out = await follow_job(client, resp.json()["job_id"], timeout=90)
    assert out.status == "succeeded", out.error
    look = (await office_file(client, out.result["file_id"]))["preview"]["appearance"]
    assert look["theme"] == "ocean" and look["image"]
    assert any(c["width"] == 1024 for c in (await mock.log())["images"])


async def test_generated_doc_without_design_words_stays_plain(client, mock):
    resp = await client.post("/api/office/generate", json={"kind": "docx", "request": "write a document about urban beekeeping basics"})
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "succeeded", out.error
    look = (await office_file(client, out.result["file_id"]))["preview"]["appearance"]
    assert look["custom"] is False and look["theme"] == "paper"
    assert not any(r["task"] == "office_design" for r in await mock.requests())


async def test_design_reads_stay_cheap(client):
    deck = await new_file(client, "pptx", "query deck")
    await design(client, deck["id"], theme="mono")
    assert queries(await client.get(f"/api/office/files/{deck['id']}")) <= 6
    assert queries(await client.get("/api/office/themes")) <= 2
    assert queries(await client.get("/api/office/recent?kind=image&limit=50")) <= 3


# ------------------------------------------------------------ Excel structure
def workbook_with_total() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws.append(["Item", "Cost"])
    for name, cost in (("rent", 900), ("food", 300), ("bus", 60)):
        ws.append([name, cost])
    ws["B6"] = "=SUM(B2:B4)"
    other = wb.create_sheet("Summary")
    other["A1"] = "=Budget!B6"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


async def test_insert_rows_and_columns_keep_formulas_right(client, db):
    up = await upload(client, "budget.xlsx", workbook_with_total())
    file_id = up["file_id"]
    resp = await client.post(f"/api/office/files/{file_id}/ops", json={"ops": [
        {"op": "insert_rows", "sheet": "Budget", "before": 3, "count": 2},
        {"op": "set_cell", "sheet": "Budget", "cell": "A3", "value": "gym"},
        {"op": "set_cell", "sheet": "Budget", "cell": "B3", "value": 40},
        {"op": "insert_column", "sheet": "Budget", "before": "B", "name": "Month"},
    ]})
    assert resp.status_code == 200, resp.text
    changes = resp.json()["changes"]
    assert changes[0] == "2 row(s) inserted before row 3 in Budget" and "inserted at B" in changes[-1]
    wb = load_workbook(io.BytesIO(await file_bytes(client, file_id)))
    budget = wb["Budget"]
    assert [c.value for c in budget[1]][:3] == ["Item", "Month", "Cost"]
    assert budget["C8"].value == "=SUM(C2:C6)"  # moved down 2, right 1, and grew to include the new rows
    assert wb["Summary"]["A1"].value == "=Budget!C8"
    resp = await client.post(f"/api/office/files/{file_id}/ops", json={"ops": [{"op": "delete_rows", "sheet": "Budget", "rows": [4]}, {"op": "delete_column", "sheet": "Budget", "name": "Month"}]})
    assert resp.status_code == 200, resp.text
    wb = load_workbook(io.BytesIO(await file_bytes(client, file_id)))
    assert wb["Budget"]["B7"].value == "=SUM(B2:B5)" and wb["Summary"]["A1"].value == "=Budget!B7"
    assert await db.fetchval("SELECT count(*) FROM file_versions WHERE file_id = $1", file_id) == 3


async def test_insert_ops_are_validated_as_a_batch(client, db):
    up = await upload(client, "budget2.xlsx", workbook_with_total())
    before = await db.fetchval("SELECT count(*) FROM file_versions WHERE file_id = $1", up["file_id"])
    resp = await client.post(f"/api/office/files/{up['file_id']}/ops", json={"ops": [
        {"op": "insert_rows", "sheet": "Budget", "before": 1},
        {"op": "insert_column", "sheet": "Budget", "name": "item"},
        {"op": "insert_rows", "sheet": "Budget", "before": 2, "count": 5000},
    ]})
    assert resp.status_code == 422
    problems = resp.json()["detail"]["problems"]
    assert len(problems) == 3 and "header" in problems[0] and "already exists" in problems[1]
    assert await db.fetchval("SELECT count(*) FROM file_versions WHERE file_id = $1", up["file_id"]) == before


async def test_csv_insert_ops(client):
    up = await upload(client, "people.csv", b"name,age\nada,36\nalan,41\n")
    resp = await client.post(f"/api/office/files/{up['file_id']}/ops", json={"ops": [
        {"op": "insert_rows", "before": 3, "rows": [["grace", 85]]},
        {"op": "insert_column", "before": "A", "name": "id", "values": [1, 2, 3]},
    ]})
    assert resp.status_code == 200, resp.text
    text = (await file_bytes(client, up["file_id"])).decode()
    assert text.replace("\r\n", "\n").strip().split("\n") == ["id,name,age", "1,ada,36", "2,grace,85", "3,alan,41"]


def test_engine_insert_column_auto_names_and_appends():
    data = excel.build_workbook([{"name": "S", "columns": ["a", "b"], "rows": [[1, 2]]}], "t")
    out, log = excel.apply_ops(data, "t.xlsx", [{"op": "insert_column", "sheet": "S"}, {"op": "insert_column", "sheet": "S", "before": "C"}])
    ws = load_workbook(io.BytesIO(out))["S"]
    assert [c.value for c in ws[1]] == ["a", "b", "Column 2", "Column 1"]
    assert len(log) == 2
