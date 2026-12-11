"""Word (.docx) engine: Markdown -> docx, docx -> blocks/Markdown, and all-or-nothing edit operations.

No regular expressions: Markdown is parsed line by line and inline markup by character scanning.

Edit operations (indices always refer to the ORIGINAL block numbering returned by ``read_blocks``):
  {"op": "replace", "index": i, "text": "..."}            new inline content, keeps the paragraph style
  {"op": "replace", "index": i, "markdown": "..."}        replace the block with one or more new blocks
  {"op": "insert_after"|"insert_before", "index": i, "markdown": "..."}
  {"op": "append", "markdown": "..."}
  {"op": "delete", "index": i}
  {"op": "set_heading", "index": i, "level": 0-6}         0 = normal paragraph
  {"op": "replace_text", "find": "...", "replace": "...", "all": true, "case_sensitive": false}
  {"op": "set_cell", "table": t, "row": r, "col": c, "text": "..."}   (0-based)
  {"op": "set_title", "text": "..."}                       document title property
"""

from __future__ import annotations

import io
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from docx import Document
from docx.document import Document as DocxDocument
from docx.enum.text import WD_BREAK
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor
from docx.table import Table
from docx.text.hyperlink import Hyperlink
from docx.text.paragraph import Paragraph

from . import OpError

ACCENT = RGBColor(0x17, 0x93, 0xD1)
INK = RGBColor(0x1C, 0x24, 0x30)
MUTED = RGBColor(0x5B, 0x68, 0x78)
CODE_FONT = "Consolas"
BODY_FONT = "Calibri"
MAX_OPS = 200
MAX_MARKDOWN = 120_000


# ------------------------------------------------------------------ markdown
@dataclass(slots=True)
class MdBlock:
    kind: str  # heading | paragraph | bullet | number | code | quote | table | rule
    text: str = ""
    level: int = 0
    lang: str = ""
    rows: list[list[str]] = field(default_factory=list)


def _is_digits(value: str) -> bool:
    return bool(value) and all("0" <= ch <= "9" for ch in value)


