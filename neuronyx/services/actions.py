"""AI-proposed actions with an explicit Accept / Decline step.

Flow: an utterance -> ``intents.detect_intents`` -> ``propose`` stores one
``Action`` row per intent and enqueues an ``action.prepare`` job for each, so
several actions are prepared *in parallel*. Each prepare handler builds a
preview (an email draft, a .docx staged in DATA/.tmp, the track it picked...).
The UI shows it in an app-like popup; nothing irreversible happens until the
user accepts. Pending proposals survive a closed tab and are listed again on
the next visit.

Feature modules register their kinds with :func:`register`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import defer

from ..core.jobs import JobContext, enqueue, handler
from ..core.paging import Page, fetch_page
from ..db import session_scope
from ..models import Action, Note, Reminder, Todo, new_id
from .intents import Intent

log = logging.getLogger("neuronyx.actions")


class ActionError(RuntimeError):
    pass


@dataclass(slots=True)
class ActionDraft:
    id: str
    kind: str
    params: dict[str, Any]
    request_text: str
    preview: dict[str, Any]
    conversation_id: int | None
    source: str
    ctx: JobContext | None = None


@dataclass(slots=True)
class ActionSpec:
    kind: str
    label: str
    icon: str
    app: str  # mail | word | excel | slides | player | tasks | notes | planner
    prepare: Callable[[ActionDraft], Awaitable[dict[str, Any]]]
    commit: Callable[[ActionDraft], Awaitable[dict[str, Any]]]
    discard: Callable[[ActionDraft], Awaitable[None]] | None = None
    editable: list[str] = field(default_factory=list)  # preview keys the user may edit before accepting


REGISTRY: dict[str, ActionSpec] = {}


def register(spec: ActionSpec) -> None:
    REGISTRY[spec.kind] = spec


HEAVY = (Action.request_text, Action.params, Action.preview, Action.result)  # a preview holds a whole document or every sheet row


def serialize(action: Action) -> dict[str, Any]:
    return {**_row(action), **{column.key: getattr(action, column.key) for column in HEAVY}}


def _row(action: Action) -> dict[str, Any]:
    """Everything but the HEAVY columns: what a list shows."""
    spec = REGISTRY.get(action.kind)
    return {
        "id": action.id,
        "kind": action.kind,
        "status": action.status,
        "title": action.title,
        "error": action.error,
        "job_id": action.job_id,
        "source": action.source,
        "conversation_id": action.conversation_id,
        "label": spec.label if spec else action.kind,
        "icon": spec.icon if spec else "sparkling",
        "app": spec.app if spec else "",
        "editable": spec.editable if spec else [],
        "created_at": action.created_at.isoformat() if action.created_at else None,
    }


def _draft(action: Action, ctx: JobContext | None = None) -> ActionDraft:
    return ActionDraft(action.id, action.kind, dict(action.params or {}), action.request_text,
                       dict(action.preview or {}), action.conversation_id, action.source, ctx)


async def propose(intents: list[Intent], request_text: str, *, conversation_id: int | None, source: str) -> list[dict[str, Any]]:
    actions: list[Action] = []
    async with session_scope() as db:
        for intent in intents:
            if intent.kind not in REGISTRY:
                continue
            action = Action(
                kind=intent.kind,
                title=intent.summary[:200],
                request_text=request_text[:4000],
                params=intent.params,
                conversation_id=conversation_id,
                source=source,
                status="preparing",
                job_id=new_id(),
            )
            db.add(action)
            actions.append(action)
        await db.flush()
    for action in actions:
        await enqueue("action.prepare", {"action_id": action.id}, title=action.title, job_id=action.job_id, notify=True)
    return [serialize(action) for action in actions]


@handler("action.prepare")
async def prepare_job(ctx: JobContext) -> dict[str, Any]:
    action_id = ctx.payload["action_id"]
    async with session_scope() as db:
        action = await db.get(Action, action_id)
        if action is None:
            return {"skipped": "missing"}
        if action.status not in ("preparing",):
            return {"skipped": action.status}
        draft = _draft(action, ctx)
    spec = REGISTRY.get(draft.kind)
    if spec is None:
        raise ActionError(f"no handler for {draft.kind}")
    await ctx.progress(5, "preparing")
    try:
        preview = await spec.prepare(draft)
    except Exception as exc:
        async with session_scope() as db:
            await db.execute(update(Action).where(Action.id == action_id).values(status="failed", error=str(exc)[:1000]))
        await ctx.emit("action", {"id": action_id, "status": "failed", "error": str(exc)[:300]})
        raise
    async with session_scope() as db:
        result = await db.execute(
            update(Action)
            .where(Action.id == action_id, Action.status == "preparing")
            .values(status="proposed", preview=preview)
            .returning(Action.id)
        )
        if result.scalar_one_or_none() is None:  # declined while preparing
            if spec.discard:
                await spec.discard(_draft_from_preview(draft, preview))
            return {"action_id": action_id, "status": "declined"}
        action = await db.get(Action, action_id)
        payload = serialize(action)
    await ctx.emit("action", payload)
    return {"action_id": action_id, "status": "proposed", "link": "/?action=" + action_id}


def _draft_from_preview(draft: ActionDraft, preview: dict[str, Any]) -> ActionDraft:
    draft.preview = preview
    return draft


async def get_action(action_id: str) -> dict[str, Any] | None:
    async with session_scope() as db:
        action = await db.get(Action, action_id)
        return serialize(action) if action else None


async def accept(action_id: str, edits: dict[str, Any] | None = None) -> dict[str, Any]:
    async with session_scope() as db:
        claimed = await db.execute(
            update(Action).where(Action.id == action_id, Action.status == "proposed").values(status="committing").returning(Action.id)
        )
        if claimed.scalar_one_or_none() is None:
            current = await db.get(Action, action_id)
            raise ActionError("action not found" if current is None else f"action is {current.status}")
        action = await db.get(Action, action_id)
        draft = _draft(action)
    spec = REGISTRY[draft.kind]
    if edits:
        for name in spec.editable:
            if name in edits:
                draft.preview[name] = edits[name]
    try:
        result = await spec.commit(draft)
    except Exception as exc:
        async with session_scope() as db:
            await db.execute(
                update(Action).where(Action.id == action_id).values(status="proposed", error=f"{type(exc).__name__}: {exc}"[:1000])
            )
        raise ActionError(str(exc)) from exc
    async with session_scope() as db:
        await db.execute(
            update(Action)
            .where(Action.id == action_id)
            .values(status="accepted", result=result, preview=draft.preview, error=None, decided_at=datetime.now(UTC))
        )
        action = await db.get(Action, action_id)
        return serialize(action)


async def decline(action_id: str) -> dict[str, Any]:
    async with session_scope() as db:
        result = await db.execute(
            update(Action)
            .where(Action.id == action_id, Action.status.in_(("proposed", "preparing", "failed")))
            .values(status="declined", decided_at=datetime.now(UTC))
            .returning(Action.id)
        )
        if result.scalar_one_or_none() is None:
            raise ActionError("action cannot be declined")
        action = await db.get(Action, action_id)
        draft = _draft(action)
        payload = serialize(action)
    spec = REGISTRY.get(draft.kind)
    if spec and spec.discard and draft.preview:
        try:
            await spec.discard(draft)
        except Exception:
            log.exception("discard failed for %s", action_id)
    return payload


async def pending(limit: int = 20, cursor: str | None = None) -> Page:
    """Waiting for a decision, newest first."""
    stmt = select(Action).where(Action.status.in_(("preparing", "proposed"))).options(*(defer(column, raiseload=True) for column in HEAVY))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, [Action.created_at.desc(), Action.id.desc()], limit=limit, cursor=cursor)
    return Page([_row(action) for action in page.items], page.next_cursor)


# ------------------------------------------------------------- simple kinds
async def _todo_prepare(draft: ActionDraft) -> dict[str, Any]:
    return {"title": draft.params.get("title", "New task")[:300], "priority": 2}


async def _todo_commit(draft: ActionDraft) -> dict[str, Any]:
    async with session_scope() as db:
        todo = Todo(title=str(draft.preview.get("title", "New task"))[:300], priority=int(draft.preview.get("priority", 2)), source="ai")
        db.add(todo)
        await db.flush()
        return {"todo_id": todo.id, "link": "/tasks"}


async def _reminder_prepare(draft: ActionDraft) -> dict[str, Any]:
    return {"text": draft.params.get("text", "Reminder")[:300], "remind_at": draft.params.get("remind_at")}


async def _reminder_commit(draft: ActionDraft) -> dict[str, Any]:
    when = datetime.fromisoformat(str(draft.preview["remind_at"]))
    if when.tzinfo is None:
        when = when.astimezone()
    async with session_scope() as db:
        reminder = Reminder(text=str(draft.preview.get("text", "Reminder"))[:300], remind_at=when.astimezone(UTC))
        db.add(reminder)
        await db.flush()
        return {"reminder_id": reminder.id, "link": "/tasks"}


async def _note_prepare(draft: ActionDraft) -> dict[str, Any]:
    return {"title": draft.params.get("title", "Note")[:200], "body": draft.params.get("body", "")}


async def _note_commit(draft: ActionDraft) -> dict[str, Any]:
    async with session_scope() as db:
        note = Note(title=str(draft.preview.get("title") or "Note")[:200], body=str(draft.preview.get("body", "")))
        db.add(note)
        await db.flush()
        return {"note_id": note.id, "link": "/tasks#notes"}


register(ActionSpec("todo.add", "To-do", "todo-list", "tasks", _todo_prepare, _todo_commit, editable=["title", "priority"]))
register(ActionSpec("reminder.add", "Reminder", "alarm", "tasks", _reminder_prepare, _reminder_commit, editable=["text", "remind_at"]))
register(ActionSpec("note.add", "Note", "sticky-notes", "notes", _note_prepare, _note_commit, editable=["title", "body"]))
