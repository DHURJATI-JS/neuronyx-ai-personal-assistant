"""Workspace file manager: scanned uploads, quarantine, sandbox boundary, recycle bin, listings."""

from __future__ import annotations

import io
import struct
import uuid
import zipfile

import pytest

from neuronyx.core.scanner import EICAR
from neuronyx.services.office import word
from tests.helpers import queries

pytestmark = pytest.mark.asyncio


def _folder() -> str:
    return f"t-{uuid.uuid4().hex[:8]}"


async def mkdir(client, path: str) -> None:
    resp = await client.post("/api/files/mkdir", json={"path": path})
    assert resp.status_code == 200, resp.text


async def upload(client, name: str, data: bytes, folder: str = ""):
    resp = await client.post("/api/files/upload", params={"folder": folder}, files={"files": (name, data, "application/octet-stream")})
    return resp, resp.json()["results"][0]


async def listing(client, path: str = "") -> dict:
    """The whole folder: every page of it."""
    items, cursor = [], None
    while True:
        resp = await client.get("/api/files", params={"path": path, "limit": 200, **({"cursor": cursor} if cursor else {})})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        items += data["items"]
        cursor = data["next_cursor"]
        if cursor is None:
            return {**data, "items": items}


def macro_docx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<w:document/>")
        archive.writestr("word/vbaProject.bin", b"\x00attribute vb_name" * 20)
    return buf.getvalue()


def tiny_png() -> bytes:
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"\x00\xff\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


# ------------------------------------------------------------------ uploads
async def test_clean_upload_is_scanned_and_listed(client, mock):
    folder = _folder()
    await mkdir(client, folder)
    before = (await mock.log())["clam_scans"]
    resp, result = await upload(client, "notes.txt", b"hello workspace\n", folder)
    assert resp.status_code == 200 and result["status"] == "stored", result
    assert result["rel_path"] == f"{folder}/notes.txt"
    assert (await mock.log())["clam_scans"] == before + 1, "ClamAV (mock clamd) saw the upload"
    items = (await listing(client, folder))["items"]
    entry = next(i for i in items if i["name"] == "notes.txt")
    assert entry["scan_status"] == "clean" and entry["ai_access"] is True and entry["id"]
    _resp, again = await upload(client, "notes.txt", b"second copy\n", folder)
    assert again["rel_path"] == f"{folder}/notes (2).txt", "name clashes get a unique suffix"


async def test_office_upload_gets_version_1(client):
    data = word.markdown_to_docx("# Uploaded\n\nbody")
    _resp, result = await upload(client, "Report Final.docx", data)
    assert result["status"] == "stored"
    office = (await client.get(f"/api/office/files/{result['file_id']}")).json()
    assert office["file"]["versions"] == 1 and office["versions"][0]["author"] == "user"
    assert office["preview"]["markdown"].startswith("# Uploaded")


async def test_eicar_is_refused_and_never_releasable(client):
    resp, result = await upload(client, "eicar.com.txt", EICAR)
    assert resp.status_code == 422 and result["status"] == "infected"
    assert any("Eicar" in f or "EICAR" in f for f in result["findings"])
    names = [i["name"] for i in (await listing(client))["items"]]
    assert "eicar.com.txt" not in names
    item = next(i for i in (await client.get("/api/files/quarantine")).json()["items"] if i["name"] == "eicar.com.txt")
    assert item["verdict"] == "infected" and item["releasable"] is False
    assert (await client.post(f"/api/files/quarantine/{item['id']}/release", json={"confirm": "RELEASE"})).status_code == 403
    assert (await client.post(f"/api/files/quarantine/{item['id']}/delete", json={"confirm": "nope"})).status_code == 400
    assert (await client.post(f"/api/files/quarantine/{item['id']}/delete", json={"confirm": "DELETE"})).status_code == 200
    assert all(i["id"] != item["id"] for i in (await client.get("/api/files/quarantine")).json()["items"])


async def test_macro_document_quarantined_then_released(client):
    resp, result = await upload(client, "invoice.docx", macro_docx())
    assert result["status"] == "quarantined", result
    assert any("macro" in f for f in result["findings"])
    item = next(i for i in (await client.get("/api/files/quarantine")).json()["items"] if i["name"] == "invoice.docx")
    assert item["releasable"] is True
    assert (await client.post(f"/api/files/quarantine/{item['id']}/release", json={})).status_code == 400, "needs typed confirmation"
    released = await client.post(f"/api/files/quarantine/{item['id']}/release", json={"confirm": "RELEASE"})
    assert released.status_code == 200, released.text
    record = released.json()["file"]
    assert record["scan_status"] == "released" and record["name"] == "invoice.docx"
    assert any(i["name"] == "invoice.docx" for i in (await listing(client))["items"])


