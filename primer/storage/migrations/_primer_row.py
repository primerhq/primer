"""The read, lock and re-check the seeded-Primer migrations share."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from typing import Any

from pydantic import ConfigDict, Field

from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
from primer.bootstrap.primer_defaults import PRIMER_DESCRIPTION, PRIMER_PROMPT, PRIMER_TOOLS
from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable
from primer.model.except_ import NotFoundError
from primer.storage import raw_generation

logger = logging.getLogger(__name__)


class Agent(Identifiable):  # noqa: N801 - name selects the storage table
    """Migration-local view: the definition and the step count; the rest of the row rides."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    description: str = Field(default="")
    system_prompt: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    turn_continuation_steps: int = Field(default=0)


def digest(row: Agent) -> str:
    canonical = json.dumps(
        [row.description, row.system_prompt, sorted(row.tools)], separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def current_definition() -> dict[str, Any]:
    return {"description": PRIMER_DESCRIPTION, "system_prompt": list(PRIMER_PROMPT), "tools": list(PRIMER_TOOLS)}


def is_current(row: Agent) -> bool:
    return digest(row) == digest(Agent(id=RESERVED_PRIMER_AGENT, **current_definition()))


def _left_as_it_is(reason: str) -> None:
    logger.info("seeded agent %r left as it is (%s)", RESERVED_PRIMER_AGENT, reason)


class _ChangedSinceRead(Exception):
    """Abort the transaction, its locking write included, on a changed row."""


async def change_primer_row(sp: StorageProvider, changes: Callable[[Agent], dict[str, Any] | None]) -> None:
    """Write what ``changes`` asks of the primer row, only if the row still asks for the same under the lock.

    ``changes`` answers ``{}`` for nothing to do and ``None`` for an edited row, which is left with one INFO line.
    """
    agents = sp.get_storage(Agent)
    row = await agents.get(RESERVED_PRIMER_AGENT)
    if row is None:
        return  # the ensure pass creates it at the current definition
    wanted = changes(row)
    if wanted is None:
        _left_as_it_is("edited")
        return
    if not wanted:
        return
    try:
        async with sp.transaction() as conn:
            # Both providers keep this write's lock until the transaction ends, so the re-check holds.
            locked = await agents.patch_if(
                RESERVED_PRIMER_AGENT, {"description": row.description},
                where={"description": [raw_generation(row, "description")]}, conn=conn,
            )
            if locked is None or changes(locked) != wanted:
                raise _ChangedSinceRead
            await agents.patch_if(
                RESERVED_PRIMER_AGENT, wanted,
                where={"description": [raw_generation(locked, "description")]}, conn=conn,
            )
    except NotFoundError:
        return  # deleted since the read: the ensure pass recreates it
    except _ChangedSinceRead:
        _left_as_it_is("changed since the read")
