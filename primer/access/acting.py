"""The acting person: who the current request, listing or tool call acts for.

One ContextVar, set by the auth middleware for every authenticated request (REST, WebSocket, MCP) and by the tool
manager around each listing and call of a run, from the run's ``initiated_by``, so a request's person never leaks into a
run. A leaf module: it imports nothing from primer at runtime, so the storage layer can read it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from primer.access.person import Person

_ACTING: ContextVar[Person | None] = ContextVar("primer_acting_person", default=None)


@contextmanager
def acting_as(person: Person | None) -> Iterator[None]:
    """Act as ``person`` inside the block (``None``: nobody); the previous person is back on exit, whatever happens inside."""
    token = _ACTING.set(person)
    try:
        yield
    finally:
        _ACTING.reset(token)


def acting_person() -> Person | None:
    """The person the current code acts for, or ``None`` when nobody is acting (worker internals, trigger dispatch, the dispatcher)."""
    return _ACTING.get()


def actor_label(person: Person | None) -> str:
    """The event actor for ``person``: ``user:<user id>``, else ``system`` (the system person, or nobody acting)."""
    if person is not None and person.user_id:
        return f"user:{person.user_id}"
    return "system"


__all__ = ["acting_as", "acting_person", "actor_label"]