@pytest.mark.parametrize("name,data", [
    ("setup.exe", b"MZ" + b"\x90" * 200),
    ("photo.jpg", b"MZ" + b"\x00" * 200),
    ("tool.scr", b"plain text pretending"),
    ("budget.xlsm", b"PK\x03\x04 not really"),
    ("run.vbs", b"WScript.Echo 1"),
])
async def test_executables_and_macro_types_rejected(client, name, data):
    resp, result = await upload(client, name, data)
    assert resp.status_code == 422 and result["status"] == "rejected", result
    assert name not in [i["name"] for i in (await listing(client))["items"]]


async def test_empty_upload_rejected(client):
    resp, result = await upload(client, "empty.txt", b"")
    assert result["status"] == "rejected" and "empty" in result["message"]


# ------------------------------------------------------------ the boundary
@pytest.mark.parametrize("folder", ["..", "../..", "..\\..", "/etc", "C:/Windows", "a/../../b", "con", "x:y"])
async def test_upload_folder_traversal_rejected(client, folder):
    resp = await client.post("/api/files/upload", params={"folder": folder}, files={"files": ("x.txt", b"x", "text/plain")})
    assert resp.status_code in (400, 404), (folder, resp.text)


@pytest.mark.parametrize("path", ["../secret.txt", "..\\..\\.env", "/etc/passwd", "C:\\Windows\\win.ini", "a/../../.env", "\\\\host\\share\\x", "x.txt:stream"])
async def test_download_preview_traversal_rejected(client, path):
    for url in ("/api/files/download", "/api/files/preview"):
        resp = await client.get(url, params={"path": path})
        assert resp.status_code == 400, (url, path, resp.status_code)


async def test_mkdir_rename_move_traversal_rejected(client):
    assert (await client.post("/api/files/mkdir", json={"path": "../outside"})).status_code == 400
    assert (await client.post("/api/files/move", json={"path": "nothing.txt", "to_folder": "../.."})).status_code in (400, 404)
    folder = _folder()
    await mkdir(client, folder)
    _resp, result = await upload(client, "a.txt", b"a", folder)
    renamed = await client.post("/api/files/rename", json={"path": result["rel_path"], "new_name": "../../escape.txt"})
    assert renamed.status_code == 200 and renamed.json()["path"] == f"{folder}/escape.txt", "separators are stripped from names"
    assert (await client.post("/api/files/rename", json={"path": f"{folder}/escape.txt", "new_name": ".."})).status_code == 400
    assert (await client.post("/api/files/rename", json={"path": f"{folder}/escape.txt", "new_name": "evil.exe"})).status_code == 400


# ------------------------------------------------------- rename / move / db
async def test_rename_and_move_keep_database_in_sync(client):
    folder = _folder()
    await mkdir(client, folder)
    await mkdir(client, f"{folder}/inner")
    _resp, result = await upload(client, "Plan.docx", word.markdown_to_docx("# Plan"), folder)
    file_id = result["file_id"]
    moved = await client.post("/api/files/move", json={"path": f"{folder}/Plan.docx", "to_folder": f"{folder}/inner"})
    assert moved.status_code == 200 and moved.json()["path"] == f"{folder}/inner/Plan.docx"
    renamed = await client.post("/api/files/rename", json={"path": f"{folder}/inner", "new_name": "renamed"})
    assert renamed.status_code == 200
    office = (await client.get(f"/api/office/files/{file_id}")).json()
    assert office["file"]["rel_path"] == f"{folder}/renamed/Plan.docx", "folder rename updates child records in one UPDATE"
    clash = await client.post("/api/files/move", json={"path": f"{folder}/renamed", "to_folder": f"{folder}/renamed"})
    assert clash.status_code == 400, "a folder cannot move into itself"
    await mkdir(client, f"{folder}/dup")
    assert (await client.post("/api/files/rename", json={"path": f"{folder}/dup", "new_name": "renamed"})).status_code == 409


# ------------------------------------------------------------- recycle bin
async def test_delete_restore_purge_cycle(client, db):
    folder = _folder()
    await mkdir(client, folder)
    _resp, result = await upload(client, "Keep.docx", word.markdown_to_docx("# Keep"), folder)
    file_id = result["file_id"]
    assert (await client.post(f"/api/office/files/{file_id}/markdown", json={"markdown": "# Keep v2"})).status_code == 200
    deleted = await client.post("/api/files/delete", json={"path": f"{folder}/Keep.docx"})
    assert deleted.status_code == 200
    recycle_id = deleted.json()["recycle_id"]
    assert "Keep.docx" not in [i["name"] for i in (await listing(client, folder))["items"]]
    assert (await client.get(f"/api/office/files/{file_id}")).status_code == 404, "trashed files are invisible (also to the AI)"
    bin_items = (await client.get("/api/recycle")).json()["items"]
    assert any(i["id"] == recycle_id and i["original_path"] == f"{folder}/Keep.docx" for i in bin_items)
    restored = await client.post(f"/api/recycle/{recycle_id}/restore")
    assert restored.status_code == 200 and restored.json()["restored"] == f"{folder}/Keep.docx"
    office = (await client.get(f"/api/office/files/{file_id}")).json()
    assert office["file"]["versions"] == 2, "versions survive a trip through the bin"
    deleted = await client.post("/api/files/delete", json={"path": f"{folder}/Keep.docx"})
    recycle_id = deleted.json()["recycle_id"]
    assert (await client.post(f"/api/recycle/{recycle_id}/purge", json={})).status_code == 400
    assert (await client.post(f"/api/recycle/{recycle_id}/purge", json={"confirm": "delete"})).status_code == 400
    assert (await client.post(f"/api/recycle/{recycle_id}/purge", json={"confirm": "DELETE"})).status_code == 200
    assert await db.fetchval("SELECT count(*) FROM workspace_files WHERE id = $1", file_id) == 0
    assert await db.fetchval("SELECT count(*) FROM file_versions WHERE file_id = $1", file_id) == 0
    assert (await client.post(f"/api/recycle/{recycle_id}/restore")).status_code == 404


