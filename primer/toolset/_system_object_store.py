"""System tools for probing and selecting object-store providers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError

from primer.object_store.active import read_active_object_store, set_active_object_store
from primer.object_store.probe import probe_object_store_provider
from primer.common.entity_checks import EntityCheckError
from primer.model.chat import Tool, ToolCallResult
from primer.model.provider import ObjectStoreProvider
from primer.toolset._describe import make_tool
from primer.toolset._helpers import err, ok
from primer.toolset._system_common import SYSTEM_TOOLSET_ID, _err_from_validation
from primer.toolset.internal import ToolHandler


if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


class _ObjectStoreProviderIdArgs(BaseModel):
    id: str = Field(..., min_length=1, description="Object store provider id.")


class _GetActiveObjectStoreArgs(BaseModel):
    """No arguments."""


class _SetActiveObjectStoreArgs(BaseModel):
    provider_id: str = Field(..., min_length=1, description="Object store provider id to select for new writes.")


def object_store_tools(
    *, storage_provider: "StorageProvider",
) -> dict[str, tuple[Tool, ToolHandler]]:
    """Build the object-store operations for the system toolset."""
    providers = storage_provider.get_storage(ObjectStoreProvider)

    async def _test(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            args = _ObjectStoreProviderIdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        row = await providers.get(args.id)
        if row is None:
            return err(
                f"ObjectStoreProvider {args.id!r} does not exist",
                error_type="not-found",
            )
        result = await probe_object_store_provider(
            row,
            storage_provider=storage_provider,
        )
        return ok(result.as_dict())

    test_tool = make_tool(
        id="test_object_store_provider",
        toolset_id=SYSTEM_TOOLSET_ID,
        args_schema=_ObjectStoreProviderIdArgs.model_json_schema(),
        required_role="admin",
        interruptible=False,
        preview_args=("id",),
    )
    async def _get_active(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            _GetActiveObjectStoreArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        row = await read_active_object_store(storage_provider)
        provider = await providers.get(row.provider_id)
        return ok({
            "provider_id": row.provider_id,
            "provider": provider.provider.value if provider is not None else None,
            "chosen": row.chosen,
        })

    async def _set_active(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            args = _SetActiveObjectStoreArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        try:
            row = await set_active_object_store(storage_provider, args.provider_id)
        except EntityCheckError as exc:
            return err(exc.tool_message(), error_type=exc.tool_error_type)
        provider = await providers.get(row.provider_id)
        return ok({
            "provider_id": row.provider_id,
            "provider": provider.provider.value if provider is not None else None,
            "chosen": row.chosen,
        })

    get_tool = make_tool(
        id="get_active_object_store",
        toolset_id=SYSTEM_TOOLSET_ID,
        args_schema=_GetActiveObjectStoreArgs.model_json_schema(),
        required_role="admin",
    )
    set_tool = make_tool(
        id="set_active_object_store",
        toolset_id=SYSTEM_TOOLSET_ID,
        args_schema=_SetActiveObjectStoreArgs.model_json_schema(),
        required_role="admin",
        interruptible=False,
        preview_args=("provider_id",),
    )
    return {
        test_tool.id: (test_tool, _test),
        get_tool.id: (get_tool, _get_active),
        set_tool.id: (set_tool, _set_active),
    }


__all__ = ["object_store_tools"]
