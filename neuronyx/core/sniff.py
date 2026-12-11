"""Content sniffing by magic bytes (never trust the extension or the browser's MIME)."""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Sniffed:
    kind: str  # docx | xlsx | pptx | zip | pdf | png | jpeg | ... | text | binary | exe
    mime: str
    family: str  # image | audio | video | office | document | archive | text | executable | binary


OOXML = {
    "word/": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "xl/": ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "ppt/": ("pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
}


def _ooxml_kind(data: bytes) -> Sniffed | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
    except (zipfile.BadZipFile, ValueError, OSError):
        return None
    if "[Content_Types].xml" not in names:
        return None
    for prefix, (kind, mime) in OOXML.items():
        if any(name.startswith(prefix) for name in names):
            return Sniffed(kind, mime, "office")
    return None


def _looks_text(data: bytes) -> bool:
    sample = data[:8192]
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError as exc:
        # a multi-byte character may be cut at the sample boundary
        return exc.start >= len(sample) - 4


def sniff(data: bytes) -> Sniffed:
    head = data[:64]
    if head.startswith(b"MZ"):
        return Sniffed("exe", "application/x-msdownload", "executable")
    if head.startswith(b"\x7fELF"):
        return Sniffed("elf", "application/x-elf", "executable")
    if head[:4] in (b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe"):
        return Sniffed("macho", "application/x-mach-binary", "executable")
    if head.startswith(b"%PDF-"):
        return Sniffed("pdf", "application/pdf", "document")
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return Sniffed("png", "image/png", "image")
    if head.startswith(b"\xff\xd8\xff"):
        return Sniffed("jpeg", "image/jpeg", "image")
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return Sniffed("gif", "image/gif", "image")
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return Sniffed("webp", "image/webp", "image")
    if head.startswith(b"BM") and len(data) > 26:
        return Sniffed("bmp", "image/bmp", "image")
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return Sniffed("wav", "audio/wav", "audio")
    if head.startswith(b"RIFF") and head[8:12] == b"AVI ":
        return Sniffed("avi", "video/x-msvideo", "video")
    if head.startswith(b"OggS"):
        return Sniffed("ogg", "audio/ogg", "audio")
    if head.startswith(b"fLaC"):
        return Sniffed("flac", "audio/flac", "audio")
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return Sniffed("mp3", "audio/mpeg", "audio")
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"M4A ", b"M4B ", b"M4P "):
            return Sniffed("m4a", "audio/mp4", "audio")
        if brand == b"qt  ":
            return Sniffed("mov", "video/quicktime", "video")
        return Sniffed("mp4", "video/mp4", "video")
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        if b"webm" in data[:4096]:
            return Sniffed("webm", "video/webm", "video")
        return Sniffed("mkv", "video/x-matroska", "video")
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return Sniffed("ole", "application/x-ole-storage", "office")
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        office = _ooxml_kind(data)
        if office is not None:
            return office
        return Sniffed("zip", "application/zip", "archive")
    if head.startswith(b"\x1f\x8b"):
        return Sniffed("gz", "application/gzip", "archive")
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return Sniffed("7z", "application/x-7z-compressed", "archive")
    if head.startswith(b"Rar!\x1a\x07"):
        return Sniffed("rar", "application/vnd.rar", "archive")
    if _looks_text(data):
        lowered = data[:2048].lstrip().lower()
        if lowered.startswith(b"<svg") or (lowered.startswith(b"<?xml") and b"<svg" in lowered):
            return Sniffed("svg", "image/svg+xml", "image")
        if lowered.startswith(b"<!doctype html") or lowered.startswith(b"<html"):
            return Sniffed("html", "text/html", "text")
        if lowered.startswith(b"#!"):
            return Sniffed("script", "text/x-script", "executable")
        return Sniffed("text", "text/plain", "text")
    return Sniffed("binary", "application/octet-stream", "binary")


EXTENSION_FAMILY = {
    "docx": "docx", "xlsx": "xlsx", "pptx": "pptx", "docm": "docx", "xlsm": "xlsx", "pptm": "pptx",
    "pdf": "pdf", "png": "png", "jpg": "jpeg", "jpeg": "jpeg", "gif": "gif", "webp": "webp", "bmp": "bmp",
    "wav": "wav", "mp3": "mp3", "ogg": "ogg", "oga": "ogg", "opus": "ogg", "flac": "flac", "m4a": "m4a",
    "mp4": "mp4", "m4v": "mp4", "mov": "mov", "webm": "webm", "mkv": "mkv", "avi": "avi",
    "zip": "zip", "gz": "gz", "7z": "7z", "rar": "rar", "svg": "svg", "html": "html", "htm": "html",
    "exe": "exe", "dll": "exe", "scr": "exe", "sys": "exe",
}
TEXT_EXTENSIONS = frozenset(
    {"txt", "md", "csv", "tsv", "json", "log", "py", "js", "ts", "css", "yaml", "yml", "toml", "ini", "xml", "sql",
     "java", "c", "cpp", "h", "rs", "go", "rb", "php", "sh", "ps1", "bat", "cmd", "html", "htm", "svg", "jsx", "tsx"}
)


def extension(name: str) -> str:
    _, dot, ext = name.rpartition(".")
    return ext.lower() if dot else ""


def extension_mismatch(name: str, sniffed: Sniffed) -> bool:
    ext = extension(name)
    if not ext:
        return False
    if ext in TEXT_EXTENSIONS:
        return sniffed.family not in ("text", "image") and sniffed.kind != "svg"
    expected = EXTENSION_FAMILY.get(ext)
    if expected is None:
        return False
    if expected == sniffed.kind:
        return False
    # mp4/m4a/mov share the ISO-BMFF container; mkv/webm share Matroska
    containers = ({"mp4", "m4a", "mov"}, {"mkv", "webm"}, {"ogg"})
    return not any(expected in group and sniffed.kind in group for group in containers)
