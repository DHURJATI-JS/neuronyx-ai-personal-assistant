"""The DATA boundary.

Every file the AI reads or writes goes through :class:`Sandbox`. A relative path
is accepted only if, after normalisation and symlink/junction resolution, it
still lives inside the sandbox root. Rejected forms include absolute paths,
drive letters, UNC paths, ``..`` segments, NTFS alternate data streams
(``name:stream``), Windows reserved device names, control characters and any
component that is a symlink or junction pointing elsewhere.
"""

from __future__ import annotations

import hashlib
import os
import stat as stat_mod
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .text import WINDOWS_RESERVED, normalize

FORBIDDEN_CHARS = frozenset('<>:"|?*')
MAX_PATH_CHARS = 400
MAX_COMPONENT_CHARS = 120


class SandboxViolation(PermissionError):
    """Raised when a path tries to leave (or abuse) the sandbox."""


@dataclass(slots=True)
class Entry:
    name: str
    rel_path: str
    is_dir: bool
    size: int
    modified: datetime


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if is_junction is not None and is_junction():
            return True
        info = os.lstat(path)
        attrs = getattr(info, "st_file_attributes", 0)
        reparse = getattr(stat_mod, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        return bool(attrs & reparse)
    except FileNotFoundError:
        return False


class Sandbox:
    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = Path(os.path.realpath(root))

    # ------------------------------------------------------------ validation
    def clean_parts(self, rel: str) -> list[str]:
        if not isinstance(rel, str):
            raise SandboxViolation("path must be text")
        if len(rel) > MAX_PATH_CHARS:
            raise SandboxViolation("path too long")
        value = normalize(rel).replace("\\", "/")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise SandboxViolation("control characters are not allowed")
        if value.startswith("/") or value.startswith("~"):
            raise SandboxViolation("absolute paths are not allowed")
        if ":" in value:
            raise SandboxViolation("drive letters, URLs and alternate data streams are not allowed")
        parts: list[str] = []
        for part in value.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                raise SandboxViolation("parent directory segments are not allowed")
            if len(part) > MAX_COMPONENT_CHARS:
                raise SandboxViolation("path component too long")
            if any(ch in FORBIDDEN_CHARS for ch in part):
                raise SandboxViolation("forbidden character in path")
            if part != part.rstrip(" ."):
                raise SandboxViolation("names may not end with a dot or space")
            stem = part.split(".")[0].lower()
            if stem in WINDOWS_RESERVED:
                raise SandboxViolation("reserved device name")
            parts.append(part)
        return parts

    def resolve(self, rel: str, *, allow_root: bool = False) -> Path:
        parts = self.clean_parts(rel)
        if not parts and not allow_root:
            raise SandboxViolation("a file or folder name is required")
        candidate = self.root.joinpath(*parts)
        probe = self.root
        for part in parts:
            probe = probe / part
            if _is_link_or_junction(probe):
                raise SandboxViolation("links and junctions are not followed")
        real = Path(os.path.realpath(candidate))
        try:
            real.relative_to(self.root)
        except ValueError as exc:
            raise SandboxViolation("path escapes the sandbox") from exc
        return candidate

    def rel(self, path: Path) -> str:
        real = Path(os.path.realpath(path))
        try:
            return real.relative_to(self.root).as_posix()
        except ValueError as exc:
            raise SandboxViolation("path escapes the sandbox") from exc

    # ------------------------------------------------------------ operations
    def exists(self, rel: str) -> bool:
        return self.resolve(rel).exists()

    def list_dir(self, rel: str = "") -> list[Entry]:
        folder = self.resolve(rel, allow_root=True)
        if not folder.is_dir():
            raise FileNotFoundError(rel)
        entries: list[Entry] = []
        for child in folder.iterdir():
            if child.name.startswith(".") or _is_link_or_junction(child):
                continue
            info = child.stat()
            entries.append(
                Entry(
                    name=child.name,
                    rel_path=self.rel(child),
                    is_dir=child.is_dir(),
                    size=0 if child.is_dir() else info.st_size,
                    modified=datetime.fromtimestamp(info.st_mtime, UTC),
                )
            )
        entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        return entries

    def read_bytes(self, rel: str, max_bytes: int | None = None) -> bytes:
        path = self.resolve(rel)
        if not path.is_file():
            raise FileNotFoundError(rel)
        size = path.stat().st_size
        if max_bytes is not None and size > max_bytes:
            raise ValueError(f"file is larger than {max_bytes} bytes")
        return path.read_bytes()

    def mkdir(self, rel: str) -> Path:
        path = self.resolve(rel)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def write_bytes_atomic(self, rel: str, data: bytes) -> Path:
        """Write via temp file + fsync + os.replace: readers never see a partial file."""
        target = self.resolve(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".nyx-", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise
        return target

    def move(self, src_rel: str, dst_rel: str) -> Path:
        src = self.resolve(src_rel)
        dst = self.resolve(dst_rel)
        if not src.exists():
            raise FileNotFoundError(src_rel)
        if dst.exists():
            raise FileExistsError(dst_rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)
        return dst

    def unique_rel(self, rel: str) -> str:
        """Return ``rel`` or ``name (2).ext`` style variant that does not exist yet."""
        parts = self.clean_parts(rel)
        folder, name = parts[:-1], parts[-1]
        stem, dot, ext = name.rpartition(".")
        if not dot:
            stem, ext = name, ""
        candidate = name
        counter = 2
        while self.root.joinpath(*folder, candidate).exists():
            candidate = f"{stem} ({counter}).{ext}" if ext else f"{stem} ({counter})"
            counter += 1
        return "/".join([*folder, candidate])


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()
