"""LLM prompts for the office suite. Every structured answer is validated/normalised before use.

Prompts stay compact because the primary local model (Gemma via the LAN gateway) has an 8K context.
"""

from __future__ import annotations

import json
from typing import Any

from ...core.text import first_line, truncate_chars
from ...llm.base import ChatMessage
from ...state import state
from . import appearance, excel, ppt

DOC_SYSTEM = (
    "You are an expert writer working inside NEURONYX. Write the complete document the user asks for in "
    "GitHub-flavoured Markdown: start with one '# Title' line, then use '##'/'###' headings, short paragraphs, "
    "bullet or numbered lists and Markdown tables where they help. Write real, specific content (no placeholders "
    "like [Name] unless the user must fill them in). No preamble, no closing remarks, do not wrap the answer in a "
    "code fence. TASK_ID: doc_generate"
)
DOC_MODIFY_SYSTEM = (
    "You edit an existing Word document by returning JSON edit operations - never the whole document. "
    "The document is given as numbered blocks; every index refers to the ORIGINAL numbering. Allowed ops:\n"
    '{"op":"replace","index":i,"text":"new inline text"} | {"op":"replace","index":i,"markdown":"one or more blocks"} | '
    '{"op":"insert_after","index":i,"markdown":"..."} | {"op":"insert_before","index":i,"markdown":"..."} | '
    '{"op":"append","markdown":"..."} | {"op":"delete","index":i} | {"op":"set_heading","index":i,"level":0-6} | '
    '{"op":"replace_text","find":"...","replace":"...","all":true} | {"op":"set_cell","table":t,"row":r,"col":c,"text":"..."}\n'
    'Markdown may use **bold**, *italic*, lists, headings and tables. Answer with ONLY JSON: '
    '{"summary":"one sentence describing the change","ops":[...]}. TASK_ID: doc_modify'
)
SHEET_SYSTEM = (
    "You design spreadsheets. Return ONLY JSON: "
    '{"title":"...","sheets":[{"name":"Sheet1","columns":["..."],"rows":[[...],[...]]}]}. '
    "Use realistic, internally consistent example data (8-40 rows unless asked otherwise), numbers as JSON numbers, "
    "dates as YYYY-MM-DD, short sheet names (<= 31 chars). Add a second sheet only if it clearly helps. TASK_ID: sheet_generate"
)
SHEET_MODIFY_SYSTEM = (
    "You edit a spreadsheet by returning JSON operations, applied in order (later ops may use columns added earlier). "
    "Allowed ops:\n"
    '{"op":"set_cell","sheet":S,"cell":"B3","value":V} | {"op":"set_formula","sheet":S,"cell":"D10","formula":"=SUM(D2:D9)"} | '
    '{"op":"append_rows","sheet":S,"rows":[[...]]} | {"op":"delete_rows","sheet":S,"rows":[5]} | '
    '{"op":"insert_rows","sheet":S,"before":5,"count":2} (blank rows; or "rows":[[...]] with values) | '
    '{"op":"insert_column","sheet":S,"name":"Region","before":"C","values":[...]} (before: letter or header; omit = at the end) | '
    '{"op":"add_column","sheet":S,"name":"Profit","expr":"Revenue - Cost"} (expr: + - * / % ^, parentheses, round/abs/min/max/sqrt, '
    'column names; use [Column Name] for names with spaces) | {"op":"add_column","sheet":S,"name":"X","values":[...]} | '
    '{"op":"rename_column","sheet":S,"from":"A","to":"B"} | {"op":"delete_column","sheet":S,"name":"Notes"} | '
    '{"op":"sort","sheet":S,"by":"Revenue","descending":true} | {"op":"filter_rows","sheet":S,"column":"Region","cmp":"==","value":"EU"} | '
    '{"op":"add_sheet","name":"Summary","columns":[...],"rows":[[...]]} | {"op":"rename_sheet","from":"A","to":"B"} | {"op":"delete_sheet","name":"A"}\n'
    'Row 1 is the header. Answer with ONLY JSON: {"summary":"...","ops":[...]}. TASK_ID: sheet_modify'
)
SLIDES_SYSTEM = (
    "You design presentations. Return ONLY JSON: "
    '{"title":"...","subtitle":"...","slides":[{"title":"...","bullets":["...","..."],"notes":"speaker notes"}]}. '
    "Exactly {count} content slides (the title slide is added automatically). 3-6 concise bullets per slide "
    "(max ~12 words each), a clear narrative arc, and 2-4 sentences of speaker notes per slide. TASK_ID: slides_generate"
)
SLIDES_MODIFY_SYSTEM = (
    "You edit a presentation by returning JSON operations. Slide numbers refer to the ORIGINAL numbering (slide 1 is "
    "the title slide). Allowed ops:\n"
    '{"op":"set_title","slide":n,"text":"..."} | {"op":"set_bullets","slide":n,"bullets":["..."]} | '
    '{"op":"set_notes","slide":n,"text":"..."} | {"op":"add_slide","after":n,"title":"...","bullets":["..."],"notes":"..."} | '
    '{"op":"delete_slide","slide":n} | {"op":"move_slide","slide":n,"after":m}\n'
    'Answer with ONLY JSON: {"summary":"...","ops":[...]}. TASK_ID: slides_modify'
)
THEME_LIST = ("arch-dark (dark blue-grey, technical), paper (clean white), midnight (deep navy + violet), forest (dark green), "
              "sunset (plum + orange), ocean (deep teal + cyan), rose (light pink + crimson), mono (light grey, minimal)")
