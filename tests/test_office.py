"""Office suite: generation jobs, AI actions, all-or-nothing edits, versions in PostgreSQL, pandas analysis."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from neuronyx.services.office import OpError, excel, ppt, word
from tests.helpers import follow_job, queries, wait_until

ROOT = Path(__file__).resolve().parent.parent



# ----------------------------------------------------------------- helpers
async def generate(client, kind: str, request: str, **extra) -> dict:
    resp = await client.post("/api/office/generate", json={"kind": kind, "request": request, **extra})
    assert resp.status_code == 200, resp.text
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "succeeded", out.error
    return out.result


async def office_file(client, file_id: int) -> dict:
    resp = await client.get(f"/api/office/files/{file_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def file_bytes(client, file_id: int) -> bytes:
    resp = await client.get(f"/api/office/files/{file_id}/download")
    assert resp.status_code == 200
    return resp.content


async def version_count(db, file_id: int) -> int:
    return await db.fetchval("SELECT count(*) FROM file_versions WHERE file_id = $1", file_id)


async def upload(client, name: str, data: bytes, folder: str = "") -> dict:
    resp = await client.post(f"/api/files/upload?folder={folder}", files={"files": (name, data, "application/octet-stream")})
    return resp.json()["results"][0]


# ------------------------------------------------------- generation (jobs)
async def test_generate_docx_job_creates_version_1(client, db):
    result = await generate(client, "docx", "write a document about urban beekeeping basics")
    assert result["link"] == f"/office/word/{result['file_id']}"
    assert result["rel_path"].startswith("ai-created/") and result["rel_path"].endswith(".docx")
    data = await office_file(client, result["file_id"])
    assert data["file"]["versions"] == 1 and data["file"]["origin"] == "ai"
    assert "Key points" in data["preview"]["markdown"]
    assert any(b["type"] == "table" for b in data["preview"]["blocks"])
    assert await version_count(db, result["file_id"]) == 1
    stored = await db.fetchval("SELECT content FROM file_versions WHERE file_id = $1 AND version_no = 1", result["file_id"])
    assert stored == await file_bytes(client, result["file_id"]), "the version row holds the exact file bytes"


async def test_generate_xlsx_and_pptx(client):
    sheet = await generate(client, "xlsx", "monthly budget planned vs actual")
    preview = (await office_file(client, sheet["file_id"]))["preview"]
    assert preview["sheets"][0]["name"] == "Budget"
    assert preview["sheets"][0]["rows"][0] == ["Category", "Planned", "Actual"]
    deck = await generate(client, "pptx", "pitch for a tool library", slides=4)
    outline = (await office_file(client, deck["file_id"]))["preview"]
    assert len(outline["slides"]) == 5, "title slide + 4 content slides"
    assert outline["slides"][0]["kind"] == "title"
    assert outline["slides"][1]["notes"] == "notes 1"
    assert outline["width_in"] == 13.33


async def test_generate_survives_llm_outage(client, mock, redis):
    for name in ("gemma", "anthropic", "openai", "gemini"):
        await mock.set(name, "down")
    resp = await client.post("/api/office/generate", json={"kind": "docx", "request": "anything at all"})
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "failed" and "reachable" in out.error["error"]
    async for name in redis.scan_iter(match="nyx:cb*"):
        await redis.delete(name)


# ------------------------------------------------------------------ actions
async def _action(client, text: str) -> dict:
    created = (await client.post("/api/actions/propose", json={"text": text})).json()["actions"]
    assert created, f"no action detected for {text!r}"
    action = created[0]

    async def proposed():
        current = (await client.get(f"/api/actions/{action['id']}")).json()
        return current if current["status"] in ("proposed", "failed") else None

    return await wait_until(proposed, timeout=40)


async def test_doc_create_action_accept(client, data_dir):
    action = await _action(client, "create a word document about urban beekeeping")
    assert action["status"] == "proposed" and action["kind"] == "doc.create"
    preview = action["preview"]
    assert preview["filename"].endswith(".docx") and "Key points" in preview["markdown"]
    staged = data_dir / ".tmp" / preview["tmp"]
    assert staged.is_file(), "the built file is staged in DATA/.tmp until accepted"
    accepted = (await client.post(f"/api/actions/{action['id']}/accept", json={"edits": {"filename": "Bees.docx"}})).json()
    assert accepted["status"] == "accepted"
    result = accepted["result"]
    assert result["rel_path"].endswith("Bees.docx")
    assert not staged.parent.exists(), "staging folder is cleaned up after accept"
    assert (await office_file(client, result["file_id"]))["file"]["versions"] == 1


async def test_sheet_and_slides_actions_decline_discard(client, data_dir):
    sheet = await _action(client, "build a budget spreadsheet for december")
    assert sheet["kind"] == "sheet.create" and sheet["preview"]["sheets"][0]["columns"] == ["Category", "Planned", "Actual"]
    staged = data_dir / ".tmp" / sheet["preview"]["tmp"]
    assert staged.is_file()
    assert (await client.post(f"/api/actions/{sheet['id']}/decline")).json()["status"] == "declined"
    assert not staged.exists(), "declining deletes the staged file"
    deck = await _action(client, "make a 3 slide presentation about composting")
    assert deck["kind"] == "slides.create" and len(deck["preview"]["slides"]) == 3
    accepted = (await client.post(f"/api/actions/{deck['id']}/accept", json={})).json()
    assert accepted["result"]["link"].startswith("/office/slides/")


# ----------------------------------------------------- edits: all-or-nothing
async def test_ai_modify_docx_creates_version_2(client, db):
    created = await generate(client, "docx", "write a short memo about the office move")
    file_id = created["file_id"]
    resp = await client.post(f"/api/office/files/{file_id}/modify", json={"instruction": "add a conclusion and rewrite the intro"})
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "succeeded", out.error
    assert out.result["version"] == 2 and out.result["changes"]
    data = await office_file(client, file_id)
    assert "Added by the mock AI." in data["preview"]["markdown"]
    assert "Rewritten by the **mock** AI." in data["preview"]["markdown"]
    assert [v["author"] for v in data["versions"]] == ["ai", "ai"]
    assert await version_count(db, file_id) == 2


@pytest.mark.parametrize("kind", ["docx", "xlsx", "pptx"])
async def test_broken_ai_edit_changes_nothing(client, db, kind):
    created = await generate(client, kind, "something to edit later")
    file_id = created["file_id"]
    before = hashlib.sha256(await file_bytes(client, file_id)).hexdigest()
    resp = await client.post(f"/api/office/files/{file_id}/modify", json={"instruction": "please BREAK it"})
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "failed"
    assert "nothing changed" in out.error["error"]
    assert hashlib.sha256(await file_bytes(client, file_id)).hexdigest() == before
    assert await version_count(db, file_id) == 1


async def test_ai_modify_sheet_and_slides(client):
    sheet = await generate(client, "xlsx", "budget")
    out = await follow_job(client, (await client.post(f"/api/office/files/{sheet['file_id']}/modify", json={"instruction": "add delta"})).json()["job_id"])
    assert out.status == "succeeded", out.error
    rows = (await office_file(client, sheet["file_id"]))["preview"]["sheets"][0]["rows"]
    assert rows[0][-1] == "Delta"
    groceries = next(r for r in rows if r[0] == "Groceries")
    assert math.isclose(groceries[-1], 52.5)
    assert [r[0] for r in rows[1:]] == sorted(r[0] for r in rows[1:]), "sorted by Category after the add"
    deck = await generate(client, "pptx", "deck", slides=3)
    out = await follow_job(client, (await client.post(f"/api/office/files/{deck['file_id']}/modify", json={"instruction": "retitle"})).json()["job_id"])
    assert out.status == "succeeded", out.error
    titles = [s["title"] for s in (await office_file(client, deck["file_id"]))["preview"]["slides"]]
    assert titles[1] == "Retitled by mock" and titles[2] == "Mock inserted slide" and len(titles) == 5


async def test_user_ops_batch_is_all_or_nothing(client, db):
    created = await generate(client, "docx", "batch test document")
    file_id = created["file_id"]
    before = await file_bytes(client, file_id)
    resp = await client.post(f"/api/office/files/{file_id}/ops", json={"ops": [
        {"op": "append", "markdown": "this part is valid"},
        {"op": "replace_text", "find": "no such text anywhere", "replace": "x"},
        {"op": "delete", "index": 4242},
    ]})
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert len(detail["problems"]) == 2, detail
    assert await file_bytes(client, file_id) == before
    assert await version_count(db, file_id) == 1
    resp = await client.post(f"/api/office/files/{file_id}/ops", json={"ops": [
        {"op": "append", "markdown": "## Appendix\nvalid batch"},
        {"op": "replace_text", "find": "first point", "replace": "1st point"},
    ], "expect_version": 1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["version"] == 2
    markdown = (await office_file(client, file_id))["preview"]["markdown"]
    assert "1st point" in markdown and "## Appendix" in markdown


async def test_stale_version_is_rejected(client):
    created = await generate(client, "docx", "conflict test")
    file_id = created["file_id"]
    ok = await client.post(f"/api/office/files/{file_id}/ops", json={"ops": [{"op": "append", "markdown": "edit one"}], "expect_version": 1})
    assert ok.status_code == 200
    stale = await client.post(f"/api/office/files/{file_id}/ops", json={"ops": [{"op": "append", "markdown": "edit two"}], "expect_version": 1})
    assert stale.status_code == 409
    stale_md = await client.post(f"/api/office/files/{file_id}/markdown", json={"markdown": "# x", "expect_version": 1})
    assert stale_md.status_code == 409


async def test_restore_and_download_versions(client, db):
    created = await generate(client, "docx", "restore test")
    file_id = created["file_id"]
    v1 = await file_bytes(client, file_id)
    assert (await client.post(f"/api/office/files/{file_id}/markdown", json={"markdown": "# Rewritten\n\nnew body"})).status_code == 200
    assert (await office_file(client, file_id))["preview"]["markdown"].startswith("# Rewritten")
    restored = await client.post(f"/api/office/files/{file_id}/versions/1/restore")
    assert restored.status_code == 200 and restored.json()["version"] == 3
    assert await file_bytes(client, file_id) == v1
    old = await client.get(f"/api/office/files/{file_id}/versions/2/download")
    assert old.status_code == 200 and "attachment" in old.headers["content-disposition"] and "(v2)" in old.headers["content-disposition"]
    authors = await db.fetch("SELECT author FROM file_versions WHERE file_id = $1 ORDER BY version_no", file_id)
    assert [r["author"] for r in authors] == ["ai", "user", "restore"]
    assert (await client.post(f"/api/office/files/{file_id}/versions/99/restore")).status_code == 409


async def test_save_document_failure_paths_leave_file_intact(data_dir):
    rel = "probe/failure-probe.docx"
    proc = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-m", "tests._office_probe", rel], cwd=str(ROOT), capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["v1"] == 1
    assert out["fail_raised"] and out["intact_after_commit_failure"]
    assert out["invalid_raised"] and out["intact_after_invalid"]
    assert out["conflict_raised"] and out["intact_after_conflict"]
    assert out["versions"] == 1, "no version row survives a failed save"
    assert out["temp_leftovers"] == []


async def test_ai_cannot_open_unclean_files(client, db):
    created = await generate(client, "docx", "gate test")
    await db.execute("UPDATE workspace_files SET scan_status = 'suspicious' WHERE id = $1", created["file_id"])
    resp = await client.post(f"/api/office/files/{created['file_id']}/modify", json={"instruction": "anything"})
    assert resp.status_code == 403
    assert (await client.post(f"/api/office/files/{created['file_id']}/analyze", json={})).status_code == 403
    await db.execute("UPDATE workspace_files SET scan_status = 'clean' WHERE id = $1", created["file_id"])


# ----------------------------------------------------------------- analysis
def _synthetic_csv() -> bytes:
    lines = ["date,region,ad_spend,revenue,returns"]
    start = date(2025, 1, 1)
    regions = ["EU", "EU", "US", "APAC"]
    for i in range(200):
        spend = 20 + (i * 37 % 80)
        revenue = spend * 4.0 + i * 0.6 + ((i * 13) % 7)
        lines.append(f"{(start + timedelta(days=i * 2)).isoformat()},{regions[i % 4]},{spend},{revenue:.2f},{2 if i % 41 else 90}")
    return "\n".join(lines).encode()


async def test_pandas_analysis_finds_correlation_and_trend(client):
    stored = await upload(client, "ads.csv", _synthetic_csv())
    assert stored["status"] == "stored", stored
    resp = await client.post(f"/api/office/files/{stored['file_id']}/analyze", json={})
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "succeeded", out.error
    analysis = out.result["analysis"]
    kinds = {i["kind"] for i in analysis["insights"]}
    assert {"correlation", "trend", "breakdown"} <= kinds, kinds
    corr = next(i for i in analysis["insights"] if i["kind"] == "correlation")
    assert corr["chart"]["type"] == "scatter" and corr["chart"]["r"] > 0.8 and corr["chart"]["trend"]["slope"] > 0
    trend = next(i for i in analysis["insights"] if i["kind"] == "trend" and i["chart"])
    assert trend["chart"]["type"] == "line" and len(trend["chart"]["points"]) >= 4
    assert analysis["useful"] is True and analysis["rows"] == 200
    assert "Mock briefing" in analysis["narrative"]
    revenue = next(c for c in analysis["column_info"] if c["name"] == "revenue")
    assert revenue["kind"] == "number" and revenue["missing"] == 0
    again = await follow_job(client, (await client.post(f"/api/office/files/{stored['file_id']}/analyze", json={})).json()["job_id"])
    assert again.result["cached"] is True


async def test_office_recent_has_no_n_plus_one(client):
    first = await client.get("/api/office/recent?kind=all&limit=200")
    for index in range(6):
        await client.post("/api/office/new", json={"kind": "xlsx", "filename": f"bulk sheet {index}"})
    second = await client.get("/api/office/recent?kind=all&limit=200")
    assert len(second.json()["files"]) >= 6
    assert queries(second) == queries(first)


async def test_office_pages_render(client):
    created = await generate(client, "docx", "page render test")
    for path in ("/office", "/office/word", "/office/excel", "/office/slides", f"/office/word/{created['file_id']}"):
        resp = await client.get(path)
        assert resp.status_code == 200, path
        assert 'id="app-main"' in resp.text
    assert (await client.get("/office/nope")).status_code == 404


# --------------------------------------------------------- engines (unit)
def test_docx_roundtrip_and_validation_unit():
    data = word.markdown_to_docx("# T\n\n## H\nPara with [link](https://x.org) and `code`.\n\n- a\n  - b\n\n| x | y |\n|---|---|\n| 1 | 2 |")
    markdown = word.docx_to_markdown(data)
    assert markdown.startswith("# T") and "## H" in markdown and "[link](https://x.org)" in markdown and "  - b" in markdown
    with pytest.raises(OpError) as info:
        word.apply_ops(data, [{"op": "set_heading", "index": 1, "level": 9}, {"op": "set_cell", "table": 3, "row": 0, "col": 0, "text": "x"}, "nope"])
    assert len(info.value.problems) == 3
    with pytest.raises(OpError):
        word.apply_ops(data, [{"op": "delete", "index": 1}, {"op": "replace", "index": 1, "text": "x"}])
    with pytest.raises(OpError):
        word.apply_ops(data, [])


def test_xlsx_formula_and_injection_guards_unit():
    data = excel.build_workbook([{"name": "S", "columns": ["a", "=EVIL()"], "rows": [["=cmd|' /C calc'!A0", 1]]}])
    from openpyxl import load_workbook

    ws = load_workbook(io.BytesIO(data)).active
    assert ws["B1"].data_type == "s" and ws["A2"].data_type == "s", "AI text never becomes a formula"
    for formula in ('=WEBSERVICE("http://x")', "=[book.xlsx]Sheet1!A1", "=cmd|'/c calc'!A0", "=HYPERLINK(1)", "SUM(A1)"):
        with pytest.raises(OpError):
            excel.apply_ops(data, "s.xlsx", [{"op": "set_formula", "sheet": "S", "cell": "C1", "formula": formula}])
    good, _ = excel.apply_ops(data, "s.xlsx", [{"op": "set_formula", "sheet": "S", "cell": "C3", "formula": "=SUM(B2:B2)"}])
    assert load_workbook(io.BytesIO(good)).active["C3"].data_type == "f"
    csv_out = excel.write_csv_rows([["name"], ["=1+1"], ["-5"], ["@SUM(A1)"]]).decode()
    assert "'=1+1" in csv_out and "\n-5\n" in csv_out and "'@SUM(A1)" in csv_out
    with pytest.raises(OpError):
        excel.apply_ops(b"a,b\n1,2\n", "x.csv", [{"op": "add_column", "name": "c", "expr": "a + nope"}])
    with pytest.raises(OpError):
        excel.apply_ops(b"a,b\n1,2\n", "x.csv", [{"op": "add_column", "name": "c", "expr": "__import__('os')"}])


def test_expression_parser_unit():
    tree, names = excel.compile_expr("round(([Unit Price] * qty - discount) / 2, 1)")
    assert names == {"Unit Price", "qty", "discount"}
    assert excel.evaluate(tree, {"unit price": 10, "qty": 3, "discount": 1}) == 14.5
    assert excel.evaluate(excel.compile_expr("a / b")[0], {"a": 1, "b": 0}) is None
    for bad in ("a +", "(a", "a ; b", "a = 1", "lambda: 1"):
        with pytest.raises(ValueError):
            excel.compile_expr(bad)


def test_pptx_ops_unit():
    deck = ppt.build_presentation({"title": "T", "slides": [{"title": "One", "bullets": ["a"]}, {"title": "Two", "bullets": ["b"]}]})
    with pytest.raises(OpError) as info:
        ppt.apply_ops(deck, [{"op": "delete_slide", "slide": 1}, {"op": "delete_slide", "slide": 2}, {"op": "delete_slide", "slide": 3}])
    assert "at least one slide" in str(info.value)
    with pytest.raises(OpError):
        ppt.apply_ops(deck, [{"op": "set_bullets", "slide": 2, "bullets": ["x"] * 13}])
    new, _log = ppt.apply_ops(deck, [{"op": "move_slide", "slide": 3, "after": 0}])
    assert [s["title"] for s in ppt.read_outline(new)["slides"]] == ["Two", "T", "One"]
