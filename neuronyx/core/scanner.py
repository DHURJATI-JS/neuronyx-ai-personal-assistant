"""Malware scanning: ClamAV (clamd INSTREAM over TCP) + built-in heuristics.

Heuristics run on every file even when ClamAV is reachable, so the app keeps a
meaningful safety net on machines without the ClamAV container. Scanning is a
risk-reduction measure, never a guarantee (see the legal page).
"""

from __future__ import annotations

import asyncio
import io
import struct
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from ..config import get_settings
from .sandbox import sha256_bytes
from .sniff import Sniffed, extension, extension_mismatch, sniff

EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"

BLOCKED_EXTENSIONS = frozenset(
    {"exe", "dll", "scr", "com", "pif", "cpl", "msi", "msp", "msc", "lnk", "hta", "vbs", "vbe", "jse", "wsf",
     "wsh", "gadget", "reg", "inf", "jar", "apk", "app", "dmg", "sys", "drv", "ocx", "appx", "msix", "iso", "img",
     "vhd", "vhdx", "xll", "xlam", "ppam", "docm", "dotm", "xlsm", "xltm", "pptm", "potm", "sldm"}
)
PDF_DANGER = (b"/JavaScript", b"/JS ", b"/JS(", b"/JS<", b"/Launch", b"/EmbeddedFile", b"/RichMedia", b"/XFA")
SCRIPT_MARKERS = (b"<script", b"javascript:", b"onload=", b"onerror=", b"onclick=", b"onmouseover=", b"<iframe", b"<foreignobject")
ZIP_MAX_TOTAL = 2 * 1024**3
ZIP_MAX_RATIO = 200
ZIP_MAX_ENTRIES = 5000
CHUNK = 64 * 1024


@dataclass(slots=True)
class ScanResult:
    verdict: str  # clean | suspicious | infected | error
    engine: str
    findings: list[str] = field(default_factory=list)
    sha256: str = ""
    sniffed_kind: str = ""
    mime: str = "application/octet-stream"

    @property
    def safe(self) -> bool:
        return self.verdict == "clean"

    def summary(self) -> str:
        return "; ".join(self.findings) if self.findings else "no threats found"


# ------------------------------------------------------------------ ClamAV
async def _clamd_open():
    settings = get_settings()
    return await asyncio.wait_for(
        asyncio.open_connection(settings.clamav_host, settings.clamav_port), timeout=3.0
    )


async def clamav_ping() -> bool:
    settings = get_settings()
    if not settings.clamav_enabled:
        return False
    try:
        reader, writer = await _clamd_open()
    except (OSError, asyncio.TimeoutError):
        return False
    try:
        writer.write(b"zPING\0")
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(64), timeout=3.0)
        return reply.strip(b"\0").strip() == b"PONG"
    except (OSError, asyncio.TimeoutError):
        return False
    finally:
        writer.close()


async def _clamav_stream(chunks) -> tuple[str, str]:
    """Return ("OK"|"FOUND"|"ERROR"|"UNAVAILABLE", detail)."""
    settings = get_settings()
    if not settings.clamav_enabled:
        return "UNAVAILABLE", "disabled"
    try:
        reader, writer = await _clamd_open()
    except (OSError, asyncio.TimeoutError) as exc:
        return "UNAVAILABLE", type(exc).__name__
    try:
        writer.write(b"zINSTREAM\0")
        async for block in chunks:
            if not block:
                continue
            writer.write(struct.pack(">I", len(block)) + block)
            await writer.drain()
        writer.write(struct.pack(">I", 0))
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(4096), timeout=settings.clamav_timeout_s)
    except (OSError, asyncio.TimeoutError) as exc:
        return "ERROR", type(exc).__name__
    finally:
        writer.close()
    reply = raw.strip(b"\0").decode("utf-8", "replace").strip()
    if reply.endswith("OK"):
        return "OK", ""
    if reply.endswith("FOUND"):
        signature = reply.removeprefix("stream:").removesuffix("FOUND").strip()
        return "FOUND", signature
    return "ERROR", reply[:200]


async def _iter_bytes(data: bytes):
    for start in range(0, len(data), CHUNK):
        yield data[start : start + CHUNK]


async def _iter_file(path: Path):
    loop = asyncio.get_running_loop()
    handle = await loop.run_in_executor(None, path.open, "rb")
    try:
        while True:
            block = await loop.run_in_executor(None, handle.read, CHUNK * 16)
            if not block:
                break
            yield block
    finally:
        await loop.run_in_executor(None, handle.close)