def _list_item(line: str) -> tuple[str, int, str] | None:
    stripped = line.lstrip(" \t")
    indent = len(line) - len(stripped)
    level = min(2, indent // 2)
    if stripped[:2] in ("- ", "* ", "+ "):
        return "bullet", level, stripped[2:].strip()
    for sep in (". ", ") "):
        cut = stripped.find(sep)
        if 0 < cut <= 3 and _is_digits(stripped[:cut]):
            return "number", level, stripped[cut + 2 :].strip()
    return None


def _table_cells(line: str) -> list[str]:
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|"):
        row = row[:-1]
    return [cell.strip() for cell in row.split("|")]


def _is_separator(line: str) -> bool:
    cells = _table_cells(line)
    return bool(cells) and all(cell and all(ch in "-: " for ch in cell) for cell in cells)


def parse_markdown(source: str) -> list[MdBlock]:
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[MdBlock] = []
    paragraph: list[str] = []

    def flush() -> None:
        if paragraph:
            blocks.append(MdBlock("paragraph", "\n".join(paragraph)))
            paragraph.clear()

    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if stripped.startswith("```"):
            flush()
            lang = stripped[3:].strip().split(" ")[0]
            body: list[str] = []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith("```"):
                body.append(lines[index])
                index += 1
            blocks.append(MdBlock("code", "\n".join(body), lang=lang))
            index += 1
            continue
        if not stripped:
            flush()
            index += 1
            continue
        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            if level <= 6 and stripped[level : level + 1] == " ":
                flush()
                blocks.append(MdBlock("heading", stripped[level + 1 :].strip(), level=level))
                index += 1
                continue
        if len(stripped) >= 3 and stripped[0] in "-*_" and all(ch == stripped[0] for ch in stripped):
            flush()
            blocks.append(MdBlock("rule"))
            index += 1
            continue
        if stripped.startswith(">"):
            flush()
            quote: list[str] = []
            while index < len(lines) and lines[index].strip().startswith(">"):
                quote.append(lines[index].strip()[1:].strip())
                index += 1
            blocks.append(MdBlock("quote", "\n".join(quote)))
            continue
        if stripped.startswith("|") and index + 1 < len(lines) and _is_separator(lines[index + 1]):
            flush()
            rows = [_table_cells(line)]
            index += 2
            while index < len(lines) and lines[index].strip().startswith("|"):
                rows.append(_table_cells(lines[index]))
                index += 1
            width = max(len(row) for row in rows)
            blocks.append(MdBlock("table", rows=[row + [""] * (width - len(row)) for row in rows]))
            continue
        item = _list_item(line)
        if item is not None:
            flush()
            kind, level, text = item
            blocks.append(MdBlock(kind, text, level=level))
            index += 1
            continue
        paragraph.append(stripped)
        index += 1
    flush()
    return blocks


@dataclass(slots=True)
class Segment:
    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False
    strike: bool = False
    link: str | None = None


def _safe_url(url: str) -> str | None:
    value = url.strip()
    lower = value.lower()
    if lower.startswith(("http://", "https://", "mailto:")):
        return value
    return None


def parse_inline(text: str, bold: bool = False, italic: bool = False, strike: bool = False) -> list[Segment]:
    out: list[Segment] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            out.append(Segment("".join(buf), bold, italic, False, strike))
            buf.clear()

    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        nxt = text[index + 1] if index + 1 < length else ""
        if ch == "\\" and nxt and nxt in "\\`*_[]()#+-.!~|>":
            buf.append(nxt)
            index += 2
            continue
        if ch == "`":
            end = text.find("`", index + 1)
            if end > index:
                flush()
                out.append(Segment(text[index + 1 : end], bold, italic, True, strike))
                index = end + 1
                continue
        if ch in "*_" and nxt == ch:
            end = text.find(ch * 2, index + 2)
            if end > index + 2:
                flush()
                out.extend(parse_inline(text[index + 2 : end], True, italic, strike))
                index = end + 2
                continue
        if ch == "~" and nxt == "~":
            end = text.find("~~", index + 2)
            if end > index + 2:
                flush()
                out.extend(parse_inline(text[index + 2 : end], bold, italic, True))
                index = end + 2
                continue
        if ch in "*_" and nxt and nxt != " " and nxt != ch:
            prev = text[index - 1] if index else " "
            if ch == "*" or not prev.isalnum():
                end = text.find(ch, index + 1)
                if end > index + 1 and text[end - 1] != " ":
                    flush()
                    out.extend(parse_inline(text[index + 1 : end], bold, True, strike))
                    index = end + 1
                    continue
        if ch == "[":
            close = text.find("]", index + 1)
            if close > index and close + 1 < length and text[close + 1] == "(":
                end = text.find(")", close + 2)
                if end > close:
                    url = _safe_url(text[close + 2 : end])
                    flush()
                    label = text[index + 1 : close]
                    if url:
                        out.append(Segment(label, bold, italic, False, strike, url))
                    else:
                        out.append(Segment(label, bold, italic, False, strike))
                    index = end + 1
                    continue
        buf.append(ch)
        index += 1
    flush()
    return out


# ------------------------------------------------------------------ writing
def _style_document(doc: DocxDocument) -> None:
    styles = doc.styles
    normal = styles["Normal"]
    normal.font.name = BODY_FONT
    normal.font.size = Pt(11)
    normal.font.color.rgb = INK
    for level, size in ((1, 18), (2, 15), (3, 13), (4, 12)):
        try:
            style = styles[f"Heading {level}"]
        except KeyError:
            continue
        style.font.name = BODY_FONT
        style.font.size = Pt(size)
        style.font.bold = True
        style.font.color.rgb = ACCENT if level <= 2 else INK
    try:
        title = styles["Title"]
        title.font.name = BODY_FONT
        title.font.size = Pt(26)
        title.font.color.rgb = INK
    except KeyError:
        pass


def _add_hyperlink(paragraph: Paragraph, text: str, url: str, seg: Segment) -> None:
    rel_id = paragraph.part.relate_to(url, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), rel_id)
    run = OxmlElement("w:r")
    props = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "1793D1")
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    props.append(color)
    props.append(underline)
    if seg.bold:
        props.append(OxmlElement("w:b"))
    if seg.italic:
        props.append(OxmlElement("w:i"))
    run.append(props)
    node = OxmlElement("w:t")
    node.set(qn("xml:space"), "preserve")
    node.text = text
    run.append(node)
    link.append(run)
    paragraph._p.append(link)


