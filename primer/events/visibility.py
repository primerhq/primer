"""What a non-admin may see of the platform event log: one rule, for ``GET /v1/events`` and ``wait_for_event``.

The allowlist bounds the SHAPE a non-admin sees, redaction (:mod:`primer.events.redaction`) bounds the values. Full rules:
docs/dev/subsystems/triggers.md.
"""

from __future__ import annotations

#: Event-type prefixes a non-admin may see: the session and workspace lifecycle. Never add ``canvas.``: rows of older
#: releases stay in the log until they age out, and they can hold what a person typed.
USER_SAFE_PREFIXES: tuple[str, ...] = ("session.", "workspace.")
#: Exact event types a non-admin may see.
USER_SAFE_TYPES: frozenset[str] = frozenset({"tool.called", "turn.started", "trigger.fired", "llm.called", "wait.changed"})
#: Never user-safe though a safe prefix reaches it: ``session.wake`` carries no workspace and holds the wake payload.
UNSAFE_TYPES: frozenset[str] = frozenset({"session.wake"})

# What makes an ``fnmatch`` glob more than a literal name (the dispatcher matches ``event_types`` with ``fnmatchcase``,
# ``primer.events.filters.matches``; the REST route reads a glob's literal head the same way).
_GLOB_CHARS = "*?["


def user_safe(event_type: str) -> bool:
    """Whether a non-admin may see an event of type ``event_type``."""
    if event_type in UNSAFE_TYPES:
        return False
    return event_type in USER_SAFE_TYPES or any(event_type.startswith(p) for p in USER_SAFE_PREFIXES)


def user_safe_glob(glob: str) -> bool:
    """Whether EVERY event type the ``fnmatch`` glob can match is one a non-admin may see.

    A wildcard glob is judged by its literal head, which must already begin with a safe PREFIX: ``session.*`` passes, ``*``,
    ``agent.*`` and ``session*`` do not.
    """
    cut = min((glob.find(c) for c in _GLOB_CHARS if c in glob), default=-1)
    if cut < 0:
        return user_safe(glob)
    head = glob[:cut]
    return any(head.startswith(p) for p in USER_SAFE_PREFIXES)


def user_safe_kinds() -> list[str]:
    """The kinds a non-admin may see, as globs (``session.*`` for a prefix), for messages and tool descriptions."""
    return [f"{p}*" for p in USER_SAFE_PREFIXES] + sorted(USER_SAFE_TYPES)


__all__ = [
    "UNSAFE_TYPES",
    "USER_SAFE_PREFIXES",
    "USER_SAFE_TYPES",
    "user_safe",
    "user_safe_glob",
    "user_safe_kinds",
]