DESIGN_SYSTEM = (
    "You choose the visual design of a {what}. Themes: " + THEME_LIST + ". Return ONLY JSON: "
    '{"theme":"<theme name>","background_color":"#RRGGBB or empty","background_prompt":"..."}. '
    "Use background_color only when the user asks for a specific colour. background_prompt: {picture_rule} "
    "Prefer {default} unless the request or topic suggests a different mood. TASK_ID: office_design"
)
PICTURE_RULE_ON = ("a short visual description (max 25 words) of an abstract, calm background picture that fits the topic - "
                   "only when the user asks for a picture/background/visual style or the topic clearly benefits (travel, nature, "
                   "a product launch); otherwise an empty string. Never ask for text or letters in the picture.")
PICTURE_RULE_OFF = "always an empty string (no image generator is installed)."
DESIGN_WORDS = {"theme", "themed", "background", "backgrounds", "colour", "color", "colours", "colors", "dark", "design",
                "designed", "style", "styled", "picture", "pictures", "image", "images", "aesthetic", "beautiful", "pretty",
                "visual", "visuals", "wallpaper", "photo", "illustrated"}


def design_hint(flux: bool) -> str:
    """Extra ops the modify prompts offer for Word / PowerPoint."""
    ops = ('Design ops (only when the user asks about the look): {"op":"set_theme","theme":"..."} (themes: '
           + ", ".join(appearance.THEMES) + ') | {"op":"set_background","color":"#RRGGBB"} | {"op":"set_accent","color":"#RRGGBB"}')
    if flux:
        ops += (' | {"op":"generate_background","prompt":"short visual description, no text"} (paints a background picture '
                'with FLUX) | {"op":"remove_background_image"}')
    else:
        ops += ' | {"op":"remove_background_image"} (background pictures cannot be generated: no image model installed)'
    return ops + "\n"


def _with_hint(system: str, hint: str) -> str:
    if not hint:
        return system
    head, marker, tail = system.rpartition("Answer with ONLY JSON")
    return f"{head}{hint}{marker}{tail}" if marker else system


def wants_design(request: str) -> bool:
    words = "".join(ch.lower() if ch.isalnum() else " " for ch in request).split()
    return any(word in DESIGN_WORDS for word in words)


async def choose_design(kind: str, request: str, title: str, *, flux: bool) -> dict[str, Any]:
    """Theme / colour / FLUX prompt for a generated document. Validated; unknown values fall back to defaults."""
    what = "slide deck" if kind == "pptx" else "Word document"
    system = (DESIGN_SYSTEM.replace("{what}", what).replace("{default}", appearance.DEFAULT_THEME[kind])
              .replace("{picture_rule}", PICTURE_RULE_ON if flux else PICTURE_RULE_OFF))
    data, _completion = await state().router.complete_json(
        [ChatMessage("system", system), ChatMessage("user", f"Title: {truncate_chars(title, 200)}\nRequest: {truncate_chars(request, 1500)}")],
        route="general", max_tokens=300,
    )
    if not isinstance(data, dict):
        raise GenerationError("no design returned")
    theme = data.get("theme") if data.get("theme") in appearance.THEMES else appearance.DEFAULT_THEME[kind]
    color = None
    if data.get("background_color"):
        try:
            color = appearance.parse_hex(data["background_color"])
        except ValueError:
            color = None
    prompt = " ".join(str(data.get("background_prompt") or "").split())[:300] if flux else ""
    return {"theme": theme, "background": color, "prompt": prompt}


INSIGHTS_SYSTEM = (
    "You are a careful data analyst. You receive statistics and findings that were already computed with pandas. "
    "Write a short Markdown briefing: 3-6 bullet points with the most useful findings in plain language (keep the "
    "key numbers), then one line starting with '**Next step:**'. Never invent numbers that are not in the input. "
    "TASK_ID: sheet_insights"
)


class GenerationError(RuntimeError):
    pass


def _strip_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        body = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        if body.rstrip().endswith("```"):
            body = body.rstrip()[:-3]
        return body.strip()
    return stripped


async def generate_markdown(request: str, *, doc_type: str = "document", topic: str = "") -> tuple[str, str]:
    prompt = f"Write a {doc_type}. Request: {truncate_chars(request, 3000)}"
    if topic and topic not in request:
        prompt += f"\nTopic: {topic}"
    completion = await state().router.complete(
        [ChatMessage("system", DOC_SYSTEM), ChatMessage("user", prompt)], route="general", temperature=0.6, max_tokens=3000
    )
    markdown = _strip_fence(completion.text)
    if len(markdown.strip()) < 20:
        raise GenerationError("the model returned an empty document")
    title = ""
    for line in markdown.split("\n"):
        if line.startswith("# "):
            title = line[2:].strip()
            break
    return title or first_line(topic or request, 80) or "Document", markdown