def write_inline(paragraph: Paragraph, text: str) -> None:
    lines = text.split("\n")
    for number, line in enumerate(lines):
        for seg in parse_inline(line):
            if seg.link:
                _add_hyperlink(paragraph, seg.text, seg.link, seg)
                continue
            run = paragraph.add_run(seg.text)
            run.bold = seg.bold or None
            run.italic = seg.italic or None
            if seg.strike:
                run.font.strike = True
            if seg.code:
                run.font.name = CODE_FONT
                run.font.size = Pt(10)
                run.font.color.rgb = RGBColor(0x0E, 0x6A, 0x99)
        if number < len(lines) - 1:
            paragraph.add_run().add_break(WD_BREAK.LINE)


def _style_or_none(doc: DocxDocument, name: str):
    try:
        return doc.styles[name]
    except KeyError:
        return None


def _shade(paragraph: Paragraph, fill: str) -> None:
    props = paragraph._p.get_or_add_pPr()
    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:color"), "auto")
    shading.set(qn("w:fill"), fill)
    props.append(shading)


def _bottom_border(paragraph: Paragraph) -> None:
    props = paragraph._p.get_or_add_pPr()
    borders = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "8")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "1793D1")
    borders.append(bottom)
    props.append(borders)


def emit_blocks(doc: DocxDocument, blocks: list[MdBlock]) -> list[Any]:
    """Append blocks to the end of ``doc``; returns the created XML elements (paragraphs/tables)."""
    created: list[Any] = []
    for block in blocks:
        if block.kind == "heading":
            level = max(1, min(block.level, 6))
            style = _style_or_none(doc, f"Heading {level}")
            para = doc.add_paragraph(style=style)
            write_inline(para, block.text)
            created.append(para._p)
        elif block.kind in ("bullet", "number"):
            base = "List Bullet" if block.kind == "bullet" else "List Number"
            name = base if block.level == 0 else f"{base} {block.level + 1}"
            style = _style_or_none(doc, name) or _style_or_none(doc, base)
            para = doc.add_paragraph(style=style)
            if style is None:
                para.add_run("\u2022 " if block.kind == "bullet" else "")
            write_inline(para, block.text)
            created.append(para._p)
        elif block.kind == "code":
            style = _style_or_none(doc, "No Spacing")
            para = doc.add_paragraph(style=style)
            for number, line in enumerate(block.text.split("\n")):
                run = para.add_run(line)
                run.font.name = CODE_FONT
                run.font.size = Pt(9.5)
                if number < block.text.count("\n"):
                    run.add_break(WD_BREAK.LINE)
            _shade(para, "EEF2F6")
            created.append(para._p)
        elif block.kind == "quote":
            style = _style_or_none(doc, "Quote")
            para = doc.add_paragraph(style=style)
            write_inline(para, block.text)
            if style is None:
                for run in para.runs:
                    run.italic = True
            created.append(para._p)
        elif block.kind == "table":
            rows, cols = len(block.rows), max(len(r) for r in block.rows)
            table = doc.add_table(rows=rows, cols=cols)
            grid = _style_or_none(doc, "Table Grid")
            if grid is not None:
                table.style = grid
            for r, row in enumerate(block.rows):
                for c, value in enumerate(row):
                    cell = table.cell(r, c)
                    cell.text = ""
                    write_inline(cell.paragraphs[0], value)
                    if r == 0:
                        for run in cell.paragraphs[0].runs:
                            run.bold = True
                        _shade_cell(cell, "DCEEF8")
            created.append(table._tbl)
        elif block.kind == "rule":
            para = doc.add_paragraph()
            _bottom_border(para)
            created.append(para._p)
        else:
            para = doc.add_paragraph()
            write_inline(para, block.text)
            created.append(para._p)
    return created


