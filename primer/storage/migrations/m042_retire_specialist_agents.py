"""Migration 42: retire the four specialist agents on upgrade (removal spec 5.4).

The specialist agents (``builder``, ``planner``, ``explorer``,
``tool-runner``) are retired: delegation is a primer session seeded with
the runbook for the job (``base_runbook``) or a graph. For each of the
four ids, a stored row that still holds the shipped definition (the v7
freeze's triple: description and prompt list exact, tools as a set) is
deleted when no stored row names it, and a referenced one stays with the
deprecation note appended to its description. A row a person edited is
left as it is. One INFO line per decision.

The references checked are the ones the agent's delete guard checks
(``primer.storage.references``: a graph's agent node, a session that is
not ENDED, a trigger subscription) plus one the guard does not look for:
``SystemState.default_agent_id`` (a column of the ``system_state`` table,
read through the provider, not a stored row). A tool approval record that
names the agent does NOT block: it is resolved history (a soft reference;
the lead's ruling on the reference set, spec 5.4 amended), so an unedited
specialist named only in approval records is still deleted.

The primer row rides along the way migration 41 moves it: a stored row
that still equals the v6 or the v7 shape is re-stamped to the current
definition under the description-preserving guarded write migration 34
uses, and the row's model profile rides. A row that no longer equals the
shipped definition (a user edit of the description or the prompt) is left
as it is with one INFO line, and a row that changes between the read and
the write is left as it is too.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ConfigDict, Field

from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import SEEDED_AGENTS_V6, SEEDED_AGENTS_V7
from primer.int.storage_provider import StorageProvider
from primer.model.agent import AgentModel
from primer.model.common import Identifiable
from primer.model.except_ import NotFoundError
from primer.model.graph import Graph
from primer.model.storage import Op
from primer.model.trigger import Subscription
from primer.model.workspace_session import WorkspaceSession
from primer.storage import raw_generation
from primer.storage.references import (
    first_graph_with_agent_node,
    first_live_session_bound_to_agent,
    first_referencing_row,
)

logger = logging.getLogger(__name__)

#: The four retired specialists, each with the runbook that replaces it:
#: the path ``base_runbook`` takes, as the deprecation note names it.
RETIRED_SPECIALISTS: dict[str, str] = {
    "builder": "runbooks/build-platform-objects",
    "planner": "runbooks/plan-a-large-task",
    "explorer": "runbooks/find-what-exists",
    "tool-runner": "runbooks/run-a-tool-for-a-request",
}

#: The note a referenced row's description gains (removal spec 5.4).
_DEPRECATION_SUFFIX = " Deprecated: use primer with the {runbook} runbook."


class Agent(Identifiable):  # noqa: N801 - name selects the storage table
    """Migration-local view: the shipped triple and the stored profile; the rest rides."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    description: str = Field(default="")
    model: AgentModel | None = Field(default=None)
    system_prompt: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)


def _equals_shipped(row: Agent, definition) -> bool:
    """Shipped equality (migration 34's rule): description and prompt list match, tools as a set."""
    return (
        row.description == definition.description
        and list(row.system_prompt) == list(definition.system_prompt)
        and set(row.tools) == set(definition.tools)
    )


class _ChangedSinceRead(Exception):
    """Abort the transaction, including its locking write, on a changed row."""


async def _first_reference(sp: StorageProvider, agent_id: str) -> tuple[str, Any] | None:
    """The first stored row that names ``agent_id``, as (kind, row), or None.

    The lookups the agent's delete guard uses (``primer.storage.references``:
    a trigger subscription, a session that is not ENDED, a graph's agent node)
    plus the system default agent the guard does not check: the default is a
    column of ``system_state``, not a row a guard can query. A tool approval
    record is resolved history (a soft reference), so it does NOT block: an
    unedited specialist named only in approval records is still deleted (the
    lead's ruling on the reference set, spec 5.4 amended).
    The graph walk runs last: it reads every graph, and a page that holds a
    row the model cannot decode comes back as an :class:`UnreadableRow`,
    which counts as a reference (the safe direction, as for the guard).
    """
    subscriptions = sp.get_storage(Subscription)
    if ref := await first_referencing_row(
        subscriptions, field="config.agent_id", op=Op.EQ, parent_id=agent_id,
    ):
        return "trigger", ref
    state = await sp.get_system_state()
    if getattr(state, "default_agent_id", None) == agent_id:
        return "default", None
    sessions = sp.get_storage(WorkspaceSession)
    if ref := await first_live_session_bound_to_agent(sessions, agent_id):
        return "session", ref
    graphs = sp.get_storage(Graph)
    if ref := await first_graph_with_agent_node(graphs, agent_id):
        return "graph", ref
    return None


