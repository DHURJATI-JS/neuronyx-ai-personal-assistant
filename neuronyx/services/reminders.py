"""Due reminders become notifications (the browser polls and shows a desktop notification)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import select, update

from ..db import session_scope
from ..models import Notification, Reminder

log = logging.getLogger("neuronyx.reminders")


async def deliver_due() -> int:
    now = datetime.now(UTC)
    async with session_scope() as db:
        due = (
            await db.execute(
                select(Reminder).where(Reminder.delivered.is_(False), Reminder.remind_at <= now).limit(50).with_for_update(skip_locked=True)
            )
        ).scalars().all()
        for reminder in due:
            db.add(Notification(kind="reminder", title="⏰ Reminder", body=reminder.text, link="/tasks"))
        if due:
            await db.execute(update(Reminder).where(Reminder.id.in_([r.id for r in due])).values(delivered=True))
        return len(due)


async def reminder_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await deliver_due()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("reminder delivery failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=10)
        except TimeoutError:
            pass
