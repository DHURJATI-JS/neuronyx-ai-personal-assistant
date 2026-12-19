"""To-dos, notes and reminders (the /tasks workspace)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.orm import defer

from ..core.paging import DEFAULT_PAGE, FAR_FUTURE, PageCursor, PageLimit, fetch_page
from ..db import session_scope
from ..models import Note, Reminder, Todo
from ..security.auth import api_user, page_user
from ..services.intents import parse_when, tokenize
from ..templating import render

router = APIRouter()

# Lists carry the start of a long text and a flag; GET /api/{todos,notes}/{id} has all of it.
TODO_NOTES_CHARS = 500
NOTE_CARD_CHARS = 1200  # what a note's card renders
CLEAR_BATCH = 5000  # rows per transaction when everything that is done goes at once


@router.get("/tasks")
async def tasks_page(request: Request, session=Depends(page_user)):
    return render(request, "tasks.html", page="tasks", title="tasks")


# ------------------------------------------------------------------- todos
TODO_ORDER = [  # tasks without a date after the dated ones of the same priority
    Todo.done.asc(), Todo.priority.asc(), case((Todo.due_at.is_(None), 1), else_=0).asc(),
    func.coalesce(Todo.due_at, FAR_FUTURE).asc(), Todo.id.desc(),
]


def todo_json(todo: Todo, start: str | None = None) -> dict:
    """``start``: the beginning of the notes, from a list - read one character too long, so a cut shows."""
    return {
        "id": todo.id,
        "title": todo.title,
        "notes": todo.notes if start is None else start[:TODO_NOTES_CHARS],
        "notes_truncated": start is not None and len(start) > TODO_NOTES_CHARS,
        "priority": todo.priority,
        "due_at": todo.due_at.isoformat() if todo.due_at else None,
        "done": todo.done,
        "done_at": todo.done_at.isoformat() if todo.done_at else None,
        "source": todo.source,
        "created_at": todo.created_at.isoformat(),
    }


@router.get("/api/todos")
async def list_todos(show: Literal["open", "done", "all"] = "open", limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None,
                     session=Depends(api_user)):
    stmt = select(Todo, func.left(Todo.notes, TODO_NOTES_CHARS + 1)).options(defer(Todo.notes, raiseload=True))
    if show != "all":
        stmt = stmt.where(Todo.done.is_(show == "done"))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, TODO_ORDER, limit=limit, cursor=cursor)
    return {"todos": [todo_json(todo, start or "") for todo, start in page.items], "next_cursor": page.next_cursor}


@router.get("/api/todos/{todo_id}")
async def get_todo(todo_id: int, session=Depends(api_user)):
    async with session_scope() as db:
        todo = await db.get(Todo, todo_id)
    if todo is None:
        raise HTTPException(404, "todo not found")
    return todo_json(todo)


class TodoIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    notes: str = Field(default="", max_length=5000)
    priority: int = Field(default=2, ge=1, le=3)
    due_at: datetime | None = None

    @field_validator("title")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("title is empty")
        return value


@router.post("/api/todos")
async def create_todo(body: TodoIn, session=Depends(api_user)):
    async with session_scope() as db:
        todo = Todo(title=body.title, notes=body.notes, priority=body.priority, due_at=body.due_at)
        db.add(todo)
        await db.flush()
        return todo_json(todo)


class TodoPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    notes: str | None = Field(default=None, max_length=5000)
    priority: int | None = Field(default=None, ge=1, le=3)
    due_at: datetime | None = None
    done: bool | None = None
    clear_due: bool = False


@router.patch("/api/todos/{todo_id}")
async def patch_todo(todo_id: int, body: TodoPatch, session=Depends(api_user)):
    async with session_scope() as db:
        todo = await db.get(Todo, todo_id)
        if todo is None:
            raise HTTPException(404, "todo not found")
        for field in ("title", "notes", "priority", "due_at"):
            value = getattr(body, field)
            if value is not None:
                setattr(todo, field, value)
        if body.clear_due:
            todo.due_at = None
        if body.done is not None and body.done != todo.done:
            todo.done = body.done
            todo.done_at = datetime.now(UTC) if body.done else None
        await db.flush()
        return todo_json(todo)


@router.delete("/api/todos/{todo_id}")
async def delete_todo(todo_id: int, session=Depends(api_user)):
    async with session_scope() as db:
        result = await db.execute(delete(Todo).where(Todo.id == todo_id).returning(Todo.id))
        if result.scalar_one_or_none() is None:
            raise HTTPException(404, "todo not found")
    return {"ok": True}


@router.post("/api/todos/clear-done")
async def clear_done(session=Depends(api_user)):
    """Every finished task, not just the ones on screen - in short transactions, however many there are."""
    removed = last = 0
    while True:  # walks up the ids, so no row is looked at twice
        batch = select(Todo.id).where(Todo.done.is_(True), Todo.id > last).order_by(Todo.id).limit(CLEAR_BATCH)
        async with session_scope() as db:
            ids = (await db.execute(batch)).scalars().all()
            if not ids:
                return {"removed": removed}
            last = ids[-1]
            gone = delete(Todo).where(Todo.done.is_(True), Todo.id.between(ids[0], last)).execution_options(synchronize_session=False)
            removed += (await db.execute(gone)).rowcount


# ------------------------------------------------------------------- notes
def note_json(note: Note, start: str | None = None) -> dict:
    """``start``: the beginning of the text, from a list (see ``todo_json``)."""
    return {
        "id": note.id,
        "title": note.title,
        "body": note.body if start is None else start[:NOTE_CARD_CHARS],
        "body_truncated": start is not None and len(start) > NOTE_CARD_CHARS,
        "pinned": note.pinned,
        "created_at": note.created_at.isoformat(),
        "updated_at": note.updated_at.isoformat() if note.updated_at else None,
    }


@router.get("/api/notes")
async def list_notes(limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    """Cards: at most NOTE_CARD_CHARS of each text. Load the note itself before copying or editing it."""
    stmt = select(Note, func.left(Note.body, NOTE_CARD_CHARS + 1)).options(defer(Note.body, raiseload=True))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, [Note.pinned.desc(), Note.updated_at.desc(), Note.id.desc()], limit=limit, cursor=cursor)
    return {"notes": [note_json(note, start or "") for note, start in page.items], "next_cursor": page.next_cursor}


@router.get("/api/notes/{note_id}")
async def get_note(note_id: int, session=Depends(api_user)):
    async with session_scope() as db:
        note = await db.get(Note, note_id)
    if note is None:
        raise HTTPException(404, "note not found")
    return note_json(note)


class NoteIn(BaseModel):
    title: str = Field(default="Untitled", max_length=200)
    body: str = Field(default="", max_length=100_000)
    pinned: bool = False


@router.post("/api/notes")
async def create_note(body: NoteIn, session=Depends(api_user)):
    async with session_scope() as db:
        note = Note(title=body.title.strip() or "Untitled", body=body.body, pinned=body.pinned)
        db.add(note)
        await db.flush()
        return note_json(note)


class NotePatch(BaseModel):
    """Only what is sent changes: pinning a note from its card never touches the text."""

    title: str | None = Field(default=None, max_length=200)
    body: str | None = Field(default=None, max_length=100_000)
    pinned: bool | None = None


async def _change_note(note_id: int, change: NoteIn | NotePatch) -> dict:
    async with session_scope() as db:
        note = await db.get(Note, note_id)
        if note is None:
            raise HTTPException(404, "note not found")
        before = (note.title, note.body)
        if change.title is not None:
            note.title = change.title.strip() or "Untitled"
        if change.body is not None:
            note.body = change.body
        if change.pinned is not None:
            note.pinned = change.pinned
        if (note.title, note.body) != before:
            note.embedding = None
        await db.flush()
        return note_json(note)


@router.put("/api/notes/{note_id}")
async def update_note(note_id: int, body: NoteIn, session=Depends(api_user)):
    return await _change_note(note_id, body)


@router.patch("/api/notes/{note_id}")
async def patch_note(note_id: int, body: NotePatch, session=Depends(api_user)):
    return await _change_note(note_id, body)


@router.delete("/api/notes/{note_id}")
async def delete_note(note_id: int, session=Depends(api_user)):
    async with session_scope() as db:
        result = await db.execute(delete(Note).where(Note.id == note_id).returning(Note.id))
        if result.scalar_one_or_none() is None:
            raise HTTPException(404, "note not found")
    return {"ok": True}


# --------------------------------------------------------------- reminders
def reminder_json(reminder: Reminder) -> dict:
    return {
        "id": reminder.id,
        "text": reminder.text,
        "remind_at": reminder.remind_at.isoformat(),
        "delivered": reminder.delivered,
        "created_at": reminder.created_at.isoformat(),
    }


@router.get("/api/reminders")
async def list_reminders(limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    async with session_scope() as db:
        page = await fetch_page(db, select(Reminder), [Reminder.delivered.asc(), Reminder.remind_at.asc(), Reminder.id.asc()],
                                limit=limit, cursor=cursor)
    return {"reminders": [reminder_json(r) for r in page.items], "next_cursor": page.next_cursor}


class ReminderIn(BaseModel):
    text: str = Field(min_length=1, max_length=300)
    remind_at: datetime | None = None
    when: str | None = Field(default=None, max_length=120)  # natural language: "in 10 minutes", "tomorrow at 9am"


@router.post("/api/reminders")
async def create_reminder(body: ReminderIn, session=Depends(api_user)):
    moment = body.remind_at
    if moment is None and body.when:
        moment, _ = parse_when(tokenize(body.when), datetime.now(UTC).astimezone())
    if moment is None:
        raise HTTPException(422, "Give a time, e.g. 'in 20 minutes' or 'tomorrow at 9am'")
    if moment.tzinfo is None:
        moment = moment.astimezone()
    async with session_scope() as db:
        reminder = Reminder(text=body.text.strip(), remind_at=moment.astimezone(UTC))
        db.add(reminder)
        await db.flush()
        return reminder_json(reminder)


@router.delete("/api/reminders/{reminder_id}")
async def delete_reminder(reminder_id: int, session=Depends(api_user)):
    async with session_scope() as db:
        result = await db.execute(delete(Reminder).where(Reminder.id == reminder_id).returning(Reminder.id))
        if result.scalar_one_or_none() is None:
            raise HTTPException(404, "reminder not found")
    return {"ok": True}


@router.post("/api/reminders/{reminder_id}/snooze")
async def snooze(reminder_id: int, minutes: int = 10, session=Depends(api_user)):
    from datetime import timedelta

    async with session_scope() as db:
        result = await db.execute(
            update(Reminder)
            .where(Reminder.id == reminder_id)
            .values(remind_at=datetime.now(UTC) + timedelta(minutes=max(1, min(minutes, 1440))), delivered=False)
            .returning(Reminder.id)
        )
        if result.scalar_one_or_none() is None:
            raise HTTPException(404, "reminder not found")
    return {"ok": True}
