"""Migration 39: the stored primer agent's shipped /how-to-era definition moves to the current one.

No seeded definition ships a ``/how-to`` subtree: it no longer exists in the wiki, and the
current definition points at the platform wiki instead (``system__wiki_search`` and the
index). But a stored row can still carry an older shipped prompt that names it. The
seeded-definition carry-forward (the migration 34 rule) rewrites a row only while it still
equals a previously shipped definition - description and prompt verbatim, tools as a set -
and migration 38 re-reads that rule for the operator id's rename. Migration 37 broke that
equality for every stored row in between: it rewrote the tool lists in place, dropping the
retired ``system__read_doc_content``, and every shipped freeze predates the removal. An
unedited row whose prompt is still a shipped ``/how-to``-era one therefore no longer
equals any of the freezes: migration 38 renamed the row and read its definition as a user
edit, leaving the prompt alone.

This migration, the last of the chain, moves the stored ``primer`` row to the current
definition while it still equals a shipped one - the retired ``operator`` id's full
lineage, which ``PREVIOUS_SHIPPED`` keeps for this read (migration 38's rule) - with
migration 37's rewrite allowed: the tools as a set with the retired tool dropped. That is
the only in-place rewrite between the freezes and this row's state, and migration 37
applied it to every row, shipped or not, so a row that equals the shipped triple minus
that one tool is a shipped row, not an edited one. A row that no longer equals any
shipped definition - a user edit of the description or the prompt - is left as it is, and
the same description-preserving guarded write migration 34 uses protects a concurrent
edit: a row that changes between the read and the write is left as edited too.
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

#: The retired id whose full shipped lineage this row descends from (migration 38's rule).
_OLD_ID = "operator"

# Migration 37's in-place rewrite: the retired tool dropped from every stored tool list.
# Every shipped freeze predates the removal, so this is the only drift a shipped row
# carries between the freezes and this migration.
_DRIFTED_TOOL = "system__read_doc_content"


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


def _equals_shipped_post_rewrite(row: Agent, definition) -> bool:
    """Shipped equality with migration 37's rewrite allowed: the retired tool dropped from the tools."""
    return (
        row.description == definition.description
        and list(row.system_prompt) == list(definition.system_prompt)
        and set(row.tools)
        in (set(definition.tools), set(definition.tools) - {_DRIFTED_TOOL})
    )


def _left_as_edited() -> None:
    logger.warning(
        "seeded agent %r was edited; left as it is (POST "
        "/v1/setup/reset_agents restores the shipped definition)",
        RESERVED_PRIMER_AGENT,
    )


class _ChangedSinceRead(Exception):
    """Abort the transaction, including its locking write, on a changed row."""


class M039PrimerCarryForward:
    """Move the stored primer agent that still equals a shipped definition to the current one."""

    version = 39
    description = "Move the stored primer agent's shipped definition to the current one"

    async def apply(self, sp: StorageProvider) -> None:
        agents = sp.get_storage(Agent)
        row = await agents.get(RESERVED_PRIMER_AGENT)
        if row is None:
            return  # the ensure pass creates it at the current definition
        profile_id = row.model.profile_id if row.model is not None else None
        if not profile_id:
            _left_as_edited()  # every shipped row carries a profile
            return
        current = SEEDED_AGENT_FACTORIES[RESERVED_PRIMER_AGENT](profile_id)
        if _equals_shipped(row, current):
            return  # already the current definition, nothing to log
        shipped = next(
            (prev for prev in PREVIOUS_SHIPPED.get(_OLD_ID, ()) if _equals_shipped_post_rewrite(row, prev)),
            None,
        )
        if shipped is None:
            _left_as_edited()
            return
        try:
            async with sp.transaction() as conn:
                # Both providers keep this write's lock until the outer transaction ends;
                # thread conn through BOTH writes.
                locked = await agents.patch_if(
                    RESERVED_PRIMER_AGENT, {"description": row.description},
                    where={"description": [raw_generation(row, "description")]},
                    conn=conn,
                )
                if locked is None or not _equals_shipped_post_rewrite(locked, shipped):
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
            _left_as_edited()
            return
        logger.info("moved the stored primer agent's shipped definition to the current one")


__all__ = ["M039PrimerCarryForward"]