def _shade_cell(cell, fill: str) -> None:
    props = cell._tc.get_or_add_tcPr()
    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:color"), "auto")
    shading.set(qn("w:fill"), fill)
    props.append(shading)


def markdown_to_docx(markdown: str, title: str = "") -> bytes:
    """Build a styled .docx from Markdown. A leading '# Title' becomes the document title."""
    blocks = parse_markdown(markdown or "")
    doc = Document()
    _style_document(doc)
    if not title and blocks and blocks[0].kind == "heading" and blocks[0].level == 1:
        title = blocks.pop(0).text
    if title:
        heading = doc.add_paragraph(style=_style_or_none(doc, "Title"))
        write_inline(heading, title)
        _bottom_border(heading)
    doc.core_properties.title = title[:250]
    doc.core_properties.author = "NEURONYX"
    doc.core_properties.comments = "Generated with NEURONYX // tty"
    emit_blocks(doc, blocks)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def validate_docx(data: bytes) -> None:
    doc = Document(io.BytesIO(data))
    _ = doc.element.body  # raises on a broken package


# ------------------------------------------------------------------ reading
def _iter_body(doc: DocxDocument):
    for child in doc.element.body.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, doc)
        elif child.tag == qn("w:tbl"):
            yield Table(child, doc)


def _paragraph_kind(paragraph: Paragraph) -> tuple[str, int]:
    name = (paragraph.style.name if paragraph.style is not None else "") or ""
    lower = name.lower()
    if lower == "title":
        return "title", 0
    if lower.startswith("heading"):
        tail = lower.replace("heading", "").strip()
        return "heading", int(tail) if _is_digits(tail) else 1
    if "list number" in lower or ("list" in lower and "bullet" in lower):
        tail = lower.rsplit(" ", 1)[-1]
        level = int(tail) - 1 if _is_digits(tail) else 0
        return ("number" if "number" in lower else "bullet"), max(0, min(level, 2))
    if lower.startswith("list paragraph"):
        return "bullet", 0
    props = paragraph._p.pPr
    if props is not None and props.numPr is not None:
        return "bullet", 0
    if "quote" in lower:
        return "quote", 0
    runs = paragraph.runs
    if runs and all((run.font.name or "") == CODE_FONT for run in runs if run.text.strip()):
        return "code", 0
    return "paragraph", 0


def _run_markdown(run) -> str:
    text = run.text
    if not text:
        return ""
    if (run.font.name or "") == CODE_FONT:
        return f"`{text}`"
    if run.bold and run.italic:
        return f"***{text}***"
    if run.bold:
        return f"**{text}**"
    if run.italic:
        return f"*{text}*"
    return text


def _runs_markdown(paragraph: Paragraph) -> str:
    parts: list[str] = []
    for item in paragraph.iter_inner_content():
        if isinstance(item, Hyperlink):
            url = item.url or ""
            parts.append(f"[{item.text}]({url})" if url and _safe_url(url) else item.text)
        else:
            parts.append(_run_markdown(item))
    joined = "".join(parts)
    return joined if joined.strip() else paragraph.text


def read_blocks(data: bytes) -> list[dict[str, Any]]:
    doc = Document(io.BytesIO(data))
    blocks: list[dict[str, Any]] = []
    table_no = 0
    for item in _iter_body(doc):
        index = len(blocks)
        if isinstance(item, Table):
            rows = [[cell.text for cell in row.cells] for row in item.rows]
            blocks.append({"index": index, "type": "table", "table": table_no, "rows": rows, "text": ""})
            table_no += 1
            continue
        kind, level = _paragraph_kind(item)
        text = item.text
        blocks.append({
            "index": index,
            "type": "empty" if not text.strip() and kind == "paragraph" else kind,
            "level": level,
            "text": text,
            "markdown": _runs_markdown(item) if text.strip() else "",
            "style": item.style.name if item.style is not None else "",
        })
    return blocks


