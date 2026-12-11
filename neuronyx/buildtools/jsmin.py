"""A conservative, tokenizer-based JavaScript minifier (no regular expressions).

It removes comments, indentation and blank lines and collapses whitespace,
while keeping a newline wherever Automatic Semicolon Insertion could depend on
it. Strings and template literals (including nested ``${...}``) are copied
verbatim. Regex *literals* are rejected on purpose: this project's own JS must
not use regular expressions (vendor libraries are never fed to this tool).
"""

from __future__ import annotations


class JSMinError(ValueError):
    pass


PUNCT_BEFORE_REGEX = set("(,=:[!&|?{};+-*%<>~^")
KEYWORDS_BEFORE_EXPR = {"return", "typeof", "instanceof", "in", "of", "new", "delete", "void", "throw", "case", "do", "else", "yield", "await"}
KEEP_NEWLINE_AFTER = set(")]}'\"`")
KEEP_NEWLINE_BEFORE = set("{!~+-/'\"`@#$_")


def _is_ident(ch: str) -> bool:
    return ch.isalnum() or ch in "_$#\\" or ord(ch) > 127


def _scan_string(src: str, start: int) -> int:
    quote = src[start]
    index = start + 1
    length = len(src)
    while index < length:
        ch = src[index]
        if ch == "\\":
            index += 2
            continue
        if ch == quote:
            return index + 1
        if ch == "\n":
            raise JSMinError(f"unterminated string literal at offset {start}")
        index += 1
    raise JSMinError(f"unterminated string literal at offset {start}")


def _scan_template(src: str, start: int) -> int:
    """Return the index just past the closing backtick, honouring nested ${ ... }."""
    index = start + 1
    length = len(src)
    while index < length:
        ch = src[index]
        if ch == "\\":
            index += 2
            continue
        if ch == "`":
            return index + 1
        if ch == "$" and index + 1 < length and src[index + 1] == "{":
            index = _scan_expression(src, index + 2)
            continue
        index += 1
    raise JSMinError(f"unterminated template literal at offset {start}")


def _scan_expression(src: str, start: int) -> int:
    """Scan a ${ ... } expression body; returns index past the matching '}'."""
    depth = 1
    index = start
    length = len(src)
    while index < length:
        ch = src[index]
        if ch in "'\"":
            index = _scan_string(src, index)
            continue
        if ch == "`":
            index = _scan_template(src, index)
            continue
        if ch == "/" and index + 1 < length and src[index + 1] == "/":
            end = src.find("\n", index)
            index = length if end < 0 else end
            continue
        if ch == "/" and index + 1 < length and src[index + 1] == "*":
            end = src.find("*/", index + 2)
            if end < 0:
                raise JSMinError("unterminated comment inside template expression")
            index = end + 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    raise JSMinError("unterminated template expression")


def _last_word(out: list[str]) -> str:
    chars: list[str] = []
    for piece in reversed(out):
        for ch in reversed(piece):
            if _is_ident(ch):
                chars.append(ch)
            else:
                return "".join(reversed(chars))
    return "".join(reversed(chars))


def _regex_allowed(out: list[str]) -> bool:
    """True when a '/' here would start a regex literal (not a division)."""
    tail = "".join(out[-3:]).rstrip(" \n")
    if not tail:
        return True
    last = tail[-1]
    if _is_ident(last):
        return _last_word(out) in KEYWORDS_BEFORE_EXPR
    return last in PUNCT_BEFORE_REGEX


def minify(src: str, *, allow_regex: bool = False) -> str:
    if src.startswith("﻿"):
        src = src[1:]
    out: list[str] = []
    pending_space = False
    pending_newline = False
    index = 0
    length = len(src)

    def last_char() -> str:
        for piece in reversed(out):
            if piece:
                return piece[-1]
        return ""

    def last_two() -> str:
        joined = "".join(out[-2:])
        return joined[-2:]

    def emit(token: str) -> None:
        nonlocal pending_space, pending_newline
        prev = last_char()
        first = token[0]
        if prev and (pending_newline or pending_space):
            if pending_newline and _needs_newline(prev, last_two(), first, token):
                out.append("\n")
            elif _needs_space(prev, first):
                out.append(" ")
        pending_space = False
        pending_newline = False
        out.append(token)

    while index < length:
        ch = src[index]
        nxt = src[index + 1] if index + 1 < length else ""
        if ch in " \t\r\n\f\v   ﻿":
            if ch in "\n\r  ":
                pending_newline = True
            else:
                pending_space = True
            index += 1
            continue
        if ch == "/" and nxt == "/":
            end = src.find("\n", index)
            index = length if end < 0 else end
            continue
        if ch == "/" and nxt == "*":
            end = src.find("*/", index + 2)
            if end < 0:
                raise JSMinError(f"unterminated block comment at offset {index}")
            if "\n" in src[index:end]:
                pending_newline = True
            else:
                pending_space = True
            index = end + 2
            continue
        if ch in "'\"":
            end = _scan_string(src, index)
            emit(src[index:end])
            index = end
            continue
        if ch == "`":
            end = _scan_template(src, index)
            emit(src[index:end])
            index = end
            continue
        if ch == "/" and _regex_allowed(out):
            if not allow_regex:
                line = src.count("\n", 0, index) + 1
                raise JSMinError(f"regex literal found on line {line} - this project does not use regular expressions")
            end = _scan_regex(src, index)
            emit(src[index:end])
            index = end
            continue
        if _is_ident(ch):
            start = index
            while index < length and (_is_ident(src[index]) or (src[index] == "." and src[start].isdigit() and index + 1 < length and src[index + 1].isdigit())):
                index += 1
            emit(src[start:index])
            continue
        if ch in "+-" and nxt == ch:  # keep ++/-- as one token (ASI-relevant)
            emit(ch * 2)
            index += 2
            continue
        emit(ch)
        index += 1
    return "".join(out).strip() + "\n"


def _scan_regex(src: str, start: int) -> int:
    index = start + 1
    in_class = False
    length = len(src)
    while index < length:
        ch = src[index]
        if ch == "\\":
            index += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            index += 1
            while index < length and src[index].isalpha():
                index += 1
            return index
        elif ch == "\n":
            raise JSMinError("unterminated regex literal")
        index += 1
    raise JSMinError("unterminated regex literal")


def _needs_space(prev: str, first: str) -> bool:
    if _is_ident(prev) and _is_ident(first):
        return True
    if prev == first and prev in "+-":
        return True
    if prev in "+-" and first in "+-":  # e.g. a - -b, a + ++b
        return True
    return False


def _needs_newline(prev: str, prev_two: str, first: str, token: str) -> bool:
    if token in ("++", "--") or (first in "+-" and token[:2] in ("++", "--")):
        return True
    ends_expression = _is_ident(prev) or prev in KEEP_NEWLINE_AFTER or prev_two in ("++", "--")
    if not ends_expression:
        return False
    if _is_ident(first) or first in KEEP_NEWLINE_BEFORE or first.isdigit():
        return True
    return False
