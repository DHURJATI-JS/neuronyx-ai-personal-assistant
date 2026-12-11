"""HTTP Range support for media streaming (seekable audio/video), parsed without regex."""

from __future__ import annotations

import asyncio
from pathlib import Path

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

CHUNK = 256 * 1024


class RangeNotSatisfiable(ValueError):
    pass


def parse_range(header: str, size: int) -> tuple[int, int] | None:
    """Parse a single ``bytes=start-end`` range. Returns inclusive (start, end) or None."""
    if not header:
        return None
    unit, sep, spec = header.strip().partition("=")
    if not sep or unit.strip().lower() != "bytes":
        return None
    first = spec.split(",")[0].strip()
    start_text, dash, end_text = first.partition("-")
    if not dash:
        raise RangeNotSatisfiable(header)
    start_text, end_text = start_text.strip(), end_text.strip()
    if start_text == "" and end_text == "":
        raise RangeNotSatisfiable(header)
    if not (start_text.isdigit() or start_text == "") or not (end_text.isdigit() or end_text == ""):
        raise RangeNotSatisfiable(header)
    if size <= 0:
        raise RangeNotSatisfiable(header)
    if start_text == "":  # suffix range: last N bytes
        length = int(end_text)
        if length == 0:
            raise RangeNotSatisfiable(header)
        return max(0, size - length), size - 1
    start = int(start_text)
    end = int(end_text) if end_text else size - 1
    if start >= size or end < start:
        raise RangeNotSatisfiable(header)
    return start, min(end, size - 1)


async def _iter_file(path: Path, start: int, end: int):
    remaining = end - start + 1
    handle = await asyncio.to_thread(path.open, "rb")
    try:
        await asyncio.to_thread(handle.seek, start)
        while remaining > 0:
            block = await asyncio.to_thread(handle.read, min(CHUNK, remaining))
            if not block:
                break
            remaining -= len(block)
            yield block
    finally:
        await asyncio.to_thread(handle.close)


def ranged_file_response(request: Request, path: Path, mime: str, filename: str | None = None, inline: bool = True) -> Response:
    size = path.stat().st_size
    headers = {
        "accept-ranges": "bytes",
        "content-type": mime,
        "cache-control": "private, max-age=3600",
    }
    if filename:
        disposition = "inline" if inline else "attachment"
        ascii_name = "".join(ch if ch.isascii() and ch.isprintable() and ch not in '"\\' else "_" for ch in filename)
        headers["content-disposition"] = f'{disposition}; filename="{ascii_name}"'
    try:
        requested = parse_range(request.headers.get("range", ""), size)
    except RangeNotSatisfiable:
        return Response(status_code=416, headers={"content-range": f"bytes */{size}"})
    if requested is None:
        headers["content-length"] = str(size)
        return StreamingResponse(_iter_file(path, 0, size - 1) if size else iter([b""]), status_code=200, headers=headers)
    start, end = requested
    headers["content-range"] = f"bytes {start}-{end}/{size}"
    headers["content-length"] = str(end - start + 1)
    return StreamingResponse(_iter_file(path, start, end), status_code=206, headers=headers)
