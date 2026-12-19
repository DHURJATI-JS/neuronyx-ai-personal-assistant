"""Cursor ("keyset") pagination - the one way list endpoints page.

A page is "the next N rows after this one", found through an index, instead of OFFSET (which makes PostgreSQL read and
throw away every earlier row). Pages stay correct while rows are added or removed: nothing is skipped or repeated.

    async def list_things(limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
        async with session_scope() as db:
            page = await fetch_page(db, select(Thing), [Thing.created_at.desc(), Thing.id.desc()], limit=limit, cursor=cursor)
        return {"things": [thing_json(t) for t in page.items], "next_cursor": page.next_cursor}

Rules for ``order``: end with a unique column (the id), no NULLs (``func.coalesce(col, FAR_FUTURE)``), and prefer one
direction for every column, so the index answers "after this row" directly. ``next_cursor`` is None on the last page:
one extra row is read to know that, never a COUNT(*). Pass ``tag`` when an endpoint has several sort orders.
"""

from __future__ import annotations

import base64
import binascii
import json
from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import HTTPException, Query
from sqlalchemy import BigInteger, Select, and_, literal, or_, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import UnaryExpression

DEFAULT_PAGE = 50
MAX_PAGE = 200
CURSOR_MAX_CHARS = 1200
FAR_FUTURE = datetime(9999, 1, 1, tzinfo=timezone.utc)  # stands in for NULL dates that sort last

PageLimit = Annotated[int, Query(ge=1, le=MAX_PAGE)]
PageCursor = Annotated[str | None, Query(max_length=CURSOR_MAX_CHARS)]


@dataclass(slots=True)
class Page:
    items: list[Any]
    next_cursor: str | None


def _bad() -> HTTPException:
    return HTTPException(400, "invalid cursor - reload the list")


def encode_cursor(values: Sequence[Any], tag: str = "") -> str:
    out: list[Any] = [tag]
    for value in values:
        if value is None:
            raise TypeError("a paging key is NULL: coalesce it in the ORDER BY")
        out.append(value.isoformat() if isinstance(value, datetime) else value)
    raw = json.dumps(out, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str, tag: str, count: int) -> list[Any]:
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        data = json.loads(raw)
    except (binascii.Error, ValueError, RecursionError) as exc:
        raise _bad() from exc
    if not isinstance(data, list) or len(data) != count + 1 or data[0] != tag:
        raise _bad()
    return data[1:]


def _typed(value: Any, column: Any) -> Any:
    """A cursor comes back from the client: the value must fit the column, or the database would raise."""
    kind = column.type.python_type
    if kind is datetime:
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError as exc:
                raise _bad() from exc
            if parsed.tzinfo is not None:
                return parsed
    elif kind is bool:
        if isinstance(value, bool):
            return value
    elif kind is int:
        bits = 63 if isinstance(column.type, BigInteger) else 31
        if isinstance(value, int) and not isinstance(value, bool) and -(2**bits) <= value < 2**bits:
            return value
    elif kind is float:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    elif kind is str and isinstance(value, str) and "\x00" not in value:
        return value
    raise _bad()


def _split(expr: Any) -> tuple[Any, bool]:
    """``col.desc()`` -> (col, True); ``col.asc()`` or a bare column -> (col, False)."""
    if isinstance(expr, UnaryExpression) and expr.modifier in (operators.desc_op, operators.asc_op):
        return expr.element, expr.modifier is operators.desc_op
    return expr, False


def _after(keys: list[tuple[Any, bool]], values: list[Any]) -> Any:
    binds = [literal(value, column.type) for value, (column, _) in zip(values, keys)]
    if len({desc for _, desc in keys}) == 1:  # one direction: a row comparison, answered straight from the index
        left, right = tuple_(*(column for column, _ in keys)), tuple_(*binds)
        return left < right if keys[0][1] else left > right
    steps = []
    for i, (column, desc) in enumerate(keys):
        same = [keys[j][0] == binds[j] for j in range(i)]
        steps.append(and_(*same, column < binds[i] if desc else column > binds[i]))
    first, desc = keys[0]
    return and_(first <= binds[0] if desc else first >= binds[0], or_(*steps))  # the first bound can use the index


async def fetch_page(db: AsyncSession, stmt: Select, order: Sequence[Any], *, limit: int, cursor: str | None = None,
                     tag: str = "") -> Page:
    """One query: the page after ``cursor``. ``select(Model)`` gives model objects, wider selects give tuples."""
    keys = [_split(expr) for expr in order]
    if cursor:
        values = decode_cursor(cursor, tag, len(keys))
        stmt = stmt.where(_after(keys, [_typed(value, column) for value, (column, _) in zip(values, keys)]))
    stmt = stmt.add_columns(*(column.label(f"page_key_{i}") for i, (column, _) in enumerate(keys)))
    rows = (await db.execute(stmt.order_by(*order).limit(limit + 1))).all()
    more, rows = len(rows) > limit, rows[:limit]
    width = len(keys)
    next_cursor = encode_cursor(rows[-1][-width:], tag) if more else None
    items = [tuple(row[:-width]) for row in rows]
    return Page([item[0] for item in items] if items and len(items[0]) == 1 else items, next_cursor)


def list_page(items: Sequence[Any], key: Callable[[Any], tuple], *, limit: int, cursor: str | None = None, tag: str = "") -> Page:
    """The same for lists that do not come from the database (a folder on disk), already sorted ascending by ``key``
    (a tuple of str / int / bool). Continues after the last item's key, so files may come and go between pages."""
    start = 0
    if cursor and items:
        sample = key(items[0])
        values = decode_cursor(cursor, tag, len(sample))
        if any(type(value) is not type(part) for value, part in zip(values, sample)):
            raise _bad()
        start = bisect_right(items, tuple(values), key=key)
    rows = list(items[start:start + limit])
    more = start + limit < len(items)
    return Page(rows, encode_cursor(key(rows[-1]), tag) if more and rows else None)
