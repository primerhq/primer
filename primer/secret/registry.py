"""The process-wide registry of resolved secret values.

Every resolution registers its pairs and every redaction point masks against all of them, so a value stays redacted
wherever it surfaces later. Empty values are skipped (they would mask everywhere) and nothing is removed: a rotated-out
value may still surface from an old provider or container.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable

_lock = threading.Lock()
_pairs: dict[str, set[str]] = {}


def register_pairs(pairs: Iterable[tuple[str, str]]) -> None:
    """Register resolved pairs; empty values are skipped and a name keeps every value it has held."""
    with _lock:
        for name, value in pairs:
            if value:
                _pairs.setdefault(name, set()).add(value)


def all_pairs() -> tuple[tuple[str, str], ...]:
    """A snapshot of the registered non-empty ``(name, value)`` pairs."""
    with _lock:
        return tuple(
            (name, value) for name, values in _pairs.items() for value in values
        )


def reset() -> None:
    """Drop every entry. Test isolation: the registry is process-wide."""
    with _lock:
        _pairs.clear()


__all__ = ["all_pairs", "register_pairs", "reset"]
