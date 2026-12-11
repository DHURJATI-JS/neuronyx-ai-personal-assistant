"""Text helpers implemented with plain string scanning (this project uses no regex)."""

from __future__ import annotations

import unicodedata

ABBREVIATIONS = frozenset(
    {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e", "approx", "no", "fig", "inc", "ltd"}
)
WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}
)
FILENAME_EXTRA_OK = frozenset(" -_.()[]")


def normalize(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def words(text: str) -> list[str]:
    """Lower-cased word tokens; apostrophes inside words are kept (don't, i'm)."""
    tokens: list[str] = []
    current: list[str] = []
    lowered = normalize(text).lower()
    length = len(lowered)
    for index, ch in enumerate(lowered):
        if ch.isalnum():
            current.append(ch)
        elif ch in "'’" and current and index + 1 < length and lowered[index + 1].isalnum():
            current.append("'")
        else:
            if current:
                tokens.append("".join(current))
                current = []
    if current:
        tokens.append("".join(current))
    return tokens


def find_phrase(tokens: list[str], phrase: tuple[str, ...]) -> int:
    """Index of the first occurrence of ``phrase`` (a token tuple) in ``tokens`` or -1."""
    size = len(phrase)
    if size == 0:
        return -1
    first = phrase[0]
    for index in range(len(tokens) - size + 1):
        if tokens[index] == first and tuple(tokens[index : index + size]) == phrase:
            return index
    return -1


def has_any(tokens: list[str], phrases: list[tuple[str, ...]] | tuple[tuple[str, ...], ...]) -> bool:
    return any(find_phrase(tokens, phrase) >= 0 for phrase in phrases)


def phrase_tuple(phrase: str) -> tuple[str, ...]:
    return tuple(words(phrase))


def sentence_boundaries(text: str, final: bool = True) -> list[int]:
    """Indexes just after each sentence end. With ``final=False`` a terminator at the very end
    of the text is not trusted yet (the next streamed chunk may continue the sentence)."""
    cuts: list[int] = []
    length = len(text)
    start = 0
    for index, ch in enumerate(text):
        if ch == "\n":
            cuts.append(index + 1)
            start = index + 1
            continue
        if ch not in ".!?…":
            continue
        if index + 1 >= length:
            if final:
                cuts.append(index + 1)
            continue
        nxt = text[index + 1]
        if nxt not in " \n\t\"')”":
            continue
        if ch == ".":
            tail = text[start:index].split()
            last = tail[-1].lower() if tail else ""
            if last.rstrip(".") in ABBREVIATIONS or (len(last) == 1 and last.isalpha()):
                continue
        cuts.append(index + 1)
        start = index + 1
    return cuts


def split_sentences(text: str, min_chars: int = 18) -> list[str]:
    """Split text into speakable sentences (for streaming TTS); very short ones are merged forward."""
    sentences: list[str] = []
    previous = 0
    for cut in sentence_boundaries(text) + [len(text)]:
        piece = text[previous:cut].strip()
        if piece:
            sentences.append(piece)
        previous = cut
    merged: list[str] = []
    for piece in sentences:
        if merged and len(merged[-1]) < min_chars:
            merged[-1] = f"{merged[-1]} {piece}"
        else:
            merged.append(piece)
    return merged


class SentenceStream:
    """Feed streamed text deltas, get complete sentences as soon as they end."""

    def __init__(self, min_chars: int = 18) -> None:
        self._pending = ""
        self.min_chars = min_chars

    def feed(self, delta: str) -> list[str]:
        self._pending += delta
        cuts = sentence_boundaries(self._pending, final=False)
        if not cuts:
            return []
        head, self._pending = self._pending[: cuts[-1]], self._pending[cuts[-1]:]
        parts = split_sentences(head, self.min_chars)
        if parts and len(parts[-1]) < self.min_chars:
            # too short to speak on its own: keep it and prepend to what follows
            self._pending = parts.pop() + " " + self._pending.lstrip()
        return parts

    def flush(self) -> list[str]:
        rest = self._pending.strip()
        self._pending = ""
        return [rest] if rest else []


def strip_markdown(text: str) -> str:
    """Markdown -> plain speech text: drops code fences, emphasis markers, link urls."""
    out_lines: list[str] = []
    in_code = False
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if line.startswith("```"):
            in_code = not in_code
            if in_code:
                out_lines.append("(code block omitted)")
            continue
        if in_code:
            continue
        while line.startswith("#"):
            line = line[1:]
        line = line.strip()
        if line.startswith(("- ", "* ", "+ ")):
            line = line[2:]
        if line.startswith(">"):
            line = line[1:].strip()
        out_lines.append(_strip_inline(line))
    return "\n".join(part for part in out_lines if part).strip()


def _strip_inline(line: str) -> str:
    result: list[str] = []
    index = 0
    length = len(line)
    while index < length:
        ch = line[index]
        if ch in "*_`~":
            index += 1
            continue
        if ch == "[":
            close = line.find("]", index)
            if close > index and close + 1 < length and line[close + 1] == "(":
                end = line.find(")", close)
                if end > close:
                    result.append(line[index + 1 : close])
                    index = end + 1
                    continue
        if ch == "|":
            result.append(" ")
            index += 1
            continue
        result.append(ch)
        index += 1
    return " ".join("".join(result).split())


def safe_filename(name: str, default: str = "file", max_len: int = 120) -> str:
    """A filename safe on Windows and Linux: no separators, no reserved names, no ADS."""
    name = normalize(name).replace("\\", "/").split("/")[-1]
    cleaned: list[str] = []
    for ch in name:
        if ch.isalnum() or ch in FILENAME_EXTRA_OK:
            cleaned.append(ch)
        elif ch.isspace():
            cleaned.append(" ")
        else:
            cleaned.append("_")
    result = " ".join("".join(cleaned).split())
    result = result.strip(" .")
    while ".." in result:
        result = result.replace("..", ".")
    if not result:
        result = default
    stem, dot, ext = result.rpartition(".")
    if not dot:
        stem, ext = result, ""
    if stem.lower() in WINDOWS_RESERVED or not stem:
        stem = f"_{stem}" if stem else default
    ext = ext[:12]
    budget = max_len - (len(ext) + 1 if ext else 0)
    stem = stem[:budget].rstrip(" .") or default
    return f"{stem}.{ext}" if ext else stem


def slugify(text: str, max_len: int = 60) -> str:
    out: list[str] = []
    dash = False
    for ch in normalize(text).lower():
        if ch.isascii() and ch.isalnum():
            out.append(ch)
            dash = False
        elif not dash and out:
            out.append("-")
            dash = True
    return "".join(out).strip("-")[:max_len] or "untitled"


def estimate_tokens(text: str) -> int:
    """Cheap, conservative token estimate (~3.6 chars/token for English)."""
    return int(len(text) / 3.6) + 1


def truncate_chars(text: str, limit: int, marker: str = "…") -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(marker))].rstrip() + marker


