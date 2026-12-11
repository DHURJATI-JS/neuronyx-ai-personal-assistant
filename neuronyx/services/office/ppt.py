"""PowerPoint (.pptx) engine: a designed dark 16:9 deck builder, outline reader and all-or-nothing slide ops.

Slide numbers in operations refer to the ORIGINAL 1-based numbering returned by ``read_outline``:
  {"op": "set_title", "slide": 2, "text": "..."}
  {"op": "set_bullets", "slide": 2, "bullets": ["...", "  indented sub-point"]}
  {"op": "set_notes", "slide": 2, "text": "..."}
  {"op": "add_slide", "after": 3, "title": "...", "bullets": [...], "notes": "..."}   (after 0 = first)
  {"op": "delete_slide", "slide": 4}
  {"op": "move_slide", "slide": 5, "after": 1}
"""

from __future__ import annotations

import io
from datetime import date
from typing import Any

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE, PP_PLACEHOLDER
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Emu, Inches, Pt

from . import OpError

BG = RGBColor(0x0A, 0x0E, 0x13)
PANEL = RGBColor(0x12, 0x19, 0x23)
ACCENT = RGBColor(0x17, 0x93, 0xD1)
ACCENT2 = RGBColor(0x3F, 0xB2, 0xEF)
INK = RGBColor(0xE6, 0xEC, 0xF2)
BODY = RGBColor(0xD4, 0xDB, 0xE4)
DIM = RGBColor(0x8B, 0x98, 0xA8)
MUTE = RGBColor(0x56, 0x63, 0x73)
LINE = RGBColor(0x28, 0x35, 0x45)
FONT = "Segoe UI"
MONO = "Consolas"
WIDTH, HEIGHT = Inches(13.333), Inches(7.5)
MAX_SLIDES = 60
MAX_BULLETS = 12


# ------------------------------------------------------------------ helpers
def _rect(slide, left, top, width, height, color: RGBColor, name: str):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, left, top, width, height)
    shape.fill.solid()
    shape.fill.fore_color.rgb = color
    shape.line.fill.background()
    shape.shadow.inherit = False
    shape.name = name
    return shape


def _textbox(slide, left, top, width, height, name: str, *, anchor=MSO_ANCHOR.TOP):
    box = slide.shapes.add_textbox(left, top, width, height)
    box.name = name
    frame = box.text_frame
    frame.word_wrap = True
    frame.vertical_anchor = anchor
    frame.margin_left = frame.margin_right = Inches(0.05)
    frame.margin_top = frame.margin_bottom = Inches(0.03)
    return box


def _run(paragraph, text: str, size: float, color: RGBColor, *, bold: bool = False, font: str = FONT):
    run = paragraph.add_run()
    run.text = text
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = color
    run.font.name = font
    return run


def _background(slide) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = BG


def _bullet(paragraph, level: int) -> None:
    props = paragraph._p.get_or_add_pPr()
    indent = 342900 if level == 0 else 685800
    props.set("marL", str(indent))
    props.set("indent", str(-285750))
    color = OxmlElement("a:buClr")
    srgb = OxmlElement("a:srgbClr")
    srgb.set("val", "1793D1" if level == 0 else "566373")
    color.append(srgb)
    font = OxmlElement("a:buFont")
    font.set("typeface", "Arial")
    char = OxmlElement("a:buChar")
    char.set("char", "▸" if level == 0 else "–")
    props.append(color)
    props.append(font)
    props.append(char)


def write_bullets(frame, bullets: list[str], *, size: float = 20) -> None:
    frame.clear()
    first = True
    for raw in bullets:
        text = str(raw)
        level = 1 if text.startswith(("  ", "\t", "- ")) else 0
        text = text.strip().removeprefix("- ").strip()
        if not text:
            continue
        paragraph = frame.paragraphs[0] if first else frame.add_paragraph()
        first = False
        paragraph.space_after = Pt(10 if level == 0 else 6)
        paragraph.level = 0
        _bullet(paragraph, level)
        _run(paragraph, text, size if level == 0 else size - 4, BODY if level == 0 else DIM)