async def document_ops(blocks: list[dict[str, Any]], instruction: str, *, hint: str = "") -> tuple[str, list[dict[str, Any]]]:
    listing: list[str] = []
    budget = 9000
    for block in blocks:
        if block["type"] == "empty":
            continue
        if block["type"] == "table":
            rows = block["rows"]
            text = " | ".join(rows[0]) if rows else ""
            line = f"[{block['index']}] table #{block['table']} ({len(rows)} rows): {text}"
        else:
            kind = f"heading{block.get('level', 1)}" if block["type"] == "heading" else block["type"]
            line = f"[{block['index']}] {kind}: {block['text']}"
        line = truncate_chars(line, 400)
        budget -= len(line)
        if budget < 0:
            listing.append("... (document truncated)")
            break
        listing.append(line)
    data, _completion = await state().router.complete_json(
        [ChatMessage("system", _with_hint(DOC_MODIFY_SYSTEM, hint)),
         ChatMessage("user", "Document blocks:\n" + "\n".join(listing) + f"\n\nEdit request: {truncate_chars(instruction, 1500)}")],
        route="general", max_tokens=2000,
    )
    return _ops_payload(data)


def _ops_payload(data: Any) -> tuple[str, list[dict[str, Any]]]:
    if isinstance(data, list):
        return "", [op for op in data if isinstance(op, dict)]
    if not isinstance(data, dict) or not isinstance(data.get("ops"), list):
        raise GenerationError("the model did not return an ops list")
    return str(data.get("summary") or "")[:300], [op for op in data["ops"] if isinstance(op, dict)]


async def generate_sheets(request: str) -> tuple[str, list[dict[str, Any]]]:
    data, _completion = await state().router.complete_json(
        [ChatMessage("system", SHEET_SYSTEM), ChatMessage("user", truncate_chars(request, 3000))],
        route="general", max_tokens=3000,
    )
    if isinstance(data, list):
        data = {"sheets": data}
    if not isinstance(data, dict):
        raise GenerationError("the model returned no spreadsheet")
    try:
        sheets = excel.normalize_sheets(data.get("sheets") or ([data] if data.get("columns") else []))
    except ValueError as exc:
        raise GenerationError(str(exc)) from exc
    return str(data.get("title") or sheets[0]["name"])[:200], sheets


def sheet_context(preview: dict[str, Any], max_rows: int = 12) -> str:
    parts = []
    for sheet in preview.get("sheets", [])[:6]:
        rows = sheet.get("rows", [])
        header = rows[0] if rows else []
        parts.append(f"Sheet '{sheet['name']}' ({sheet.get('total_rows', len(rows))} rows incl. header): header = {json.dumps(header, default=str)}")
        for number, row in enumerate(rows[1 : max_rows + 1], start=2):
            parts.append(f"  row {number}: {json.dumps(row, default=str)}")
    return truncate_chars("\n".join(parts), 7000)


async def sheet_ops(preview: dict[str, Any], instruction: str) -> tuple[str, list[dict[str, Any]]]:
    data, _completion = await state().router.complete_json(
        [ChatMessage("system", SHEET_MODIFY_SYSTEM),
         ChatMessage("user", sheet_context(preview) + f"\n\nEdit request: {truncate_chars(instruction, 1500)}")],
        route="general", max_tokens=2000,
    )
    return _ops_payload(data)


async def generate_outline(request: str, count: int = 6) -> dict[str, Any]:
    count = max(2, min(20, int(count or 6)))
    data, _completion = await state().router.complete_json(
        [ChatMessage("system", SLIDES_SYSTEM.replace("{count}", str(count))),
         ChatMessage("user", f"{truncate_chars(request, 3000)}\n(Make exactly {count} content slides.)")],
        route="general", max_tokens=3500,
    )
    try:
        return ppt.normalize_outline(data, fallback_title=first_line(request, 80) or "Presentation")
    except ValueError as exc:
        raise GenerationError(str(exc)) from exc


async def slide_ops(outline: dict[str, Any], instruction: str, *, hint: str = "") -> tuple[str, list[dict[str, Any]]]:
    lines = []
    for slide in outline.get("slides", []):
        bullets = "; ".join(slide.get("bullets", [])[:8])
        lines.append(truncate_chars(f"[{slide['number']}] {slide['title']} :: {bullets}", 500))
    data, _completion = await state().router.complete_json(
        [ChatMessage("system", _with_hint(SLIDES_MODIFY_SYSTEM, hint)),
         ChatMessage("user", "Slides:\n" + "\n".join(lines) + f"\n\nEdit request: {truncate_chars(instruction, 1500)}")],
        route="general", max_tokens=2500,
    )
    return _ops_payload(data)


async def insights_narrative(summary: str) -> tuple[str, str]:
    completion = await state().router.complete(
        [ChatMessage("system", INSIGHTS_SYSTEM), ChatMessage("user", summary)], route="general", temperature=0.3, max_tokens=700
    )
    return _strip_fence(completion.text), completion.provider
