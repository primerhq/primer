"""The one query behind a reference-integrity block, and what references an agent and a graph.

A parent must not be deleted while a child row references it. The REST routes and the system tools share this query and
the :data:`AGENT_REFERENCES` / :data:`GRAPH_REFERENCES` declarations, so they cannot disagree. Two kinds have their own
:data:`Lookup`: a session references only while it is not ended, and a graph references through its ``nodes`` list.
"""

from __future__ import annotations

import json
import logging
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from primer.model.except_ import RowDecodeError
from primer.model.graph import Graph
from primer.model.model_profile import ModelProfile
from primer.model.storage import CursorPage, FieldRef, OffsetPage, Op, Predicate, Value
from primer.model.trigger import Subscription
from primer.model.workspace_session import SessionStatus, WorkspaceSession

logger = logging.getLogger(__name__)

# ``(storage of the child kind, parent id) -> a referencing row or None``, for references the field query cannot express.
Lookup = Callable[[Any, str], Awaitable[Any | None]]

# The storage layer caps a page at this many rows; a walk over every row asks for full pages.
_PAGE = 200

# Errors that can only come from decoding a stored row: text that is not JSON, or a shape the model rejects.
_DECODE_ERRORS = (ValidationError, json.JSONDecodeError)

# The name of the method both backends decode a row in (``SqliteStorage._from_row`` and ``PostgresStorage._from_row``).
_ROW_DECODER = "_from_row"


def _is_row_decode_failure(exc: BaseException) -> bool:
    """Whether ``exc`` from ``storage.list`` means a stored row could not be decoded, as opposed to a bug or an outage.

    ``RowDecodeError``, ``ValidationError`` and ``JSONDecodeError`` count. A ``TypeError`` (JSON that is not an object)
    counts only when raised under the backend's row decoder, which is found by its method name; other ``TypeError``s do
    not.
    """
    if isinstance(exc, RowDecodeError):
        return True
    if isinstance(exc, _DECODE_ERRORS):
        return True
    if isinstance(exc, TypeError):
        return any(frame.name == _ROW_DECODER for frame in traceback.extract_tb(exc.__traceback__))
    return False


async def first_referencing_row(
    storage: Any, *, field: str, op: Op, parent_id: str, also: Predicate | None = None,
) -> Any | None:
    """One child row whose ``field`` matches ``parent_id`` under ``op`` (``EQ``, or ``CONTAINS`` for an array field),
    ANDed with ``also``, or ``None``. Only one row is fetched.
    """
    match: Predicate = Predicate(left=FieldRef(name=field), op=op, right=Value(value=parent_id))
    if also is not None:
        match = Predicate(left=match, op=Op.AND, right=also)
    page = await storage.find(match, OffsetPage(offset=0, length=1, want_total=False))
    return page.items[0] if page.items else None


# "Not ended" rather than a list of statuses, so a status added later blocks a delete by default.
_NOT_ENDED = Predicate(left=FieldRef(name="status"), op=Op.NE, right=Value(value=SessionStatus.ENDED.value))


async def first_live_session_bound_to_agent(storage: Any, parent_id: str) -> Any | None:
    return await first_referencing_row(
        storage, field="binding.agent_id", op=Op.EQ, parent_id=parent_id, also=_NOT_ENDED,
    )


async def first_live_session_bound_to_graph(storage: Any, parent_id: str) -> Any | None:
    return await first_referencing_row(
        storage, field="binding.graph_id", op=Op.EQ, parent_id=parent_id, also=_NOT_ENDED,
    )


@dataclass(frozen=True)
class UnreadableRow:
    """Stands in for a row that does not decode, where a referencing row is expected. It blocks the delete, since that
    row may name the parent, and is named by the last graph that did read.
    """

    id: str


async def _first_graph_with_node(
    storage: Any, parent_id: str, *, node_kind: str, id_attr: str, skip_own_row: bool,
) -> Any | None:
    """The first graph whose ``nodes`` hold a node of ``node_kind`` with ``id_attr == parent_id``, or ``None``.

    Walks every graph by cursor (an offset walk skips rows deleted mid-walk). The match is exact on the node's ``kind``;
    ``skip_own_row`` keeps a graph that names itself deletable. A page that fails to decode is re-walked one row at a
    time, and the first unreadable row refuses the delete.
    """

    def names_parent(graph: Any) -> bool:
        if skip_own_row and graph.id == parent_id:
            return False
        return any(
            getattr(node, "kind", None) == node_kind and getattr(node, id_attr, None) == parent_id for node in graph.nodes
        )

    cursor: str | None = None
    last_readable: str | None = None
    length = _PAGE
    while True:
        try:
            page = await storage.list(CursorPage(cursor=cursor, length=length))
        except Exception as exc:
            if not _is_row_decode_failure(exc):
                raise
            if length > 1:
                length = 1
                continue
            where = f"after {last_readable}" if last_readable is not None else "that comes first"
            logger.warning(
                "references: a graph row (%s) cannot be decoded; it blocks the delete of %r until it is fixed or removed",
                where, parent_id, exc_info=exc,
            )
            return UnreadableRow(id=f"unreadable graph row {where}")
        for graph in page.items:
            if names_parent(graph):
                return graph
            last_readable = graph.id
        if page.next_cursor is None:
            return None
        cursor = page.next_cursor