def first_line(text: str, limit: int = 80) -> str:
    for line in text.split("\n"):
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return truncate_chars(stripped, limit)
    return ""


def extract_json_block(text: str) -> str | None:
    """Find the outermost JSON object/array in an LLM reply (handles ``` fences and prose)."""
    start = -1
    opener = ""
    for index, ch in enumerate(text):
        if ch in "{[":
            start = index
            opener = ch
            break
    if start < 0:
        return None
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        ch = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                return text[start : index + 1] if ch == closer else None
    return None


def is_email_address(value: str) -> bool:
    """Structural email check without regex (local@domain.tld, no spaces)."""
    value = value.strip()
    if len(value) > 254 or value.count("@") != 1 or any(ch.isspace() for ch in value):
        return False
    local, domain = value.split("@")
    if not local or not domain or len(local) > 64:
        return False
    if domain.startswith(".") or domain.endswith(".") or ".." in domain or "." not in domain:
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    allowed_domain = set("abcdefghijklmnopqrstuvwxyz0123456789-.")
    if any(ch not in allowed_domain for ch in domain.lower() if ch.isascii()):
        return False
    forbidden_local = set('()<>[]:;,\\"')
    return not any(ch in forbidden_local for ch in local)


def split_addresses(value: str) -> list[str]:
    parts: list[str] = []
    for chunk in value.replace(";", ",").split(","):
        item = chunk.strip()
        if "<" in item and item.endswith(">"):
            item = item[item.rfind("<") + 1 : -1].strip()
        if item:
            parts.append(item)
    return parts