class M042RetireSpecialistAgents:
    """Delete the unedited, unreferenced specialist rows; mark a referenced
    one deprecated; re-stamp the unedited primer row to the current
    definition."""

    version = 42
    description = "Retire the specialist agents on upgrade and re-stamp the unedited primer row"

    async def apply(self, sp: StorageProvider) -> None:
        agents = sp.get_storage(Agent)
        for agent_id, runbook in RETIRED_SPECIALISTS.items():
            row = await agents.get(agent_id)
            if row is None:
                continue  # a fresh install seeds none of the retired ids
            shipped = SEEDED_AGENTS_V7[agent_id]
            marked = shipped._replace(
                description=shipped.description + _DEPRECATION_SUFFIX.format(runbook=runbook),
            )
            if _equals_shipped(row, marked):
                continue  # its own previous output: the note is already there
            if not _equals_shipped(row, shipped):
                logger.info("seeded agent %r left as it is (edited)", agent_id)
                continue
            reference = await _first_reference(sp, agent_id)
            if reference is not None:
                await self._mark_deprecated(agents, sp, row, agent_id, runbook)
                continue
            await agents.delete(agent_id)
            logger.info(
                "seeded agent %r deleted (retired: unedited and unreferenced)", agent_id,
            )
        await self._re_stamp_primer(agents, sp)

    async def _mark_deprecated(self, agents, sp: StorageProvider, row: Agent, agent_id: str, runbook: str) -> None:
        """Append the deprecation note, fenced on the description the read saw."""
        try:
            written = await agents.patch_if(
                agent_id,
                {"description": row.description + _DEPRECATION_SUFFIX.format(runbook=runbook)},
                where={"description": [raw_generation(row, "description")]},
            )
        except NotFoundError:
            return  # deleted since the read: the ensure pass never re-creates retired ids
        if written is None:
            logger.info("seeded agent %r left as it is (changed since the read)", agent_id)
            return
        logger.info("seeded agent %r kept (referenced): description marked deprecated", agent_id)

    async def _re_stamp_primer(self, agents, sp: StorageProvider) -> None:
        row = await agents.get(RESERVED_PRIMER_AGENT)
        if row is None:
            return  # the ensure pass creates it at the current definition
        profile_id = row.model.profile_id if row.model is not None else None
        if not profile_id:
            logger.info("seeded agent %r left as it is (no model profile)", RESERVED_PRIMER_AGENT)
            return
        current = SEEDED_AGENT_FACTORIES[RESERVED_PRIMER_AGENT](profile_id)
        if _equals_shipped(row, current):
            return  # already the current definition, nothing to log
        previous = (SEEDED_AGENTS_V6[RESERVED_PRIMER_AGENT], SEEDED_AGENTS_V7[RESERVED_PRIMER_AGENT])
        if not any(_equals_shipped(row, shape) for shape in previous):
            logger.info("seeded agent %r left as it is (edited)", RESERVED_PRIMER_AGENT)
            return
        try:
            async with sp.transaction() as conn:
                # Both providers keep this write's lock until the outer
                # transaction ends; thread conn through BOTH writes.
                locked = await agents.patch_if(
                    RESERVED_PRIMER_AGENT, {"description": row.description},
                    where={"description": [raw_generation(row, "description")]},
                    conn=conn,
                )
                if locked is None or not any(_equals_shipped(locked, shape) for shape in previous):
                    raise _ChangedSinceRead
                written = await agents.patch_if(
                    RESERVED_PRIMER_AGENT,
                    {
                        "description": current.description,
                        "system_prompt": current.system_prompt,
                        "tools": current.tools,
                    },
                    where={"description": [raw_generation(locked, "description")]},
                    conn=conn,
                )
                if written is None:
                    raise _ChangedSinceRead
        except NotFoundError:
            return  # deleted since the read: the ensure pass recreates it
        except _ChangedSinceRead:
            logger.info("seeded agent %r left as it is (changed since the read)", RESERVED_PRIMER_AGENT)
            return
        logger.info("re-stamped the stored primer row to the runbook delegation definition")


__all__ = ["M042RetireSpecialistAgents"]
