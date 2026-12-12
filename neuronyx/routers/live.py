"""Live talk (Gemini-Live style) + immersive WebXR pages and the ``/ws/live`` WebSocket.

Protocol (JSON text frames; audio travels as binary frames)
  client -> server
    {"t":"hello","csrf","character_id","conversation_id"?,"tz","duplex"?}   first frame, CSRF-checked
    {"t":"utterance_meta","overlap","duplex","uid","barge"}  describes the next binary frame
    <binary>  one utterance as a 16 kHz mono PCM WAV
    {"t":"text","text","source"?,"overlap"?,"duplex"?,"uid"?}  typed input or browser speech recognition
    {"t":"duplex","mode"}  mic while NYX speaks: smart (talk over, echo-filtered) | ignore | headphones
    {"t":"playing","id","seq"}  a sentence started playing (keeps it in the echo guard's memory)
    {"t":"interrupt"}  barge-in: stop the current reply (generation is cancelled, partial text kept)
    {"t":"cancel_action"}  drop the task that is waiting for silence
    {"t":"character","id"}  switch persona/voice      {"t":"ping"}
  server -> client
    ready, conversation, character, transcript {text,uid,ignored?,echo?,why?,heard?}, assistant_start, status,
    delta, reset, sentence {seq,text}, audio {seq,mime,engine,size} (+ the next binary frame),
    tts_unavailable {seq}, assistant_end {status}, interrupted, action_pending {id,summary,kinds,seconds,text},
    action_cancelled, action {action}, error {code,message,uid?}, pong

Echo handling: NYX's own voice coming back through the microphone must never become a user turn. Each
voice transcript goes through ``services.echo.EchoGuard`` (dropped when it repeats NYX, trimmed to the
user's words when it is NYX + the user). In ``ignore`` mode anything recorded while NYX was audible is
dropped without even being transcribed. A transcript recorded over NYX that turns out to be the user
interrupts the reply; a mere "mm-hmm" does not.

A detected task (e-mail, music, document, reminder...) is *not* executed immediately: the server waits
``NYX_LIVE_ACTION_WAIT_S`` (5 s) of silence, merging anything else the user says, then prepares the
proposals as parallel jobs. Closing the tab never loses work: replies keep generating and are stored,
and a waiting task is still proposed (it shows up in the pending tray to accept or decline later).
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request, WebSocket, WebSocketDisconnect
from sqlalchemy import update

from ..config import get_settings
from ..core import jobs as jobs_core
from ..core.audio import AudioError, inspect_wav
from ..core.text import SentenceStream, first_line, words
from ..services.echo import EchoGuard, is_backchannel
from ..db import session_scope
from ..models import Character, Conversation, Message, new_id
from ..security import csrf
from ..security.auth import page_user
from ..security.sessions import Session, load_session
from ..services import actions as actions_service
from ..services import chat as chat_service
from ..services import chat_images
from ..services import stt as stt_service
from ..services import tts as tts_service
from ..services.characters import character_json
from ..services.intents import Intent, detect_intents, is_cancel
from ..templating import render

log = logging.getLogger("neuronyx.live")
router = APIRouter()

MAX_UTTERANCE_BYTES = 4 * 1024 * 1024
MAX_UTTERANCE_SECONDS = 60.0
TERMINAL = ("succeeded", "failed", "cancelled")
DUPLEX_MODES = ("smart", "ignore", "headphones")
WHISPER_PHANTOMS = {"", "you", "thanks for watching", "thank you for watching", "subtitles by the amara org community", "bye"}
ACKS = {
    "email.draft": "Okay, I'll draft that email.",
    "media.play": "Sure, let me find something to play.",
    "doc.create": "On it, I'll prepare that document.",
    "sheet.create": "Okay, I'll build that spreadsheet.",
    "slides.create": "Got it, I'll put that deck together.",
    "todo.add": "Adding that to your to-do list.",
    "reminder.add": "Okay, I'll set that reminder.",
    "note.add": "Noted, I'll save that.",
    "plan.trip": "Nice, let me plan that trip.",
    "plan.business": "Let's work through that together.",
}


@router.get("/live")
async def live_page(request: Request, session=Depends(page_user)):
    settings = get_settings()
    return render(request, "live.html", page="live", title="live talk",
                  action_wait_s=settings.live_action_wait_s)


@router.get("/immersive")
async def immersive_page(request: Request, session=Depends(page_user)):
    settings = get_settings()
    return render(request, "immersive.html", page="immersive", title="immersive xr",
                  action_wait_s=settings.live_action_wait_s)


def _int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _local_now(tz_minutes: Any) -> datetime:
    try:
        offset = int(tz_minutes)
    except (TypeError, ValueError):
        return datetime.now(UTC).astimezone()
    if not -840 <= offset <= 840:
        return datetime.now(UTC).astimezone()
    return datetime.now(timezone(timedelta(minutes=offset)))


def _is_phantom(text: str) -> bool:
    return " ".join(words(text)) in WHISPER_PHANTOMS


def _duplex(value: Any, default: str = "smart") -> str:
    return value if value in DUPLEX_MODES else default


def _picture_ids(value: Any) -> list[int]:
    if not isinstance(value, list):
        return []
    ids = []
    for item in value[:12]:
        number = _int(item)
        if number is not None and number > 0 and number not in ids:
            ids.append(number)
    return ids


def _uid(value: Any) -> int | None:
    """The client's id for one utterance (echoed back so it can match the verdict to what it sent)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53 else None


