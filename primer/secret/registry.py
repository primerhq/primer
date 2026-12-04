"""The process-wide registry of resolved secret values (review C-1, fix round 1).

Every resolution registers the ``(name, value)`` pairs it resolved: the
per-call argument resolution at the two dispatch seams, and the config-time
``resolve_row`` (workspace templates and re-attach, MCP toolset headers and
env, provider credentials, channel tokens). Every redaction point masks
against the whole registry, not only the current call's ``used`` pairs: a
value resolved once stays redacted wherever it surfaces later - a tool output
that dumps an environment the value was put into, an error a provider build
raises, an event or a log record - because the in-flight window of the
resolution that put the value in flight is long over by then.

Empty values are skipped: a placeholder that resolved to an empty string
would write the placeholder back into every empty stretch of text. The
registry is bounded by the distinct (name, value) pairs and never removes
one: a rotation adds the new value and keeps the old, because a retired
provider or a container that keeps its environment may still surface an
old value, and the old value stays redacted for the process's life.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable

_lock = threading.Lock()
_pairs: dict[str, set[str]] = {}


def register_pairs(pairs: Iterable[tuple[str, str]]) -> None:
    """Register the ``(name, value)`` pairs a resolution produced.

    Empty values are skipped; a name registered again keeps every value it
    has held (a rotation adds the new value and never drops the old)."""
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
