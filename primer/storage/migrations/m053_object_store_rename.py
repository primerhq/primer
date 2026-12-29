"""Migration 53: artifact storage is now the object store: its rows move to the new tables, and stored tool names
follow.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import ConfigDict, Field

from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable
from primer.model.except_ import ConflictError, NotFoundError
from primer.storage import raw_generation
from primer.storage.migrations._rows import iter_rows

_NEW_ACTIVE_CONFIG_ID = "_active_object_store_config"
_MAX_TRIES = 5


class _Row(Identifiable):
    """Migration-local view: the fields this migration reads; the rest of the row rides."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())


# A class's name selects its storage table.
class ArtifactStorageProvider(_Row): ...


class ObjectStoreProvider(_Row): ...


class ActiveArtifactStorageConfig(_Row): ...


class ActiveObjectStoreConfig(_Row): ...


class Agent(_Row):
    tools: list[str] = Field(default_factory=list)


class McpExposure(_Row):
    allowed_tools: list[str] = Field(default_factory=list)


class ToolApprovalPolicy(_Row):
    toolset_id: str = Field(default="")
    tool_name: str = Field(default="")


class Graph(_Row):
    nodes: list[dict[str, Any]] = Field(default_factory=list)


#: Old scoped tool id to new.
TOOL_NAMES: dict[str, str] = {
    "system__create_artifact_storage_provider": "system__create_object_store_provider",
    "system__delete_artifact_storage_provider": "system__delete_object_store_provider",
    "system__get_artifact_storage_provider": "system__get_object_store_provider",
    "system__update_artifact_storage_provider": "system__update_object_store_provider",
    "system__test_artifact_storage_provider": "system__test_object_store_provider",
    "system__find_artifact_storage_providers": "system__find_object_store_providers",
    "system__list_artifact_storage_providers": "system__list_object_store_providers",
    "system__get_active_artifact_store": "system__get_active_object_store",
    "system__set_active_artifact_store": "system__set_active_object_store",
    "artifact_storage_providers__find": "object_store_providers__find",
    "artifact_storage_providers__list_artifact_storage_types": "object_store_providers__list_object_store_types",
    "artifact_storage_providers__put_active_artifact_storage_config": (
        "object_store_providers__put_active_object_store_config"
    ),
    "artifact_storage_providers__test_artifact_storage_draft": "object_store_providers__test_object_store_draft",
    "artifact_storage_providers__test_saved_artifact_storage_provider": (
        "object_store_providers__test_saved_object_store_provider"
    ),
}


async def _move(sp: StorageProvider, old_cls: type[_Row], new_cls: type[_Row], new_id: str | None = None) -> None:
    """Every old row into the new table, then the old row gone. A stop between the two leaves both rows; the next run
    keeps the new one (a create conflict keeps the row already there) and deletes the old.
    """
    old_rows, new_rows = sp.get_storage(old_cls), sp.get_storage(new_cls)
    async for row in iter_rows(old_rows):
        stored = row.model_dump()
        if new_id is not None:
            stored["id"] = new_id
        try:
            await new_rows.create(new_cls.model_validate(stored))
        except ConflictError:
            pass  # the new row is already there and wins
        try:
            await old_rows.delete(row.id)
        except NotFoundError:
            pass  # deleted since the read


def _renamed(names: list[str]) -> list[str]:
    """``names`` with the old tool names replaced, in order; a duplicate the rename makes is dropped."""
    if not any(name in TOOL_NAMES for name in names):
        return names
    return list(dict.fromkeys(TOOL_NAMES.get(name, name) for name in names))


def _agent_patch(row: Agent) -> dict[str, Any]:
    return {"tools": _renamed(row.tools)}


def _exposure_patch(row: McpExposure) -> dict[str, Any]:
    return {"allowed_tools": _renamed(row.allowed_tools)}


def _policy_patch(row: ToolApprovalPolicy) -> dict[str, Any]:
    scoped = f"{row.toolset_id}__{row.tool_name}"
    toolset_id, _, tool_name = TOOL_NAMES.get(scoped, scoped).partition("__")
    return {"tool_name": tool_name, "toolset_id": toolset_id} if scoped in TOOL_NAMES else {}


def _graph_patch(row: Graph) -> dict[str, Any]:
    return {"nodes": [
        {**node, "tool_id": TOOL_NAMES[node["tool_id"]]} if node.get("tool_id") in TOOL_NAMES else node
        for node in row.nodes
    ]}


async def _rewrite(sp: StorageProvider, model: type[_Row], patch_of: Callable[[Any], dict[str, Any]]) -> None:
    """Write ``patch_of(row)`` to every row it changes, guarded on the patch's fields. A refused write reads the row
    again and computes the patch anew, so an edit made meanwhile is kept.
    """
    rows = sp.get_storage(model)
    async for found in iter_rows(rows):
        row: Any = found
        for _ in range(_MAX_TRIES):
            patch = {} if row is None else patch_of(row)
            if all(getattr(row, field) == value for field, value in patch.items()):
                break
            try:
                if await rows.patch_if(row.id, patch, where={f: [raw_generation(row, f)] for f in patch}) is not None:
                    break
            except NotFoundError:
                break  # deleted since the read
            row = await rows.get(row.id)
        else:
            raise RuntimeError(f"migration 53: {model.__name__} {found.id!r} kept changing; start primer again")


class M053ObjectStoreRename:
    """Move the artifact storage rows to the object store tables and rewrite the stored tool names."""

    version = 53
    description = "Move the artifact storage rows to the object store and rename the stored tool names"

    async def apply(self, sp: StorageProvider) -> None:
        await _move(sp, ArtifactStorageProvider, ObjectStoreProvider)
        await _move(sp, ActiveArtifactStorageConfig, ActiveObjectStoreConfig, new_id=_NEW_ACTIVE_CONFIG_ID)
        await _rewrite(sp, Agent, _agent_patch)
        await _rewrite(sp, McpExposure, _exposure_patch)
        await _rewrite(sp, ToolApprovalPolicy, _policy_patch)
        await _rewrite(sp, Graph, _graph_patch)


__all__ = ["TOOL_NAMES", "M053ObjectStoreRename"]
