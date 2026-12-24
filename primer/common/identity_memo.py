"""Memo of a costly pure function of an object, keyed by identity (the token estimates).

A weak reference ties an entry to the object's life; a ``guard`` value recomputes one resized in place.
"""

from __future__ import annotations

import weakref
from collections.abc import Callable, Hashable
from typing import Any, TypeVar

T = TypeVar("T")


class IdentityMemo:
    def __init__(self) -> None:
        self._entries: dict[int, tuple[weakref.ref[Any], Hashable, Any]] = {}

    def get(self, obj: Any, guard: Hashable, compute: Callable[[], T]) -> T:
        oid = id(obj)
        entry = self._entries.get(oid)
        if entry is not None and entry[0]() is obj and entry[1] == guard:
            return entry[2]
        value = compute()
        try:
            ref = weakref.ref(obj, lambda _ref, oid=oid: self._entries.pop(oid, None))
        except TypeError:  # not weak-referenceable: nothing safe to key on
            return value
        self._entries[oid] = (ref, guard, value)
        return value

    def __len__(self) -> int:
        return len(self._entries)
