"""Migration 40: turn soft compaction on for every unedited seeded agent (spec 4.9).

The five default agents (``primer``, ``builder``, ``planner``, ``explorer``,
``tool-runner``) now ship with ``soft_compaction`` at ``trigger_ratio`` 0.8
(below their hard trigger, the runtime default 0.90), and a fresh install's
seed and the setup reset build the rows from the factories that carry it.
On an upgrade, this step turns it on for a stored row that still holds a
shipped definition and has no ``soft_compaction`` yet, the way the earlier
seeded-agent migrations (11, 15, 30, 34, 38) treat a row nobody edited:
its definition (description and prompt list exact, tools as a set) equals
the current one or one in ``PREVIOUS_SHIPPED``. The definition digest does
not include ``soft_compaction``, so the factories' new field is not a new
shipped definition and no freeze is needed.

A row a person edited, a row that already has a ``soft_compaction``, and a
row whose ``compaction_trigger_ratio`` is at or below the 0.8 threshold
(which the agent's validator would reject the setting on) are left alone,
one INFO line per skip reason. The definition fields are NOT written: this
step only adds the setting, so a row at an older shipped definition keeps
its text and gains the setting. The CAS guard is m034's: a
description-preserving locking write acquires the row lock, the returned
CURRENT row is rechecked against the same rules while the lock is held,
and a changed row rolls back the locking write too.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ConfigDict, Field

from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import PREVIOUS_SHIPPED
from primer.int.storage_provider import StorageProvider
from primer.model.agent import AgentModel
from primer.model.common import Identifiable
from primer.model.except_ import NotFoundError
from primer.storage import raw_generation

logger = logging.getLogger(__name__)

#: The setting every eligible row gets; below the runtime default hard
#: trigger (0.90), which none of the five factories overrides.
SOFT_COMPACTION: dict[str, Any] = {"trigger_ratio": 0.8}
#: A row whose hard trigger sits at or below this cannot legally carry the
#: setting (the agent's validator keeps the soft threshold below its hard
#: trigger), so it is left alone.
_HARD_TRIGGER_FLOOR = 0.8


class Agent(Identifiable):  # noqa: N801 - name selects the storage table
    """Migration-local view: the shipped triple, the two compaction fields, the rest rides."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    description: str = Field(default="")
    model: AgentModel | None = Field(default=None)
    system_prompt: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    soft_compaction: dict[str, Any] | None = Field(default=None)
    compaction_trigger_ratio: float | None = Field(default=None)


def _equals_shipped(row: Agent, definition) -> bool:
    """Shipped equality (the earlier seeded-agent migrations' rule): description and
    prompt list exact, tools as a set. ``soft_compaction`` is not part of the
    definition, so it neither counts as an edit nor as a difference."""
    return (
        row.description == definition.description
        and list(row.system_prompt) == list(definition.system_prompt)
        and set(row.tools) == set(definition.tools)
    )


def _holds_shipped(row: Agent, agent_id: str) -> bool:
    """The "nobody edited it" test: the row equals the current definition or a
    previously shipped one."""
    if _equals_shipped(row, SEEDED_AGENT_FACTORIES[agent_id]("p")):
        return True
    return any(
        _equals_shipped(row, prev) for prev in PREVIOUS_SHIPPED.get(agent_id, ())
    )


def _skip_reason(row: Agent, agent_id: str) -> str | None:
    """The row's skip reason, or None when it gets the setting."""
    if row.soft_compaction is not None:
        return "it already has a soft_compaction"
    if not _holds_shipped(row, agent_id):
        return (
            "it was edited; POST /v1/setup/reset_agents restores the "
            "shipped definition"
        )
    hard = row.compaction_trigger_ratio
    if hard is not None and hard <= _HARD_TRIGGER_FLOOR:
        return (
            f"its compaction trigger {hard} is at or below the "
            f"{_HARD_TRIGGER_FLOOR} soft threshold, so the setting would be invalid"
        )
    return None


class _ChangedSinceRead(Exception):
    """Abort the transaction, including its locking write, on a changed row."""


class M040SeededAgentsSoftCompaction:
    """Turn soft compaction on for every seeded agent that still holds a shipped definition."""

    version = 40
    description = "Turn soft compaction on for every unedited seeded agent"

    async def apply(self, sp: StorageProvider) -> None:
        agents = sp.get_storage(Agent)
        turned_on = 0
        for agent_id in SEEDED_AGENT_FACTORIES:
            row = await agents.get(agent_id)
            if row is None:
                continue  # the ensure pass creates it at the current definition
            if (reason := _skip_reason(row, agent_id)) is not None:
                logger.info("seeded agent %r left as it is (%s)", agent_id, reason)
                continue
            try:
                async with sp.transaction() as conn:
                    # The description-preserving write acquires the row/write
                    # lock; thread conn through BOTH writes (m034's rule).
                    locked = await agents.patch_if(
                        agent_id, {"description": row.description},
                        where={"description": [raw_generation(row, "description")]},
                        conn=conn,
                    )
                    if locked is None:
                        raise _ChangedSinceRead
                    # The CURRENT row is rechecked under the lock; a reason
                    # that appeared after the read logs once and rolls back.
                    if (reason := _skip_reason(locked, agent_id)) is not None:
                        logger.info("seeded agent %r left as it is (%s)", agent_id, reason)
                        raise _ChangedSinceRead
                    written = await agents.patch_if(
                        agent_id,
                        {"soft_compaction": SOFT_COMPACTION},
                        where={"description": [raw_generation(locked, "description")]},
                        conn=conn,
                    )
                    if written is None:
                        raise _ChangedSinceRead
            except NotFoundError:
                continue  # deleted since the read: the ensure pass recreates it
            except _ChangedSinceRead:
                continue
            turned_on += 1
        if turned_on:
            logger.info("turned soft compaction on for the seeded agents",
                        extra={"count": turned_on})


__all__ = ["M040SeededAgentsSoftCompaction", "SOFT_COMPACTION"]
