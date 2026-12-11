"""Pictures attached to chat messages, so the AI can see them.

Upload: the ORIGINAL is malware-scanned first (ClamAV + heuristics, like every upload). Only a clean original is
decoded and re-encoded with Pillow - EXIF orientation applied, every metadata block (GPS, camera serials, ICC,
comments) dropped, at most 2560 px - and only that clean copy is stored, through the normal workspace path, in
``workspace/chat-images/<yyyy-mm>/``. It shows up in Files, the AI may read it (you uploaded it and it was
scanned clean), and deleting it goes to the recycle bin like everything else.

Prompting: the newest pictures of a conversation (at most NYX_CHAT_IMAGES_PER_MESSAGE) are sent to a model that
can see - Gemma 3 on the gateway, or a cloud fallback - downscaled to NYX_CHAT_IMAGE_MODEL_PX; older pictures
are only mentioned by name so the 8K local context is not flooded.
"""

from __future__ import annotations

import asyncio
import io
import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from ..config import get_settings
from ..core.paths import get_paths, workspace
from ..core.scanner import scan_path
from ..core.sniff import sniff
from ..core.text import safe_filename
from ..db import session_scope
from ..llm.base import ImagePart
from ..models import WorkspaceFile
from ..redisx import get_redis, key
from .workspace import AI_ACCESSIBLE, WorkspaceError, read_file, store_upload

log = logging.getLogger("neuronyx.chat_images")

ACCEPTED = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif", "bmp": "image/bmp"}
STORE_PX = 2560
MAX_PIXELS = 50_000_000
THUMB_WIDTHS = (160, 360, 720)
FOLDER = "chat-images"
MB = 1024 * 1024


class ImageRejected(ValueError):
    def __init__(self, message: str, status: int = 415) -> None:
        super().__init__(message)
        self.status = status


def image_url(file_id: int, width: int | None = None) -> str:
    return f"/api/chat/images/{file_id}" + (f"?w={width}" if width else "")


# ----------------------------------------------------------------- Pillow work
def _open_checked(data: bytes):
    from PIL import Image

    img = Image.open(io.BytesIO(data))
    if img.width * img.height > MAX_PIXELS:
        img.close()
        raise ImageRejected("that picture is too large (more than 50 megapixels)", 413)
    return img


def reencode(data: bytes) -> tuple[bytes, str, int, int]:
    """Clean copy for storage: first frame, orientation applied, no metadata, <= 2560 px. (bytes, ext, w, h)."""
    from PIL import Image, ImageOps

    with _open_checked(data) as img:
        img.seek(0)  # animated GIF / WebP: the first frame
        img.load()
        frame = ImageOps.exif_transpose(img)  # bake the EXIF rotation in before the EXIF is dropped
        alpha = frame.mode in ("RGBA", "LA", "PA") or (frame.mode == "P" and "transparency" in frame.info)
        frame = frame.convert("RGBA" if alpha else "RGB")
        frame.thumbnail((STORE_PX, STORE_PX), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        if alpha:  # nothing from img.info is passed on: no text chunks, no ICC, no EXIF
            frame.save(out, "PNG", optimize=True)
            return out.getvalue(), "png", frame.width, frame.height
        frame.save(out, "JPEG", quality=90, optimize=True, progressive=True)
        return out.getvalue(), "jpg", frame.width, frame.height


def _flatten(frame):
    from PIL import Image

    if frame.mode in ("RGBA", "LA", "PA") or (frame.mode == "P" and "transparency" in frame.info):
        rgba = frame.convert("RGBA")
        flat = Image.new("RGB", rgba.size, (255, 255, 255))
        flat.paste(rgba, mask=rgba.getchannel("A"))
        return flat
    return frame.convert("RGB")


def for_model(data: bytes, max_px: int) -> bytes:
    """What the vision model gets: RGB JPEG, longest side <= max_px (transparency flattened onto white)."""
    from PIL import Image

    with _open_checked(data) as img:
        img.seek(0)
        img.load()
        frame = _flatten(img)
        frame.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        frame.save(out, "JPEG", quality=85, optimize=True)
        return out.getvalue()


def thumbnail(data: bytes, width: int) -> tuple[bytes, str]:
    from PIL import Image

    with _open_checked(data) as img:
        img.seek(0)
        img.load()
        alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
        frame = img.convert("RGBA" if alpha else "RGB")
        frame.thumbnail((width, width * 4), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        if alpha:
            frame.save(out, "PNG", optimize=True)
            return out.getvalue(), "image/png"
        frame.save(out, "JPEG", quality=82, optimize=True, progressive=True)
        return out.getvalue(), "image/jpeg"


def dimensions(data: bytes) -> tuple[int, int]:
    from PIL import Image

    with Image.open(io.BytesIO(data)) as img:
        return img.width, img.height


# --------------------------------------------------------------------- upload
def _head(path: Path, size: int = 64 * 1024) -> bytes:
    with path.open("rb") as handle:
        return handle.read(size)


async def store_chat_image(staged: Path, original_name: str) -> dict[str, Any]:
    """Scan, clean and store one staged upload. Raises ImageRejected with an HTTP status."""
    settings = get_settings()
    name = safe_filename(original_name, default="picture")
    try:
        size = staged.stat().st_size
        if size == 0:
            raise ImageRejected("that file is empty", 400)
        if size > settings.chat_image_max_mb * MB:
            raise ImageRejected(f"pictures can be at most {settings.chat_image_max_mb} MB", 413)
        sniffed = sniff(await asyncio.to_thread(_head, staged))
        if sniffed.kind not in ACCEPTED:
            extra = " (SVG can carry scripts, so it is not accepted)" if sniffed.kind == "svg" else ""
            raise ImageRejected(f"only PNG, JPEG, WebP, GIF or BMP pictures can be attached{extra}", 415)
        result = await scan_path(staged, name)
        if result.verdict != "clean":
            # hand it to the regular upload path so it is refused / quarantined with the usual records
            outcome = await store_upload(staged, name, "")
            raise ImageRejected(outcome.message, 422)
        try:
            clean, ext, width, height = await asyncio.to_thread(reencode, await asyncio.to_thread(staged.read_bytes))
        except ImageRejected:
            raise
        except Exception as exc:  # truncated / corrupt / exotic picture
            raise ImageRejected(f"that picture could not be read ({type(exc).__name__})", 422) from exc
        folder = f"{FOLDER}/{datetime.now():%Y-%m}"
        await asyncio.to_thread(workspace().mkdir, folder)
        stem = name.rpartition(".")[0] if "." in name else name
        cleaned_name = f"{safe_filename(stem, default='picture', max_len=80)}.{ext}"
        staging = get_paths().tmp / "uploads"
        staging.mkdir(parents=True, exist_ok=True)
        clean_path = staging / uuid.uuid4().hex
        await asyncio.to_thread(clean_path.write_bytes, clean)
        outcome = await store_upload(clean_path, cleaned_name, folder)
        if outcome.status != "stored" or outcome.file_id is None:
            raise ImageRejected(outcome.message, 422)
        return {
            "file_id": outcome.file_id, "name": cleaned_name, "rel_path": outcome.rel_path, "width": width, "height": height,
            "mime": "image/png" if ext == "png" else "image/jpeg", "size": len(clean),
            "url": image_url(outcome.file_id), "thumb": image_url(outcome.file_id, 360),
        }
    finally:
        try:
            staged.unlink()
        except FileNotFoundError:
            pass


# ----------------------------------------------------------------- attaching
async def records_for(ids: list[int]) -> dict[int, WorkspaceFile]:
    if not ids:
        return {}
    async with session_scope() as db:
        rows = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.id.in_(ids)))).scalars().all()
    return {row.id: row for row in rows}


