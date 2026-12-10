"""Migration 43: the stored primer row becomes the long-horizon worker (spec 5, version 1.1).

The primer agent's definition moves to the long-horizon one: the identity
part gains the obsessive long-horizon worker character, and the rules
part's "Stop when the task is done and report the result plainly."
becomes the reporting sentence, so no form of the word "stop" remains in
the rendered prompt. The build before this one shipped the definition now
frozen as ``SEEDED_AGENTS_V8`` in ``primer.bootstrap.seeded_agents_v1``. A
stored ``primer`` row that still equals it (description and prompt list
exact, tools as a set) is re-stamped to the current definition under the
description-preserving guarded write migration 34 uses. A row already at
the current definition is the way migration 42 left the v6 and v7 rows
(this build's factory, at apply time, is the long-horizon one): its prompt
is left as it is, but it still holds the old settings. Either way, a row
the build before this one seeded or re-stamped holds ``turn_continuation_
steps`` at 0 and ``max_tool_turns`` at 50, and this migration moves them
to 1 and None (spec 5.3, decision 5.4: a migration cannot tell the old
default from a person's choice, so only those two exact values move, and
only the primer row is moved); the row's model profile rides. A row that
no longer equals a shipped definition (a user edit of the description or
the prompt) is left as it is with one INFO line, and a row that changes
between the read and the write is left as it is too.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ConfigDict, Field

from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import SEEDED_AGENTS_V8
from primer.int.storage_provider import StorageProvider
from primer.model.agent import AgentModel
from primer.model.common import Identifiable
from primer.model.except_ import NotFoundError
from primer.storage import raw_generation

logger = logging.getLogger(__name__)


class Agent(Identifiable):  # noqa: N801 - name selects the storage table
    """Migration-local view: the shipped triple, the stored profile and the two settings; the rest rides."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    description: str = Field(default="")
    model: AgentModel | None = Field(default=None)
    system_prompt: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    turn_continuation_steps: int | None = Field(default=None)
    max_tool_turns: int | None = Field(default=None)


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


#: The settings defaults every row the build before this one seeded or
#: re-stamped still holds (spec 5.4).
_OLD_STEPS = 0
_OLD_CAP = 50


class M043PrimerLongHorizon:
    """Move the unedited primer row to the long-horizon definition and settings."""

    version = 43
    description = "Move the unedited primer row to the long-horizon definition and settings"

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
        previous = SEEDED_AGENTS_V8[RESERVED_PRIMER_AGENT]
        if not _equals_shipped(row, current) and not _equals_shipped(row, previous):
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
                if locked is None or (
                    not _equals_shipped(locked, current)
                    and not _equals_shipped(locked, previous)
                ):
                    raise _ChangedSinceRead
                updates: dict[str, Any] = {}
                if not _equals_shipped(locked, current):
                    updates = {
                        "description": current.description,
                        "system_prompt": current.system_prompt,
                        "tools": current.tools,
                    }
                if locked.turn_continuation_steps == _OLD_STEPS:
                    updates["turn_continuation_steps"] = 1
                if locked.max_tool_turns == _OLD_CAP:
                    updates["max_tool_turns"] = None
                if not updates:
                    return  # the long-horizon row already: commit and write nothing
                written = await agents.patch_if(
                    RESERVED_PRIMER_AGENT, updates,
                    where={"description": [raw_generation(locked, "description")]},
                    conn=conn,
                )
                if written is None:
                    raise _ChangedSinceRead
                if "system_prompt" in updates:
                    message = "re-stamped the stored primer row to the long-horizon definition"
                    if "turn_continuation_steps" in updates or "max_tool_turns" in updates:
                        message += " and settings"
                    logger.info(message)
                else:
                    logger.info("moved the stored primer row's settings to the long-horizon defaults")
        except NotFoundError:
            return  # deleted since the read: the ensure pass recreates it
        except _ChangedSinceRead:
            _left_as_edited("changed since the read")
            return


__all__ = ["M043PrimerLongHorizon"]
