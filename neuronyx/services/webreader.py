"""Reader mode: HTML -> metadata + the main content as blocks -> Markdown (to show) and plain text (for the LLM).

Pure functions, no network, no regex, and no script ever runs: the page is parsed with lxml, every active or
interactive element (scripts, styles, frames, forms, SVG, media) and the boilerplate around the article (nav,
footer, cookie banners, share bars, ads ...) is dropped, the main content is chosen (article / main / the densest
text container) and converted. Links are resolved to absolute http(s) URLs; pictures are replaced by their alt text.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from lxml import etree
from lxml import html as lhtml

DROP_TAGS = (
    "script", "style", "noscript", "iframe", "frame", "frameset", "object", "embed", "applet", "svg", "math", "canvas",
    "template", "form", "button", "input", "select", "textarea", "option", "optgroup", "label", "link", "meta", "base",
    "dialog", "audio", "video", "source", "track", "map", "area", "picture",
)
BOILERPLATE_TAGS = ("nav", "footer", "aside")
JUNK_TOKENS = {
    "cookie", "cookies", "consent", "gdpr", "banner", "popup", "modal", "overlay", "newsletter", "subscribe",
    "subscription", "signup", "advert", "advertisement", "ad", "ads", "adslot", "sponsor", "sponsored", "promo",
    "promotion", "share", "sharing", "social", "related", "recommended", "sidebar", "comments", "comment",
    "breadcrumb", "breadcrumbs", "skip", "navbar", "toolbar", "masthead", "paywall", "outbrain", "taboola", "footer",
    # page chrome that sits inside <main> on wikis and docs sites: tables of contents, edit links, menus
    "toc", "navbox", "catlinks", "printfooter", "noprint", "editsection", "dropdown", "portlet", "interlanguage",
    "langlinks", "hatnote",
}
KEEP_TOKENS = {"article", "content", "main", "post", "entry", "story", "body", "text", "page", "column", "container", "wrapper", "layout"}
JUNK_ROLES = {"navigation", "banner", "contentinfo", "complementary", "search", "dialog", "alertdialog", "menu", "menubar", "toolbar"}
HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
BLOCK_TAGS = set(HEADINGS) | {
    "p", "ul", "ol", "pre", "blockquote", "table", "hr", "dl", "figure", "figcaption", "div", "section", "article",
    "main", "header", "address", "details", "summary", "center", "hgroup", "li", "body", "html", "img",
}
ESCAPE = set("\\`*_[]|~")
LINE_START_ESCAPE = set("#>-+=|")
MAX_MARKDOWN = 300_000
MAX_TABLE_ROWS = 80
MAX_TABLE_COLS = 12
WORDS_PER_MINUTE = 230


# ----------------------------------------------------------------- helpers
def squash(text: str | None) -> str:
    """Collapse whitespace runs to one space, keeping one leading / trailing space if there was any."""
    if not text:
        return ""
    core = " ".join(text.split())
    if not core:
        return " "
    return (" " if text[0].isspace() else "") + core + (" " if text[-1].isspace() else "")


def clean_line(text: str) -> str:
    return " ".join(text.split())


def tokens_of(el) -> set[str]:
    raw = f"{el.get('class') or ''} {el.get('id') or ''}".lower()
    words: set[str] = set()
    for word in raw.split():
        words.add(word)
        for part in word.replace("_", "-").split("-"):
            if part:
                words.add(part)
    return words


def absolute(base: str, href: str | None) -> str:
    """An absolute http(s) URL, or "" for anything else (javascript:, data:, mailto:, fragments of this page)."""
    if not href:
        return ""
    href = href.strip()
    if not href or href.startswith("#"):
        return ""
    joined = urljoin(base, href)
    parts = urlsplit(joined)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    return joined.split("#", 1)[0] if parts.fragment else joined


def _drop(el) -> None:
    """Remove an element but keep the text that follows it."""
    parent = el.getparent()
    if parent is None:
        return
    tail = el.tail
    if tail:
        previous = el.getprevious()
        if previous is not None:
            previous.tail = (previous.tail or "") + tail
        else:
            parent.text = (parent.text or "") + tail
    parent.remove(el)


def _text_len(el) -> int:
    return len(clean_line(el.text_content()))


def _link_density(el) -> float:
    total = _text_len(el)
    if not total:
        return 0.0
    linked = sum(_text_len(a) for a in el.iter("a"))
    return min(1.0, linked / total)


def _hidden(el) -> bool:
    if el.get("hidden") is not None or (el.get("aria-hidden") or "").lower() == "true":
        return True
    style = "".join((el.get("style") or "").lower().split())
    return "display:none" in style or "visibility:hidden" in style


# ------------------------------------------------------------------ cleaning
def language_menus(doc) -> list:
    """Lists that are mostly links to other-language versions of the page (lang / hreflang on the links)."""
    counts: dict[Any, int] = {}
    for link in doc.xpath("//a[@hreflang or @lang]"):
        holder = next((a for a in link.iterancestors() if isinstance(a.tag, str) and a.tag.lower() in ("ul", "ol", "menu", "dl")), None)
        if holder is not None:
            counts[holder] = counts.get(holder, 0) + 1
    return [holder for holder, count in counts.items() if count >= 5 and count >= 0.6 * len(holder.xpath(".//a"))]


def clean(doc) -> None:
    for comment in list(doc.iter(etree.Comment, etree.ProcessingInstruction)):
        _drop(comment)
    for el in list(doc.iter(*DROP_TAGS)):
        _drop(el)
    for menu in language_menus(doc):
        _drop(menu)
    total = max(1, _text_len(doc))
    for el in list(doc.iter()):
        if not isinstance(el.tag, str) or el.getparent() is None:
            continue
        tag = el.tag.lower()
        if tag in ("html", "body", "article", "main"):
            continue
        inside_article = any(isinstance(a.tag, str) and a.tag.lower() in ("article", "main") for a in el.iterancestors())
        if tag in BOILERPLATE_TAGS or (tag == "header" and not inside_article):
            _drop(el)
            continue
        if _hidden(el) or (el.get("role") or "").lower() in JUNK_ROLES:
            _drop(el)
            continue
        words = tokens_of(el)
        if words & JUNK_TOKENS and not words & KEEP_TOKENS and _text_len(el) < total * 0.25:
            _drop(el)


def main_node(doc):
    """article -> main / role=main -> the container whose paragraphs carry the most (non-link) text."""
    body = doc.find("body") if doc.find("body") is not None else doc
    total = _text_len(body)
    for path in ("//article", "//main | //*[@role='main']"):
        found = [el for el in doc.xpath(path) if _text_len(el) >= 200]
        if found:
            best = max(found, key=_text_len)
            if _text_len(best) >= max(200, total * 0.2):
                return best
    scores: dict[Any, float] = {}
    for p in doc.iter("p", "pre", "blockquote", "li", "td"):
        length = _text_len(p)
        if length < 25:
            continue
        value = length * (1.0 - _link_density(p)) + 10
        parent = p.getparent()
        if parent is None:
            continue
        scores[parent] = scores.get(parent, 0.0) + value
        grand = parent.getparent()
        if grand is not None:
            scores[grand] = scores.get(grand, 0.0) + value / 2
    if scores:
        best = max(scores, key=lambda el: scores[el])
        if _text_len(best) >= min(140, total):
            return best
    return body


# ---------------------------------------------------------------- conversion
def _inline(el, base: str) -> list[tuple]:
    parts: list[tuple] = []
    if el.text:
        parts.append(("text", el.text))
    for child in el:
        if isinstance(child.tag, str):
            parts.extend(_inline_node(child, base))
        if child.tail:
            parts.append(("text", child.tail))
    return parts


def _inline_node(el, base: str) -> list[tuple]:
    tag = el.tag.lower()
    if tag in ("strong", "b"):
        return [("strong", _inline(el, base))]
    if tag in ("em", "i", "cite", "dfn"):
        return [("em", _inline(el, base))]
    if tag in ("code", "kbd", "samp", "tt", "var"):
        return [("code", el.text_content())]
    if tag == "a":
        href = absolute(base, el.get("href"))
        inner = _inline(el, base)
        if _has_link(inner):  # e.g. <a href="File:..."><img></a>: Markdown links cannot nest - keep the inner one
            return inner
        return [("link", inner, href)] if href else inner
    if tag == "br":
        return [("br",)]
    if tag == "img":
        return _picture(el, base)
    if tag in BLOCK_TAGS:  # a block inside inline content: keep its words, separated
        return [("text", " ")] + _inline(el, base) + [("text", " ")]
    return _inline(el, base)


def _has_link(parts: list[tuple]) -> bool:
    for part in parts:
        if part[0] == "link":
            return True
        if part[0] in ("em", "strong") and _has_link(part[1]):
            return True
    return False


def _picture(el, base: str) -> list[tuple]:
    """Pictures are never loaded into the page: they become a link to the picture (open / save it on purpose)."""
    alt = clean_line(el.get("alt") or "")
    src = absolute(base, el.get("src") or el.get("data-src"))
    label = [("text", f"image: {alt or 'picture'}")]  # no brackets: they cannot nest inside a Markdown link label
    if src:
        return [("em", [("link", label, src)])]
    return [("em", label)] if alt else []


def _has_text(parts: list[tuple]) -> bool:
    for part in parts:
        if part[0] in ("text", "code") and part[1].strip():
            return True
        if part[0] in ("strong", "em") and _has_text(part[1]):
            return True
        if part[0] == "link" and (_has_text(part[1]) or part[2]):
            return True
    return False


def _lang(el) -> str:
    for node in (el, *el.iter("code")):
        for word in (node.get("class") or "").split():
            for prefix in ("language-", "lang-"):
                if word.startswith(prefix) and word[len(prefix):].isalnum():
                    return word[len(prefix):].lower()
    return ""


def _list(el, base: str) -> dict:
    items = []
    for li in el:
        if not isinstance(li.tag, str) or li.tag.lower() != "li":
            continue
        own: list[tuple] = []
        subs: list[list[tuple]] = []
        if li.text:
            own.append(("text", li.text))
        for child in li:
            if not isinstance(child.tag, str):
                pass
            elif child.tag.lower() in ("ul", "ol"):
                for sub in child.iter("li"):
                    text = _inline(sub, base)
                    if _has_text(text):
                        subs.append(text)
            else:
                own.extend(_inline_node(child, base))
            if child.tail:
                own.append(("text", child.tail))
        if _has_text(own) or subs:
            items.append({"inl": own, "sub": subs})
    return {"t": "list", "ordered": el.tag.lower() == "ol", "items": items}


def _table(el, base: str) -> list[dict]:
    rows = []
    for tr in el.iter("tr"):
        cells = [_inline(cell, base) for cell in tr if isinstance(cell.tag, str) and cell.tag.lower() in ("td", "th")]
        if cells:
            rows.append(cells[:MAX_TABLE_COLS])
    width = max((len(r) for r in rows), default=0)
    nested = sum(1 for _ in el.iter("table")) > 1
    if not rows or width < 2 or nested:  # a layout table: treat it as a container
        return blocks(el, base)
    return [{"t": "table", "rows": rows[:MAX_TABLE_ROWS]}]


def _block(el, base: str, depth: int) -> list[dict]:
    tag = el.tag.lower()
    if tag in HEADINGS:
        inline = _inline(el, base)
        return [{"t": "h", "level": HEADINGS[tag], "inl": inline}] if _has_text(inline) else []
    if tag in ("p", "address", "summary", "li"):
        inline = _inline(el, base)
        return [{"t": "p", "inl": inline}] if _has_text(inline) else []
    if tag in ("ul", "ol"):
        found = _list(el, base)
        return [found] if found["items"] else []
    if tag == "pre":
        text = el.text_content().strip("\n")
        return [{"t": "code", "lang": _lang(el), "text": text}] if text.strip() else []
    if tag == "blockquote":
        inner = blocks(el, base, depth + 1)
        return [{"t": "quote", "blocks": inner}] if inner else []
    if tag == "table":
        return _table(el, base)
    if tag == "hr":
        return [{"t": "hr"}]
    if tag == "figcaption":
        inline = _inline(el, base)
        return [{"t": "p", "inl": [("em", inline)]}] if _has_text(inline) else []
    if tag == "img":
        parts = _picture(el, base)
        return [{"t": "p", "inl": parts}] if parts else []
    if tag == "dl":
        out = []
        for child in el:
            if isinstance(child.tag, str) and child.tag.lower() == "dt":
                out.append({"t": "p", "inl": [("strong", _inline(child, base))]})
            elif isinstance(child.tag, str) and child.tag.lower() == "dd":
                out.append({"t": "p", "inl": _inline(child, base)})
        return out
    if depth > 60:
        inline = _inline(el, base)
        return [{"t": "p", "inl": inline}] if _has_text(inline) else []
    return blocks(el, base, depth + 1)


def blocks(el, base: str, depth: int = 0) -> list[dict]:
    out: list[dict] = []
    buffer: list[tuple] = []

    def flush() -> None:
        if _has_text(buffer):
            out.append({"t": "p", "inl": list(buffer)})
        buffer.clear()

    if el.text:
        buffer.append(("text", el.text))
    for child in el:
        if isinstance(child.tag, str):
            if child.tag.lower() in BLOCK_TAGS:
                flush()
                out.extend(_block(child, base, depth))
            else:
                buffer.extend(_inline_node(child, base))
        if child.tail:
            buffer.append(("text", child.tail))
    flush()
    return out


# ------------------------------------------------------------------ rendering
def escape(text: str) -> str:
    return "".join("\\" + ch if ch in ESCAPE else ch for ch in text)


def _href(url: str) -> str:
    return quote(url, safe=":/?#[]@!$&'*+,;=%~-._")


def _wrap(marker: str, inner: str) -> str:
    core = inner.strip()
    if not core:
        return inner
    return (" " if inner[:1].isspace() else "") + marker + core + marker + (" " if inner[-1:].isspace() else "")


def md_inline(parts: list[tuple]) -> str:
    out: list[str] = []
    for part in parts:
        kind = part[0]
        if kind == "text":
            out.append(escape(squash(part[1])))
        elif kind == "strong":
            out.append(_wrap("**", md_inline(part[1])))
        elif kind == "em":
            out.append(_wrap("*", md_inline(part[1])))
        elif kind == "code":
            code = clean_line(part[1]).replace("`", "'")
            if code:
                out.append(f"`{code}`")
        elif kind == "link":
            label = clean_line(md_inline(part[1])) or escape(part[2])
            out.append(f"[{label}]({_href(part[2])})")
        elif kind == "br":
            out.append("\n")
    return "\n".join(clean_line(line) for line in "".join(out).split("\n")).strip("\n")


def text_inline(parts: list[tuple]) -> str:
    out: list[str] = []
    for part in parts:
        kind = part[0]
        if kind in ("text", "code"):
            out.append(squash(part[1]))
        elif kind in ("strong", "em"):
            out.append(text_inline(part[1]))
        elif kind == "link":
            out.append(text_inline(part[1]))
        elif kind == "br":
            out.append("\n")
    return "\n".join(clean_line(line) for line in "".join(out).split("\n")).strip("\n")


def _guard(line: str) -> str:
    """Escape what would otherwise start a block (heading, quote, list, table, fence)."""
    if not line:
        return line
    if line[0] in LINE_START_ESCAPE or line.startswith("```"):
        return "\\" + line
    digits = 0
    while digits < len(line) and line[digits].isdigit():
        digits += 1
    if digits and line[digits:digits + 2] in (". ", ") "):
        return line[:digits] + "\\" + line[digits:]
    return line


def to_markdown(items: list[dict]) -> str:
    chunks: list[str] = []
    for block in items:
        kind = block["t"]
        if kind == "h":
            chunks.append("#" * block["level"] + " " + md_inline(block["inl"]).replace("\n", " "))
        elif kind == "p":
            chunks.append("\n".join(_guard(line) for line in md_inline(block["inl"]).split("\n")))
        elif kind == "list":
            lines = []
            for index, item in enumerate(block["items"], start=1):
                marker = f"{index}." if block["ordered"] else "-"
                lines.append(f"{marker} {md_inline(item['inl']).replace(chr(10), ' ') or ' '}")
                for sub in item["sub"]:
                    lines.append(f"  - {md_inline(sub).replace(chr(10), ' ')}")
            chunks.append("\n".join(lines))
        elif kind == "code":
            chunks.append(f"```{block['lang']}\n{block['text'].replace('```', '` ` `')}\n```")
        elif kind == "quote":
            inner = to_markdown(block["blocks"])
            chunks.append("\n".join("> " + line if line else ">" for line in inner.split("\n")))
        elif kind == "table":
            rows = block["rows"]
            width = max(len(r) for r in rows)

            def row_md(row: list) -> str:
                cells = [md_inline(cell).replace("\n", " ") for cell in row] + [""] * (width - len(row))
                return "| " + " | ".join(cells) + " |"

            chunks.append("\n".join([row_md(rows[0]), "| " + " | ".join(["---"] * width) + " |", *[row_md(r) for r in rows[1:]]]))
        elif kind == "hr":
            chunks.append("---")
    return "\n\n".join(c for c in chunks if c.strip())


def to_text(items: list[dict]) -> str:
    chunks: list[str] = []
    for block in items:
        kind = block["t"]
        if kind == "h":
            chunks.append("#" * block["level"] + " " + text_inline(block["inl"]).replace("\n", " "))
        elif kind == "p":
            chunks.append(text_inline(block["inl"]))
        elif kind == "list":
            lines = []
            for index, item in enumerate(block["items"], start=1):
                lines.append(f"{f'{index}.' if block['ordered'] else '-'} {text_inline(item['inl']).replace(chr(10), ' ')}")
                lines += [f"  - {text_inline(sub).replace(chr(10), ' ')}" for sub in item["sub"]]
            chunks.append("\n".join(lines))
        elif kind == "code":
            chunks.append(block["text"][:4000])
        elif kind == "quote":
            chunks.append("\n".join("> " + line for line in to_text(block["blocks"]).split("\n")))
        elif kind == "table":
            chunks.append("\n".join(" | ".join(text_inline(cell).replace("\n", " ") for cell in row) for row in block["rows"]))
        elif kind == "hr":
            chunks.append("---")
    return "\n\n".join(c for c in chunks if c.strip())


# --------------------------------------------------------------------- entry
def _meta(doc, *names: str) -> str:
    for name in names:
        for el in doc.iter("meta"):
            if (el.get("property") or el.get("name") or "").lower() == name and el.get("content"):
                return clean_line(el.get("content"))
    return ""


def _strip_prolog(text: str) -> str:
    stripped = text.lstrip("﻿ \t\r\n")
    if stripped.startswith("<?xml"):
        end = stripped.find("?>")
        if end >= 0:
            return stripped[end + 2:]
    return text


def stats(plain: str) -> dict[str, int]:
    words = len(plain.split())
    return {"words": words, "reading_minutes": max(1, round(words / WORDS_PER_MINUTE)) if words else 0}


def read_html(html_text: str, url: str, drop: Any = None) -> dict[str, Any]:
    """Reader view of an HTML page: {title, site, description, lang, markdown, text, words, reading_minutes, links}.
    ``drop(doc)`` may remove elements first (the ad / component blocker's element-hiding rules)."""
    try:
        doc = lhtml.document_fromstring(_strip_prolog(html_text) or "<html></html>")
    except (etree.ParserError, ValueError):
        doc = lhtml.document_fromstring("<html><body></body></html>")
    base = url
    base_el = doc.find(".//base")
    if base_el is not None and base_el.get("href"):
        base = absolute(url, base_el.get("href")) or url
    title = _meta(doc, "og:title", "twitter:title") or clean_line(doc.findtext(".//title") or "")
    description = _meta(doc, "description", "og:description", "twitter:description")
    site = _meta(doc, "og:site_name") or (urlsplit(url).hostname or "").removeprefix("www.")
    lang = (doc.get("lang") or "").strip()[:20]
    if drop is not None:
        drop(doc)
    clean(doc)
    node = main_node(doc)
    items = blocks(node, base)
    if not title:
        first = next((b for b in items if b["t"] == "h"), None)
        title = text_inline(first["inl"]) if first else site
    if items and items[0]["t"] == "h" and items[0]["level"] <= 2:
        heading = text_inline(items[0]["inl"]).strip()
        if heading and (heading.lower() == title.lower() or title.lower().startswith(heading.lower())):
            title = heading  # "Headline | Site" -> "Headline"; the heading is shown as the title, not twice
            items = items[1:]
    markdown = to_markdown(items)
    plain = to_text(items)
    truncated = len(markdown) > MAX_MARKDOWN
    links = sum(1 for _ in node.iter("a"))
    return {"title": title[:300] or url, "site": site[:120], "description": description[:500], "lang": lang,
            "markdown": markdown[:MAX_MARKDOWN], "text": plain[:MAX_MARKDOWN], "truncated": truncated, "links": links,
            **stats(plain)}


CODE_TYPES = {
    "application/json": "json", "application/ld+json": "json", "text/xml": "xml", "application/xml": "xml",
    "text/css": "css", "text/javascript": "javascript", "application/javascript": "javascript", "text/csv": "csv",
    "text/x-python": "python", "application/x-yaml": "yaml", "text/yaml": "yaml",
}


def read_text(text: str, url: str, mime: str) -> dict[str, Any]:
    """Plain text and code-like documents (JSON is pretty-printed). Shown, never executed."""
    name = (urlsplit(url).path.rsplit("/", 1)[-1] or urlsplit(url).hostname or url)[:200]
    lang = CODE_TYPES.get(mime, "")
    if lang == "json":
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except ValueError:
            pass
    if lang:
        body = text[:MAX_MARKDOWN].replace("```", "` ` `")
        markdown = f"```{lang}\n{body}\n```"
        plain = text[:MAX_MARKDOWN]
    else:
        paragraphs = [p.strip("\n") for p in text.replace("\r\n", "\n").split("\n\n") if p.strip()]
        markdown = "\n\n".join("\n".join(_guard(escape(line.rstrip())) for line in p.split("\n")) for p in paragraphs)[:MAX_MARKDOWN]
        plain = "\n\n".join(paragraphs)[:MAX_MARKDOWN]
    return {"title": name, "site": (urlsplit(url).hostname or "").removeprefix("www."), "description": "", "lang": "",
            "markdown": markdown, "text": plain, "truncated": len(text) > MAX_MARKDOWN, "links": 0, **stats(plain)}


# --------------------------------------------------------------- web search
def _has_class(name: str) -> str:
    return f"contains(concat(' ', normalize-space(@class), ' '), ' {name} ')"


def search_target(href: str | None) -> str:
    """DuckDuckGo wraps results as //duckduckgo.com/l/?uddg=<url>: unwrap them."""
    if not href:
        return ""
    full = urljoin("https://duckduckgo.com/", href.strip())
    parts = urlsplit(full)
    if parts.path.startswith("/l/") and (parts.hostname or "").endswith("duckduckgo.com"):
        full = (parse_qs(parts.query).get("uddg") or [""])[0]
    return full if urlsplit(full).scheme in ("http", "https") else ""


def read_search(html_text: str, limit: int = 20) -> list[dict[str, str]]:
    """Results of a DuckDuckGo HTML search page (ads skipped)."""
    try:
        doc = lhtml.document_fromstring(_strip_prolog(html_text) or "<html></html>")
    except (etree.ParserError, ValueError):
        return []
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for result in doc.xpath(f"//div[{_has_class('result')}]"):
        if "result--ad" in (result.get("class") or "").split():
            continue
        anchors = result.xpath(f".//a[{_has_class('result__a')}]")
        if not anchors:
            continue
        url = search_target(anchors[0].get("href"))
        if not url or url in seen:
            continue
        seen.add(url)
        snippet = result.xpath(f".//*[{_has_class('result__snippet')}]")
        results.append({"title": clean_line(anchors[0].text_content())[:300] or url, "url": url,
                        "snippet": clean_line(snippet[0].text_content())[:500] if snippet else ""})
        if len(results) >= limit:
            break
    return results