async def test_folder_trash_and_restore_keeps_children(client):
    folder = _folder()
    await mkdir(client, folder)
    await mkdir(client, f"{folder}/sub")
    _resp, result = await upload(client, "Deep.docx", word.markdown_to_docx("# Deep"), f"{folder}/sub")
    deleted = await client.post("/api/files/delete", json={"path": folder})
    assert deleted.status_code == 200
    assert folder not in [i["name"] for i in (await listing(client))["items"]]
    assert (await client.get(f"/api/office/files/{result['file_id']}")).status_code == 404
    restored = await client.post(f"/api/recycle/{deleted.json()['recycle_id']}/restore")
    assert restored.status_code == 200
    office = (await client.get(f"/api/office/files/{result['file_id']}")).json()
    assert office["file"]["rel_path"] == f"{folder}/sub/Deep.docx"


async def test_empty_bin_requires_typed_confirmation(client):
    _resp, result = await upload(client, "trash-me.txt", b"bye")
    await client.post("/api/files/delete", json={"path": result["rel_path"]})
    assert (await client.post("/api/recycle/empty", json={"confirm": "yes"})).status_code == 400
    assert (await client.get("/api/recycle")).json()["items"], "nothing was purged without confirmation"
    emptied = await client.post("/api/recycle/empty", json={"confirm": "DELETE"})
    assert emptied.status_code == 200 and emptied.json()["removed"] >= 1
    assert (await client.get("/api/recycle")).json()["items"] == []


# ------------------------------------------------- preview / download / misc
async def test_download_and_preview_headers(client):
    _resp, text_file = await upload(client, "readme.md", b"# hello\n")
    resp = await client.get("/api/files/download", params={"path": text_file["rel_path"]})
    assert resp.status_code == 200 and resp.headers["content-disposition"].startswith("attachment")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-type"] == "application/octet-stream"
    preview = (await client.get("/api/files/preview", params={"path": text_file["rel_path"]})).json()
    assert preview["type"] == "text" and preview["text"] == "# hello\n"
    _resp, image = await upload(client, "dot.png", tiny_png())
    assert image["status"] == "stored", image
    resp = await client.get("/api/files/preview", params={"path": image["rel_path"]})
    assert resp.headers["content-type"] == "image/png" and resp.content.startswith(b"\x89PNG")
    _resp, svg = await upload(client, "logo.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><rect width='1' height='1'/></svg>")
    assert svg["status"] == "stored"
    preview = await client.get("/api/files/preview", params={"path": svg["rel_path"]})
    assert preview.headers["content-type"].startswith("application/json"), "SVG is never served inline as an image"


async def test_unregistered_file_needs_scan(client, data_dir):
    folder = _folder()
    await mkdir(client, folder)
    (data_dir / "workspace" / folder / "dropped.txt").write_text("placed on disk directly")
    entry = next(i for i in (await listing(client, folder))["items"] if i["name"] == "dropped.txt")
    assert entry["scan_status"] == "unregistered" and entry["ai_access"] is False
    scanned = await client.post("/api/files/scan", json={"path": f"{folder}/dropped.txt"})
    assert scanned.status_code == 200 and scanned.json()["verdict"] == "clean"
    entry = next(i for i in (await listing(client, folder))["items"] if i["name"] == "dropped.txt")
    assert entry["scan_status"] == "clean" and entry["ai_access"] is True


async def test_listing_has_no_n_plus_one(client):
    folder = _folder()
    await mkdir(client, folder)
    await upload(client, "one.txt", b"1", folder)
    small = await client.get("/api/files", params={"path": folder})
    for index in range(12):
        await upload(client, f"f{index}.txt", f"{index}".encode(), folder)
    big = await client.get("/api/files", params={"path": folder})
    assert len(big.json()["items"]) == 13
    assert queries(big) == queries(small)
    for path in ("/api/recycle", "/api/files/quarantine"):
        resp = await client.get(path)
        assert queries(resp) <= 2, path


async def test_files_page_renders_tabs(client):
    resp = await client.get("/files?tab=recycle")
    assert resp.status_code == 200 and 'data-panel="quarantine"' in resp.text
