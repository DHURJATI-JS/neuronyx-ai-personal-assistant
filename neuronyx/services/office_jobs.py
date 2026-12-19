"""Office suite orchestration: background jobs, AI action kinds and the helpers the routers use.

Job kinds   office.generate | office.modify | office.analyze
Action kinds doc.create | sheet.create | slides.create (preview staged in DATA/.tmp until accepted)
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from ..core.jobs import JobContext, JobFatal, handler
from ..core.paging import DEFAULT_PAGE, fetch_page
from ..core.paths import get_paths, tmp_box, workspace
from ..core.text import first_line, safe_filename, truncate_chars
from ..core.versions import VersionError, save_document
from ..db import session_scope
from ..llm.base import AllProvidersFailed
from ..models import FileVersion, WorkspaceFile
from ..redisx import get_json, key, set_json
from . import actions as actions_service
from . import imagegen
from .office import OpError, analysis, appearance, excel, generate, ppt, word
from .workspace import WorkspaceError, file_json, get_record, read_file, validator_for

log = logging.getLogger("neuronyx.office")

APP_FOR_KIND = {"docx": "word", "xlsx": "excel", "csv": "excel", "pptx": "slides"}
EXT_FOR_KIND = {"docx": ".docx", "xlsx": ".xlsx", "pptx": ".pptx", "csv": ".csv"}
AI_FOLDER = "ai-created"


def link_for(record: WorkspaceFile) -> str:
    app = APP_FOR_KIND.get(record.kind)
    return f"/office/{app}/{record.id}" if app else f"/files?path={record.rel_path.rsplit('/', 1)[0] if '/' in record.rel_path else ''}"


def filename_for(title: str, kind: str) -> str:
    ext = EXT_FOR_KIND[kind]
    base = safe_filename(truncate_chars(title or "Untitled", 70, marker=""), default="Untitled")
    if base.lower().endswith(ext):
        return base
    if "." in base:
        base = base.replace(".", " ").strip() or "Untitled"
    return base + ext


def ensure_extension(name: str, kind: str) -> str:
    cleaned = safe_filename(name or "", default="")
    if not cleaned:
        raise ValueError("file name is empty")
    ext = EXT_FOR_KIND[kind]
    return cleaned if cleaned.lower().endswith(ext) else filename_for(cleaned, kind)


# ------------------------------------------------------------------ preview
async def preview_for(record: WorkspaceFile, data: bytes) -> dict[str, Any]:
    name = record.rel_path.rsplit("/", 1)[-1]
    def with_design(reader):
        def run() -> dict[str, Any]:
            out = reader(data)
            out["appearance"] = appearance.read(record.kind, data).public()
            return out
        return run

    if record.kind == "docx":
        return await asyncio.to_thread(with_design(word.describe))
    if record.kind in ("xlsx", "csv"):
        return await asyncio.to_thread(excel.preview, data, name)
    if record.kind == "pptx":
        return await asyncio.to_thread(with_design(ppt.read_outline))
    raise WorkspaceError(f"{record.kind} files are not office documents", 415)


async def versions_for(file_id: int, limit: int = DEFAULT_PAGE, cursor: str | None = None) -> dict[str, Any]:
    """Newest first. Never the content: that is the whole document, once per version."""
    columns = select(FileVersion.version_no, FileVersion.size, FileVersion.author, FileVersion.note, FileVersion.created_at, FileVersion.sha256)
    async with session_scope() as db:
        page = await fetch_page(db, columns.where(FileVersion.file_id == file_id), [FileVersion.version_no.desc()], limit=limit, cursor=cursor)
    versions = [{"version": r[0], "size": r[1], "author": r[2], "note": r[3], "created_at": r[4].isoformat(), "sha256": r[5]} for r in page.items]
    return {"versions": versions, "next_cursor": page.next_cursor}


# ----------------------------------------------------------------- building
async def build_generated(kind: str, request: str, *, slides: int | None = None, topic: str = "", doc_type: str = "document",
                          ctx: JobContext | None = None) -> tuple[str, bytes, dict[str, Any]]:
    """Ask the LLM for content and build the file. Returns (title, bytes, preview payload)."""
    async def progress(pct: int, note: str) -> None:
        if ctx is not None:
            await ctx.progress(pct, note)

    await progress(10, "asking the model")
    if kind == "docx":
        title, markdown = await generate.generate_markdown(request, doc_type=doc_type, topic=topic)
        await progress(70, "building .docx")
        data = await asyncio.to_thread(word.markdown_to_docx, markdown)
        data, design = await auto_design(kind, request, title, data, progress)
        return title, data, {"markdown": markdown, "design": design}
    if kind == "xlsx":
        title, sheets = await generate.generate_sheets(request)
        await progress(70, "building .xlsx")
        data = await asyncio.to_thread(excel.build_workbook, sheets, title)
        return title, data, {"sheets": [{"name": s["name"], "columns": s["columns"], "rows": s["rows"][:60]} for s in sheets]}
    if kind == "pptx":
        outline = await generate.generate_outline(request, slides or 6)
        await progress(70, "designing slides")
        data = await asyncio.to_thread(ppt.build_presentation, outline)
        data, design = await auto_design(kind, request, outline["title"], data, progress)
        return outline["title"], data, {"slides": outline["slides"], "subtitle": outline["subtitle"], "design": design}
    raise JobFatal(f"cannot generate {kind}")


async def auto_design(kind: str, request: str, title: str, data: bytes, progress) -> tuple[bytes, dict[str, Any] | None]:
    """Let the model pick a theme (and, when FLUX is available and it helps, a painted background)."""
    if kind not in appearance.KINDS or (kind == "docx" and not generate.wants_design(request)):
        return data, None
    flux, _why = await imagegen.available()
    await progress(75, "choosing a design")
    try:
        choice = await generate.choose_design(kind, request, title, flux=flux)
    except (generate.GenerationError, AllProvidersFailed, ValueError) as exc:
        log.info("design choice skipped: %s", exc)
        return data, None
    changes: dict[str, Any] = {"theme": choice["theme"]}
    if choice["background"]:
        changes["background"] = choice["background"]
    picture = None
    if choice["prompt"] and flux:
        await progress(80, "painting the background with FLUX")
        try:
            picture = await imagegen.generate_image(choice["prompt"], "slide" if kind == "pptx" else "page")
            changes["prompt"] = choice["prompt"]
        except imagegen.ImageUnavailable as exc:
            log.warning("FLUX background skipped: %s", exc)
    if picture is None and changes == {"theme": appearance.DEFAULT_THEME[kind]}:
        return data, None
    new_data, look = await asyncio.to_thread(appearance.restyle, kind, data, changes, picture)
    return new_data, look.public()


async def create_document(kind: str, data: bytes, filename: str, *, folder: str = AI_FOLDER, author: str = "ai", note: str = "") -> WorkspaceFile:
    sandbox = workspace()
    rel = sandbox.unique_rel(f"{folder}/{filename}" if folder else filename)
    return await save_document(rel, data, author=author, origin="ai" if author == "ai" else "user", note=note[:300],
                               validate=validator_for(kind))


def _engine_apply(kind: str, data: bytes, name: str, ops: Any) -> tuple[bytes, list[str]]:
    if kind == "docx":
        return word.apply_ops(data, ops)
    if kind in ("xlsx", "csv"):
        return excel.apply_ops(data, name, ops)
    if kind == "pptx":
        return ppt.apply_ops(data, ops)
    raise OpError(f"{kind} files cannot be edited")


DESIGN_OPS = {"set_theme", "set_background", "set_accent", "generate_background", "remove_background_image"}


def _split_design(kind: str, ops: Any) -> tuple[list[dict[str, Any]], Any]:
    if not isinstance(ops, list):
        return [], ops
    design = [op for op in ops if isinstance(op, dict) and op.get("op") in DESIGN_OPS]
    rest = [op for op in ops if not (isinstance(op, dict) and op.get("op") in DESIGN_OPS)]
    if design and kind not in appearance.KINDS:
        raise OpError(f"{kind} files have no design (themes and backgrounds are for Word and PowerPoint)")
    return design, rest


def design_plan(design: list[dict[str, Any]]) -> tuple[dict[str, Any], str | None, bool, list[str]]:
    """Validate design ops as a whole -> (appearance changes, FLUX prompt, remove picture?, change log)."""
    changes: dict[str, Any] = {}
    prompt: str | None = None
    remove = False
    problems: list[str] = []
    notes: list[str] = []
    for number, op in enumerate(design, start=1):
        kind = op["op"]
        label = f"design op {number} ({kind})"
        if kind == "set_theme":
            theme = op.get("theme")
            if theme not in appearance.THEMES:
                problems.append(f"{label}: unknown theme {theme!r} (have: {', '.join(appearance.THEMES)})")
                continue
            changes["theme"] = theme
            notes.append(f"design: theme {theme}")
        elif kind in ("set_background", "set_accent"):
            key = "background" if kind == "set_background" else "accent"
            value = op.get("color")
            if value in (None, ""):
                changes[key] = ""
                notes.append(f"design: {key} colour reset to the theme's")
                continue
            try:
                changes[key] = "#" + appearance.parse_hex(value)
            except OpError as exc:
                problems.append(f"{label}: {exc}")
                continue
            notes.append(f"design: {key} {changes[key]}")
        elif kind == "generate_background":
            text = " ".join(str(op.get("prompt") or "").split())
            if not 3 <= len(text) <= 400:
                problems.append(f"{label}: prompt must be 3-400 characters")
            elif prompt is not None:
                problems.append(f"{label}: only one generate_background per batch")
            else:
                prompt = text
                notes.append(f"design: FLUX background \u201c{text[:70]}\u201d")
        elif kind == "remove_background_image":
            remove = True
            notes.append("design: background picture removed")
    if prompt and remove:
        problems.append("generate_background and remove_background_image contradict each other")
    if problems:
        raise OpError(problems)
    return changes, prompt, remove, notes


async def apply_ops(record: WorkspaceFile, ops: Any, *, author: str, note: str, allow_generate: bool = False,
                    progress=None) -> tuple[WorkspaceFile, list[str]]:
    """All-or-nothing: validate + apply on a copy, then one atomic versioned save (fails if the file changed).

    Design ops (theme / colours / FLUX background) ride along in the same batch for Word and PowerPoint; a
    FLUX picture is painted *before* anything is applied, so a failure leaves the document untouched."""
    base_version = record.current_version
    data = await read_file(record)
    name = record.rel_path.rsplit("/", 1)[-1]
    design, engine_ops = _split_design(record.kind, ops)
    changes_wanted, prompt, remove, design_notes = design_plan(design)
    picture = None
    if prompt:
        if not allow_generate:
            raise OpError("generate_background runs as a background job - use the FLUX picker in the design dialog")
        ok, why = await imagegen.available()
        if not ok:
            raise OpError(why)
        if progress is not None:
            await progress(70, "painting the background with FLUX")
        try:
            picture = await imagegen.generate_image(prompt, "slide" if record.kind == "pptx" else "page")
        except imagegen.ImageUnavailable as exc:
            raise OpError(f"the background picture could not be painted: {exc}") from exc
        changes_wanted["prompt"] = prompt
    if engine_ops or not design:
        new_data, changes = await asyncio.to_thread(_engine_apply, record.kind, data, name, engine_ops)
    else:
        new_data, changes = data, []
    if design:
        new_data, _look = await asyncio.to_thread(appearance.restyle, record.kind, new_data, changes_wanted, picture, remove_picture=remove)
        changes = changes + design_notes
    elif record.kind in appearance.KINDS:
        new_data = await asyncio.to_thread(appearance.reapply, record.kind, new_data)  # new slides / paragraphs match
    saved = await save_document(record.rel_path, new_data, author=author, note=note[:300], validate=validator_for(record.kind),
                                scan_status=record.scan_status, scan_detail=record.scan_detail, expect_version=base_version)
    return saved, changes


async def save_markdown(record: WorkspaceFile, markdown: str) -> WorkspaceFile:
    if record.kind != "docx":
        raise WorkspaceError("only Word documents can be saved from Markdown", 415)
    previous = await read_file(record)
    data = await asyncio.to_thread(word.markdown_to_docx, markdown, "")
    data = await asyncio.to_thread(appearance.reapply, "docx", data, previous)  # the rebuild keeps the design
    return await save_document(record.rel_path, data, author="user", note="edited in the Markdown editor",
                               validate=word.validate_docx, scan_status=record.scan_status, scan_detail=record.scan_detail,
                               expect_version=record.current_version)


async def set_appearance(record: WorkspaceFile, changes: dict[str, Any], *, image_token: str | None = None,
                         image_file_id: int | None = None, remove_image: bool = False,
                         expect_version: int | None = None) -> tuple[WorkspaceFile, dict[str, Any]]:
    """Design dialog: theme, colours, picture strength, and a FLUX candidate or an attached picture."""
    if record.kind not in appearance.KINDS:
        raise WorkspaceError("only Word and PowerPoint documents have a design", 415)
    base_version = record.current_version
    if expect_version is not None and expect_version != base_version:
        raise VersionError("the document changed since you opened it - reload first")
    data = await read_file(record)
    picture = None
    notes = [f"theme {changes['theme']}"] if changes.get("theme") else []
    if changes.get("background") not in (None, ""):
        notes.append(f"background {changes['background']}")
    if image_token:
        try:
            picture = await asyncio.to_thread(imagegen.load_candidate, image_token)
        except ValueError as exc:
            raise WorkspaceError("bad picture reference", 400) from exc
        except FileNotFoundError as exc:
            raise WorkspaceError(str(exc), 410) from exc
        notes.append("FLUX background")
    elif image_file_id is not None:
        source = await get_record(image_file_id)
        if source.kind != "image":
            raise WorkspaceError("that file is not a picture (png, jpeg, webp, gif or bmp)", 415)
        if (source.size or 0) > 25 * 1024 * 1024:
            raise WorkspaceError("that picture is larger than 25 MB", 413)
        picture = await read_file(source)
        changes = {**changes, "prompt": ""}
        notes.append(f"picture {source.rel_path.rsplit('/', 1)[-1]}")
    elif remove_image:
        notes.append("background picture removed")
    try:
        new_data, look = await asyncio.to_thread(appearance.restyle, record.kind, data, changes, picture, remove_picture=remove_image)
    except OpError:
        raise
    except Exception as exc:  # Pillow could not decode the picture, or a broken package
        raise WorkspaceError(f"could not apply the design: {exc}", 422) from exc
    saved = await save_document(record.rel_path, new_data, author="user", note=("design: " + ", ".join(notes or ["updated"]))[:300],
                                validate=validator_for(record.kind), scan_status=record.scan_status, scan_detail=record.scan_detail,
                                expect_version=base_version)
    return saved, look.public()


async def create_blank(kind: str, filename: str, folder: str = "") -> WorkspaceFile:
    name = ensure_extension(filename, kind)
    title = name.rsplit(".", 1)[0]
    if kind == "docx":
        data = await asyncio.to_thread(word.blank_docx, title)
    elif kind == "xlsx":
        data = await asyncio.to_thread(excel.blank_workbook, title)
    elif kind == "pptx":
        data = await asyncio.to_thread(ppt.blank_presentation, title)
    else:
        raise WorkspaceError("unsupported kind", 415)
    return await create_document(kind, data, name, folder=folder, author="user", note="created blank")


# --------------------------------------------------------------------- jobs
@handler("office.generate")
async def generate_job(ctx: JobContext) -> dict[str, Any]:
    payload = ctx.payload
    kind = payload.get("kind", "docx")
    request = str(payload.get("request") or "").strip()
    if kind not in ("docx", "xlsx", "pptx") or not request:
        raise JobFatal("need a kind (docx|xlsx|pptx) and a request")
    try:
        title, data, _preview = await build_generated(kind, request, slides=payload.get("slides"), ctx=ctx)
    except generate.GenerationError as exc:
        raise JobFatal(f"the model could not produce a usable file: {exc}") from exc
    except AllProvidersFailed as exc:
        raise JobFatal(f"no model is reachable right now: {exc}") from exc
    filename = ensure_extension(payload["filename"], kind) if payload.get("filename") else filename_for(title, kind)
    await ctx.progress(90, "saving + version 1")
    record = await create_document(kind, data, filename, folder=payload.get("folder") or AI_FOLDER, note=f"generated: {first_line(request, 120)}")
    return {"file_id": record.id, "rel_path": record.rel_path, "title": title, "kind": kind, "version": record.current_version, "link": link_for(record)}


@handler("office.modify")
async def modify_job(ctx: JobContext) -> dict[str, Any]:
    instruction = str(ctx.payload.get("instruction") or "").strip()
    if not instruction:
        raise JobFatal("empty instruction")
    try:
        record = await get_record(int(ctx.payload["file_id"]), ai=True)
    except WorkspaceError as exc:
        raise JobFatal(str(exc)) from exc
    data = await read_file(record)
    name = record.rel_path.rsplit("/", 1)[-1]
    await ctx.progress(10, "reading the document")
    hint = ""
    if record.kind in appearance.KINDS:
        flux, _why = await imagegen.available()
        hint = generate.design_hint(flux)
    try:
        if record.kind == "docx":
            blocks = await asyncio.to_thread(word.read_blocks, data)
            summary, ops = await generate.document_ops(blocks, instruction, hint=hint)
        elif record.kind in ("xlsx", "csv"):
            snapshot = await asyncio.to_thread(excel.preview, data, name, 25)
            summary, ops = await generate.sheet_ops(snapshot, instruction)
        elif record.kind == "pptx":
            outline = await asyncio.to_thread(ppt.read_outline, data)
            summary, ops = await generate.slide_ops(outline, instruction, hint=hint)
        else:
            raise JobFatal(f"{record.kind} files cannot be edited by the AI")
    except (generate.GenerationError, ValueError) as exc:
        raise JobFatal(f"the model did not return usable edits (nothing changed): {exc}") from exc
    except AllProvidersFailed as exc:
        raise JobFatal(f"no model is reachable right now (nothing changed): {exc}") from exc
    if not ops:
        raise JobFatal("the model proposed no changes (nothing changed)")
    await ctx.progress(60, f"validating {len(ops)} edit(s)")
    try:
        saved, changes = await apply_ops(record, ops, author="ai", note=f"AI: {first_line(instruction, 200)}",
                                         allow_generate=True, progress=ctx.progress)
    except OpError as exc:
        raise JobFatal(f"the AI's edit batch was rejected as a whole - nothing changed: {exc}") from exc
    except VersionError as exc:
        raise JobFatal(str(exc)) from exc
    return {"file_id": saved.id, "version": saved.current_version, "summary": summary, "changes": changes, "ops": ops, "link": link_for(saved)}


def _fallback_narrative(result: dict[str, Any]) -> str:
    lines = [f"- **{item['title']}** — {item['text']}" for item in result["insights"][:6]]
    if not lines:
        lines = [f"- {result['rows']} rows × {result['columns']} columns; no strong patterns stood out."]
    return "\n".join(lines) + "\n\n_The language model is offline, so these are the computed findings only._"


@handler("office.analyze")
async def analyze_job(ctx: JobContext) -> dict[str, Any]:
    try:
        record = await get_record(int(ctx.payload["file_id"]), ai=True)
    except WorkspaceError as exc:
        raise JobFatal(str(exc)) from exc
    if record.kind not in ("xlsx", "csv"):
        raise JobFatal("only spreadsheets (.xlsx / .csv) can be analysed")
    sheet = ctx.payload.get("sheet")
    cache = key("analysis", record.sha256, sheet or "-")
    cached = await get_json(cache)
    if cached is not None:
        return {"analysis": cached, "link": link_for(record), "cached": True}
    data = await read_file(record)
    await ctx.progress(15, "profiling columns with pandas")
    try:
        result = await asyncio.to_thread(analysis.analyze_bytes, data, record.rel_path.rsplit("/", 1)[-1], sheet)
    except Exception as exc:  # pandas/openpyxl parse errors
        raise JobFatal(f"could not read the spreadsheet: {exc}") from exc
    await ctx.progress(60, "writing the briefing")
    try:
        narrative, provider = await generate.insights_narrative(analysis.narrative_input(result))
        result["narrative"], result["narrative_provider"] = narrative, provider
    except AllProvidersFailed:
        result["narrative"], result["narrative_provider"] = _fallback_narrative(result), None
    result["analyzed_at"] = datetime.now(UTC).isoformat()
    await set_json(cache, result, ttl=3600)
    return {"analysis": result, "link": link_for(record), "cached": False}


# ------------------------------------------------------------------ actions
def _stage_rel(action_id: str, filename: str) -> str:
    return f"actions/{action_id}/{filename}"


async def _prepare(draft: actions_service.ActionDraft, kind: str) -> dict[str, Any]:
    params = draft.params
    request = str(params.get("request") or draft.request_text or params.get("topic") or "").strip()
    try:
        title, data, preview = await build_generated(kind, request, slides=params.get("slides"), topic=str(params.get("topic") or ""),
                                                     doc_type=str(params.get("doc_type") or "document"), ctx=draft.ctx)
    except generate.GenerationError as exc:
        raise actions_service.ActionError(f"the model could not produce a usable file: {exc}") from exc
    filename = filename_for(title, kind)
    staged = _stage_rel(draft.id, filename)
    await asyncio.to_thread(tmp_box().write_bytes_atomic, staged, data)
    return {"title": title, "filename": filename, "tmp": staged, "request": truncate_chars(request, 500), **preview}


async def _commit(draft: actions_service.ActionDraft, kind: str) -> dict[str, Any]:
    staged = str(draft.preview.get("tmp") or "")
    if not staged.startswith(f"actions/{draft.id}/"):
        raise actions_service.ActionError("staged file reference is invalid")
    try:
        data = await asyncio.to_thread(tmp_box().read_bytes, staged)
    except FileNotFoundError as exc:
        raise actions_service.ActionError("the prepared file expired - ask again") from exc
    try:
        filename = ensure_extension(str(draft.preview.get("filename") or ""), kind)
    except ValueError:
        filename = filename_for(str(draft.preview.get("title") or "Untitled"), kind)
    record = await create_document(kind, data, filename, note=f"accepted AI proposal: {first_line(str(draft.preview.get('request', '')), 160)}")
    await _discard(draft)
    return {"file_id": record.id, "rel_path": record.rel_path, "link": link_for(record), "version": record.current_version}


async def _discard(draft: actions_service.ActionDraft) -> None:
    folder = get_paths().tmp / "actions" / draft.id
    if folder.exists():
        await asyncio.to_thread(shutil.rmtree, folder, True)


def _spec(kind: str, action_kind: str, label: str, icon: str, app: str) -> actions_service.ActionSpec:
    async def prepare(draft):
        return await _prepare(draft, kind)

    async def commit(draft):
        return await _commit(draft, kind)

    return actions_service.ActionSpec(action_kind, label, icon, app, prepare, commit, _discard, editable=["filename"])


actions_service.register(_spec("docx", "doc.create", "Word", "document", "word"))
actions_service.register(_spec("xlsx", "sheet.create", "Excel", "table", "excel"))
actions_service.register(_spec("pptx", "slides.create", "PowerPoint", "presentation", "slides"))
