"""Layout of the DATA directory (the only place the app and the AI write files)."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..config import get_settings
from .sandbox import Sandbox


@dataclass(frozen=True, slots=True)
class DataPaths:
    root: Path
    workspace: Path  # user uploads + AI-created documents (the AI boundary)
    media: Path  # music & video library
    characters: Path  # character photos & voice samples
    recycle: Path  # recycle bin (manual permanent delete only)
    quarantine: Path  # files flagged by the malware scanner
    tmp: Path  # staging area for previews awaiting accept/decline


@lru_cache(maxsize=1)
def get_paths() -> DataPaths:
    root = get_settings().data_dir
    paths = DataPaths(
        root=root,
        workspace=root / "workspace",
        media=root / "media",
        characters=root / "characters",
        recycle=root / ".recycle",
        quarantine=root / ".quarantine",
        tmp=root / ".tmp",
    )
    for folder in (paths.workspace, paths.media, paths.characters, paths.recycle, paths.quarantine, paths.tmp):
        folder.mkdir(parents=True, exist_ok=True)
    return paths


@lru_cache(maxsize=1)
def workspace() -> Sandbox:
    """The sandbox the AI is confined to."""
    return Sandbox(get_paths().workspace)


@lru_cache(maxsize=1)
def media_box() -> Sandbox:
    return Sandbox(get_paths().media)


@lru_cache(maxsize=1)
def characters_box() -> Sandbox:
    return Sandbox(get_paths().characters)


@lru_cache(maxsize=1)
def tmp_box() -> Sandbox:
    return Sandbox(get_paths().tmp)


def reset_path_caches() -> None:
    for fn in (get_paths, workspace, media_box, characters_box, tmp_box):
        fn.cache_clear()