async def attachments_for(ids: list[int]) -> list[dict[str, Any]]:
    """Validate the pictures of a new message (one query) and describe them for Message.meta["images"]."""
    settings = get_settings()
    unique = list(dict.fromkeys(int(i) for i in ids))
    if len(unique) > settings.chat_images_per_message:
        raise ImageRejected(f"at most {settings.chat_images_per_message} pictures per message", 400)
    records = await records_for(unique)
    out = []
    for file_id in unique:
        record = records.get(file_id)
        if record is None or record.trashed:
            raise ImageRejected(f"picture #{file_id} was not found (or is in the recycle bin)", 404)
        if record.kind != "image":
            raise ImageRejected(f"{record.rel_path} is not a picture", 415)
        if record.scan_status not in AI_ACCESSIBLE:
            raise ImageRejected(f"{record.rel_path} was not scanned clean, so the AI may not look at it", 403)
        try:
            width, height = await asyncio.to_thread(dimensions, await read_file(record))
        except Exception:
            width = height = 0
        out.append({"file_id": record.id, "name": record.rel_path.rsplit("/", 1)[-1], "rel_path": record.rel_path,
                    "mime": record.mime, "size": record.size, "width": width, "height": height})
    return out


async def model_parts(ids: list[int]) -> dict[int, ImagePart]:
    """Prepared pictures for a vision model, keyed by file id (one query; cached by content hash)."""
    settings = get_settings()
    px = settings.chat_image_model_px
    records = await records_for(ids)
    redis = get_redis()
    parts: dict[int, ImagePart] = {}
    for file_id in ids:
        record = records.get(file_id)
        if record is None or record.trashed or record.kind != "image" or record.scan_status not in AI_ACCESSIBLE:
            continue
        cache = key("chatimg", record.sha256 or str(record.id), px)
        data = await redis.get(cache)
        if data is None:
            try:
                data = await asyncio.to_thread(for_model, await read_file(record), px)
            except (WorkspaceError, OSError, ValueError) as exc:
                log.warning("picture %s could not be prepared: %s", record.rel_path, exc)
                continue
            await redis.set(cache, data, ex=3600)
        parts[file_id] = ImagePart("image/jpeg", bytes(data), record.rel_path.rsplit("/", 1)[-1])
    return parts


async def thumb_for(record: WorkspaceFile, width: int) -> tuple[bytes, str]:
    cache = key("chatthumb", record.sha256 or str(record.id), width)
    redis = get_redis()
    cached = await redis.get(cache)
    if cached is not None:
        return bytes(cached[1:]), "image/png" if cached[:1] == b"p" else "image/jpeg"
    data, mime = await asyncio.to_thread(thumbnail, await read_file(record), width)
    await redis.set(cache, (b"p" if mime == "image/png" else b"j") + data, ex=86400)
    return data, mime
