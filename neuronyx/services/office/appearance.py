"""Word / PowerPoint appearance: themes, background colour and background pictures (FLUX or your own).

The appearance lives *inside* the document (core property ``category`` = ``nyx:`` + compact JSON), so it
travels with downloads, the version history and restores. Every edit path re-applies it (slide / paragraph
ops, the Markdown editor's rebuild, AI edits), so new slides and new paragraphs always match the design.

PowerPoint: the picture is a locked, semi-transparent picture behind everything on the slide (``a:alphaModFix``),
over the solid background colour - the original picture stays untouched, so changing the theme or the
strength never degrades it. Word: page backgrounds cannot be transparent, so the picture is pre-blended with
the page colour (Pillow) and the original is kept in a private part of the package for later re-blends.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, replace
from typing import Any

from . import OpError

# role colours (RRGGBB). Word uses bg/ink/body/accent/dim + code_fill/header_fill/code_ink; slides use all.
THEMES: dict[str, dict[str, Any]] = {
    "arch-dark": {"label": "Arch dark", "dark": True, "bg": "0A0E13", "panel": "121923", "accent": "1793D1", "accent2": "3FB2EF",
                  "ink": "E6ECF2", "body": "D4DBE4", "dim": "8B98A8", "mute": "566373", "line": "283545"},
    "paper": {"label": "Paper", "dark": False, "bg": "FFFFFF", "panel": "EEF2F6", "accent": "1793D1", "accent2": "0E6A99",
              "ink": "1C2430", "body": "1C2430", "dim": "5B6878", "mute": "8794A3", "line": "D3DCE6",
              "code_fill": "EEF2F6", "header_fill": "DCEEF8", "code_ink": "0E6A99"},
    "midnight": {"label": "Midnight", "dark": True, "bg": "0B1026", "panel": "151B3B", "accent": "8B5CF6", "accent2": "A78BFA",
                 "ink": "EEF0FF", "body": "D6DAF5", "dim": "9AA0C8", "mute": "636A99", "line": "2A3160"},
    "forest": {"label": "Forest", "dark": True, "bg": "0F1F17", "panel": "16291F", "accent": "3FB950", "accent2": "7EE2A8",
               "ink": "E8F5EC", "body": "D2E5D8", "dim": "93AE9C", "mute": "5E7A67", "line": "24402F"},
    "sunset": {"label": "Sunset", "dark": True, "bg": "2B1320", "panel": "3A1A2B", "accent": "F97316", "accent2": "FDBA74",
               "ink": "FFF1E8", "body": "F4DCCF", "dim": "C9A1A0", "mute": "8E6670", "line": "52293B"},
    "ocean": {"label": "Ocean", "dark": True, "bg": "062A3A", "panel": "0B3A4F", "accent": "22D3EE", "accent2": "67E8F9",
              "ink": "E6FAFF", "body": "CDEEF5", "dim": "8FB8C4", "mute": "5A8594", "line": "15506A"},
    "rose": {"label": "Rose", "dark": False, "bg": "FFF1F2", "panel": "FFE4E6", "accent": "E11D48", "accent2": "BE123C",
             "ink": "3F0D1A", "body": "4C1D2A", "dim": "7F4A57", "mute": "A8848D", "line": "F6C9D1"},
    "mono": {"label": "Mono", "dark": False, "bg": "F4F4F5", "panel": "E4E4E7", "accent": "52525B", "accent2": "27272A",
             "ink": "18181B", "body": "27272A", "dim": "52525B", "mute": "A1A1AA", "line": "D4D4D8"},
}
DEFAULT_THEME = {"pptx": "arch-dark", "docx": "paper"}
DEFAULT_FADE = {"pptx": 0.45, "docx": 0.82}
KINDS = ("docx", "pptx")
META_PREFIX = "nyx:"
HEX_DIGITS = set("0123456789ABCDEF")
SLIDE_SIZE = (1600, 900)
PAGE_SIZE = (1240, 1754)  # A4 at 150 dpi
BG_SHAPE = "nyx-bg-image"
SOURCE_REL = "http://neuronyx.local/relationships/background-source"
VML = "urn:schemas-microsoft-com:vml"
VML_OFFICE = "urn:schemas-microsoft-com:office:office"
# python-docx's settings may only hold these before <w:displayBackgroundShape/> (CT_Settings order)
SETTINGS_BEFORE_BG = {"writeProtection", "view", "zoom", "removePersonalInformation", "removeDateAndTime", "doNotDisplayPageBoundaries"}


# ------------------------------------------------------------------- colours
def parse_hex(value: Any) -> str:
    text = str(value or "").strip().lstrip("#").upper()
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6 or any(ch not in HEX_DIGITS for ch in text):
        raise OpError(f"{value!r} is not a colour - use #RRGGBB")
    return text


def _maybe_hex(value: Any) -> str | None:
    try:
        return parse_hex(value) if value else None
    except OpError:
        return None


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def mix(a: str, b: str, t: float) -> str:
    """t=0 -> a, t=1 -> b."""
    return "".join(f"{round(x * (1 - t) + y * t):02X}" for x, y in zip(_rgb(a), _rgb(b)))


def luminance(color: str) -> float:
    def channel(value: int) -> float:
        c = value / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(v) for v in _rgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    la, lb = luminance(a), luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


# ------------------------------------------------------------------ the model
@dataclass(frozen=True)
class Appearance:
    kind: str
    theme: str
    background: str | None = None  # custom background colour overriding the theme's
    accent: str | None = None  # custom accent colour
    image: bool = False
    fade: float = 0.45  # how much of the background colour covers the picture (0 = picture only)
    scope: str = "all"  # slides: picture on "all" slides or only the "title" slide
    prompt: str = ""  # what FLUX was asked (shown in the design dialog)
    stored: bool = True  # False = the document never had a NEURONYX design applied

    @classmethod
    def default(cls, kind: str) -> Appearance:
        return cls(kind, DEFAULT_THEME[kind], fade=DEFAULT_FADE[kind], stored=False)

    def palette(self) -> dict[str, Any]:
        base = dict(THEMES.get(self.theme) or THEMES[DEFAULT_THEME[self.kind]])
        if self.background:
            bg = self.background
            dark = contrast(bg, "FFFFFF") >= contrast(bg, "111111")  # light text reads better
            if dark:
                base.update(ink="F1F5F9", body="DCE3EB", dim="A3AFBD", mute="738091", panel=mix(bg, "FFFFFF", 0.08), line=mix(bg, "FFFFFF", 0.18))
            else:
                base.update(ink="141B24", body="1F2A37", dim="4B5868", mute="7B8794", panel=mix(bg, "000000", 0.05), line=mix(bg, "000000", 0.14))
            base.update(bg=bg, dark=dark)
            for derived in ("code_fill", "header_fill", "code_ink"):
                base.pop(derived, None)
            if contrast(base["accent"], bg) < 2.4:  # the theme accent would vanish on this colour
                options = [base["accent2"], "3FB2EF", "0E6A99", mix(bg, "FFFFFF", 0.7), mix(bg, "000000", 0.6)]
                base["accent"] = max(options, key=lambda color: contrast(color, bg))
            if contrast(base["accent2"], bg) < 2.4:
                options = [mix(base["accent"], "FFFFFF", 0.3), mix(base["accent"], "000000", 0.3), mix(bg, "FFFFFF", 0.75), mix(bg, "000000", 0.65)]
                base["accent2"] = max(options, key=lambda color: contrast(color, bg))
        if self.accent:
            base["accent"] = self.accent
            base["accent2"] = mix(self.accent, "FFFFFF" if base["dark"] else "000000", 0.3)
            for derived in ("header_fill", "code_ink"):
                base.pop(derived, None)
        base.setdefault("code_fill", base["panel"])
        base.setdefault("header_fill", mix(base["accent"], base["bg"], 0.8))
        base.setdefault("code_ink", base["accent2"] if base["dark"] else mix(base["accent"], "000000", 0.3))
        return base

    def to_meta(self) -> str:
        data: dict[str, Any] = {"t": self.theme}
        if self.background:
            data["b"] = self.background
        if self.accent:
            data["a"] = self.accent
        if self.image:
            data["i"] = 1
            data["f"] = round(self.fade, 2)
            if self.kind == "pptx" and self.scope != "all":
                data["s"] = self.scope
        prompt = self.prompt
        while True:  # core properties are limited to 255 characters
            if prompt:
                data["p"] = prompt
            text = META_PREFIX + json.dumps(data, separators=(",", ":"), ensure_ascii=False)
            if len(text) <= 250 or not prompt:
                return text
            prompt = prompt[: max(0, len(prompt) - 20)].rstrip()
            if not prompt:
                data.pop("p", None)

    @classmethod
    def from_meta(cls, kind: str, text: str | None) -> Appearance:
        if not text or not text.startswith(META_PREFIX):
            return cls.default(kind)
        try:
            data = json.loads(text[len(META_PREFIX):])
        except ValueError:
            return cls.default(kind)
        if not isinstance(data, dict):
            return cls.default(kind)
        theme = data.get("t") if data.get("t") in THEMES else DEFAULT_THEME[kind]
        try:
            fade = min(0.9, max(0.0, float(data.get("f", DEFAULT_FADE[kind]))))
        except (TypeError, ValueError):
            fade = DEFAULT_FADE[kind]
        return cls(kind, theme, _maybe_hex(data.get("b")), _maybe_hex(data.get("a")), bool(data.get("i")), fade,
                   "title" if data.get("s") == "title" else "all", str(data.get("p") or "")[:200])

    def public(self) -> dict[str, Any]:
        pal = self.palette()
        return {"theme": self.theme, "background": f"#{self.background}" if self.background else None,
                "accent": f"#{self.accent}" if self.accent else None, "image": self.image, "fade": self.fade,
                "scope": self.scope, "prompt": self.prompt, "custom": self.stored, "dark": pal["dark"],
                "palette": {k: f"#{v}" for k, v in pal.items() if isinstance(v, str) and k != "label"}}


def themes_payload() -> list[dict[str, Any]]:
    out = []
    for name, theme in THEMES.items():
        out.append({"name": name, "label": theme["label"], "dark": theme["dark"],
                    "palette": {k: f"#{v}" for k, v in theme.items() if isinstance(v, str) and k != "label"}})
    return out


def change(look: Appearance, changes: dict[str, Any]) -> Appearance:
    """Validated update. Keys: theme, background ("" clears), accent ("" clears), fade, scope, prompt, image."""
    problems = []
    updates: dict[str, Any] = {"stored": True}
    if changes.get("theme") is not None:
        if changes["theme"] not in THEMES:
            problems.append(f"unknown theme {changes['theme']!r} (have: {', '.join(THEMES)})")
        else:
            updates["theme"] = changes["theme"]
            if "background" not in changes:
                updates["background"] = None  # a new theme brings its own background colour
            if "accent" not in changes:
                updates["accent"] = None
    for key in ("background", "accent"):
        if key in changes:
            value = changes[key]
            if value in (None, ""):
                updates[key] = None
            else:
                try:
                    updates[key] = parse_hex(value)
                except OpError as exc:
                    problems.extend(exc.problems)
    if changes.get("fade") is not None:
        try:
            updates["fade"] = min(0.9, max(0.0, float(changes["fade"])))
        except (TypeError, ValueError):
            problems.append("fade must be a number between 0 and 0.9")
    if changes.get("scope") is not None:
        if changes["scope"] not in ("all", "title"):
            problems.append("scope must be 'all' or 'title'")
        else:
            updates["scope"] = changes["scope"]
    if "prompt" in changes:
        updates["prompt"] = " ".join(str(changes["prompt"] or "").split())[:200]
    if "image" in changes:
        updates["image"] = bool(changes["image"])
    if problems:
        raise OpError(problems)
    return replace(look, **updates)


# ------------------------------------------------------------------ pictures
def prepare_picture(raw: bytes, kind: str) -> bytes:
    """Crop to the slide / page shape and re-encode as JPEG (the original, not blended)."""
    from PIL import Image, ImageOps

    size = SLIDE_SIZE if kind == "pptx" else PAGE_SIZE
    with Image.open(io.BytesIO(raw)) as img:
        if img.format == "JPEG" and img.size == size and img.mode == "RGB":
            return raw  # already prepared: re-encoding on every edit would slowly degrade it
        img.load()
        picture = ImageOps.fit(img.convert("RGB"), size, method=Image.Resampling.LANCZOS)
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=88, optimize=True, progressive=True)
    return out.getvalue()


def blend_picture(source: bytes, color: str, fade: float) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(source)) as img:
        picture = img.convert("RGB")
    if fade > 0:
        picture = Image.blend(picture, Image.new("RGB", picture.size, "#" + color), fade)
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=86, optimize=True, progressive=True)
    return out.getvalue()


def _ref_count(element, rid: str) -> int:
    count = 0
    for node in element.iter():
        for name, value in node.attrib.items():
            if value == rid and name.startswith("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"):
                count += 1
    return count


# ------------------------------------------------------------------ reading
def read(kind: str, data: bytes) -> Appearance:
    if kind == "pptx":
        from pptx import Presentation

        doc = Presentation(io.BytesIO(data))
        look = Appearance.from_meta(kind, doc.core_properties.category)
        has_image = any(shape.name == BG_SHAPE for slide in doc.slides for shape in slide.shapes)
    elif kind == "docx":
        from docx import Document

        doc = Document(io.BytesIO(data))
        look = Appearance.from_meta(kind, doc.core_properties.category)
        has_image = _docx_fill_rid(doc) is not None
    else:
        raise OpError(f"{kind} files have no appearance")
    return replace(look, image=look.image and has_image)


def picture_source(kind: str, data: bytes) -> tuple[bytes | None, bool]:
    """(picture, is_original). Slides always keep the original; Word keeps it in a private part, but a
    document re-saved by another editor may only have the blended page background left."""
    if kind == "pptx":
        from pptx import Presentation

        prs = Presentation(io.BytesIO(data))
        for slide in prs.slides:
            for shape in slide.shapes:
                if shape.name == BG_SHAPE:
                    return shape.image.blob, True
        return None, False
    if kind == "docx":
        from docx import Document

        doc = Document(io.BytesIO(data))
        for rel in doc.part.rels.values():
            if rel.reltype == SOURCE_REL and not rel.is_external:
                return rel.target_part.blob, True
        rid = _docx_fill_rid(doc)
        return (doc.part.related_parts[rid].blob, False) if rid else (None, False)
    return None, False


def background_picture(kind: str, data: bytes, *, original: bool = True) -> bytes | None:
    """The picture to show: slides -> the original (the page adds the fade); Word -> the blended page."""
    if kind == "docx" and not original:
        from docx import Document

        doc = Document(io.BytesIO(data))
        rid = _docx_fill_rid(doc)
        return doc.part.related_parts[rid].blob if rid else None
    return picture_source(kind, data)[0]


def picture_mime(blob: bytes) -> str:
    return "image/png" if blob[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"


# ------------------------------------------------------------------ applying
def apply(kind: str, data: bytes, look: Appearance, picture: bytes | None) -> bytes:
    """Apply ``look`` to the document. ``picture`` is the ORIGINAL background picture (any image format) or
    None for no picture. Returns the new document bytes."""
    if look.image and picture is None:
        raise OpError("a background picture is required for this design")
    source = prepare_picture(picture, kind) if look.image and picture is not None else None
    if kind == "pptx":
        return _apply_pptx(data, look, source)
    if kind == "docx":
        return _apply_docx(data, look, source)
    raise OpError(f"{kind} files have no appearance")


def restyle(kind: str, data: bytes, changes: dict[str, Any], picture: bytes | None = None, *,
            remove_picture: bool = False) -> tuple[bytes, Appearance]:
    """Change the design (theme / colours / fade / scope / prompt) and the picture: a new one, removed, or kept."""
    if kind not in KINDS:
        raise OpError("only Word and PowerPoint documents have a design")
    look = change(read(kind, data), changes)
    source: bytes | None = None
    if picture is not None:
        look = replace(look, image=True)
        source = picture
    elif remove_picture:
        look = replace(look, image=False, prompt="")
    elif look.image:
        source, original = picture_source(kind, data)
        if source is None:
            look = replace(look, image=False)
        elif not original and "fade" not in changes:
            look = replace(look, fade=0.0)
    if source is None:
        look = replace(look, image=False)
    return apply(kind, data, look, source), replace(look, stored=True)


def reapply(kind: str, data: bytes, previous: bytes | None = None) -> bytes:
    """After an edit or a rebuild: re-apply the design stored in ``previous`` (or ``data``) to ``data``."""
    if kind not in KINDS:
        return data
    source = previous if previous is not None else data
    look = read(kind, source)
    if not look.stored:
        return data
    picture, original = picture_source(kind, source) if look.image else (None, False)
    if look.image and picture is None:
        look = replace(look, image=False)
    elif look.image and not original:
        look = replace(look, fade=0.0)  # only the blended page survived: never blend it twice
    return apply(kind, data, look, picture)


# ----------------------------------------------------------------- PowerPoint
def _set_alpha(color_el, alpha: float | None) -> None:
    from pptx.oxml.ns import qn
    from pptx.oxml.xmlchemy import OxmlElement

    for old in color_el.findall(qn("a:alpha")):
        color_el.remove(old)
    if alpha is not None and alpha < 1:
        node = OxmlElement("a:alpha")
        node.set("val", str(int(alpha * 100000)))
        color_el.append(node)


def _fill_shape(shape, color: str, alpha: float | None = None) -> None:
    from pptx.dml.color import RGBColor
    from pptx.oxml.ns import qn

    shape.fill.solid()
    shape.fill.fore_color.rgb = RGBColor.from_string(color)
    solid = shape._element.spPr.find(qn("a:solidFill"))
    if solid is not None:
        clr = solid.find(qn("a:srgbClr"))
        if clr is not None:
            _set_alpha(clr, alpha)


def _color_runs(shape, color: str) -> None:
    from pptx.dml.color import RGBColor

    if not shape.has_text_frame:
        return
    for paragraph in shape.text_frame.paragraphs:
        for run in paragraph.runs:
            run.font.color.rgb = RGBColor.from_string(color)


def _color_bullets(shape, pal: dict[str, Any]) -> None:
    from pptx.dml.color import RGBColor
    from pptx.oxml.ns import qn

    if not shape.has_text_frame:
        return
    for paragraph in shape.text_frame.paragraphs:
        props = paragraph._p.find(qn("a:pPr"))
        sub = False
        if props is not None:
            char = props.find(qn("a:buChar"))
            sub = char is not None and char.get("char") == "–"
            bullet_color = props.find(qn("a:buClr"))
            if bullet_color is not None:
                srgb = bullet_color.find(qn("a:srgbClr"))
                if srgb is not None:
                    srgb.set("val", pal["mute"] if sub else pal["accent"])
        for run in paragraph.runs:
            run.font.color.rgb = RGBColor.from_string(pal["dim"] if sub else pal["body"])


def _drop_unused_rel(part, rid: str | None) -> None:
    if rid and rid in part.rels and _ref_count(part._element, rid) == 0:
        part.rels.pop(rid)


def _remove_bg_pictures(slide) -> None:
    from pptx.oxml.ns import qn

    for shape in list(slide.shapes):
        if shape.name != BG_SHAPE:
            continue
        blip = shape._element.find(".//" + qn("a:blip"))
        rid = blip.get(qn("r:embed")) if blip is not None else None
        shape._element.getparent().remove(shape._element)
        _drop_unused_rel(slide.part, rid)


def _add_bg_picture(slide, picture: bytes, width: int, height: int, opacity: float) -> None:
    from pptx.oxml.ns import qn
    from pptx.oxml.xmlchemy import OxmlElement

    pic = slide.shapes.add_picture(io.BytesIO(picture), 0, 0, width, height)
    pic.name = BG_SHAPE
    element = pic._element
    tree = element.getparent()
    tree.remove(element)
    tree.insert(2, element)  # behind everything (after nvGrpSpPr + grpSpPr)
    blip = element.find(".//" + qn("a:blip"))
    if blip is not None and opacity < 1:
        amount = OxmlElement("a:alphaModFix")
        amount.set("amt", str(int(max(0.05, opacity) * 100000)))
        blip.insert(0, amount)
    locks_parent = element.find(".//" + qn("p:cNvPicPr"))
    if locks_parent is not None:
        locks = locks_parent.find(qn("a:picLocks"))
        if locks is None:
            locks = OxmlElement("a:picLocks")
            locks_parent.insert(0, locks)
        for flag in ("noGrp", "noSelect", "noRot", "noChangeAspect", "noMove", "noResize"):
            locks.set(flag, "1")
    cnv = element.find(".//" + qn("p:cNvPr"))
    if cnv is not None:
        cnv.set("descr", "Background picture (NEURONYX design)")


def _apply_pptx(data: bytes, look: Appearance, picture: bytes | None) -> bytes:
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.util import Emu

    pal = look.palette()
    prs = Presentation(io.BytesIO(data))
    width, height = prs.slide_width or Emu(12192000), prs.slide_height or Emu(6858000)
    for index, slide in enumerate(prs.slides):
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = RGBColor.from_string(pal["bg"])
        _remove_bg_pictures(slide)
        is_title = any(shape.name == "nyx-kicker" for shape in slide.shapes) or index == 0
        show_picture = picture is not None and (look.scope == "all" or is_title)
        if show_picture:
            _add_bg_picture(slide, picture, width, height, 1 - look.fade)
        dots = 0
        for shape in slide.shapes:
            name = shape.name
            if not name.startswith("nyx-") or name == BG_SHAPE:
                continue
            if name in ("nyx-deco-bar", "nyx-deco-mark"):
                _fill_shape(shape, pal["accent"])
            elif name == "nyx-deco-rule":
                _fill_shape(shape, pal["accent"] if shape.height > Emu(20000) else pal["line"])
            elif name == "nyx-deco-divider":
                _fill_shape(shape, pal["line"])
            elif name == "nyx-deco-panel":
                _fill_shape(shape, pal["panel"], 0.72 if show_picture else None)
            elif name == "nyx-deco-dot":
                row, col = divmod(dots, 4)
                _fill_shape(shape, pal["accent"] if (row + col) % 3 == 0 else pal["line"])
                dots += 1
            elif name == "nyx-kicker":
                _color_runs(shape, pal["accent2"])
            elif name == "nyx-title":
                _color_runs(shape, pal["ink"])
            elif name == "nyx-subtitle":
                _color_runs(shape, pal["dim"])
            elif name in ("nyx-date", "nyx-footer"):
                _color_runs(shape, pal["mute"])
            elif name == "nyx-number" and shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    for i, run in enumerate(paragraph.runs):
                        run.font.color.rgb = RGBColor.from_string(pal["accent2"] if i == 0 else pal["mute"])
            elif name.startswith("nyx-body"):
                _color_bullets(shape, pal)
    prs.core_properties.category = replace(look, image=picture is not None, stored=True).to_meta()
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


# ----------------------------------------------------------------------- Word
def _docx_fill_rid(doc) -> str | None:
    from docx.oxml.ns import qn

    background = doc.element.find(qn("w:background"))
    if background is None:
        return None
    for node in background.iter(f"{{{VML}}}fill"):
        rid = node.get(qn("r:id"))
        if rid:
            return rid
    return None


def _style_color(styles, name: str, color: str) -> None:
    from docx.shared import RGBColor

    try:
        style = styles[name]
    except KeyError:
        return
    style.font.color.rgb = RGBColor.from_string(color)


def _table_grid_borders(styles, color: str | None) -> None:
    from docx.oxml.ns import qn

    try:
        style = styles["Table Grid"]
    except KeyError:
        return
    borders = style.element.find(".//" + qn("w:tblBorders"))
    if borders is None:
        return
    for edge in borders:
        edge.set(qn("w:color"), color or "auto")


def _word_mapping(old: dict[str, Any], new: dict[str, Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    default = Appearance.default("docx").palette()
    for source in (default, old):
        for role in ("accent", "code_ink", "code_fill", "header_fill"):
            mapping[source[role]] = new[role]
    return mapping


def _docx_background(doc, color: str, blended: bytes | None, source: bytes | None) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.opc.part import Part
    from lxml import etree

    root = doc.element
    old_rid = _docx_fill_rid(doc)
    for node in root.findall(qn("w:background")):
        root.remove(node)
    for rid, rel in list(doc.part.rels.items()):
        if rel.reltype == SOURCE_REL:
            doc.part.rels.pop(rid)
    new_rid = None
    if blended is not None or color != "FFFFFF":
        background = OxmlElement("w:background")
        background.set(qn("w:color"), color)
        root.insert(0, background)  # must precede <w:body>; inserted first so v:/o: prefixes resolve
        if blended is not None:
            new_rid, _image = doc.part.get_or_add_image(io.BytesIO(blended))
            shape = etree.SubElement(background, f"{{{VML}}}background")
            shape.set("id", "_x0000_s1025")
            shape.set(f"{{{VML_OFFICE}}}bwmode", "white")
            shape.set(f"{{{VML_OFFICE}}}targetscreensize", "1024,768")
            fill = etree.SubElement(shape, f"{{{VML}}}fill")
            fill.set(qn("r:id"), new_rid)
            fill.set(f"{{{VML_OFFICE}}}title", "NEURONYX background")
            fill.set("recolor", "t")
            fill.set("type", "frame")
            if source is not None:  # keep the untouched original for later re-blends
                package = doc.part.package
                part = Part(package.next_partname("/word/media/nyx-bgsrc%d.jpg"), "image/jpeg", source, package)
                doc.part.relate_to(part, SOURCE_REL)
        settings = doc.settings.element
        if settings.find(qn("w:displayBackgroundShape")) is None:
            flag = OxmlElement("w:displayBackgroundShape")
            index = 0
            for child in settings:
                tag = child.tag.rsplit("}", 1)[-1]
                if tag not in SETTINGS_BEFORE_BG:
                    break
                index += 1
            settings.insert(index, flag)
    if old_rid and old_rid != new_rid:
        _drop_unused_rel(doc.part, old_rid)


def _apply_docx(data: bytes, look: Appearance, picture: bytes | None) -> bytes:
    from docx import Document
    from docx.oxml.ns import qn

    doc = Document(io.BytesIO(data))
    previous = Appearance.from_meta("docx", doc.core_properties.category)
    pal = look.palette()
    mapping = _word_mapping(previous.palette(), pal)
    styles = doc.styles
    _style_color(styles, "Normal", pal["body"])
    _style_color(styles, "Title", pal["ink"])
    _style_color(styles, "Subtitle", pal["dim"])
    for level in range(1, 10):
        _style_color(styles, f"Heading {level}", pal["accent"] if level <= 2 else pal["ink"])
    for name in ("Quote", "Intense Quote"):
        _style_color(styles, name, pal["dim"])
    _table_grid_borders(styles, pal["line"] if pal["dark"] else None)
    body = doc.element.body
    for node in body.iter(qn("w:shd")):
        fill = (node.get(qn("w:fill")) or "").upper()
        if fill in mapping:
            node.set(qn("w:fill"), mapping[fill])
    for node in body.iter(qn("w:color")):
        value = (node.get(qn("w:val")) or "").upper()
        if value in mapping:
            node.set(qn("w:val"), mapping[value])
    for borders in body.iter(qn("w:pBdr")):
        for edge in borders:
            value = (edge.get(qn("w:color")) or "").upper()
            if value in mapping:
                edge.set(qn("w:color"), mapping[value])
    blended = blend_picture(picture, pal["bg"], look.fade) if picture is not None else None
    _docx_background(doc, pal["bg"], blended, picture)
    doc.core_properties.category = replace(look, image=picture is not None, stored=True).to_meta()
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()

