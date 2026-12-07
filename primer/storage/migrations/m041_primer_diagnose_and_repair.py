"""Migration 41: the stored primer row gains the diagnose-and-repair sentence (spec 10.1).

The primer agent's identity prompt part gained one sentence (on an unexpected
platform error in its own work, follow the diagnose-and-repair wiki runbook
before retrying or giving up). The build before this one shipped the
definition now frozen as ``SEEDED_AGENTS_V6`` in
``primer.bootstrap.seeded_agents_v1``. A stored ``primer`` row that still
equals it (description and prompt list exact, tools as a set) is re-stamped
to the current definition, and the row's model profile rides. The other four
seeded agents were unchanged in this build, so this migration touches only
the primer row. A row that no longer equals the shipped definition (a user
edit of the description or the prompt) is left as it is with one INFO line,
and the description-preserving guarded write migration 34 uses protects a
concurrent edit, so a row that changes between the read and the write is
left as it is too.
"""

from __future__ import annotations

import logging

from pydantic import ConfigDict, Field

from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import SEEDED_AGENTS_V6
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


def _left_as_edited(reason: str) -> None:
    logger.info("seeded agent %r left as it is (%s)", RESERVED_PRIMER_AGENT, reason)


class _ChangedSinceRead(Exception):
    """Abort the transaction, including its locking write, on a changed row."""


class M041PrimerDiagnoseAndRepair:
    """Re-stamp the stored primer row that still equals the previous build's definition."""

    version = 41
    description = "Re-stamp the unedited primer row to the diagnose-and-repair definition"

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
        if _equals_shipped(row, current):
            return  # already the current definition, nothing to log
        previous = SEEDED_AGENTS_V6[RESERVED_PRIMER_AGENT]
        if not _equals_shipped(row, previous):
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
                if locked is None or not _equals_shipped(locked, previous):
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
            _left_as_edited("changed since the read")
            return
        logger.info("re-stamped the stored primer row to the diagnose-and-repair definition")


__all__ = ["M041PrimerDiagnoseAndRepair"]
