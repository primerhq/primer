"""Migration 51: the stored Primer row learns to hand off work as child sessions.

A row whose description, prompt and tools still equal the definition 1.0 seeded is re-stamped to the current one.
An edited row is left as it is, with one INFO line.
"""

from __future__ import annotations

import hashlib
import json
import logging

from pydantic import ConfigDict, Field

from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
from primer.bootstrap.primer_defaults import PRIMER_DESCRIPTION, PRIMER_PROMPT, PRIMER_TOOLS
from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable
from primer.model.except_ import NotFoundError
from primer.storage import raw_generation

logger = logging.getLogger(__name__)

#: :func:`_digest` of the definition every 1.0 release seeded.
_SEEDED_1_0 = "a234b2d2df9a6083c0dc6b960a8f5a950df7866abeb39fde56b1e7f583f37aa7"


class Agent(Identifiable):  # noqa: N801 - name selects the storage table
    """Migration-local view: the definition; the rest of the row rides."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    description: str = Field(default="")
    system_prompt: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)


def _digest(row: Agent) -> str:
    canonical = json.dumps(
        [row.description, row.system_prompt, sorted(row.tools)], separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _left_as_it_is(reason: str) -> None:
    logger.info("seeded agent %r left as it is (%s)", RESERVED_PRIMER_AGENT, reason)


class _ChangedSinceRead(Exception):
    """Abort the transaction, its locking write included, on a changed row."""


class M051PrimerChildSessions:
    """Move the unedited primer row to the child-sessions definition."""

    version = 51
    description = "Move the unedited primer row to the child-sessions prompt"

    async def apply(self, sp: StorageProvider) -> None:
        agents = sp.get_storage(Agent)
        row = await agents.get(RESERVED_PRIMER_AGENT)
        if row is None:
            return  # the ensure pass creates it at the current definition
        current = {
            "description": PRIMER_DESCRIPTION,
            "system_prompt": list(PRIMER_PROMPT),
            "tools": list(PRIMER_TOOLS),
        }
        if _digest(row) == _digest(Agent(id=RESERVED_PRIMER_AGENT, **current)):
            return
        if _digest(row) != _SEEDED_1_0:
            _left_as_it_is("edited")
            return
        try:
            async with sp.transaction() as conn:
                # Both providers keep this write's lock until the transaction ends, so the re-check holds.
                locked = await agents.patch_if(
                    RESERVED_PRIMER_AGENT, {"description": row.description},
                    where={"description": [raw_generation(row, "description")]}, conn=conn,
                )
                if locked is None or _digest(locked) != _SEEDED_1_0:
                    raise _ChangedSinceRead
                await agents.patch_if(
                    RESERVED_PRIMER_AGENT, current,
                    where={"description": [raw_generation(locked, "description")]}, conn=conn,
                )
        except NotFoundError:
            return  # deleted since the read: the ensure pass recreates it
        except _ChangedSinceRead:
            _left_as_it_is("changed since the read")


__all__ = ["M051PrimerChildSessions"]