def _footer(slide, number: int, total: int, deck_title: str) -> None:
    footer = _textbox(slide, Inches(0.85), Inches(6.92), Inches(8), Inches(0.35), "nyx-footer")
    _run(footer.text_frame.paragraphs[0], f"NEURONYX  ·  {deck_title[:60]}", 10, MUTE, font=MONO)
    counter = _textbox(slide, Inches(11.0), Inches(6.88), Inches(1.5), Inches(0.4), "nyx-number")
    paragraph = counter.text_frame.paragraphs[0]
    paragraph.alignment = PP_ALIGN.RIGHT
    _run(paragraph, f"{number:02d}", 12, ACCENT2, bold=True, font=MONO)
    _run(paragraph, f" / {total:02d}", 10, MUTE, font=MONO)
    _rect(slide, Inches(0.85), Inches(6.82), Inches(11.65), Emu(9525), LINE, "nyx-deco-rule")


def _title_slide(prs, title: str, subtitle: str, notes: str = "") -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    _background(slide)
    _rect(slide, 0, 0, Inches(0.22), HEIGHT, ACCENT, "nyx-deco-bar")
    _rect(slide, Inches(9.6), Inches(0), Inches(3.733), HEIGHT, PANEL, "nyx-deco-panel")
    kicker = _textbox(slide, Inches(0.9), Inches(1.55), Inches(8.4), Inches(0.45), "nyx-kicker")
    _run(kicker.text_frame.paragraphs[0], "NEURONYX // DECK", 14, ACCENT2, bold=True, font=MONO)
    box = _textbox(slide, Inches(0.9), Inches(2.05), Inches(8.5), Inches(1.95), "nyx-title", anchor=MSO_ANCHOR.BOTTOM)
    _run(box.text_frame.paragraphs[0], title, 40, INK, bold=True)
    _rect(slide, Inches(0.9), Inches(4.15), Inches(2.2), Inches(0.06), ACCENT, "nyx-deco-rule")
    sub = _textbox(slide, Inches(0.9), Inches(4.4), Inches(8.4), Inches(1.2), "nyx-subtitle")
    _run(sub.text_frame.paragraphs[0], subtitle or "", 20, DIM)
    stamp = _textbox(slide, Inches(0.9), Inches(6.7), Inches(6), Inches(0.4), "nyx-date")
    _run(stamp.text_frame.paragraphs[0], date.today().strftime("%d %B %Y"), 12, MUTE, font=MONO)
    for row in range(6):
        for col in range(4):
            dot = slide.shapes.add_shape(MSO_SHAPE.OVAL, Inches(10.2 + col * 0.7), Inches(1.6 + row * 0.7), Inches(0.09), Inches(0.09))
            dot.fill.solid()
            dot.fill.fore_color.rgb = ACCENT if (row + col) % 3 == 0 else LINE
            dot.line.fill.background()
            dot.name = "nyx-deco-dot"
    if notes:
        slide.notes_slide.notes_text_frame.text = notes


def _content_slide(prs, spec: dict[str, Any], number: int, total: int, deck_title: str):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    _background(slide)
    _rect(slide, Inches(0.55), Inches(0.55), Inches(0.12), Inches(0.62), ACCENT, "nyx-deco-mark")
    title = _textbox(slide, Inches(0.85), Inches(0.42), Inches(11.65), Inches(0.9), "nyx-title", anchor=MSO_ANCHOR.MIDDLE)
    _run(title.text_frame.paragraphs[0], spec.get("title", ""), 30, INK, bold=True)
    _rect(slide, Inches(0.85), Inches(1.4), Inches(11.65), Emu(12700), LINE, "nyx-deco-divider")
    bullets = [b for b in spec.get("bullets", []) if str(b).strip()]
    if len(bullets) > 6:
        half = (len(bullets) + 1) // 2
        left = _textbox(slide, Inches(0.85), Inches(1.7), Inches(5.7), Inches(5.0), "nyx-body")
        right = _textbox(slide, Inches(6.8), Inches(1.7), Inches(5.7), Inches(5.0), "nyx-body-2")
        write_bullets(left.text_frame, bullets[:half], size=18)
        write_bullets(right.text_frame, bullets[half:], size=18)
    else:
        body = _textbox(slide, Inches(0.85), Inches(1.7), Inches(11.65), Inches(5.0), "nyx-body")
        write_bullets(body.text_frame, bullets)
    _footer(slide, number, total, deck_title)
    if spec.get("notes"):
        slide.notes_slide.notes_text_frame.text = str(spec["notes"])
    return slide


