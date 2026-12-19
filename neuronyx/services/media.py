"""Music & video library: rights-confirmed uploads, scanning, streaming metadata and the AI DJ.

Uploads are two-step so multi-GB videos stream straight to disk (no multipart spooling):
``create_upload`` validates the user's manual details (+ the rights confirmation) and returns an id;
``finish_upload`` streams the raw body to ``DATA/.tmp``, enforces the size cap, scans it (ClamAV +
heuristics), requires real audio/video content, reads the duration with mutagen (in a thread) and
moves it into ``DATA/media``.

``pick`` chooses what to play for a request like "something calm for studying": mood groups,
category / tags / title / artist overlap, EmbeddingGemma similarity (computed in the same SQL query
via pgvector) and a small penalty for tracks played very recently. It explains its choice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, literal, select, update
from sqlalchemy.orm import defer

from ..config import get_settings
from ..core.paging import DEFAULT_PAGE, fetch_page
from ..core.paths import get_paths
from ..core.recycle import recycle, restore
from ..core.scanner import scan_path
from ..core.text import safe_filename, truncate_chars, words
from ..db import session_scope
from ..llm.embeddings import EmbeddingUnavailable
from ..models import MediaItem, RecycleItem, ScanReport
from ..redisx import get_redis, key
from ..state import state
from . import actions as actions_service
from .intents import GENRES, MOODS, VIDEO_NOUNS

log = logging.getLogger("neuronyx.media")

UPLOAD_TTL = 3 * 3600
LIST_DESCRIPTION_CHARS = 300  # a card shows two lines of it; GET /api/media/{id} has the whole text
MAX_CATEGORIES, MAX_MOODS = 100, 60  # the biggest ones; the search box still finds a rare category
PRESET_MOODS = ["calm", "happy", "energetic", "sad", "focus", "romantic", "dark", "epic", "nostalgic", "party",
                "dreamy", "funny", "chill", "uplifting", "intense"]
MOOD_GROUPS: dict[str, set[str]] = {
    "calm": {"calm", "relaxing", "relaxed", "relax", "chill", "chilled", "peaceful", "soothing", "cozy", "sleepy",
             "sleep", "dreamy", "mellow", "ambient", "quiet", "soft", "lofi", "lo-fi"},
    "happy": {"happy", "upbeat", "uplifting", "cheerful", "joyful", "fun", "funny", "feelgood", "bright", "sunny", "comedy"},
    "energetic": {"energetic", "energy", "party", "intense", "epic", "motivational", "hype", "workout", "gym",
                  "pump", "power", "dance", "action"},
    "sad": {"sad", "melancholic", "melancholy", "nostalgic", "emotional", "blue", "heartbreak", "lonely", "down", "drama"},
    "focus": {"focus", "focused", "study", "studying", "work", "working", "concentration", "instrumental", "deep", "coding"},
    "romantic": {"romantic", "love", "date", "romance"},
    "dark": {"dark", "scary", "angry", "horror", "creepy", "aggressive", "heavy", "thriller"},
}
REQUEST_STOP = {"play", "some", "something", "music", "song", "songs", "track", "tracks", "please", "me", "a", "an",
                "the", "for", "to", "of", "my", "i", "want", "need", "like", "while", "with", "and", "or", "put", "on",
                "can", "you", "could", "would", "let's", "lets", "listen", "watch", "video", "videos", "movie", "movies",
                "film", "show", "episode", "clip", "nyx", "hey", "from", "by", "that", "is", "it", "in", "some", "any",
                "good", "nice", "kind", "sort", "playlist", "tune", "tunes", "audio"}


class MediaError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def stem(word: str) -> str:
    """Tiny suffix stemmer so 'studying' matches a 'study' tag and 'movies' matches 'movie'."""
    word = word.lower()
    for suffix, replacement in (("ying", "y"), ("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", "")):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)] + replacement
    return word


def stems(text_or_words) -> set[str]:
    items = words(text_or_words) if isinstance(text_or_words, str) else text_or_words
    return {stem(w) for w in items if w}


def canonical_mood(value: str) -> str:
    low = value.strip().lower()
    for group, members in MOOD_GROUPS.items():
        if low == group or low in members:
            return group
    return low


def clean_labels(values: Any, limit: int = 12, max_len: int = 32) -> list[str]:
    if isinstance(values, str):
        values = values.split(",")
    out: list[str] = []
    for value in values or []:
        text = "".join(ch for ch in str(value).lower() if ch.isalnum() or ch in " -&")
        text = " ".join(text.split())[:max_len]
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def media_path(item: MediaItem) -> Path:
    return get_paths().media / item.file_name


def serialize(item: MediaItem, description: str | None = None) -> dict[str, Any]:
    return {
        "id": item.id,
        "kind": item.kind,
        "title": item.title,
        "artist": item.artist,
        "category": item.category,
        "moods": list(item.moods or []),
        "tags": list(item.tags or []),
        "description": item.description if description is None else description,
        "mime": item.mime,
        "size": item.size,
        "duration_s": item.duration_s,
        "stream_url": f"/api/media/{item.id}/stream",
        "play_count": item.play_count,
        "last_played_at": item.last_played_at.isoformat() if item.last_played_at else None,
        "scan_status": item.scan_status,
        "rights_confirmed": item.rights_confirmed,
        "created_at": item.created_at.isoformat() if item.created_at else None,
    }


# ---------------------------------------------------------------- uploads
def _upload_key(upload_id: str) -> str:
    return key("mediaupload", upload_id)


async def create_upload(meta: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    if meta.get("rights_confirmed") is not True:
        raise MediaError("You must confirm that you own this content or have the rights to use it.", 422)
    title = " ".join(str(meta.get("title") or "").split())[:200]
    category = " ".join(str(meta.get("category") or "").split())[:80]
    moods = clean_labels(meta.get("moods"), limit=8)
    if not title or not category or not moods:
        raise MediaError("Title, category and at least one mood are required - details are entered by you.", 422)
    size = int(meta.get("size") or 0)
    if size <= 0:
        raise MediaError("the file is empty", 422)
    if size > settings.max_media_upload_mb * 1024 * 1024:
        raise MediaError(f"file is larger than the {settings.max_media_upload_mb} MB limit", 413)
    filename = safe_filename(str(meta.get("filename") or "media"), default="media")
    record = {
        "filename": filename,
        "size": size,
        "kind_hint": meta.get("kind") if meta.get("kind") in ("audio", "video") else None,
        "title": title,
        "artist": " ".join(str(meta.get("artist") or "").split())[:200],
        "category": category,
        "moods": moods,
        "tags": clean_labels(meta.get("tags"), limit=20),
        "description": str(meta.get("description") or "").strip()[:4000],
    }
    upload_id = uuid.uuid4().hex
    await get_redis().set(_upload_key(upload_id), json.dumps(record), ex=UPLOAD_TTL)
    return {"upload_id": upload_id, "max_bytes": settings.max_media_upload_mb * 1024 * 1024}


async def _quarantine(tmp: Path, filename: str, verdict: str, detail: str, sha: str) -> None:
    target = get_paths().quarantine / f"{uuid.uuid4().hex[:12]}__{safe_filename(filename)}"
    try:
        await asyncio.to_thread(os.replace, tmp, target)
    except OSError:
        await asyncio.to_thread(_unlink, tmp)
    async with session_scope() as db:
        db.add(ScanReport(target=f"media upload: {filename}"[:500], sha256=sha, engine="upload", verdict=verdict, detail=detail[:2000]))


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _duration(path: Path) -> float | None:
    try:
        import mutagen

        info = mutagen.File(str(path))
        length = getattr(getattr(info, "info", None), "length", None)
        return round(float(length), 2) if length else None
    except Exception:  # unknown container (webm/mkv) or corrupt header
        return None


async def finish_upload(upload_id: str, chunks) -> dict[str, Any]:
    """Stream the body (an async iterator of bytes) to disk, verify it and add it to the library."""
    settings = get_settings()
    redis = get_redis()
    raw = await redis.get(_upload_key(upload_id))
    if raw is None:
        raise MediaError("upload not found or expired - start again", 404)
    meta = json.loads(raw)
    limit = settings.max_media_upload_mb * 1024 * 1024
    paths = get_paths()
    tmp = paths.tmp / f"upload-{upload_id}.part"
    received = 0
    try:
        import aiofiles

        async with aiofiles.open(tmp, "wb") as handle:
            async for chunk in chunks:
                if not chunk:
                    continue
                received += len(chunk)
                if received > limit:
                    raise MediaError(f"file is larger than the {settings.max_media_upload_mb} MB limit", 413)
                await handle.write(chunk)
        if received == 0:
            raise MediaError("the upload was empty", 400)
        if received != meta["size"]:
            raise MediaError(f"upload incomplete ({received} of {meta['size']} bytes) - try again", 400)
        result = await scan_path(tmp, meta["filename"])
        if result.verdict != "clean":
            await _quarantine(tmp, meta["filename"], result.verdict, result.summary(), result.sha256)
            raise MediaError(f"Upload rejected by the malware scanner ({result.verdict}): {result.summary()}", 422)
        family = result.mime.split("/")[0]
        if family not in ("audio", "video"):
            await asyncio.to_thread(_unlink, tmp)
            raise MediaError(f"not an audio or video file (detected {result.sniffed_kind or 'unknown'})", 415)
        kind = family
        if meta.get("kind_hint") == "audio" and result.sniffed_kind in ("mp4", "webm", "mkv", "ogg", "m4a"):
            kind = "audio"
        elif meta.get("kind_hint") == "video" and result.sniffed_kind in ("mp4", "webm", "mkv", "ogg"):
            kind = "video"
        stored = f"{uuid.uuid4().hex[:12]}__{meta['filename']}"
        final = paths.media / stored
        await asyncio.to_thread(os.replace, tmp, final)
        duration = await asyncio.to_thread(_duration, final)
        mime = result.mime
        if kind == "audio" and mime.startswith("video/"):
            mime = "audio/" + mime.split("/", 1)[1]
        async with session_scope() as db:
            item = MediaItem(
                kind=kind, title=meta["title"], artist=meta["artist"], category=meta["category"], moods=meta["moods"],
                tags=meta["tags"], description=meta["description"], file_name=stored, mime=mime, size=received,
                duration_s=duration, sha256=result.sha256, rights_confirmed=True, scan_status=result.verdict,
            )
            db.add(item)
            db.add(ScanReport(target=f"media/{stored}"[:500], sha256=result.sha256, engine=result.engine, verdict=result.verdict, detail=result.summary()))
            await db.flush()
            payload = serialize(item)
        await redis.delete(_upload_key(upload_id))
        return payload
    finally:
        if tmp.exists():
            await asyncio.to_thread(_unlink, tmp)


# ----------------------------------------------------------------- library
async def list_media(kind: str | None = None, category: str | None = None, mood: str | None = None, q: str | None = None,
                     limit: int = DEFAULT_PAGE, cursor: str | None = None) -> dict[str, Any]:
    stmt = (
        select(MediaItem, func.left(MediaItem.description, LIST_DESCRIPTION_CHARS))
        .options(defer(MediaItem.description, raiseload=True))
        .where(MediaItem.trashed.is_(False))
    )
    if kind in ("audio", "video"):
        stmt = stmt.where(MediaItem.kind == kind)
    if category:
        stmt = stmt.where(func.lower(MediaItem.category) == category.strip().lower())
    if mood:
        stmt = stmt.where(MediaItem.moods.any(mood.strip().lower()))
    if q:
        pattern = f"%{q.strip()[:100]}%"
        stmt = stmt.where(
            MediaItem.title.ilike(pattern) | MediaItem.artist.ilike(pattern) | MediaItem.description.ilike(pattern)
            | MediaItem.category.ilike(pattern)
        )
    async with session_scope() as db:
        page = await fetch_page(db, stmt, [MediaItem.created_at.desc(), MediaItem.id.desc()], limit=limit, cursor=cursor)
    return {"items": [serialize(item, description) for item, description in page.items], "next_cursor": page.next_cursor}


async def facets(kind: str | None = None) -> dict[str, Any]:
    base = [MediaItem.trashed.is_(False)]
    if kind in ("audio", "video"):
        base.append(MediaItem.kind == kind)
    async with session_scope() as db:
        categories = (
            await db.execute(
                select(MediaItem.category, func.count(MediaItem.id)).where(*base, MediaItem.category != "").group_by(MediaItem.category)
                .order_by(func.count(MediaItem.id).desc(), MediaItem.category).limit(MAX_CATEGORIES)
            )
        ).all()
        mood_col = func.unnest(MediaItem.moods).label("mood")
        moods_sub = select(mood_col).where(*base).subquery()
        moods = (
            await db.execute(select(moods_sub.c.mood, func.count()).group_by(moods_sub.c.mood)
                             .order_by(func.count().desc(), moods_sub.c.mood).limit(MAX_MOODS))
        ).all()
    return {
        "categories": [{"name": name, "count": count} for name, count in categories if name],
        "moods": [{"name": name, "count": count} for name, count in moods if name],
        "presets": PRESET_MOODS,
    }


async def get_item(media_id: int, include_trashed: bool = False) -> MediaItem | None:
    async with session_scope() as db:
        item = await db.get(MediaItem, media_id)
        if item is None or (item.trashed and not include_trashed):
            return None
        return item


async def update_item(media_id: int, fields: dict[str, Any]) -> dict[str, Any]:
    async with session_scope() as db:
        item = await db.get(MediaItem, media_id)
        if item is None or item.trashed:
            raise MediaError("media not found", 404)
        if "title" in fields and str(fields["title"]).strip():
            item.title = " ".join(str(fields["title"]).split())[:200]
        if "artist" in fields:
            item.artist = " ".join(str(fields["artist"] or "").split())[:200]
        if "category" in fields and str(fields["category"]).strip():
            item.category = " ".join(str(fields["category"]).split())[:80]
        if "moods" in fields:
            moods = clean_labels(fields["moods"], limit=8)
            if not moods:
                raise MediaError("at least one mood is required", 422)
            item.moods = moods
        if "tags" in fields:
            item.tags = clean_labels(fields["tags"], limit=20)
        if "description" in fields:
            item.description = str(fields["description"] or "").strip()[:4000]
        item.embedding = None  # re-embed with the new details
        await db.flush()
        return serialize(item)


async def mark_played(media_id: int) -> bool:
    async with session_scope() as db:
        result = await db.execute(
            update(MediaItem)
            .where(MediaItem.id == media_id, MediaItem.trashed.is_(False))
            .values(play_count=MediaItem.play_count + 1, last_played_at=datetime.now(UTC))
            .returning(MediaItem.id)
        )
        return result.scalar_one_or_none() is not None


async def trash_item(media_id: int) -> dict[str, Any]:
    async with session_scope() as db:
        item = await db.get(MediaItem, media_id)
        if item is None or item.trashed:
            raise MediaError("media not found", 404)
        path = media_path(item)
        if not path.exists():
            item.trashed = True
            return {"recycle_id": None}
        recycled = await recycle(db, path, kind="media", original_path=item.file_name,
                                 meta={"media_id": item.id, "title": item.title, "kind": item.kind})
        item.trashed = True
        await db.flush()
        return {"recycle_id": recycled.id}


async def restore_item(media_id: int) -> dict[str, Any]:
    async with session_scope() as db:
        recycled = (
            await db.execute(
                select(RecycleItem).where(RecycleItem.kind == "media", RecycleItem.meta["media_id"].astext == str(media_id))
                .order_by(RecycleItem.deleted_at.desc()).limit(1)
            )
        ).scalar_one_or_none()
        if recycled is None:
            raise MediaError("this media is not in the recycle bin", 404)
        await restore(db, recycled.id)
        item = await db.get(MediaItem, media_id)
        await db.flush()
        return serialize(item)


# -------------------------------------------------------------- AI selection
def parse_request(text: str, kind: str | None = None, moods: list[str] | None = None, genres: list[str] | None = None) -> dict[str, Any]:
    tokens = words(text or "")
    token_set = set(tokens)
    if kind not in ("audio", "video"):
        kind = "video" if token_set & (VIDEO_NOUNS | {"watch"}) else "audio"
    found_moods = list(moods or []) + [t for t in tokens if t in MOODS or canonical_mood(t) in MOOD_GROUPS]
    found_genres = list(genres or []) + [t for t in tokens if t in GENRES]
    query = [t for t in tokens if t not in REQUEST_STOP and t not in MOODS and len(t) > 1]
    return {
        "kind": kind,
        "moods": sorted({canonical_mood(m) for m in found_moods}),
        "genres": sorted(set(found_genres)),
        "query": query,
        "text": text or "",
    }


async def pick(text: str = "", *, kind: str | None = None, moods: list[str] | None = None,
               genres: list[str] | None = None, exclude: list[int] | None = None) -> dict[str, Any]:
    request = parse_request(text, kind, moods, genres)
    vector = None
    if text.strip():
        try:
            vector = await state().embedder.embed_query(text)
        except EmbeddingUnavailable:
            vector = None
    columns = [MediaItem]
    if vector is not None:
        columns.append((literal(1.0) - MediaItem.embedding.cosine_distance(vector)).label("sim"))
    stmt = (
        select(*columns)
        .where(MediaItem.trashed.is_(False), MediaItem.kind == request["kind"], MediaItem.scan_status == "clean")
        .order_by(MediaItem.created_at.desc())
        .limit(500)
    )
    if exclude:
        stmt = stmt.where(MediaItem.id.notin_(exclude))
    async with session_scope() as db:
        rows = (await db.execute(stmt)).all()
    if not rows:
        label = "videos" if request["kind"] == "video" else "music"
        return {"item": None, "reason": "", "alternatives": [], "request": request,
                "message": f"No {label} in your library yet - upload some on the media page (only content you own)."}
    now = datetime.now(UTC)
    wanted_moods = set(request["moods"])
    wanted_words = stems(list(request["genres"]) + list(request["query"]))
    query_stems = stems(request["query"])
    scored: list[tuple[float, MediaItem, list[str]]] = []
    for row in rows:
        item: MediaItem = row[0]
        similarity = float(row[1]) if vector is not None and len(row) > 1 and row[1] is not None else None
        score = 0.0
        reasons: list[str] = []
        item_moods = {canonical_mood(m) for m in item.moods or []}
        mood_hits = sorted(item_moods & wanted_moods)
        if mood_hits:
            score += 3.0 * len(mood_hits)
            reasons.append("mood " + ", ".join(mood_hits))
        category_hits = sorted(stems(item.category or "") & wanted_words)
        if category_hits:
            score += 3.0 * len(category_hits)
            reasons.append(f"category {item.category}")
        tag_hits = sorted({t.lower() for t in item.tags or [] if stem(t) in wanted_words})
        if tag_hits:
            score += 1.5 * len(tag_hits)
            reasons.append("tags " + ", ".join(tag_hits))
        name_hits = stems(f"{item.title} {item.artist}") & query_stems
        if name_hits:
            score += 2.0 * len(name_hits)
            reasons.append("title/artist match")
        desc_hits = stems(item.description or "") & query_stems
        score += min(2.0, 0.5 * len(desc_hits))
        if similarity is not None:
            score += 5.0 * max(0.0, similarity - 0.25)
            if similarity >= 0.45:
                reasons.append("close to what you asked for")
        if item.last_played_at is not None:
            age = now - item.last_played_at
            if age < timedelta(minutes=30):
                score -= 2.5
            elif age < timedelta(hours=3):
                score -= 1.0
        score += random.uniform(0.0, 0.25)
        scored.append((score, item, reasons))
    scored.sort(key=lambda entry: entry[0], reverse=True)
    best_score, best, reasons = scored[0]
    if not reasons:
        reasons = ["a pick from your library (nothing matched closely)"]
    return {
        "item": serialize(best),
        "reason": "Picked for " + " · ".join(reasons),
        "score": round(best_score, 3),
        "alternatives": [{"id": other.id, "title": other.title, "artist": other.artist} for _, other, _ in scored[1:4]],
        "request": request,
    }


# ------------------------------------------------------------- action kind
async def _action_prepare(draft: actions_service.ActionDraft) -> dict[str, Any]:
    params = draft.params
    text = draft.request_text or str(params.get("query") or "")
    selection = await pick(text, kind=params.get("kind"), moods=params.get("moods"), genres=params.get("genres"))
    preview = {"item": selection["item"], "reason": selection.get("reason", ""), "alternatives": selection.get("alternatives", [])}
    if selection.get("message"):
        preview["message"] = selection["message"]
    return preview


async def _action_commit(draft: actions_service.ActionDraft) -> dict[str, Any]:
    item = draft.preview.get("item")
    if not item:
        raise MediaError("nothing to play - upload some media first", 409)
    await mark_played(int(item["id"]))
    return {"media_id": item["id"], "link": "/media", "play": item}


actions_service.register(actions_service.ActionSpec("media.play", "Player", "musical-notes", "player", _action_prepare, _action_commit))


def describe_duration(seconds: float | None) -> str:
    if not seconds:
        return "-"
    total = int(seconds)
    return f"{total // 60}:{total % 60:02d}"


def summary_line(item: dict[str, Any]) -> str:
    return truncate_chars(" · ".join(part for part in (item["title"], item.get("artist"), item.get("category")) if part), 120)