# --------------------------------------------------------------- heuristics
def _scan_zip(data: bytes, findings: list[str], office: bool) -> None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError, OSError):
        findings.append("corrupt archive")
        return
    with archive:
        infos = archive.infolist()
        if len(infos) > ZIP_MAX_ENTRIES:
            findings.append(f"archive has {len(infos)} entries (possible zip bomb)")
        total = sum(info.file_size for info in infos)
        packed = sum(info.compress_size for info in infos) or 1
        if total > ZIP_MAX_TOTAL or (total > 50 * 1024**2 and total / packed > ZIP_MAX_RATIO):
            findings.append("extreme compression ratio (possible zip bomb)")
        for info in infos:
            name = info.filename.replace("\\", "/")
            lower = name.lower()
            if info.flag_bits & 0x1:
                findings.append(f"encrypted entry cannot be scanned: {name[:80]}")
            if name.startswith("/") or "../" in name or ":" in name:
                findings.append(f"path traversal entry (zip-slip): {name[:80]}")
            if extension(lower) in BLOCKED_EXTENSIONS and not office:
                findings.append(f"archive contains blocked file type: {name[:80]}")
            if office:
                if lower.endswith("vbaproject.bin"):
                    findings.append("document contains VBA macros")
                elif "activex" in lower:
                    findings.append("document contains ActiveX controls")
                elif "oleobject" in lower and lower.endswith(".bin"):
                    findings.append("document embeds OLE objects")
        if office:
            for info in infos:
                lower = info.filename.lower()
                if info.file_size > 20 * 1024**2:
                    continue
                if lower.endswith(".rels"):
                    body = archive.read(info)
                    if b'TargetMode="External"' in body and (b"attachedTemplate" in body or b"oleObject" in body or b"frame" in body):
                        findings.append("document loads a remote template/object (template injection)")
                elif lower in ("word/document.xml", "xl/workbook.xml") or lower.startswith("ppt/slides/slide"):
                    body = archive.read(info)
                    if b"DDEAUTO" in body or b"<w:fldSimple w:instr=\" DDE" in body:
                        findings.append("document contains DDE auto-execution fields")


def heuristic_scan(data: bytes, filename: str, sniffed: Sniffed) -> list[str]:
    findings: list[str] = []
    ext = extension(filename)
    if EICAR in data:
        findings.append("EICAR-Test-Signature")
    if sniffed.family == "executable" and sniffed.kind != "script":
        findings.append(f"executable content ({sniffed.kind})")
    if ext in BLOCKED_EXTENSIONS:
        findings.append(f"blocked file type .{ext}")
    if extension_mismatch(filename, sniffed):
        findings.append(f"extension .{ext} does not match content ({sniffed.kind})")
    if sniffed.kind in ("zip", "docx", "xlsx", "pptx"):
        _scan_zip(data, findings, office=sniffed.kind != "zip")
    elif sniffed.kind == "ole":
        utf16 = [marker.encode("utf-16-le") for marker in ("_VBA_PROJECT", "Macros", "VBA")]
        if any(marker in data for marker in utf16) or b"_VBA_PROJECT" in data:
            findings.append("legacy Office file contains VBA macros")
    elif sniffed.kind == "pdf":
        hits = [marker.decode().strip() for marker in PDF_DANGER if marker in data]
        if hits:
            findings.append("PDF with active content: " + ", ".join(sorted(set(hits))))
    if sniffed.kind in ("svg", "html") or ext in ("svg", "html", "htm", "xhtml"):
        lowered = data[: 2 * 1024**2].lower()
        if any(marker in lowered for marker in SCRIPT_MARKERS):
            findings.append("markup contains script or event handlers")
    return findings


def _verdict(findings: list[str], clam_state: str) -> str:
    if clam_state == "FOUND" or any(item.startswith("EICAR") for item in findings):
        return "infected"
    if findings:
        return "suspicious"
    return "clean"


async def scan_bytes(data: bytes, filename: str) -> ScanResult:
    sniffed = sniff(data)
    findings = heuristic_scan(data, filename, sniffed)
    state, detail = await _clamav_stream(_iter_bytes(data))
    engine = "clamav+heuristics" if state in ("OK", "FOUND") else "heuristics"
    if state == "FOUND":
        findings.insert(0, f"ClamAV: {detail}")
    elif state == "ERROR":
        engine = f"heuristics (clamav: {detail[:60]})"
    return ScanResult(
        verdict=_verdict(findings, state),
        engine=engine,
        findings=findings,
        sha256=sha256_bytes(data),
        sniffed_kind=sniffed.kind,
        mime=sniffed.mime,
    )


async def scan_path(path: Path, filename: str, head_bytes: int = 32 * 1024**2) -> ScanResult:
    """Scan a (possibly huge) file on disk: full stream to ClamAV, heuristics on the head."""
    loop = asyncio.get_running_loop()

    def _read_head() -> tuple[bytes, int]:
        with path.open("rb") as handle:
            head = handle.read(head_bytes)
        return head, path.stat().st_size

    head, size = await loop.run_in_executor(None, _read_head)
    if size <= head_bytes:
        return await scan_bytes(head, filename)
    sniffed = sniff(head)
    findings = heuristic_scan(head, filename, sniffed) if sniffed.kind not in ("zip", "docx", "xlsx", "pptx") else []
    state, detail = await _clamav_stream(_iter_file(path))
    if state == "FOUND":
        findings.insert(0, f"ClamAV: {detail}")
    from .sandbox import sha256_file

    digest = await loop.run_in_executor(None, sha256_file, path)
    return ScanResult(
        verdict=_verdict(findings, state),
        engine="clamav+heuristics" if state in ("OK", "FOUND") else "heuristics",
        findings=findings,
        sha256=digest,
        sniffed_kind=sniffed.kind,
        mime=sniffed.mime,
    )
