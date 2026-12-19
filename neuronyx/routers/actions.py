"""Accept / decline AI-proposed actions (the app-like popups)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..core.paging import PageCursor, PageLimit
from ..security.auth import api_user
from ..services import actions as actions_service
from ..services.intents import detect_intents

router = APIRouter()


@router.get("/api/actions/pending")
async def pending(limit: PageLimit = 20, cursor: PageCursor = None, session=Depends(api_user)):
    """Titles and states only: load ``/api/actions/{id}`` to show (or edit) one of them."""
    page = await actions_service.pending(limit, cursor)
    return {"actions": page.items, "next_cursor": page.next_cursor}


@router.get("/api/actions/{action_id}")
async def get_action(action_id: str, session=Depends(api_user)):
    action = await actions_service.get_action(action_id)
    if action is None:
        raise HTTPException(404, "action not found")
    return action


class AcceptIn(BaseModel):
    edits: dict[str, Any] = Field(default_factory=dict)


@router.post("/api/actions/{action_id}/accept")
async def accept(action_id: str, body: AcceptIn, session=Depends(api_user)):
    try:
        return await actions_service.accept(action_id, body.edits)
    except actions_service.ActionError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/actions/{action_id}/decline")
async def decline(action_id: str, session=Depends(api_user)):
    try:
        return await actions_service.decline(action_id)
    except actions_service.ActionError as exc:
        raise HTTPException(409, str(exc)) from exc


class ProposeIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    source: str = Field(default="chat", max_length=16)
    conversation_id: int | None = None


@router.post("/api/actions/propose")
async def propose(body: ProposeIn, session=Depends(api_user)):
    intents = detect_intents(body.text)
    if not intents:
        return {"actions": [], "detected": []}
    created = await actions_service.propose(intents, body.text, conversation_id=body.conversation_id, source=body.source)
    return {"actions": created, "detected": [i.kind for i in intents]}


@router.post("/api/actions/detect")
async def detect(body: ProposeIn, session=Depends(api_user)):
    return {"intents": [{"kind": i.kind, "params": i.params, "summary": i.summary} for i in detect_intents(body.text)]}
