"""Row iteration for data migrations, by keyset paging: offset paging is quadratic and counts on every page."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from primer.model.storage import CursorPage, Predicate

PAGE = 200


async def iter_rows(storage: Any, *, predicate: Predicate | None = None, page_size: int = PAGE) -> AsyncIterator[Any]:
    """Every row of a table (or those matching ``predicate``), a page at a time. A step may write the row it was
    handed.
    """
    cursor: str | None = None
    while True:
        page = await storage.find(predicate, CursorPage(cursor=cursor, length=page_size))
        for row in page.items:
            yield row
        cursor = page.next_cursor
        if cursor is None:
            return


async def read_all(storage: Any, *, page_size: int = PAGE) -> list[Any]:
    """Every row as a list, for the migrations that must see the whole table before writing (an owner election, a heir rule)."""
    return [row async for row in iter_rows(storage, page_size=page_size)]


__all__ = ["PAGE", "iter_rows", "read_all"]
