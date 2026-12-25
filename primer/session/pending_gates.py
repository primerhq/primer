"""Enumerate + resolve pending human-decision gates on a parked session.

A parked ``WorkspaceSession`` carries exactly one pending item in the
common (non-graph) case: ``parked_state['yielded']``. A graph park is
different -- a single superstep can suspend on SEVERAL nodes at once (a
fan-out with concurrent approval gates, or a mix of tool-call approvals
and agent-node ``ask_user`` yields), and only the FIRST of those is
projected onto the top-level ``yielded`` blob
(:meth:`primer.graph._checkpoint._CheckpointMixin._build_pending_park_yield`).
The rest live only in ``parked_state['graph_checkpoint']``'s
``pending_toolcalls`` / ``pending_agent_yields`` lists.

Before this module, every REST consumer read ``yielded`` alone, so a
reply aimed at any gate but the primary one had nothing to match against
and 404'd -- even though :mod:`primer.channel.inbox` already resolves any
entry correctly for channel replies. :func:`enumerate_pending_gates` and
:func:`resolve_pending_gate` are the ONE shared implementation for both
directions (list everything pending / find one by tool_call_id), used by
``workspaces.py``'s session yields lister and both
``tool_approval.py`` pending/respond routes, so the three call sites
can't drift the way the primary-only projection and the inbox's own
matcher already have.

Deliberately reads the checkpoint's raw ``pending_toolcalls`` /
``pending_agent_yields`` -- NOT
:func:`primer.worker.yield_runtime.merge_pending_dispatch`'s
``pending_dispatch``-based view. That view is purpose-built for channel
prompts and denormalises tool-call approval entries down to
``{"original_call": ...}``, dropping ``policy_id`` / ``approval_type`` /
``gate_reason`` / ``approvers`` and the entry's own ``parked_event_key``
entirely (channel dispatch only ever needs a human-readable prompt +
the ability to reconstruct the unscoped key by convention). REST needs
the real stored event_key (a graph fan-out gate's key may be
node-scoped) plus the full metadata for approver enforcement and the
audit record, so this module goes straight to the source fields instead.

Known, accepted gap: a checkpoint written before 575c9b1d can carry a
``pending_toolcalls``/``pending_agent_yields`` entry whose own
``resume_metadata`` lacks ``original_call`` (main's top-level
``yielded``-projection read had its own reconstruction for that legacy
shape, which this module does not reproduce) -- verified real but not
worth a fallback here: that pre-575c9b1d window was brief and no park
from it survived into this deployment.

A round of tool jobs is the third shape: its blob has no ``yielded``, and the gates its jobs wait on are listed at
``parked_state[PENDING_TASK_GATES]``, already in this module's entry shape, plus ``task_id`` and ``deadline``
(:func:`primer.session.task_gates.project_task_gates`).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from primer.model.workspace_session import SessionStatus
from primer.model.yield_ import gate_id_of, parse_wait_deadline, wake_gate_id_of
from primer.session.gate_token import gate_token_matches
from primer.session.tool_wait_batches import is_tool_wait_park, park_has_jobs
from primer.session.yields import _tool_call_id_for


logger = logging.getLogger(__name__)

PENDING_TASK_GATES = "pending_task_gates"
"""Where a session parked on a round of tool jobs lists the gates its jobs wait on."""


def enumerate_pending_gates(blob: dict[str, Any]) -> list[dict[str, Any]]:
    """Every pending human-decision entry on a parked_state blob.

    Each entry is normalised to::

        {
            "kind": str,               # tool_name: "_approval", "ask_user", ...
            "node_id": str | None,     # graph node/instance id; None for a
                                        # non-graph (agent-session/chat) park
            "tool_call_id": str | None,
            "event_key": str | None,
            "resume_metadata": dict,     # carries the gate's ``gate_id`` when it has one
        }

    A non-graph park yields at most one entry, built from
    ``blob['yielded']``. A graph park yields one entry per pending
    tool-call approval (``graph_checkpoint['pending_toolcalls']``) followed
    by one per pending agent yield (``graph_checkpoint['pending_agent_yields']``)
    -- toolcalls first, matching
    :meth:`_CheckpointMixin._build_pending_park_yield`'s own primary-pick
    order, so callers that only look at ``[0]`` see the same "primary"
    entry that endpoint already projects today.

    A round of tool jobs adds one entry per gate its jobs wait on (see :data:`PENDING_TASK_GATES`), after the above.

    Returns ``[]`` for an unparked/empty blob.
    """
    return [*park_gates(blob), *(dict(entry) for entry in blob.get(PENDING_TASK_GATES) or [])]


def park_gates(blob: dict[str, Any]) -> list[dict[str, Any]]:
    """The entries of the park itself, not of the jobs it waits for."""
    checkpoint = blob.get("graph_checkpoint")
    if checkpoint:
        entries: list[dict[str, Any]] = []
        for p in checkpoint.get("pending_toolcalls") or []:
            entries.append({
                "kind": p.get("tool_name") or "_approval",
                "node_id": p.get("node_id"),
                "tool_call_id": p.get("tool_call_id"),
                "event_key": p.get("parked_event_key"),
                "resume_metadata": dict(p.get("resume_metadata") or {}),
            })
        for p in checkpoint.get("pending_agent_yields") or []:
            entries.append({
                "kind": p.get("tool_name") or "",
                "node_id": p.get("node_id"),
                "tool_call_id": p.get("tool_call_id"),
                "event_key": p.get("event_key"),
                "resume_metadata": dict(p.get("resume_metadata") or {}),
            })
        return entries

    yielded: dict[str, Any] = blob.get("yielded") or {}
    tool_name = yielded.get("tool_name")
    if not tool_name:
        return []
    return [{
        "kind": tool_name,
        "node_id": None,
        "tool_call_id": _tool_call_id_for(blob),
        "event_key": yielded.get("event_key"),
        "resume_metadata": dict(yielded.get("resume_metadata") or {}),
    }]


def gate_parked_at(session: Any, gate: dict[str, Any]) -> str | None:
    """Since when ``gate`` waits, as an ISO string: its own time (a job's gate), else the park's."""
    if gate.get("parked_at"):
        return gate["parked_at"]
    return session.parked_at.isoformat() if session.parked_at is not None else None


def as_single_park(
    blob: dict[str, Any], *, tool_call_id: str, gate_id: str | None, kind: str | None = None,
) -> dict[str, Any] | None:
    """The gate of a tool job that a request names, in the shape of a classic single park's blob.

    The entry under ``gate_id`` when one carries it, else the first under ``tool_call_id`` (the caller's own fence then
    refuses a ``gate_id`` that is no longer pending). ``blob`` itself for a graph park's own gate (or none). ``None``
    when ``blob`` is a round's park and no job waits on that call.
    """
    gate = resolve_pending_gate(blob, tool_call_id=tool_call_id, kind=kind, gate_id=gate_id)
    gate = gate or resolve_pending_gate(blob, tool_call_id=tool_call_id, kind=kind)
    if gate is None:
        return None if is_tool_wait_park(blob) else blob
    if "task_id" not in gate:
        return blob
    return {
        "tool_call_id": gate["tool_call_id"],
        "yielded": {
            "tool_name": gate["kind"], "event_key": gate["event_key"], "resume_metadata": gate["resume_metadata"],
        },
    }


def pending_key_deadlines(session: Any) -> dict[str, datetime]:
    """When each key of a parked session's park is due (GR-4), for the timer and timeout sweeps.

    A graph park's entry and a job's gate carry their own ``deadline``; any other park's primary key is due at
    ``parked_until``. A round of tool jobs' own key is never due (its ``parked_until`` is the earliest gate deadline),
    and a key the row does not wait on, or with no deadline, is left out.
    """
    out: dict[str, datetime] = {}
    waited = {*(session.parked_event_keys or []), session.parked_event_key}
    blob = getattr(session, "parked_state", None) or {}
    checkpoint = blob.get("graph_checkpoint") or {}
    for entry in [
        *(checkpoint.get("pending_toolcalls") or []),
        *(checkpoint.get("pending_agent_yields") or []),
        *(blob.get(PENDING_TASK_GATES) or []),
    ]:
        if not isinstance(entry, dict):
            continue
        key = entry.get("parked_event_key") or entry.get("event_key")
        deadline = parse_wait_deadline(entry.get("deadline"))
        if key in waited and deadline is not None:
            out[key] = min(deadline, out.get(key, deadline))
    if session.parked_event_key and session.parked_until is not None and not park_has_jobs(blob):
        out.setdefault(session.parked_event_key, session.parked_until)
    return out


def gate_is_decided(session: Any, gate: dict[str, Any]) -> bool:
    """Whether ``gate`` (an entry of :func:`enumerate_pending_gates` over ``session.parked_state``) already holds a decision stamped on the row.

    A respond stamps its decision before any worker runs it (:func:`primer.session.yields.durably_mark_session_resumable`):
    ``parked_status='resumable'`` and the wake under the gate's own event key (the singular ``resume_event_payload`` / ``resume_event_key`` and, on
    a multi-event park, the key's ``resume_event_payloads`` entry), whose payload names the gate it decides
    (:func:`~primer.model.yield_.with_wake_gate`). The gate stays in ``parked_state`` until a worker claims the row, so a pending read that does not
    ask this offers a gate whose respond can only answer 409 ``already_decided`` (or 404 ``gate_not_pending`` once the row is claimed): ticket 01a16ca6.

    * A row that is not ``resumable`` holds no decision.
    * A single-event park takes ONE wake (the flip advances it from ``parked`` only), so once it is ``resumable`` its gate is decided, timed out or
      cancelled: nothing more can be decided on it.
    * On a multi-event park (a graph park with several gates) a gate is decided when a wake held under its event key names it, or names no gate
      (a timeout marker, a decision from before gates had ids); a gate with no id is judged by the key alone. A held wake that names ANOTHER gate
      is not this one's decision.
    """
    if getattr(session, "parked_status", None) != "resumable":
        return False
    if not getattr(session, "parked_event_keys", None):
        return True
    event_key = gate.get("event_key")
    if not event_key:
        return False
    gate_id = gate_id_of(gate.get("resume_metadata"))
    state: dict[str, Any] = getattr(session, "parked_state", None) or {}
    held = [(state.get("resume_event_key"), state.get("resume_event_payload"))]
    held += [
        (entry.get("event_key"), entry.get("payload"))
        for entry in (state.get("resume_event_payloads") or {}).values()
        if isinstance(entry, dict)
    ]
    for key, payload in held:
        if key != event_key:
            continue
        named = wake_gate_id_of(payload)
        if named is None or gate_id is None or named == gate_id:
            return True
    return False


def undecided_pending_gates(session: Any) -> list[dict[str, Any]]:
    """The pending entries of ``session``'s park that a person can still decide: :func:`enumerate_pending_gates` less every
    :func:`gate_is_decided` one. What every pending read offers.

    An ended session offers none: an end without a worker keeps the park on the row."""
    if getattr(session, "status", None) == SessionStatus.ENDED:
        return []
    return [gate for gate in enumerate_pending_gates(getattr(session, "parked_state", None) or {}) if not gate_is_decided(session, gate)]


_PERSON_KINDS = frozenset({"_approval", "ask_user"})


def asks_a_person(session: Any) -> bool:
    """Whether ``session``'s park holds an approval or a question that nobody has answered yet."""
    return any(gate["kind"] in _PERSON_KINDS for gate in undecided_pending_gates(session))


_KEY_FIELD_BY_LIST = {"pending_toolcalls": "parked_event_key", "pending_agent_yields": "event_key"}
"""The field of each checkpoint list that holds the event key an entry waits on."""


def fired_key_names_a_pending_entry(checkpoint: dict[str, Any], event_key: str | None) -> bool:
    """Whether ``event_key`` is the key one of the checkpoint's pending human entries waits on."""
    if not event_key:
        return False
    return any(
        entry.get(field) == event_key
        for list_name, field in _KEY_FIELD_BY_LIST.items()
        for entry in checkpoint.get(list_name) or []
    )


def pending_entries(
    checkpoint: dict[str, Any], list_name: str, *, tool_call_id: str | None, event_key: str | None = None,
) -> list[dict[str, Any]]:
    """The entries of ``checkpoint[list_name]`` a reply answers (C-033 round 2, ticket 01a11fc6-0cce).

    The provider repeats ``tool_call_id`` across rounds AND across fan-out siblings of one superstep, so the raw id alone can name several entries. The event
    key a reply fired is the entry's own, so when it names a pending entry the selection is by it, in BOTH lists (a key that belongs to an agent-node yield
    must not also select a tool_call entry that shares the raw id). A key that names no entry (a park written before keys were node-scoped), or none at
    all (the key-less legacy drain), selects by the raw id as before.
    """
    entries = checkpoint.get(list_name) or []
    if fired_key_names_a_pending_entry(checkpoint, event_key):
        field = _KEY_FIELD_BY_LIST[list_name]
        return [entry for entry in entries if entry.get(field) == event_key]
    return [entry for entry in entries if entry.get("tool_call_id") == tool_call_id]


def matching_pending_gates(
    blob: dict[str, Any],
    *,
    tool_call_id: str,
    kind: str | None = None,
    gate_id: str | None = None,
    event_key: str | None = None,
) -> list[dict[str, Any]]:
    """Every pending entry a reply answers: :func:`resolve_pending_gate` takes the first, and a caller that must not guess between several (the audit record of a decision that named no gate) counts them."""
    entries = enumerate_pending_gates(blob)
    # The event key a reply fired names its gate exactly (see :func:`pending_entries`); the raw id decides only when the key names none.
    by_key = bool(event_key) and any(entry.get("event_key") == event_key for entry in entries)
    return [
        entry for entry in entries
        if (entry.get("event_key") == event_key if by_key else entry.get("tool_call_id") == tool_call_id)
        and (kind is None or entry.get("kind") == kind)
        and (gate_id is None or gate_token_matches(gate_id_of(entry.get("resume_metadata")), gate_id))
    ]


def resolve_pending_gate(
    blob: dict[str, Any],
    *,
    tool_call_id: str,
    kind: str | None = None,
    gate_id: str | None = None,
    event_key: str | None = None,
) -> dict[str, Any] | None:
    """The one pending entry matching ``tool_call_id`` (and ``kind`` / ``gate_id`` if given).

    ``kind`` narrows to one tool_name (e.g. ``"_approval"``) when a caller
    knows only entries of that kind can answer the request. Mirrors
    :func:`primer.api.routers.yields._graph_ask_user_dispatch`'s collision
    handling: two concurrent fan-out siblings can share a raw provider
    tool_call_id, which only ``gate_id`` can disambiguate: a caller that
    names the gate it answers gets exactly that entry (``None`` when the
    id given belongs to no pending entry, e.g. a gate since replaced by
    one under the same tool_call_id; a token shorter than a full id, which
    a platform with a tight limit sends, matches by prefix), and a caller
    that names none gets
    the first match with a warning rather than an exception.
    """
    matches = matching_pending_gates(blob, tool_call_id=tool_call_id, kind=kind, gate_id=gate_id, event_key=event_key)
    if len(matches) > 1:
        logger.warning(
            "resolve_pending_gate: %d pending entries share "
            "tool_call_id=%r (kind=%r); resolving the first",
            len(matches), tool_call_id, kind,
        )
    return matches[0] if matches else None


__all__ = [
    "PENDING_TASK_GATES",
    "as_single_park",
    "asks_a_person",
    "enumerate_pending_gates",
    "fired_key_names_a_pending_entry",
    "gate_is_decided",
    "gate_parked_at",
    "matching_pending_gates",
    "park_gates",
    "pending_entries",
    "resolve_pending_gate",
    "undecided_pending_gates",
]