def blocks_to_markdown(blocks: list[dict[str, Any]]) -> str:
    out: list[str] = []
    counter = 0
    previous = ""
    for block in blocks:
        kind = block["type"]
        if kind == "empty":
            continue
        if kind != "number":
            counter = 0
        if previous in ("bullet", "number") and kind not in ("bullet", "number"):
            out.append("")
        previous = kind
        indent = "  " * int(block.get("level") or 0) if kind in ("bullet", "number") else ""
        if kind == "title":
            out.append(f"# {block['text']}")
        elif kind == "heading":
            out.append("#" * max(1, min(6, block["level"])) + " " + block["markdown"])
        elif kind == "bullet":
            out.append(f"{indent}- {block['markdown']}")
            continue
        elif kind == "number":
            counter += 1
            out.append(f"{indent}{counter}. {block['markdown']}")
            continue
        elif kind == "code":
            out.append("```\n" + block["text"] + "\n```")
        elif kind == "quote":
            out.append("> " + block["markdown"].replace("\n", "\n> "))
        elif kind == "table":
            rows = block["rows"]
            if rows:
                width = max(len(r) for r in rows)
                safe = [[cell.replace("|", "\\|").replace("\n", " ") for cell in r] + [""] * (width - len(r)) for r in rows]
                out.append("| " + " | ".join(safe[0]) + " |")
                out.append("|" + "|".join(["---"] * width) + "|")
                for row in safe[1:]:
                    out.append("| " + " | ".join(row) + " |")
        else:
            out.append(block["markdown"])
        out.append("")
    return "\n".join(out).strip() + "\n"


def docx_to_markdown(data: bytes) -> str:
    return blocks_to_markdown(read_blocks(data))


def describe(data: bytes) -> dict[str, Any]:
    doc = Document(io.BytesIO(data))
    blocks = read_blocks(data)
    words = sum(len(b.get("text", "").split()) for b in blocks)
    return {
        "title": doc.core_properties.title or "",
        "blocks": blocks,
        "markdown": blocks_to_markdown(blocks),
        "stats": {
            "blocks": len(blocks),
            "words": words,
            "headings": sum(1 for b in blocks if b["type"] in ("heading", "title")),
            "tables": sum(1 for b in blocks if b["type"] == "table"),
        },
    }


# --------------------------------------------------------------- operations
INDEX_OPS = {"replace", "insert_after", "insert_before", "delete", "set_heading"}
ALL_OPS = INDEX_OPS | {"append", "replace_text", "set_cell", "set_title"}


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and _is_digits(value.strip()):
        return int(value.strip())
    return None