def normalize_outline(data: Any, fallback_title: str = "Presentation") -> dict[str, Any]:
    if not isinstance(data, dict):
        data = {"slides": data if isinstance(data, list) else []}
    slides = []
    for raw in (data.get("slides") or [])[:MAX_SLIDES]:
        if not isinstance(raw, dict):
            continue
        bullets = raw.get("bullets") or raw.get("points") or []
        if isinstance(bullets, str):
            bullets = [line for line in bullets.split("\n") if line.strip()]
        slides.append({
            "title": str(raw.get("title") or "Untitled")[:200],
            "bullets": [str(b)[:300] for b in bullets if str(b).strip()][:MAX_BULLETS],
            "notes": str(raw.get("notes") or "")[:4000],
        })
    if not slides:
        raise ValueError("the outline has no slides")
    return {"title": str(data.get("title") or fallback_title)[:200], "subtitle": str(data.get("subtitle") or "")[:300], "slides": slides}


def build_presentation(outline: Any, *, closing: bool = False) -> bytes:
    spec = normalize_outline(outline)
    prs = Presentation()
    prs.slide_width, prs.slide_height = WIDTH, HEIGHT
    total = len(spec["slides"]) + 1 + (1 if closing else 0)
    _title_slide(prs, spec["title"], spec["subtitle"])
    for number, slide in enumerate(spec["slides"], start=2):
        _content_slide(prs, slide, number, total, spec["title"])
    if closing:
        _content_slide(prs, {"title": "Thank you", "bullets": ["Questions & discussion"]}, total, total, spec["title"])
    prs.core_properties.title = spec["title"]
    prs.core_properties.author = "NEURONYX"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def blank_presentation(title: str = "Untitled deck") -> bytes:
    return build_presentation({"title": title, "subtitle": "Created with NEURONYX", "slides": [{"title": "First slide", "bullets": ["Your first point"]}]})


def validate_pptx(data: bytes) -> None:
    prs = Presentation(io.BytesIO(data))
    _ = len(prs.slides)


# ------------------------------------------------------------------ reading
def _title_shape(slide):
    for shape in slide.shapes:
        if shape.name == "nyx-title":
            return shape
    try:
        if slide.shapes.title is not None:
            return slide.shapes.title
    except (KeyError, ValueError):
        pass
    return None


def _body_shapes(slide, title_shape) -> list:
    ours = [s for s in slide.shapes if s.name.startswith("nyx-body")]
    if ours:
        return ours
    if any(s.name == "nyx-subtitle" for s in slide.shapes):
        return [s for s in slide.shapes if s.name == "nyx-subtitle"]
    bodies = []
    for shape in slide.shapes:
        if shape is title_shape or not shape.has_text_frame or shape.name.startswith("nyx-"):
            continue
        if shape.is_placeholder and shape.placeholder_format.type in (PP_PLACEHOLDER.SLIDE_NUMBER, PP_PLACEHOLDER.FOOTER, PP_PLACEHOLDER.DATE):
            continue
        bodies.append(shape)
    return bodies


def _paragraph_text(paragraph) -> str:
    return "".join(run.text for run in paragraph.runs).strip()


def read_outline(data: bytes) -> dict[str, Any]:
    prs = Presentation(io.BytesIO(data))
    slides = []
    for number, slide in enumerate(prs.slides, start=1):
        title_shape = _title_shape(slide)
        title = title_shape.text_frame.text.strip() if title_shape is not None and title_shape.has_text_frame else ""
        bullets: list[str] = []
        for shape in _body_shapes(slide, title_shape):
            for paragraph in shape.text_frame.paragraphs:
                text = _paragraph_text(paragraph)
                if text:
                    indented = paragraph.level > 0 or any(
                        el.tag.endswith("buChar") and el.get("char") == "–" for el in paragraph._p.iter()
                    )
                    bullets.append(("  " if indented else "") + text)
        notes = ""
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
        kind = "title" if any(s.name == "nyx-kicker" for s in slide.shapes) else "content"
        slides.append({"number": number, "kind": kind, "title": title, "bullets": bullets, "notes": notes})
    return {"title": prs.core_properties.title or (slides[0]["title"] if slides else ""), "slides": slides,
            "width_in": round(prs.slide_width / 914400, 2) if prs.slide_width else None,
            "height_in": round(prs.slide_height / 914400, 2) if prs.slide_height else None}


