"""Migration 38: the stored operator agent becomes primer (spec 5, task 4.1).

The reserved agent id ``operator`` ships as ``primer`` (display "Primer") from this build on: a
fresh install seeds ``primer`` and never knows the old id, and an upgraded install's rows are
moved in place here, the way migration 37 rewrote the stored references of a dropped tool.

* the ``Agent`` row: its id moves ``operator`` -> ``primer``. An update cannot change a row's
  id, so the move is a create and a delete inside one transaction: a crash leaves either id,
  not a half-rename. A row that still equals a previously shipped operator definition (the
  freezes in ``primer.bootstrap.seeded_agents_v1``, v1 through v5) also moves to the current
  primer definition - the seeded-definition carry-forward, the migration 34 rule, whose
  ``PREVIOUS_SHIPPED`` lineage this step reads. An edited row keeps its own description,
  prompt and tools under the new id; a row with no model profile is treated as edited (every
  shipped row carries one). While a ``primer`` row already exists the rename is skipped and a
  warning is logged: the id is no longer reserved, so a row that still holds ``operator`` is
  a user agent that stands beside the seeded one, not the seeded row.
* the ``WorkspaceSession`` rows: the binding and the pending binding switch (both dicts,
  ``kind == "agent"``) that name the old id - the prime main sessions and every other
  session bound to it. Graph bindings never name an agent and pass through.
* the graph agent nodes (``nodes`` entries with ``agent_id``); a tool node's ``tool_id`` is a
  scoped tool id and is never an agent id, so it passes through.
* the triggers' agent-subscription configs (``config.agent_id``; only the
  ``agent_fresh_session`` kind carries one).
* the approval records' issuer (``agent_id``, "the agent that issued the gated call, when
  known"): the renamed agent still exists under its new id, so the reference stays resolvable
  and the audit names the actor it recorded.
* the ``SystemState`` singleton's ``default_agent_id`` (the agent a binding-less create
  resolves to).

Chat history is left as it is, as migration 37 left it: a past tool call or message names the
actor it was recorded under and is a record, not a reference nothing dispatches on. The
on-disk session snapshots (``AgentBinding`` in the session's ``session.json``) are left as
they are too: they are rebuilt from the DB binding when the session's next turn is built.
Rows are paged by id (keyset, PERF-T16); a rewrite never changes a row's id, so nothing skips
or repeats. Update and delete are both no-ops a concurrent writer may win, so ``ConflictError``
is skipped. The views redefine the live models, so a stored row the live model may reject is
still read (see m002/m003/m019).
"""
from __future__ import annotations

import logging

from pydantic import ConfigDict, Field

from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import PREVIOUS_SHIPPED
from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable
from primer.model.except_ import ConflictError
from primer.storage.migrations._rows import iter_rows

logger = logging.getLogger(__name__)

_OLD_ID = "operator"
_NEW_ID = "primer"


class Agent(Identifiable):  # noqa: N801 - the class name selects the table
    """Migration-local view of an agent row: the shipped triple, the stored profile and the id; every other stored field kept as it is."""

    model_config = ConfigDict(extra="allow")

    description: str = Field(default="")
    model: dict = Field(default_factory=dict)
    system_prompt: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)


class WorkspaceSession(Identifiable):  # noqa: N801 - the class name selects the table
    """Migration-local view of a session row: the two binding dicts; every other stored field kept as it is."""

    model_config = ConfigDict(extra="allow")

    binding: dict | None = None
    pending_binding_switch: dict | None = None