def validate_ops(doc: DocxDocument, ops: Any) -> list[dict[str, Any]]:
    """Check every op against the document; raise OpError listing *all* problems."""
    if not isinstance(ops, list) or not ops:
        raise OpError("ops must be a non-empty list")
    if len(ops) > MAX_OPS:
        raise OpError(f"too many ops (max {MAX_OPS})")
    items = list(_iter_body(doc))
    tables = [item for item in items if isinstance(item, Table)]
    problems: list[str] = []
    cleaned: list[dict[str, Any]] = []
    deleted: set[int] = set()
    replaced: set[int] = set()
    total_markdown = 0
    for number, raw in enumerate(ops, start=1):
        if not isinstance(raw, dict):
            problems.append(f"op {number}: must be an object")
            continue
        kind = raw.get("op")
        if kind not in ALL_OPS:
            problems.append(f"op {number}: unknown op {kind!r}")
            continue
        op = dict(raw)
        if kind in INDEX_OPS:
            index = _as_int(op.get("index"))
            if index is None or not 0 <= index < len(items):
                problems.append(f"op {number} ({kind}): index {op.get('index')!r} is out of range 0..{len(items) - 1}")
                continue
            op["index"] = index
            if index in deleted:
                problems.append(f"op {number} ({kind}): block {index} is deleted by an earlier op")
            if kind == "delete":
                if index in replaced:
                    problems.append(f"op {number}: block {index} is both replaced and deleted")
                deleted.add(index)
            if kind == "replace":
                if index in replaced:
                    problems.append(f"op {number}: block {index} is replaced twice")
                replaced.add(index)
                if isinstance(items[index], Table) and "markdown" not in op:
                    problems.append(f"op {number}: replacing a table needs 'markdown'")
            if kind == "set_heading":
                level = _as_int(op.get("level"))
                if level is None or not 0 <= level <= 6:
                    problems.append(f"op {number}: level must be 0..6")
                elif isinstance(items[index], Table):
                    problems.append(f"op {number}: a table cannot become a heading")
                elif level and _style_or_none(doc, f"Heading {level}") is None:
                    problems.append(f"op {number}: this document has no 'Heading {level}' style")
                op["level"] = level
        if kind in ("replace", "insert_after", "insert_before", "append"):
            text = op.get("markdown", op.get("text") if kind == "replace" else None)
            if not isinstance(text, str) or (kind != "replace" and not text.strip()):
                problems.append(f"op {number} ({kind}): needs non-empty 'markdown'{' or text' if kind == 'replace' else ''}")
                continue
            total_markdown += len(text)
        if kind == "replace_text":
            find = op.get("find")
            replace = op.get("replace", "")
            if not isinstance(find, str) or not find:
                problems.append(f"op {number}: replace_text needs 'find'")
                continue
            if not isinstance(replace, str):
                problems.append(f"op {number}: 'replace' must be text")
                continue
            sensitive = bool(op.get("case_sensitive", False))
            haystack = [p.text for p in doc.paragraphs] + [c.text for t in tables for row in t.rows for c in row.cells]
            needle = find if sensitive else find.lower()
            if not any(needle in (h if sensitive else h.lower()) for h in haystack):
                problems.append(f"op {number}: text {find[:60]!r} was not found")
        if kind == "set_cell":
            t, r, c = _as_int(op.get("table")), _as_int(op.get("row")), _as_int(op.get("col"))
            if t is None or not 0 <= t < len(tables):
                problems.append(f"op {number}: table {op.get('table')!r} does not exist ({len(tables)} tables)")
            else:
                table = tables[t]
                if r is None or not 0 <= r < len(table.rows) or c is None or not 0 <= c < len(table.columns):
                    problems.append(f"op {number}: cell ({op.get('row')}, {op.get('col')}) is outside table {t}")
            if not isinstance(op.get("text", ""), str):
                problems.append(f"op {number}: cell text must be text")
            op.update(table=t, row=r, col=c)
        if kind == "set_title" and not isinstance(op.get("text"), str):
            problems.append(f"op {number}: set_title needs 'text'")
        cleaned.append(op)
    if total_markdown > MAX_MARKDOWN:
        problems.append("the inserted content is too large")
    if problems:
        raise OpError(problems)
    return cleaned


def _clear_paragraph(paragraph: Paragraph) -> None:
    for child in list(paragraph._p):
        if child.tag != qn("w:pPr"):
            paragraph._p.remove(child)


def _substitute(text: str, find: str, replace: str, sensitive: bool, limit: int | None) -> tuple[str, int]:
    """Replace up to ``limit`` occurrences (None = all) without regex. Returns (new text, count)."""
    haystack = text if sensitive else text.lower()
    needle = find if sensitive else find.lower()
    pieces: list[str] = []
    start = 0
    count = 0
    while limit is None or count < limit:
        at = haystack.find(needle, start)
        if at < 0:
            break
        pieces.append(text[start:at])
        pieces.append(replace)
        start = at + len(find)
        count += 1
    pieces.append(text[start:])
    return "".join(pieces), count


def _occurrences(text: str, find: str, sensitive: bool) -> int:
    return _substitute(text, find, "", sensitive, None)[1]