async def first_graph_with_agent_node(storage: Any, parent_id: str) -> Any | None:
    return await _first_graph_with_node(storage, parent_id, node_kind="agent", id_attr="agent_id", skip_own_row=False)


async def first_graph_with_subgraph_node(storage: Any, parent_id: str) -> Any | None:
    return await _first_graph_with_node(storage, parent_id, node_kind="graph", id_attr="graph_id", skip_own_row=True)


async def first_graph_with_profile_override(storage: Any, parent_id: str) -> Any | None:
    """A graph whose agent node overrides the model profile with ``parent_id`` (graph save validates that id)."""
    return await _first_graph_with_node(storage, parent_id, node_kind="agent", id_attr="profile_id", skip_own_row=False)


@dataclass(frozen=True)
class ReferenceSpec:
    """One child kind that blocks a parent's deletion, declared once for the route and the tool. With a ``lookup``,
    ``child_field`` only documents where the reference lives.
    """

    child_kind: str
    child_model: type
    child_field: str
    op: Op = Op.EQ
    lookup: Lookup | None = None


AGENT_REFERENCES: tuple[ReferenceSpec, ...] = (
    ReferenceSpec("graph", Graph, "nodes[].agent_id", lookup=first_graph_with_agent_node),
    ReferenceSpec("session", WorkspaceSession, "binding.agent_id", lookup=first_live_session_bound_to_agent),
    ReferenceSpec("trigger subscription", Subscription, "config.agent_id"),
)

# What blocks a model profile's deletion besides an agent and an aggregate member (those two are declared where the profile guards are).
MODEL_PROFILE_GRAPH_REFERENCE = ReferenceSpec(
    "graph", Graph, "nodes[].profile_id", lookup=first_graph_with_profile_override,
)

GRAPH_REFERENCES: tuple[ReferenceSpec, ...] = (
    ReferenceSpec("graph", Graph, "nodes[].graph_id", lookup=first_graph_with_subgraph_node),
    ReferenceSpec("session", WorkspaceSession, "binding.graph_id", lookup=first_live_session_bound_to_graph),
    ReferenceSpec("trigger subscription", Subscription, "config.graph_id"),
)


async def _readable(storage_provider: Any, person: Any, child: Any) -> bool:
    """Whether ``person`` may read the referencing row: a session through its workspace, a subscription through its
    trigger and reach, any other row through its own ``access`` (a row with none is admin-only).
    """
    from primer.access.policy import level_of
    from primer.access.workspaces import workspace_level
    from primer.model.trigger import Trigger
    from primer.trigger.reach import subscription_in_reach

    if person.is_admin:
        return True
    if isinstance(child, WorkspaceSession):
        return await workspace_level(storage_provider, person, child.workspace_id) is not None
    if isinstance(child, Subscription):
        trigger = await storage_provider.get_storage(Trigger).get(child.trigger_id)
        return (
            trigger is not None and level_of(person, trigger.access) is not None
            and await subscription_in_reach(storage_provider, person, child)
        )
    access = getattr(child, "access", None)
    return access is not None and level_of(person, access) is not None


async def referenced_by_text(
    storage_provider: Any, person: Any, *, error_code: str, child_kind: str, parent_id: str, child: Any,
) -> str:
    """The 409 text of a delete ``child`` blocks. It names the row only when ``person`` can read it, so a delete never
    reveals a row the caller cannot see.
    """
    if await _readable(storage_provider, person, child):
        return f"{error_code}: 1 {child_kind}(s) reference {parent_id!r} (first: {child.id!r})"
    return f"{error_code}: 1 other entity references {parent_id!r}"


async def default_agent_refusal(storage_provider: Any, agent_id: str, *, exempt: str) -> str | None:
    """Why ``agent_id`` may not be deleted when it is the system default agent, or ``None`` when it may.

    The default lives in ``system_state``, so it cannot be one of :data:`AGENT_REFERENCES`; route and tool call this
    after those blocks. ``exempt`` (the seeded primer) stays deletable, or an install could not be. The sentence names
    the only remedy: the seed pass makes ``exempt`` the default again.
    """
    if agent_id == exempt:
        return None
    state = await storage_provider.get_system_state()
    if getattr(state, "default_agent_id", None) != agent_id:
        return None
    return (
        f"in_use_by: agent {agent_id!r} is the system default agent, which sessions created without a binding run; "
        f"no route or tool sets the default, so run POST /v1/setup/seed (or restart the server) to reset it to {exempt!r}, "
        f"then delete {agent_id!r} again"
    )


__all__ = [
    "AGENT_REFERENCES",
    "GRAPH_REFERENCES",
    "MODEL_PROFILE_GRAPH_REFERENCE",
    "Lookup",
    "ReferenceSpec",
    "UnreadableRow",
    "default_agent_refusal",
    "first_graph_with_agent_node",
    "first_graph_with_subgraph_node",
    "first_live_session_bound_to_agent",
    "first_live_session_bound_to_graph",
    "first_referencing_row",
]