class Graph(Identifiable):  # noqa: N801 - the class name selects the table
    """Migration-local view of a graph row: the node list; every other stored field kept as it is."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    nodes: list[dict] = Field(default_factory=list)


class Trigger(Identifiable):  # noqa: N801 - the class name selects the table
    """Migration-local view of a trigger row: the subscription config; every other stored field kept as it is."""

    model_config = ConfigDict(extra="allow")

    config: dict = Field(default_factory=dict)


class ToolApprovalRecord(Identifiable):  # noqa: N801 - the class name selects the table
    """Migration-local view of an approval record: the issuer; every other stored field kept as it is."""

    model_config = ConfigDict(extra="allow")

    agent_id: str | None = None


def _binding_names_old_id(binding: dict | None) -> bool:
    """A binding (or pending switch) dict that is an agent binding naming the old id."""
    return binding is not None and binding.get("kind") == "agent" and binding.get("agent_id") == _OLD_ID


def _rekeyed_binding(binding: dict | None) -> dict | None:
    """The dict with the agent id re-pointed; non-agent bindings pass through unchanged."""
    if not _binding_names_old_id(binding):
        return binding
    return {**binding, "agent_id": _NEW_ID}


def _equals_shipped(row: Agent, definition) -> bool:
    """Shipped equality (migration 34's rule): description and prompt list match, tools as a set."""
    return (
        row.description == definition.description
        and list(row.system_prompt) == list(definition.system_prompt)
        and set(row.tools) == set(definition.tools)
    )


class M038RenameOperatorToPrimer:
    """Rename the stored operator agent to primer and re-point every stored reference to the old id."""

    version = 38
    description = "Rename the stored operator agent to primer (bindings, references and the unedited definition)"

    async def apply(self, sp: StorageProvider) -> None:
        renamed = await self._rename_agent_row(sp)

        sessions = sp.get_storage(WorkspaceSession)
        rewritten_sessions = await self._rewrite_session_bindings(sessions)

        graphs = sp.get_storage(Graph)
        rewritten_graphs = await self._repoint_graph_nodes(graphs)

        triggers = sp.get_storage(Trigger)
        rewritten_triggers = await self._repoint_trigger_configs(triggers)

        records = sp.get_storage(ToolApprovalRecord)
        rewritten_records = await self._repoint_record_issuers(records)

        state_moved = await self._move_default_agent(sp)

        if renamed or rewritten_sessions or rewritten_graphs or rewritten_triggers or rewritten_records or state_moved:
            logger.info(
                "renamed the stored operator agent to primer",
                extra={
                    "agent_row": renamed,
                    "sessions": rewritten_sessions,
                    "graphs": rewritten_graphs,
                    "triggers": rewritten_triggers,
                    "approval_records": rewritten_records,
                    "system_state": state_moved,
                },
            )

    async def _rename_agent_row(self, sp: StorageProvider) -> bool:
        """The stored row's id moves; an unedited row also moves to the current primer definition."""
        agents = sp.get_storage(Agent)
        row = await agents.get(_OLD_ID)
        if row is None:
            return False
        if await agents.get(_NEW_ID) is not None:
            logger.warning(
                "the seeded %r agent already exists beside a stored %r row: the rename is "
                "skipped (the id is no longer reserved, so the %r row may be a user agent)",
                _NEW_ID, _OLD_ID, _OLD_ID,
            )
            return False
        profile_id = row.model.get("profile_id") if row.model else None
        current = SEEDED_AGENT_FACTORIES[_NEW_ID](profile_id) if profile_id else None
        if current is not None and any(_equals_shipped(row, prev) for prev in PREVIOUS_SHIPPED.get(_OLD_ID, ())):
            new = row.model_copy(update={
                "id": _NEW_ID,
                "description": current.description,
                "system_prompt": list(current.system_prompt),
                "tools": list(current.tools),
            })
        else:
            new = row.model_copy(update={"id": _NEW_ID})  # an edited row keeps its own definition
        try:
            async with sp.transaction() as conn:
                await agents.create(new, conn=conn)
                await agents.delete(_OLD_ID, conn=conn)
        except ConflictError:
            return False  # a concurrent writer won (the row moved or the twin appeared); the next boot re-reads
        return True

    async def _rewrite_session_bindings(self, store) -> int:
        """Every session row whose binding or pending switch names the old id, re-pointed, as it is paged."""
        rewritten = 0
        async for row in iter_rows(store):
            binding = _rekeyed_binding(row.binding)
            pending = _rekeyed_binding(row.pending_binding_switch)
            if binding is row.binding and pending is row.pending_binding_switch:
                continue
            try:
                await store.update(row.model_copy(update={"binding": binding, "pending_binding_switch": pending}))
            except ConflictError:
                continue
            rewritten += 1
        return rewritten

    async def _repoint_graph_nodes(self, store) -> int:
        """Every graph row with an agent node naming the old id, re-pointed, as it is paged."""
        repointed = 0
        async for row in iter_rows(store):
            if not any(node.get("agent_id") == _OLD_ID for node in row.nodes):
                continue
            rewritten = [{**node, "agent_id": _NEW_ID} if node.get("agent_id") == _OLD_ID else node for node in row.nodes]
            try:
                await store.update(row.model_copy(update={"nodes": rewritten}))
            except ConflictError:
                continue
            repointed += 1
        return repointed

    async def _repoint_trigger_configs(self, store) -> int:
        """Every trigger row whose subscription config names the old id, re-pointed, as it is paged."""
        repointed = 0
        async for row in iter_rows(store):
            if row.config.get("agent_id") != _OLD_ID:
                continue
            try:
                await store.update(row.model_copy(update={"config": {**row.config, "agent_id": _NEW_ID}}))
            except ConflictError:
                continue
            repointed += 1
        return repointed

    async def _repoint_record_issuers(self, store) -> int:
        """Every approval record issued by the old id, re-pointed, as it is paged."""
        repointed = 0
        async for row in iter_rows(store):
            if row.agent_id != _OLD_ID:
                continue
            try:
                await store.update(row.model_copy(update={"agent_id": _NEW_ID}))
            except ConflictError:
                continue
            repointed += 1
        return repointed

    async def _move_default_agent(self, sp: StorageProvider) -> bool:
        """The singleton's default agent, the old id re-pointed."""
        state = await sp.get_system_state()
        if state.default_agent_id != _OLD_ID:
            return False
        await sp.set_default_agent_id(_NEW_ID)
        return True


__all__ = ["M038RenameOperatorToPrimer"]