def _replace_in_paragraph(paragraph: Paragraph, find: str, replace: str, sensitive: bool, replace_all: bool) -> int:
    text = paragraph.text
    if not text:
        return 0
    total = _occurrences(text, find, sensitive)
    if not total:
        return 0
    limit = None if replace_all else 1
    runs = paragraph.runs
    if sum(_occurrences(run.text, find, sensitive) for run in runs) == total:
        # every match lives inside a single run: replace run by run and keep all formatting
        done = 0
        for run in runs:
            if limit is not None and done >= limit:
                break
            new_text, count = _substitute(run.text, find, replace, sensitive, None if limit is None else limit - done)
            if count:
                run.text = new_text
                done += count
        return done
    new_text, done = _substitute(text, find, replace, sensitive, limit)
    first_props = deepcopy(runs[0]._r.rPr) if runs and runs[0]._r.rPr is not None else None
    _clear_paragraph(paragraph)
    run = paragraph.add_run(new_text)
    if first_props is not None:
        run._r.insert(0, first_props)
    return done


def apply_ops(data: bytes, ops: Any) -> tuple[bytes, list[str]]:
    """Validate the whole batch, then apply it to an in-memory copy. Returns (new bytes, change log)."""
    doc = Document(io.BytesIO(data))
    cleaned = validate_ops(doc, ops)
    items = list(_iter_body(doc))
    elements = [item._p if isinstance(item, Paragraph) else item._tbl for item in items]
    tables = [item for item in items if isinstance(item, Table)]
    log: list[str] = []
    for op in cleaned:
        kind = op["op"]
        if kind in ("insert_after", "insert_before", "append") or (kind == "replace" and "markdown" in op):
            created = emit_blocks(doc, parse_markdown(op.get("markdown", "")))
            if kind == "append":
                log.append(f"appended {len(created)} block(s)")
                continue
            anchor = elements[op["index"]]
            if kind == "insert_before":
                for element in created:
                    anchor.addprevious(element)
                log.append(f"inserted {len(created)} block(s) before block {op['index']}")
            else:
                cursor = anchor
                for element in created:
                    cursor.addnext(element)
                    cursor = element
                if kind == "replace":
                    anchor.getparent().remove(anchor)
                    log.append(f"replaced block {op['index']} with {len(created)} block(s)")
                else:
                    log.append(f"inserted {len(created)} block(s) after block {op['index']}")
        elif kind == "replace":
            paragraph = items[op["index"]]
            _clear_paragraph(paragraph)
            write_inline(paragraph, op.get("text", ""))
            log.append(f"rewrote block {op['index']}")
        elif kind == "delete":
            element = elements[op["index"]]
            element.getparent().remove(element)
            log.append(f"deleted block {op['index']}")
        elif kind == "set_heading":
            paragraph = items[op["index"]]
            paragraph.style = doc.styles["Normal"] if op["level"] == 0 else doc.styles[f"Heading {op['level']}"]
            log.append(f"block {op['index']} -> {'paragraph' if op['level'] == 0 else 'heading ' + str(op['level'])}")
        elif kind == "replace_text":
            sensitive = bool(op.get("case_sensitive", False))
            replace_all = bool(op.get("all", True))
            total = 0
            targets = list(doc.paragraphs) + [p for t in tables for row in t.rows for c in row.cells for p in c.paragraphs]
            for paragraph in targets:
                total += _replace_in_paragraph(paragraph, op["find"], op.get("replace", ""), sensitive, replace_all)
                if total and not replace_all:
                    break
            log.append(f"replaced {total} occurrence(s) of {op['find'][:40]!r}")
        elif kind == "set_cell":
            cell = tables[op["table"]].cell(op["row"], op["col"])
            cell.text = ""
            write_inline(cell.paragraphs[0], op.get("text", ""))
            log.append(f"table {op['table']} cell ({op['row']},{op['col']}) updated")
        elif kind == "set_title":
            doc.core_properties.title = op["text"][:250]
            log.append("title property updated")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue(), log


def blank_docx(title: str = "Untitled document") -> bytes:
    return markdown_to_docx("Start writing here.", title=title)