# --------------------------------------------------------------- operations
SLIDE_OPS = {"set_title", "set_bullets", "set_notes", "add_slide", "delete_slide", "move_slide"}


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def validate_ops(total: int, ops: Any) -> list[dict[str, Any]]:
    if not isinstance(ops, list) or not ops:
        raise OpError("ops must be a non-empty list")
    if len(ops) > 100:
        raise OpError("too many ops (max 100)")
    problems: list[str] = []
    cleaned: list[dict[str, Any]] = []
    deleted: set[int] = set()
    moved: set[int] = set()
    added = 0
    for number, raw in enumerate(ops, start=1):
        if not isinstance(raw, dict) or raw.get("op") not in SLIDE_OPS:
            problems.append(f"op {number}: unknown or malformed op {raw.get('op') if isinstance(raw, dict) else raw!r}")
            continue
        op = dict(raw)
        kind = op["op"]
        label = f"op {number} ({kind})"
        if kind in ("set_title", "set_bullets", "set_notes", "delete_slide", "move_slide"):
            slide = _int(op.get("slide"))
            if slide is None or not 1 <= slide <= total:
                problems.append(f"{label}: slide {op.get('slide')!r} is outside 1..{total}")
                continue
            if slide in deleted:
                problems.append(f"{label}: slide {slide} is deleted by another op")
            op["slide"] = slide
            if kind == "delete_slide":
                if slide in moved:
                    problems.append(f"{label}: slide {slide} is moved and deleted")
                deleted.add(slide)
            if kind == "move_slide":
                after = _int(op.get("after"))
                if after is None or not 0 <= after <= total:
                    problems.append(f"{label}: 'after' must be 0..{total}")
                    continue
                if slide in moved:
                    problems.append(f"{label}: slide {slide} is moved twice")
                moved.add(slide)
                op["after"] = after
        if kind == "add_slide":
            after = _int(op.get("after", total))
            if after is None or not 0 <= after <= total:
                problems.append(f"{label}: 'after' must be 0..{total}")
                continue
            op["after"] = after
            added += 1
        if kind in ("set_title", "add_slide"):
            text = op.get("text") if kind == "set_title" else op.get("title")
            if not isinstance(text, str) or not text.strip() or len(text) > 200:
                problems.append(f"{label}: title must be 1-200 characters")
        if kind in ("set_bullets", "add_slide"):
            bullets = op.get("bullets", [] if kind == "add_slide" else None)
            if not isinstance(bullets, list) or len(bullets) > MAX_BULLETS or any(not isinstance(b, str) or len(b) > 300 for b in bullets):
                problems.append(f"{label}: bullets must be a list of up to {MAX_BULLETS} strings (<= 300 chars)")
        if kind == "set_notes" and (not isinstance(op.get("text"), str) or len(op["text"]) > 4000):
            problems.append(f"{label}: notes must be text up to 4000 characters")
        cleaned.append(op)
    if total - len(deleted) + added < 1:
        problems.append("a presentation must keep at least one slide")
    if total + added > MAX_SLIDES:
        problems.append(f"too many slides (max {MAX_SLIDES})")
    if problems:
        raise OpError(problems)
    return cleaned


def _deck_title(prs) -> str:
    return prs.core_properties.title or "Presentation"


def _set_title(slide, text: str) -> None:
    shape = _title_shape(slide)
    if shape is None:
        shape = _textbox(slide, Inches(0.85), Inches(0.42), Inches(11.65), Inches(0.9), "nyx-title", anchor=MSO_ANCHOR.MIDDLE)
    frame = shape.text_frame
    ours = shape.name == "nyx-title"
    size = None
    if frame.paragraphs and frame.paragraphs[0].runs:
        size = frame.paragraphs[0].runs[0].font.size
    frame.clear()
    if ours:
        _run(frame.paragraphs[0], text, size.pt if size else 30, INK, bold=True)
    else:
        frame.paragraphs[0].text = text


