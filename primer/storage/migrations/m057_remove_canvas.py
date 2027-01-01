"""Migration 57: nothing stored names the canvas tools any more, and the stored Primer row no longer speaks of a canvas.

A graph node that calls a canvas tool stays and fails when it runs: dropping it would change what the graph does.
"""

from __future__ import annotations

from typing import Any

from pydantic import ConfigDict, Field

from primer.common.toolset_ids import canonical_toolset_id
from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable
from primer.model.except_ import NotFoundError
from primer.storage.migrations._primer_row import Agent, change_primer_row, current_definition, digest, is_current
from primer.storage.migrations._rows import iter_rows

#: :func:`digest` of the definition this replaces.
_REPLACED = "0b17a822f899b3c77bc3558c3c432faa730be1fae2314af949ecc87731fb56cc"

_TOOLSETS = frozenset({"canvas", "canvas_api"})
_TOOLS = frozenset({"system__get_canvas_settings", "system__update_canvas_settings"})


class _Row(Identifiable):
    """Migration-local view: the fields this migration reads; the rest of the row rides."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())


# A class's name selects its storage table.
class McpExposure(_Row):
    allowed_tools: list[str] = Field(default_factory=list)


class ToolApprovalPolicy(_Row):
    toolset_id: str = Field(default="")
    tool_name: str = Field(default="")


class PendingSessionMessage(_Row):
    attribution: dict[str, Any] | None = Field(default=None)


def _gone(tool: str) -> bool:
    """Whether ``tool`` is a removed one: a scoped id, or a toolset id alone."""
    toolset_id, sep, name = tool.partition("__")
    toolset_id = canonical_toolset_id(toolset_id)
    return toolset_id in _TOOLSETS or f"{toolset_id}{sep}{name}" in _TOOLS


async def _drop_from_lists(sp: StorageProvider, model: type[Any], field: str) -> None:
    """Take the removed tools out of ``field`` of every row. The row is read again under a lock, so an edit made meanwhile
    is kept.
    """
    rows = sp.get_storage(model)
    async for found in iter_rows(rows):
        if not any(map(_gone, getattr(found, field))):
            continue
        async with sp.locking_transaction(models=(model,)) as conn:
            row = await rows.get_for_update(found.id, conn=conn)
            if row is not None:
                kept = [tool for tool in getattr(row, field) if not _gone(tool)]
                await rows.update(row.model_copy(update={field: kept}), conn=conn)


async def _delete(sp: StorageProvider, model: type[Any], unwanted: Any) -> None:
    rows = sp.get_storage(model)
    async for row in iter_rows(rows):
        if unwanted(row):
            try:
                await rows.delete(row.id)
            except NotFoundError:
                pass  # deleted since the read


def _primer_changes(row: Agent) -> dict[str, Any] | None:
    if is_current(row):
        return {}
    return current_definition() if digest(row) == _REPLACED else None


class M057RemoveCanvas:
    """Drop the canvas tools from grants, rules and queues, and move the unedited primer row to the prompt without them."""

    version = 57
    description = "Drop the removed canvas tools from what is stored"

    async def apply(self, sp: StorageProvider) -> None:
        await _drop_from_lists(sp, Agent, "tools")
        await _drop_from_lists(sp, McpExposure, "allowed_tools")
        await _delete(sp, ToolApprovalPolicy, lambda row: _gone(f"{row.toolset_id}__{row.tool_name}"))
        # A click still queued for a turn: no canvas is left to take it.
        await _delete(sp, PendingSessionMessage, lambda row: "canvas_event" in (row.attribution or {}))
        await change_primer_row(sp, _primer_changes)


__all__ = ["M057RemoveCanvas"]
