"""Migration 48: the stored primer row learns the working principles.

The primer agent's prompt changes in five places: the principles part and
the acting-for-the-person part join the prompt right after the person (the
working principles spec 4.2 and 4.3, the assume-nothing root rule and its
groups, and the operating rules for acting for the person), and the
knowledge part's wiki-layout block and the runbooks part's runbook list
are reduced to pointers to the wiki's start-here pages (spec 4.4). The
six parts of the character and method, the person, the tools, the
workspaces and the rules keep their text. The build before this one
shipped the definition now frozen as ``SEEDED_AGENTS_V13`` in
``primer.bootstrap.seeded_agents_v1``, and every earlier primer shape
(the v6 to the v12 freezes) still moves too: a stored ``primer`` row that
equals ANY previously shipped definition (``PREVIOUS_SHIPPED``'s primer
lineage) is re-stamped to the current definition under the
description-preserving guarded write migration 34 uses. A row already at
the current definition is left as it is and writes nothing (the rerun is
a no-op). A row that equals no shipped definition (a user edit of the
description, the prompt or the tools) is left as it is with one INFO
line, and a row that changes between the read and the write is left as it
is too. No settings move with this migration: the change is the prompt
only.
"""

from __future__ import annotations

import logging

from pydantic import ConfigDict, Field

from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import PREVIOUS_SHIPPED
from primer.int.storage_provider import StorageProvider
from primer.model.agent import AgentModel
from primer.model.common import Identifiable
from primer.model.except_ import NotFoundError
from primer.storage import raw_generation

logger = logging.getLogger(__name__)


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


def _at_a_shipped_shape(row: Agent, current, previous) -> bool:
    return _equals_shipped(row, current) or any(_equals_shipped(row, d) for d in previous)


def _left_as_edited(reason: str) -> None:
    logger.info("seeded agent %r left as it is (%s)", RESERVED_PRIMER_AGENT, reason)


class _ChangedSinceRead(Exception):
    """Abort the transaction, including its locking write, on a changed row."""


class M048PrimerPrinciples:
    """Move the unedited primer row to the principles definition."""

    version = 48
    description = "Move the unedited primer row to the principles definition"

    async def apply(self, sp: StorageProvider) -> None:
        agents = sp.get_storage(Agent)
        row = await agents.get(RESERVED_PRIMER_AGENT)
        if row is None:
            return  # the ensure pass creates it at the current definition
        profile_id = row.model.profile_id if row.model is not None else None
        if not profile_id:
            _left_as_edited("no model profile")  # every shipped row carries a profile
            return
        current = SEEDED_AGENT_FACTORIES[RESERVED_PRIMER_AGENT](profile_id)
        previous = PREVIOUS_SHIPPED.get(RESERVED_PRIMER_AGENT, ())
        if not _at_a_shipped_shape(row, current, previous):
            _left_as_edited("edited")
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
                if locked is None or not _at_a_shipped_shape(locked, current, previous):
                    raise _ChangedSinceRead
                if _equals_shipped(locked, current):
                    return  # already the principles definition: commit and write nothing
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
                logger.info("re-stamped the stored primer row to the principles definition")
        except NotFoundError:
            return  # deleted since the read: the ensure pass recreates it
        except _ChangedSinceRead:
            _left_as_edited("changed since the read")
            return


__all__ = ["M048PrimerPrinciples"]
