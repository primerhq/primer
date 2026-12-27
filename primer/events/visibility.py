"""What a non-admin may see of the platform event log: one rule, for ``GET /v1/events`` and ``wait_for_event``.

The allowlist bounds the SHAPE a non-admin sees, redaction (:mod:`primer.events.redaction`) bounds the values. What a user
entered on a canvas (:data:`INPUT_KEYS`) is removed, not masked, from every session wake and every non-admin read, and a
non-admin wait may not match on it. Full rules: docs/dev/subsystems/triggers.md.
"""

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from primer.model.event import Event

#: Event-type prefixes a non-admin may see: the session and workspace lifecycle, and the session canvas.
USER_SAFE_PREFIXES: tuple[str, ...] = ("session.", "workspace.", "canvas.")
#: Exact event types a non-admin may see.
USER_SAFE_TYPES: frozenset[str] = frozenset({"tool.called", "turn.started", "trigger.fired", "llm.called", "wait.changed"})
#: Never user-safe though a safe prefix reaches it: ``session.wake`` carries no workspace and holds the wake payload.
UNSAFE_TYPES: frozenset[str] = frozenset({"session.wake"})
#: Event-type prefixes a non-admin may wait on only with a workspace or session matcher: the canvas events carry user-entered content.
SCOPED_PREFIXES: tuple[str, ...] = ("canvas.",)
#: The envelope fields a non-admin's ``eq`` matcher names to scope such a wait.
SCOPE_PATHS: tuple[str, ...] = ("workspace_id", "session_id")
#: The payload keys of an event type that hold what a user ENTERED: a Select's or an Html element's ``value``, an Html emit's ``data``.
#: They never leave the session they belong to through the event log, except to an admin reading ``GET /v1/events`` (module docstring).
INPUT_KEYS: dict[str, frozenset[str]] = {"canvas.event": frozenset({"value", "data"})}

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


def needs_scope(glob: str) -> bool:
    """Whether ``glob`` can match a kind of :data:`SCOPED_PREFIXES`, judged on its literal head."""
    cut = min((glob.find(c) for c in _GLOB_CHARS if c in glob), default=-1)
    head = glob if cut < 0 else glob[:cut]
    return any(head.startswith(p) or p.startswith(head) for p in SCOPED_PREFIXES)


def user_safe_kinds() -> list[str]:
    """The kinds a non-admin may see, as globs (``session.*`` for a prefix), for messages and tool descriptions."""
    return [f"{p}*" for p in USER_SAFE_PREFIXES] + sorted(USER_SAFE_TYPES)


def payload_without_input(event_type: Any, payload: Any) -> Any:
    """``payload`` without the keys of :data:`INPUT_KEYS` for ``event_type`` (removed, not masked); ``payload`` itself when it has none or
    is not a dict (an envelope read back from a wake is not typed)."""
    keys = INPUT_KEYS.get(event_type) if isinstance(event_type, str) else None
    if not keys or not isinstance(payload, dict) or not keys & payload.keys():
        return payload
    return {k: v for k, v in payload.items() if k not in keys}


def without_input(event: "Event") -> "Event":
    """``event`` without the payload keys of :data:`INPUT_KEYS` for its type (removed, not masked); ``event`` itself when it has none."""
    payload = payload_without_input(event.event_type, event.payload)
    return event if payload is event.payload else event.model_copy(update={"payload": payload})


def input_glob(glob: str) -> bool:
    """Whether the ``fnmatch`` glob ``glob`` matches an event type that carries input (a key of :data:`INPUT_KEYS`)."""
    return any(fnmatchcase(event_type, glob) for event_type in INPUT_KEYS)


def reads_input(path: str) -> bool:
    """Whether a matcher on the dotted ``path`` reads what a user entered: an input key, a key under one, or the whole payload.

    A path is looked up in the envelope first, then in the payload, so ``value`` reads ``payload.value``.
    """
    parts = path.split(".")
    if parts[0] == "payload":
        parts = parts[1:]
        if not parts:
            return True
    return any(parts[0] in keys for keys in INPUT_KEYS.values())


__all__ = [
    "INPUT_KEYS",
    "SCOPED_PREFIXES",
    "SCOPE_PATHS",
    "UNSAFE_TYPES",
    "USER_SAFE_PREFIXES",
    "USER_SAFE_TYPES",
    "input_glob",
    "needs_scope",
    "payload_without_input",
    "reads_input",
    "user_safe",
    "user_safe_glob",
    "user_safe_kinds",
    "without_input",
]
