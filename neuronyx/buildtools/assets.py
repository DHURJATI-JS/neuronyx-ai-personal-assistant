"""Asset pipeline: Tailwind CSS (compiled + minified) and regex-free JS minification.

Output goes to ``static/dist/<build-id>/`` so every URL changes when any source
changes (safe to cache forever); ``static/dist/manifest.json`` points at the
current build. ES-module relative imports keep working because the whole tree
is versioned together.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

from .jsmin import minify

PACKAGE_DIR = Path(__file__).resolve().parent.parent
STATIC = PACKAGE_DIR / "static"
SRC = STATIC / "src"
DIST = STATIC / "dist"
TEMPLATES = PACKAGE_DIR / "templates"
TAILWIND_VERSION = "v4.3.5"
KEEP_BUILDS = 8
KEEP_SECONDS = 3 * 86400  # a running app keeps serving the build it started with: never delete recent ones
LOCK = DIST / ".build.lock"


def _sources() -> list[Path]:
    files = sorted(p for p in SRC.rglob("*") if p.is_file())
    files += sorted(p for p in TEMPLATES.rglob("*.html"))
    return files


def build_id() -> str:
    digest = hashlib.sha256()
    for path in _sources():
        digest.update(path.relative_to(PACKAGE_DIR).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def build_css(out_file: Path) -> None:
    import pytailwindcss

    out_file.parent.mkdir(parents=True, exist_ok=True)
    pytailwindcss.run(
        ["-i", str(SRC / "css" / "app.css"), "-o", str(out_file), "--minify"],
        cwd=str(PACKAGE_DIR),
        auto_install=True,
        version=TAILWIND_VERSION,
    )
    if not out_file.exists() or out_file.stat().st_size < 1000:
        raise RuntimeError("Tailwind produced no CSS")


def build_js(out_dir: Path) -> dict[str, tuple[int, int]]:
    stats: dict[str, tuple[int, int]] = {}
    for path in sorted((SRC / "js").rglob("*.js")):
        rel = path.relative_to(SRC).as_posix()
        source = path.read_text(encoding="utf-8")
        try:
            minified = minify(source)
        except ValueError as exc:
            raise RuntimeError(f"{rel}: {exc}") from exc
        target = out_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(minified, encoding="utf-8")
        stats[rel] = (len(source.encode()), len(minified.encode()))
    return stats


@contextlib.contextmanager
def _build_lock(timeout: float = 300.0):
    """Serialise builds across processes (parallel test runs, the launcher, a dev shell)."""
    DIST.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        except FileExistsError:
            with contextlib.suppress(OSError):
                if time.time() - LOCK.stat().st_mtime > 180:  # a crashed build left it behind
                    LOCK.unlink()
                    continue
            if time.monotonic() > deadline:
                raise RuntimeError("another asset build is still running (static/dist/.build.lock)") from None
            time.sleep(0.25)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            LOCK.unlink()


def _read_manifest(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def build(clean: bool = True, verbose: bool = True) -> dict:
    with _build_lock():
        return _build(clean, verbose)


def _build(clean: bool, verbose: bool) -> dict:
    started = time.perf_counter()
    bid = build_id()
    out = DIST / f"b-{bid}"
    manifest_path = DIST / "manifest.json"
    if out.is_dir() and (out / "css" / "app.css").exists() and manifest_path.exists():
        current = _read_manifest(manifest_path)
        if current.get("build") == f"b-{bid}":
            if verbose:
                print(f"build b-{bid}: up to date")
            return current
    tmp = DIST / f".tmp-{bid}-{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        build_css(tmp / "css" / "app.css")
        js_stats = build_js(tmp)
        if out.exists():
            shutil.rmtree(out)
        tmp.rename(out)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    files = {p.relative_to(out).as_posix(): p.stat().st_size for p in out.rglob("*") if p.is_file()}
    manifest = {"build": f"b-{bid}", "files": files, "built_at": int(time.time())}
    staged = DIST / f".manifest-{os.getpid()}.json"
    staged.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    os.replace(staged, manifest_path)  # atomic: readers never see half a manifest
    if clean:
        now = time.time()
        builds = sorted((p for p in DIST.iterdir() if p.is_dir() and p.name.startswith("b-")), key=lambda p: p.stat().st_mtime)
        for old in builds[:-KEEP_BUILDS]:
            if old != out and now - old.stat().st_mtime > KEEP_SECONDS:
                shutil.rmtree(old, ignore_errors=True)
    if verbose:
        raw = sum(a for a, _ in js_stats.values())
        small = sum(b for _, b in js_stats.values())
        css = files.get("css/app.css", 0)
        print(f"build b-{bid}: css {css/1024:.1f} KiB, js {len(js_stats)} files {raw/1024:.1f} -> {small/1024:.1f} KiB "
              f"({100 - small * 100 / max(raw, 1):.0f}% smaller) in {time.perf_counter() - started:.1f}s")
    return manifest


if __name__ == "__main__":
    try:
        build()
    except RuntimeError as exc:
        print(f"build failed: {exc}", file=sys.stderr)
        sys.exit(1)