def _set_bullets(slide, bullets: list[str]) -> None:
    bodies = _body_shapes(slide, _title_shape(slide))
    if not bodies:
        box = _textbox(slide, Inches(0.85), Inches(1.7), Inches(11.65), Inches(5.0), "nyx-body")
        write_bullets(box.text_frame, bullets)
        return
    first = bodies[0]
    for extra in bodies[1:]:
        if extra.name.startswith("nyx-body"):
            extra._element.getparent().remove(extra._element)
    if first.name.startswith("nyx-") or not first.is_placeholder:
        write_bullets(first.text_frame, bullets, size=18 if first.name == "nyx-subtitle" else 20)
    else:
        frame = first.text_frame
        frame.clear()
        for index, text in enumerate(b for b in bullets if b.strip()):
            paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            paragraph.text = text.strip()
            paragraph.level = 1 if text.startswith(("  ", "\t")) else 0


def apply_ops(data: bytes, ops: Any) -> tuple[bytes, list[str]]:
    prs = Presentation(io.BytesIO(data))
    id_list = prs.slides._sldIdLst
    original_ids = list(id_list.sldId_lst)
    original_slides = list(prs.slides)
    cleaned = validate_ops(len(original_slides), ops)
    log: list[str] = []
    for op in cleaned:
        if op["op"] == "set_title":
            _set_title(original_slides[op["slide"] - 1], op["text"].strip())
            log.append(f"slide {op['slide']}: title updated")
        elif op["op"] == "set_bullets":
            _set_bullets(original_slides[op["slide"] - 1], op["bullets"])
            log.append(f"slide {op['slide']}: {len(op['bullets'])} bullet(s)")
        elif op["op"] == "set_notes":
            original_slides[op["slide"] - 1].notes_slide.notes_text_frame.text = op["text"]
            log.append(f"slide {op['slide']}: notes updated")
    last_inserted: dict[int, Any] = {}
    for op in cleaned:
        if op["op"] == "add_slide":
            total = len(original_slides) + 1
            _content_slide(prs, {"title": op["title"].strip(), "bullets": op.get("bullets", []), "notes": op.get("notes", "")}, total, total, _deck_title(prs))
            new_id = id_list.sldId_lst[-1]
            anchor = last_inserted.get(op["after"])
            if anchor is not None:
                anchor.addnext(new_id)
            elif op["after"] == 0:
                original_ids[0].addprevious(new_id)
            else:
                original_ids[op["after"] - 1].addnext(new_id)
            last_inserted[op["after"]] = new_id
            log.append(f"slide added after {op['after']}")
        elif op["op"] == "move_slide":
            element = original_ids[op["slide"] - 1]
            if op["after"] == op["slide"]:
                continue
            if op["after"] == 0:
                id_list.remove(element)
                id_list.insert(0, element)
            else:
                anchor = original_ids[op["after"] - 1]
                id_list.remove(element)
                anchor.addnext(element)
            log.append(f"slide {op['slide']} moved after {op['after']}")
    for op in cleaned:
        if op["op"] == "delete_slide":
            element = original_ids[op["slide"] - 1]
            prs.part.drop_rel(element.rId)
            id_list.remove(element)
            log.append(f"slide {op['slide']} deleted")
    _renumber(prs)
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue(), log


def _renumber(prs) -> None:
    slides = list(prs.slides)
    total = len(slides)
    for number, slide in enumerate(slides, start=1):
        for shape in slide.shapes:
            if shape.name == "nyx-number":
                frame = shape.text_frame
                frame.clear()
                paragraph = frame.paragraphs[0]
                paragraph.alignment = PP_ALIGN.RIGHT
                _run(paragraph, f"{number:02d}", 12, ACCENT2, bold=True, font=MONO)
                _run(paragraph, f" / {total:02d}", 10, MUTE, font=MONO)
