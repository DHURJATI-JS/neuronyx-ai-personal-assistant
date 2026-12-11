"""To-dos, notes and reminders (the /tasks workspace)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, delete, select, update

from ..db import session_scope
from ..models import Note, Reminder, Todo
from ..security.auth import api_user, page_user
from ..services.intents import parse_when, tokenize
from ..templating import render

router = APIRouter()


@router.get("/tasks")
async def tasks_page(request: Request, session=Depends(page_user)):
    return render(request, "tasks.html", page="tasks", title="tasks")


# ------------------------------------------------------------------- todos
def todo_json(todo: Todo) -> dict:
    return {
        "id": todo.id,
        "title": todo.title,
        "notes": todo.notes,
        "priority": todo.priority,
        "due_at": todo.due_at.isoformat() if todo.due_at else None,
        "done": todo.done,
        "done_at": todo.done_at.isoformat() if todo.done_at else None,
        "source": todo.source,
        "created_at": todo.created_at.isoformat(),
    }


@router.get("/api/todos")
async def list_todos(show: Literal["open", "done", "all"] = "open", session=Depends(api_user)):
    stmt = select(Todo).order_by(
        Todo.done.asc(), Todo.priority.asc(), case((Todo.due_at.is_(None), 1), else_=0), Todo.due_at.asc(), Todo.id.desc()
    ).limit(500)
    if show == "open":
        stmt = stmt.where(Todo.done.is_(False))
    elif show == "done":
        stmt = stmt.where(Todo.done.is_(True))
    async with session_scope() as db:
        rows = (await db.execute(stmt)).scalars().all()
    return {"todos": [todo_json(t) for t in rows]}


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
    async with session_scope() as db:
        result = await db.execute(delete(Todo).where(Todo.done.is_(True)))
    return {"removed": result.rowcount or 0}


# ------------------------------------------------------------------- notes
def note_json(note: Note) -> dict:
    return {
        "id": note.id,
        "title": note.title,
        "body": note.body,
        "pinned": note.pinned,
        "created_at": note.created_at.isoformat(),
        "updated_at": note.updated_at.isoformat() if note.updated_at else None,
    }


@router.get("/api/notes")
async def list_notes(session=Depends(api_user)):
    async with session_scope() as db:
        rows = (await db.execute(select(Note).order_by(Note.pinned.desc(), Note.updated_at.desc()).limit(500))).scalars().all()
    return {"notes": [note_json(n) for n in rows]}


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


@router.put("/api/notes/{note_id}")
async def update_note(note_id: int, body: NoteIn, session=Depends(api_user)):
    async with session_scope() as db:
        note = await db.get(Note, note_id)
        if note is None:
            raise HTTPException(404, "note not found")
        changed = note.body != body.body or note.title != body.title
        note.title = body.title.strip() or "Untitled"
        note.body = body.body
        note.pinned = body.pinned
        if changed:
            note.embedding = None
        await db.flush()
        return note_json(note)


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
async def list_reminders(session=Depends(api_user)):
    async with session_scope() as db:
        rows = (await db.execute(select(Reminder).order_by(Reminder.delivered.asc(), Reminder.remind_at.asc()).limit(300))).scalars().all()
    return {"reminders": [reminder_json(r) for r in rows]}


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