@dataclass
class PendingAction:
    id: str
    parts: list[str]
    intents: list[Intent]
    timer: asyncio.Task | None = None


@dataclass
class ReplyStream:
    job_id: str
    message_id: int
    task: asyncio.Task | None = None
    tts_tasks: list[asyncio.Task] = field(default_factory=list)
    tts_failed: bool = False


class LiveSession:
    def __init__(self, ws: WebSocket, session: Session, hello: dict[str, Any]) -> None:
        self.ws = ws
        self.session = session
        self.settings = get_settings()
        self.character_id = _int(hello.get("character_id"))
        self.conversation_id = _int(hello.get("conversation_id"))
        self.tz = hello.get("tz")
        self.character: Character | None = None
        self.send_lock = asyncio.Lock()
        self.action_lock = asyncio.Lock()
        self.inbox: asyncio.Queue[tuple[str, Any, dict[str, Any]]] = asyncio.Queue(maxsize=12)
        self.reply: ReplyStream | None = None
        self.pending: PendingAction | None = None
        self.closed = False
        self.tts_sem = asyncio.Semaphore(2)
        self.background: set[asyncio.Task] = set()
        self.echo = EchoGuard()  # what NYX said aloud recently - its own voice must not become user input
        self.duplex = _duplex(hello.get("duplex"))  # what the mic does while NYX speaks (client setting)
        self._next_meta: dict[str, Any] = {}  # set by the client's utterance_meta right before a WAV frame

    # ------------------------------------------------------------ sending
    async def send(self, payload: dict[str, Any]) -> None:
        if self.closed:
            return
        async with self.send_lock:
            try:
                await self.ws.send_text(json.dumps(payload, separators=(",", ":"), default=str))
            except (WebSocketDisconnect, RuntimeError, ConnectionError):
                self.closed = True

    async def send_audio(self, header: dict[str, Any], audio: bytes) -> None:
        if self.closed:
            return
        async with self.send_lock:
            try:
                await self.ws.send_text(json.dumps(header, separators=(",", ":")))
                await self.ws.send_bytes(audio)
            except (WebSocketDisconnect, RuntimeError, ConnectionError):
                self.closed = True

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return task

    # ---------------------------------------------------------- lifecycle
    async def run(self) -> None:
        self.character = await chat_service.load_character(self.character_id)
        if self.character is not None and self.character.voice_engine == "clone" and self.character.voice_file:
            warm = asyncio.create_task(tts_service.prewarm_clone())  # load the voice model before the first reply
            self.background.add(warm)
            warm.add_done_callback(self.background.discard)
        if self.conversation_id is not None:
            async with session_scope() as db:
                if await db.get(Conversation, self.conversation_id) is None:
                    self.conversation_id = None
        tts_status, stt_ok = await asyncio.gather(tts_service.engines_status(), stt_service.health())
        await self.send({
            "t": "ready",
            "conversation_id": self.conversation_id,
            "character": character_json(self.character) if self.character else None,
            "stt": "server" if stt_ok else "browser",
            "tts": tts_status,
            "action_wait_s": self.settings.live_action_wait_s,
            "duplex": self.duplex,
        })
        processor = asyncio.create_task(self._process_inbox())
        try:
            while True:
                message = await self.ws.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("bytes") is not None:
                    data = message["bytes"]
                    if len(data) > MAX_UTTERANCE_BYTES:
                        await self.send({"t": "error", "code": "too_large", "message": "utterance too long"})
                        continue
                    meta, self._next_meta = self._next_meta, {}
                    await self._enqueue(("audio", data, {**meta, "source": "voice"}))
                elif message.get("text") is not None:
                    await self._control(message["text"])
        except WebSocketDisconnect:
            pass
        finally:
            self.closed = True
            processor.cancel()
            pending = self.pending
            if pending is not None:  # failsafe: the task the user asked for still becomes a proposal
                with contextlib.suppress(Exception):
                    await asyncio.shield(self.fire_pending(pending))
            if self.reply is not None and self.reply.task is not None:
                self.reply.task.cancel()  # stop streaming; the job itself finishes and is stored
            for task in list(self.background):
                task.cancel()

    async def _control(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except ValueError:
            await self.send({"t": "error", "code": "bad_json", "message": "invalid JSON"})
            return
        if not isinstance(payload, dict):
            return
        kind = payload.get("t")
        if kind == "text":
            text = str(payload.get("text", ""))[:4000].strip()
            source = "browser" if payload.get("source") == "browser" else "text"
            meta = {**self._meta(payload), "source": source}
            if text or meta["images"]:  # a picture alone is a question too ("what is this?")
                await self._enqueue(("text", text, meta))
        elif kind == "utterance_meta":
            self._next_meta = self._meta(payload)
        elif kind == "duplex":
            self.duplex = _duplex(payload.get("mode"), self.duplex)
        elif kind == "playing":
            seq = _int(payload.get("seq"))
            reply_id = _int(payload.get("id"))
            if seq is not None:
                self.echo.touch((reply_id if reply_id is not None else "canned", seq))
        elif kind == "interrupt":
            await self.interrupt()
        elif kind == "cancel_action":
            await self.cancel_pending()
        elif kind == "character":
            await self.switch_character(_int(payload.get("id")))
        elif kind == "ping":
            await self.send({"t": "pong", "at": datetime.now(UTC).isoformat()})
        elif kind != "hello":
            await self.send({"t": "error", "code": "unknown", "message": f"unknown message type {kind!r}"})

    def _meta(self, payload: dict[str, Any]) -> dict[str, Any]:
        duplex = _duplex(payload.get("duplex"), self.duplex)
        self.duplex = duplex
        return {"overlap": bool(payload.get("overlap")), "duplex": duplex, "uid": _uid(payload.get("uid")),
                "barge": bool(payload.get("barge")), "images": _picture_ids(payload.get("images"))}

    async def _enqueue(self, item: tuple[str, Any, dict[str, Any]]) -> None:
        try:
            self.inbox.put_nowait(item)
        except asyncio.QueueFull:
            await self.send({"t": "error", "code": "busy", "message": "still processing - say that again in a moment"})

    async def _process_inbox(self) -> None:
        while True:
            kind, data, meta = await self.inbox.get()
            try:
                await self._process(kind, data, meta)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the session alive
                log.exception("live utterance failed")
                await self.send({"t": "error", "code": "internal", "message": f"{type(exc).__name__}: {exc}"[:300]})

    async def _process(self, kind: str, data: Any, meta: dict[str, Any]) -> None:
        source = meta.get("source", "text")
        uid = meta.get("uid")
        overlap = bool(meta.get("overlap"))
        heard_live = source in ("voice", "browser")  # typed text is always the user
        if heard_live and overlap and meta.get("duplex", self.duplex) == "ignore":
            # strict half-duplex: whatever the mic caught while NYX was audible is not even transcribed
            await self.send({"t": "transcript", "text": "", "source": source, "final": True, "ignored": True,
                             "why": "nyx_speaking", "reason": "NYX was speaking - the mic is ignored while it talks", "uid": uid})
            return
        pictures = meta.get("images") or []
        text = await self.transcribe(data, uid) if kind == "audio" else data
        if not text and not (pictures and kind == "text"):
            return
        extra: dict[str, Any] = {}
        if heard_live:
            verdict = self.echo.check(text, overlap=overlap)
            if verdict.drop:
                log.info("ignored echo of NYX's own voice (coverage %.2f, run %d): %r", verdict.coverage, verdict.run, text[:80])
                await self.send({"t": "transcript", "text": text, "source": source, "final": True, "echo": True,
                                 "ignored": True, "why": "echo", "reason": verdict.reason, "uid": uid})
                return
            if verdict.keep:
                log.info("cut NYX's echo out of an utterance, kept %r", verdict.keep[:80])
                extra = {"heard": text, "echo_stripped": True}
                text = verdict.keep
            if overlap and is_backchannel(text):
                await self.send({"t": "transcript", "text": text, "source": source, "final": True, "ignored": True,
                                 "why": "backchannel", "reason": "just a listening noise - NYX keeps talking", "uid": uid})
                return
            if overlap:
                await self.interrupt()  # it really was you talking over NYX: stop the reply now
        await self.handle_utterance(text, source=source, uid=uid, extra=extra, over_nyx=heard_live and overlap, pictures=pictures)

    # ------------------------------------------------------------- speech
    async def transcribe(self, wav: bytes, uid: int | None = None) -> str | None:
        try:
            info = await asyncio.to_thread(inspect_wav, wav)
        except AudioError as exc:
            await self.send({"t": "error", "code": "bad_audio", "message": str(exc), "uid": uid})
            return None
        if info.seconds > MAX_UTTERANCE_SECONDS:
            await self.send({"t": "error", "code": "too_long", "message": "utterances are limited to 60 seconds", "uid": uid})
            return None
        await self.send({"t": "status", "state": "transcribing", "seconds": round(info.seconds, 2), "uid": uid})
        try:
            result = await stt_service.transcribe(wav, "audio/wav", None)
        except stt_service.STTUnavailable as exc:
            await self.send({"t": "error", "code": "stt_unavailable", "message": str(exc), "uid": uid})
            return None
        text = result["text"].strip()
        if _is_phantom(text):
            await self.send({"t": "transcript", "text": "", "empty": True, "source": "voice", "uid": uid})
            return None
        return text

    async def say(self, text: str) -> None:
        """Speak a short canned line (no LLM), e.g. the acknowledgement of a task."""
        await self.send({"t": "assistant_start", "id": None, "canned": True})
        await self.send({"t": "delta", "text": text})
        await self.send({"t": "sentence", "seq": 1, "text": text})
        self.echo.spoken(text, key=("canned", 1))
        try:
            async with self.tts_sem:
                speech = await tts_service.synthesize(text, self.character)
            await self.send_audio({"t": "audio", "seq": 1, "mime": speech.mime, "engine": speech.engine, "size": len(speech.audio)}, speech.audio)
        except (tts_service.TTSUnavailable, ValueError):
            await self.send({"t": "tts_unavailable", "seq": 1})
        await self.send({"t": "assistant_end", "id": None, "status": "done", "canned": True})

    # ---------------------------------------------------------- utterances
    async def handle_utterance(self, text: str, source: str, uid: int | None = None, extra: dict[str, Any] | None = None,
                               over_nyx: bool = False, pictures: list[int] | None = None) -> None:
        """``over_nyx``: said while NYX was audible - a "stop" then only stops NYX, it never starts a reply.
        ``pictures``: file ids shown with this utterance - it then always becomes a question for a model that can see."""
        if pictures and not (is_cancel(text) and (self.reply is not None or over_nyx)):
            await self.send({"t": "transcript", "text": text, "source": source, "final": True, "uid": uid, **(extra or {})})
            await self.start_reply(text, pictures=pictures, uid=uid)
            return
        await self.send({"t": "transcript", "text": text, "source": source, "final": True, "uid": uid, **(extra or {})})
        async with self.action_lock:
            pending = self.pending
            if pending is not None:
                if is_cancel(text):
                    self._drop_pending()
                    cancelled = pending
                else:
                    pending.parts.append(text)
                    self._arm(pending)
                    cancelled = None
        if pending is not None:
            if cancelled is not None:
                await self.send({"t": "action_cancelled", "id": cancelled.id, "reason": "cancelled by voice"})
                await self.say("Okay, I've cancelled that.")
            else:
                await self.send({"t": "action_pending", "id": pending.id, "summary": self._summary(pending.intents),
                                 "kinds": [i.kind for i in pending.intents], "seconds": self.settings.live_action_wait_s,
                                 "text": " ".join(pending.parts), "merged": True})
            return
        if is_cancel(text) and (self.reply is not None or over_nyx):
            await self.interrupt()
            return
        intents = detect_intents(text, now=_local_now(self.tz))
        if intents:
            await self.interrupt(quiet=True)
            pending = PendingAction(id=new_id(), parts=[text], intents=intents)
            async with self.action_lock:
                self.pending = pending
                self._arm(pending)
            await self.send({"t": "action_pending", "id": pending.id, "summary": self._summary(intents),
                             "kinds": [i.kind for i in intents], "seconds": self.settings.live_action_wait_s, "text": text})
            ack = ACKS.get(intents[0].kind, "Okay.")
            await self.say(f"{ack} Keep talking to add details, or say cancel.")
            return
        await self.start_reply(text)

    @staticmethod
    def _summary(intents: list[Intent]) -> str:
        first = intents[0].summary
        return first if len(intents) == 1 else f"{first} (+{len(intents) - 1} more)"

    def _arm(self, pending: PendingAction) -> None:
        if pending.timer is not None:
            pending.timer.cancel()
        pending.timer = self.spawn(self._countdown(pending))

    def _drop_pending(self) -> None:
        if self.pending is not None and self.pending.timer is not None:
            self.pending.timer.cancel()
        self.pending = None

    async def _countdown(self, pending: PendingAction) -> None:
        await asyncio.sleep(self.settings.live_action_wait_s)
        # shielded: a disconnect at this exact moment must not cut the proposal off half-way
        await asyncio.shield(self.fire_pending(pending))

    async def cancel_pending(self) -> None:
        async with self.action_lock:
            pending = self.pending
            self._drop_pending()
        if pending is not None:
            await self.send({"t": "action_cancelled", "id": pending.id, "reason": "cancelled"})

    async def fire_pending(self, pending: PendingAction) -> None:
        async with self.action_lock:
            if self.pending is not pending:
                return
            self.pending = None
        merged = " ".join(part.strip() for part in pending.parts if part.strip())
        intents = detect_intents(merged, now=_local_now(self.tz)) or pending.intents
        extra = " ".join(pending.parts[1:]).strip()
        if extra:
            for intent in intents:
                params = intent.params
                if intent.kind == "todo.add" and extra.lower() not in params.get("title", "").lower():
                    params["title"] = f"{params.get('title', '')} {extra}".strip()[:300]
                elif intent.kind == "note.add":
                    params["body"] = f"{params.get('body', '')} {extra}".strip()
                elif intent.kind == "reminder.add" and extra.lower() not in params.get("text", "").lower():
                    params["text"] = f"{params.get('text', '')} {extra}".strip()[:300]
                else:
                    params["details"] = extra
        conversation_id = await self.ensure_conversation(merged)
        created = await actions_service.propose(intents, merged, conversation_id=conversation_id, source="live")
        note = "; ".join(action["title"] for action in created) or "nothing I can do yet"
        await self.store_turn(merged, f"⚙ Preparing for your review: {note}", {"actions": [a["id"] for a in created]})
        if not created:
            await self.send({"t": "action_cancelled", "id": pending.id, "reason": "unsupported"})
            if not self.closed:
                await self.say("Sorry, I can't do that one yet.")
            return
        for action in created:
            await self.send({"t": "action", "pending_id": pending.id, "action": action})

    # --------------------------------------------------------- persistence
    async def ensure_conversation(self, title_hint: str) -> int:
        if self.conversation_id is None:
            self.conversation_id = await chat_service.ensure_conversation(
                None, character_id=self.character.id if self.character else None, mode="live",
                title_hint=f"live · {first_line(title_hint, 48)}",
            )
            await self.send({"t": "conversation", "id": self.conversation_id})
        return self.conversation_id

    async def store_turn(self, user_text: str, assistant_text: str, meta: dict[str, Any]) -> None:
        now = datetime.now(UTC)
        async with session_scope() as db:
            db.add_all([
                Message(conversation_id=self.conversation_id, role="user", content=user_text, status="done", meta={"source": "live"}),
                Message(conversation_id=self.conversation_id, role="assistant", content=assistant_text, status="done", meta=meta),
            ])
            await db.execute(update(Conversation).where(Conversation.id == self.conversation_id).values(last_message_at=now, updated_at=now))

    async def switch_character(self, character_id: int | None) -> None:
        character = await chat_service.load_character(character_id) if character_id else None
        if character is None:
            await self.send({"t": "error", "code": "character", "message": "character not found"})
            return
        self.character, self.character_id = character, character.id
        await self.send({"t": "character", "character": character_json(character)})

    # -------------------------------------------------------------- replies
    async def start_reply(self, text: str, *, pictures: list[int] | None = None, uid: int | None = None) -> None:
        await self.interrupt(quiet=True)
        try:
            result = await chat_service.send(
                text,
                conversation_id=self.conversation_id,
                character_id=self.character.id if self.character else None,
                mode="live",
                detect_actions=False,
                images=pictures or None,
            )
        except chat_images.ImageRejected as exc:
            await self.send({"t": "error", "code": "image", "message": str(exc), "uid": uid})
            await self.say("I couldn't open that picture.")
            return
        if pictures:  # the browser clears exactly these from its tray
            await self.send({"t": "images_used", "ids": pictures, "uid": uid,
                             "pictures": (result["user_message"].get("meta") or {}).get("images", [])})
        if result["conversation_id"] != self.conversation_id:
            self.conversation_id = result["conversation_id"]
            await self.send({"t": "conversation", "id": self.conversation_id})
        stream = ReplyStream(job_id=result["job_id"], message_id=result["assistant_message"]["id"])
        self.reply = stream
        stream.task = self.spawn(self._follow(stream))

    async def interrupt(self, quiet: bool = False) -> None:
        stream = self.reply
        self.reply = None
        if stream is None or stream.task is None or stream.task.done():
            return
        stream.task.cancel()
        if not quiet:
            await self.send({"t": "interrupted", "id": stream.message_id})
        await jobs_core.cancel(stream.job_id)

    async def _synth(self, text: str):
        async with self.tts_sem:
            return await tts_service.synthesize(text, self.character)

    async def _follow(self, stream: ReplyStream) -> None:
        status = "interrupted"
        queue: asyncio.Queue = asyncio.Queue()
        sender = self.spawn(self._send_in_order(queue, stream))
        try:
            await self.send({"t": "assistant_start", "id": stream.message_id, "job_id": stream.job_id})
            sentences = SentenceStream(min_chars=28)
            seq = 0
            cursor = "0"
            finished = None

            async def emit_sentence(text: str) -> None:
                nonlocal seq
                seq += 1
                await self.send({"t": "sentence", "seq": seq, "text": text})
                spoken = tts_service.speakable(text)
                self.echo.spoken(spoken or text, key=(stream.message_id, seq))
                if not spoken:
                    await queue.put((seq, None))
                    return
                task = None if stream.tts_failed else asyncio.create_task(self._synth(spoken))
                if task is not None:
                    stream.tts_tasks.append(task)
                await queue.put((seq, task))

            while finished is None:
                events = await jobs_core.read_events(stream.job_id, cursor, block_ms=4000)
                if not events:
                    snapshot = await jobs_core.job_snapshot(stream.job_id)
                    if snapshot is None or snapshot["status"] in TERMINAL:
                        finished = snapshot["status"] if snapshot else "failed"
                    continue
                for event_id, kind, data in events:
                    cursor = event_id
                    if kind == "delta":
                        chunk = (data or {}).get("text", "")
                        await self.send({"t": "delta", "text": chunk})
                        for sentence in sentences.feed(chunk):
                            await emit_sentence(sentence)
                    elif kind == "reset":
                        sentences = SentenceStream(min_chars=28)
                        await self.send({"t": "reset"})
                    elif kind == "provider":
                        await self.send({"t": "status", "provider": data.get("provider"), "route": data.get("route"), "model": data.get("model")})
                    elif kind == "fallback":
                        await self.send({"t": "status", "fallback": data})
                    elif kind == "error":
                        await self.send({"t": "error", "code": "reply", "message": (data or {}).get("error", "reply failed")})
                    elif kind == "end":
                        finished = (data or {}).get("status", "succeeded")
                        break
            for sentence in sentences.flush():
                await emit_sentence(sentence)
            status = "done" if finished == "succeeded" else finished
            await queue.put(None)
            await sender
        except asyncio.CancelledError:
            sender.cancel()
            for task in stream.tts_tasks:
                task.cancel()
            raise
        finally:
            await self.send({"t": "assistant_end", "id": stream.message_id, "status": status})
            if self.reply is stream:
                self.reply = None

    async def _send_in_order(self, queue: asyncio.Queue, stream: ReplyStream) -> None:
        while True:
            item = await queue.get()
            if item is None:
                return
            seq, task = item
            if task is None or stream.tts_failed:
                if task is not None:
                    task.cancel()
                await self.send({"t": "tts_unavailable", "seq": seq})
                continue
            try:
                speech = await task
            except (tts_service.TTSUnavailable, ValueError):
                stream.tts_failed = True  # the browser voice reads the rest of this reply
                await self.send({"t": "tts_unavailable", "seq": seq})
                continue
            await self.send_audio({"t": "audio", "seq": seq, "mime": speech.mime, "engine": speech.engine, "size": len(speech.audio)}, speech.audio)


@router.websocket("/ws/live")
async def live_socket(ws: WebSocket) -> None:
    session = await load_session(ws)
    if session is None:
        await ws.close(code=4401)
        return
    if not ws.headers.get("origin") or not csrf.origin_allowed(ws):
        await ws.close(code=4403)
        return
    await ws.accept()
    try:
        hello = json.loads(await asyncio.wait_for(ws.receive_text(), timeout=15))
    except (asyncio.TimeoutError, WebSocketDisconnect, ValueError, KeyError, RuntimeError):
        with contextlib.suppress(Exception):
            await ws.close(code=4400)
        return
    token = str(hello.get("csrf", "")) if isinstance(hello, dict) else ""
    if not isinstance(hello, dict) or hello.get("t") != "hello" or not hmac.compare_digest(token.encode(), session.csrf.encode()):
        with contextlib.suppress(Exception):
            await ws.close(code=4403)
        return
    await LiveSession(ws, session, hello).run()
