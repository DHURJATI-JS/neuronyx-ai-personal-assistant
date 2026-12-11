"""Turn a chat/voice utterance into actionable intents (no regex).

Only imperative requests trigger actions: the action verb must open a clause
(after polite fillers like "hey nyx, could you please ..."), so "I watched a
movie yesterday" does not start a video. Several intents can be found in one
utterance ("make a deck about solar power and play some focus music").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

FILLERS = frozenset(
    {"please", "pls", "plz", "can", "could", "would", "will", "you", "hey", "hi", "hello", "ok", "okay", "yo",
     "nyx", "neuronyx", "i", "i'd", "id", "want", "wanna", "need", "like", "to", "let's", "lets", "go", "ahead",
     "and", "now", "just", "kindly", "also", "then", "quickly", "for", "me", "maybe", "so", "um", "uh", "alright",
     "right", "be", "able", "help", "would'nt", "do", "a", "favor", "favour", "us"}
)
SPLITTERS = frozenset({"and", "then", "also", "plus", "after", "afterwards"})
CANCEL_WORDS = (("cancel",), ("stop",), ("never", "mind"), ("nevermind",), ("forget", "it"), ("don't", "do", "it"),
                ("no", "thanks"), ("scratch", "that"), ("abort",))

CREATE_VERBS = frozenset({"create", "make", "write", "draft", "generate", "build", "prepare", "compose", "produce",
                          "start", "put", "design", "type", "set", "whip", "knock", "give"})
EMAIL_NOUNS = frozenset({"email", "e-mail", "mail", "emails", "mails"})
DOC_NOUNS = frozenset({"document", "doc", "docx", "word", "report", "essay", "letter", "proposal", "resume", "cv",
                       "article", "memo", "brief", "summary", "paper", "story", "cover"})
SHEET_NOUNS = frozenset({"spreadsheet", "excel", "sheet", "xlsx", "workbook", "table", "tracker"})
SLIDE_NOUNS = frozenset({"presentation", "powerpoint", "slides", "slide", "deck", "pptx", "ppt", "slideshow"})
TRIP_NOUNS = frozenset({"trip", "tour", "vacation", "itinerary", "holiday", "getaway", "travel", "journey", "roadtrip"})
VIDEO_NOUNS = frozenset({"video", "videos", "movie", "movies", "film", "films", "show", "episode", "clip", "series", "trailer", "documentary"})
AUDIO_NOUNS = frozenset({"music", "song", "songs", "track", "tracks", "playlist", "tune", "tunes", "album", "beats", "audio", "something"})
MOODS = frozenset({"happy", "sad", "calm", "chill", "relaxing", "relaxed", "energetic", "upbeat", "focus", "focused",
                   "romantic", "party", "epic", "dark", "nostalgic", "melancholic", "peaceful", "motivational",
                   "uplifting", "angry", "sleepy", "dreamy", "funny", "scary", "intense", "cozy", "lofi", "lo-fi"})
GENRES = frozenset({"rock", "pop", "jazz", "classical", "lofi", "lo-fi", "hiphop", "hip-hop", "rap", "edm", "techno",
                    "house", "metal", "ambient", "synthwave", "country", "blues", "indie", "folk", "rnb", "r&b",
                    "soul", "reggae", "kpop", "k-pop", "bollywood", "instrumental", "piano", "acoustic", "electronic",
                    "comedy", "drama", "action", "horror", "thriller", "romance", "animation", "anime", "sci-fi",
                    "scifi", "documentary", "tutorial", "vlog"})
NUMBER_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
                "thirty": 30, "forty": 40, "forty-five": 45, "fifty": 50, "sixty": 60, "couple": 2, "few": 3}
UNITS = {"second": 1, "seconds": 1, "sec": 1, "secs": 1, "minute": 60, "minutes": 60, "min": 60, "mins": 60,
         "hour": 3600, "hours": 3600, "hr": 3600, "hrs": 3600, "day": 86400, "days": 86400, "week": 604800, "weeks": 604800}
TOPIC_MARKERS = ("about", "on", "regarding", "re", "covering", "titled", "called", "named", "for", "saying", "that")


@dataclass(slots=True)
class Word:
    raw: str
    norm: str


@dataclass(slots=True)
class Intent:
    kind: str
    params: dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    confidence: float = 0.8


def _norm(raw: str) -> str:
    stripped = raw.strip(".,!?;:\"'()[]{}<>“”‘’")
    return stripped.lower()


def tokenize(text: str) -> list[Word]:
    out: list[Word] = []
    for raw in text.replace("’", "'").split():
        # split trailing commas so they act as clause boundaries
        norm = _norm(raw)
        if norm:
            out.append(Word(raw.strip(",;"), norm))
        if raw.endswith((",", ";")):
            out.append(Word(",", ","))
    return out


def is_cancel(text: str) -> bool:
    norms = [w.norm for w in tokenize(text)]
    if not norms or len(norms) > 6:
        return False
    for phrase in CANCEL_WORDS:
        size = len(phrase)
        for index in range(len(norms) - size + 1):
            if tuple(norms[index : index + size]) == phrase:
                return True
    return False


def _clause_starts(words: list[Word]) -> list[int]:
    """Indexes where an imperative clause begins (first non-filler word of the utterance or after 'and'/',')."""
    starts: list[int] = []
    expecting = True
    for index, word in enumerate(words):
        if word.norm == "," or word.norm in SPLITTERS:
            expecting = True
            continue
        if expecting:
            if word.norm in FILLERS and word.norm not in ("play",):
                continue
            starts.append(index)
            expecting = False
    return starts


def _text(words: list[Word]) -> str:
    return " ".join(w.raw for w in words if w.norm != ",").strip(" ,.;:")


def _after_marker(words: list[Word], markers: tuple[str, ...] = TOPIC_MARKERS) -> str:
    for index, word in enumerate(words):
        if word.norm in markers and index + 1 < len(words):
            return _text(words[index + 1 :])
    return ""


def _emails(words: list[Word]) -> list[str]:
    found: list[str] = []
    for word in words:
        candidate = word.raw.strip("<>.,;:()[]\"'")
        if "@" in candidate and "." in candidate.split("@")[-1]:
            found.append(candidate)
    return found


def _number(token: str) -> int | None:
    if token.isdigit():
        return int(token)
    return NUMBER_WORDS.get(token)


def parse_when(words: list[Word], now: datetime) -> tuple[datetime | None, set[int]]:
    """Find a time expression; returns (moment, indexes consumed)."""
    norms = [w.norm for w in words]
    used: set[int] = set()
    for index, token in enumerate(norms):
        if token == "in" and index + 1 < len(norms):
            look = norms[index + 1 : index + 4]
            if look[:3] == ["half", "an", "hour"]:
                used.update(range(index, index + 4))
                return now + timedelta(minutes=30), used
            amount = _number(look[0]) if look else None
            unit_index = 1
            if amount is None and look and look[0] in ("a", "an"):
                amount = 1
            if amount is not None and len(look) > unit_index and look[unit_index] in UNITS:
                used.update(range(index, index + 1 + unit_index + 1))
                return now + timedelta(seconds=amount * UNITS[look[unit_index]]), used
    day_offset = 0
    default_hour: int | None = None
    for index, token in enumerate(norms):
        if token == "tomorrow":
            day_offset, default_hour = 1, 9
            used.add(index)
        elif token == "tonight":
            default_hour = 20
            used.add(index)
        elif token == "this" and index + 1 < len(norms) and norms[index + 1] in ("evening", "afternoon", "morning"):
            default_hour = {"evening": 18, "afternoon": 15, "morning": 9}[norms[index + 1]]
            used.update({index, index + 1})
        elif token == "next" and index + 1 < len(norms) and norms[index + 1] == "week":
            day_offset, default_hour = 7, 9
            used.update({index, index + 1})
    for index, token in enumerate(norms):
        if token not in ("at", "by") or index + 1 >= len(norms):
            continue
        clock = norms[index + 1]
        suffix = norms[index + 2] if index + 2 < len(norms) else ""
        meridiem = ""
        for tail in ("am", "pm"):
            if clock.endswith(tail):
                meridiem, clock = tail, clock[: -len(tail)]
        if not meridiem and suffix in ("am", "pm", "a.m", "p.m"):
            meridiem = suffix[0] + "m"
        hour_text, _, minute_text = clock.partition(":")
        if not hour_text.isdigit() or (minute_text and not minute_text.isdigit()):
            continue
        hour, minute = int(hour_text), int(minute_text or 0)
        if meridiem == "pm" and hour < 12:
            hour += 12
        if meridiem == "am" and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            continue
        used.update({index, index + 1} | ({index + 2} if suffix in ("am", "pm", "a.m", "p.m") else set()))
        moment = now.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=day_offset)
        if moment <= now and day_offset == 0:
            moment += timedelta(days=1)
        return moment, used
    if default_hour is not None:
        moment = now.replace(hour=default_hour, minute=0, second=0, microsecond=0) + timedelta(days=day_offset)
        if moment <= now:
            moment += timedelta(days=1)
        return moment, used
    return None, used


def _media_intent(clause: list[Word], verb_index: int) -> Intent | None:
    rest = clause[verb_index + 1 :]
    norms = {w.norm for w in rest}
    verb = clause[verb_index].norm
    is_video = bool(norms & VIDEO_NOUNS) or verb == "watch"
    kind = "video" if is_video else "audio"
    if verb in ("play", "queue", "start", "resume") or (verb == "put" and rest and rest[0].norm == "on"):
        pass
    elif verb == "listen":
        kind = "audio"
    elif verb == "watch":
        kind = "video"
    else:
        return None
    if kind == "audio" and not (norms & (AUDIO_NOUNS | MOODS | GENRES)) and verb not in ("play", "listen"):
        return None
    moods = sorted(norms & MOODS)
    genres = sorted(norms & GENRES)
    skip = AUDIO_NOUNS | VIDEO_NOUNS | MOODS | GENRES | FILLERS | {"some", "on", "to", "the", "a", "an", "my", "of", "music", "by", "from", "please"}
    query = " ".join(w.raw for w in rest if w.norm not in skip and w.norm != ",").strip()
    label = " ".join(moods + genres) or query or "something"
    return Intent("media.play", {"kind": kind, "moods": moods, "genres": genres, "query": query},
                  f"Play {label} {'video' if kind == 'video' else 'music'}".replace("  ", " "), 0.85)


def detect_intents(text: str, now: datetime | None = None) -> list[Intent]:
    now = now or datetime.now(timezone.utc).astimezone()
    words = tokenize(text)
    if not words:
        return []
    starts = _clause_starts(words)
    intents: list[Intent] = []
    bounds = starts + [len(words)]
    for position, start in enumerate(starts):
        clause = words[start : bounds[position + 1]]
        intent = _clause_intent(clause, now, full=words)
        if intent is not None and not any(existing.kind == intent.kind for existing in intents):
            intents.append(intent)
    return intents


def _clause_intent(clause: list[Word], now: datetime, full: list[Word]) -> Intent | None:
    norms = [w.norm for w in clause]
    if not norms:
        return None
    verb = norms[0]
    rest_norms = set(norms[1:])

    # media -------------------------------------------------------------
    if verb in ("play", "queue", "watch", "listen", "resume") or (verb == "put" and len(norms) > 1 and norms[1] == "on"):
        intent = _media_intent(clause, 0)
        if intent is not None:
            return intent

    # reminders / todos / notes ---------------------------------------------
    if verb == "remind" or (verb == "set" and "reminder" in rest_norms):
        moment, used = parse_when(clause, now)
        body_words = [w for i, w in enumerate(clause) if i not in used]
        body = _text(body_words)
        for lead in ("remind me to ", "remind me ", "set a reminder to ", "set a reminder for ", "set a reminder ", "remind "):
            if body.lower().startswith(lead):
                body = body[len(lead):]
                break
        body = body.strip() or "Reminder"
        if moment is not None:
            return Intent("reminder.add", {"text": body[:300], "remind_at": moment.isoformat()},
                          f"Remind you to {body[:80]} at {moment:%a %H:%M}", 0.9)
        return Intent("todo.add", {"title": body[:300]}, f"Add to-do: {body[:80]}", 0.75)
    if "todo" in norms or "to-do" in norms or "todos" in norms or ("task" in rest_norms and verb in ("add", "create", "new")):
        if verb in ("add", "create", "new", "put", "make") or norms[0] in ("todo", "to-do"):
            body = _text(clause[1:])
            for tail in (" to my todo list", " to my to-do list", " to my todos", " to the todo list", " to my list",
                         " to my tasks", " to my task list", " to todo", " to to-do", " as a task", " task"):
                if body.lower().endswith(tail):
                    body = body[: -len(tail)]
            for lead in ("a todo ", "todo ", "a to-do ", "to-do ", "a task ", "task ", "new task ", "to "):
                if body.lower().startswith(lead):
                    body = body[len(lead):]
            body = body.strip(" :") or "New task"
            return Intent("todo.add", {"title": body[:300]}, f"Add to-do: {body[:80]}", 0.85)
    if verb in ("note", "jot") or (verb in ("take", "make", "save", "write") and ("note" in rest_norms or "notes" in rest_norms) and not (rest_norms & DOC_NOUNS)):
        body = _after_marker(clause, ("that", "down", "note", ":")) or _text(clause[1:])
        return Intent("note.add", {"title": body[:60] or "Note", "body": body}, f"Save a note: {body[:80]}", 0.8)

    # email ---------------------------------------------------------------
    if verb in ("email", "mail", "e-mail") or (verb in CREATE_VERBS | {"send", "reply", "respond", "shoot"} and rest_norms & EMAIL_NOUNS) or (verb in ("reply", "respond") and "to" in rest_norms):
        recipients = _emails(clause) or _emails(full)
        to_name = ""
        for index, word in enumerate(clause):
            if word.norm == "to" and index + 1 < len(clause):
                candidate = clause[index + 1]
                if candidate.norm not in ("my", "the", "a", "an", "him", "her", "them") and "@" not in candidate.raw:
                    to_name = candidate.raw.strip(",.")
                elif candidate.norm == "my" and index + 2 < len(clause):
                    to_name = "my " + clause[index + 2].raw.strip(",.")
                break
        if verb in ("email", "mail") and len(clause) > 1 and not to_name and "@" not in clause[1].raw:
            to_name = clause[1].raw.strip(",.")
        topic = _after_marker(clause) or _text(clause)
        reply = verb in ("reply", "respond")
        who = ", ".join(recipients) or to_name or "someone"
        return Intent("email.draft", {"to": recipients, "to_name": to_name, "topic": topic, "reply": reply, "instructions": _text(full)},
                      f"Draft an email to {who}: {topic[:70]}", 0.9)

    # office files ----------------------------------------------------------
    if verb in CREATE_VERBS or verb in ("open", "new"):
        if rest_norms & SLIDE_NOUNS:
            count = 6
            for index, token in enumerate(norms):
                number = _number(token)
                if number and index + 1 < len(norms) and norms[index + 1] in ("slide", "slides", "page", "pages"):
                    count = max(2, min(20, number))
            topic = _after_marker(clause) or _text(clause[1:])
            return Intent("slides.create", {"topic": topic, "slides": count, "request": _text(clause)},
                          f"Create a {count}-slide deck: {topic[:70]}", 0.85)
        if rest_norms & SHEET_NOUNS:
            topic = _after_marker(clause) or _text(clause[1:])
            return Intent("sheet.create", {"topic": topic, "request": _text(clause)}, f"Create a spreadsheet: {topic[:70]}", 0.85)
        if rest_norms & DOC_NOUNS and not (rest_norms & EMAIL_NOUNS):
            doc_type = next((w for w in norms if w in DOC_NOUNS and w not in ("document", "doc", "docx", "word")), "document")
            topic = _after_marker(clause) or _text(clause[1:])
            return Intent("doc.create", {"topic": topic, "doc_type": doc_type, "request": _text(clause)},
                          f"Create a Word {doc_type}: {topic[:70]}", 0.85)

    # planning ---------------------------------------------------------------
    if verb in ("plan", "organize", "organise", "arrange", "schedule", "design", "map") and rest_norms & TRIP_NOUNS:
        destination = ""
        days = 0
        for index, word in enumerate(clause):
            if word.norm == "to" and index + 1 < len(clause) and not destination:
                destination = _text(clause[index + 1 : index + 4])
                for stop in (" for ", " in ", " with ", " next ", " this "):
                    cut = destination.lower().find(stop)
                    if cut > 0:
                        destination = destination[:cut]
            number = _number(word.norm.split("-")[0]) if word.norm else None
            if number and index + 1 < len(clause) and clause[index + 1].norm in ("day", "days", "night", "nights"):
                days = number
            if word.norm.endswith("-day") and _number(word.norm[:-4]):
                days = _number(word.norm[:-4]) or days
        return Intent("plan.trip", {"destination": destination.strip(), "days": days or 3, "request": _text(clause)},
                      f"Plan a trip{' to ' + destination if destination else ''}", 0.85)
    if (verb in ("solve", "analyze", "analyse", "fix", "plan", "help") and ("business" in rest_norms or "startup" in rest_norms)):
        return Intent("plan.business", {"problem": _text(clause)}, "Work through a business problem", 0.75)
    return None
