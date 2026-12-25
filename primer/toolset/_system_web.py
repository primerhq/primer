"""The ``system`` tools that read and set where web searches and page fetches go, twins of the two
``*_active_config`` routes.

A get returns the stored config and the first 200 provider rows by id. A set runs the PUT route's own check and write
(refused: nothing stored), is admin only and, unlike the route, drops no cache (a tool may run in another process): each
process picks the choice up within ``cache_ttl_seconds`` (5 s). A set is one row write, so a Stop may cancel it.
Storages are resolved in the handlers (tests build the toolset over fakes).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError

from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import PrimerError
from primer.model.storage import OffsetPage, OrderBy
from primer.model.web_fetch import (
    ACTIVE_WEB_FETCH_CONFIG_ID,
    ActiveFetchConfig,
    ActiveWebFetchConfig,
    WebFetchProvider,
)
from primer.model.web_search import (
    ACTIVE_WEB_SEARCH_CONFIG_ID,
    ActiveProviderConfig,
    ActiveWebSearchConfig,
    WebSearchProvider,
)
from primer.toolset._describe import make_tool
from primer.toolset._helpers import err as _err, ok as _ok
from primer.toolset._system_common import SYSTEM_TOOLSET_ID, _err_from_primer, _err_from_validation
from primer.web_fetch import active_config as _fetch_config
from primer.web_search import active_config as _search_config

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider
    from primer.toolset.internal import ToolHandler


# The first page of provider rows a get lists: the API's page cap, which is also what the console asks for.
_PROVIDER_PAGE = 200


class _GetActiveConfigArgs(BaseModel):
    """No arguments."""


class _SetWebSearchActiveConfigArgs(BaseModel):
    config: ActiveProviderConfig = Field(
        ...,
        description=(
            'Where web searches go: {"mode": "single", "provider_id": "<id>"}, or {"mode": "aggregated", "provider_ids": '
            '["<id>", ...]} tried in that order. Every id must be an existing web search provider.'
        ),
    )


class _SetWebFetchActiveConfigArgs(BaseModel):
    config: ActiveFetchConfig = Field(
        ...,
        description=(
            'Where page fetches go: {"mode": "single", "provider_id": "<id>"}, or {"mode": "aggregated", "provider_ids": '
            '["<id>", ...]} tried in that order. Every id must be an existing fetcher.'
        ),
    )


@dataclass(frozen=True)
class _Setting:
    """What differs between the two settings: the words, the models, and the check and write the PUT route runs."""

    stem: str  # the tool ids are get_<stem>_active_config and set_<stem>_active_config
    setting: str  # "web search": the unavailable message
    set_args: type[BaseModel]
    provider_model: type[BaseModel]
    active_model: type[BaseModel]
    active_id: str
    unknown_provider_ids: Callable[..., Awaitable[list[str]]]
    unknown_ids_message: Callable[[list[str]], str]
    save_active_config: Callable[..., Awaitable[Any]]


_SEARCH = _Setting(
    stem="web_search",
    setting="web search",
    set_args=_SetWebSearchActiveConfigArgs,
    provider_model=WebSearchProvider,
    active_model=ActiveWebSearchConfig,
    active_id=ACTIVE_WEB_SEARCH_CONFIG_ID,
    unknown_provider_ids=_search_config.unknown_provider_ids,
    unknown_ids_message=_search_config.unknown_ids_message,
    save_active_config=_search_config.save_active_config,
)

_FETCH = _Setting(
    stem="web_fetch",
    setting="web fetch",
    set_args=_SetWebFetchActiveConfigArgs,
    provider_model=WebFetchProvider,
    active_model=ActiveWebFetchConfig,
    active_id=ACTIVE_WEB_FETCH_CONFIG_ID,
    unknown_provider_ids=_fetch_config.unknown_provider_ids,
    unknown_ids_message=_fetch_config.unknown_ids_message,
    save_active_config=_fetch_config.save_active_config,
)


def _get_handler(spec: _Setting, storage_provider: StorageProvider) -> ToolHandler:
    async def handler(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            row = await storage_provider.get_storage(spec.active_model).get(spec.active_id)
            if row is None:
                return _err(
                    f"the active {spec.setting} config is missing; the server creates it at startup, so check the server logs for "
                    "a bootstrap failure",
                    error_type="unavailable",
                )
            page = await storage_provider.get_storage(spec.provider_model).list(
                OffsetPage(offset=0, length=_PROVIDER_PAGE), order_by=[OrderBy(field="id", direction="asc")],
            )
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok({
            "config": row.config.model_dump(mode="json"),
            "providers": [{"id": p.id, "provider_type": p.provider_type.value} for p in page.items],
        })

    return handler


def _set_handler(spec: _Setting, storage_provider: StorageProvider) -> ToolHandler:
    async def handler(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            args = spec.set_args.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        try:
            unknown = await spec.unknown_provider_ids(args.config, storage_provider.get_storage(spec.provider_model))
            if unknown:
                return _err(spec.unknown_ids_message(unknown), error_type="validation-error")
            row = await spec.save_active_config(args.config, storage_provider.get_storage(spec.active_model))
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok({"config": row.config.model_dump(mode="json")})

    return handler


def web_active_config_tools(*, storage_provider: StorageProvider) -> dict[str, tuple[Tool, ToolHandler]]:
    """The four tools, keyed by id, for ``build_system_toolset`` to add to the ``system`` registry."""
    out: dict[str, tuple[Tool, ToolHandler]] = {}
    for spec in (_SEARCH, _FETCH):
        get_id, set_id = f"get_{spec.stem}_active_config", f"set_{spec.stem}_active_config"
        out[get_id] = (
            make_tool(
                id=get_id,
                toolset_id=SYSTEM_TOOLSET_ID,
                args_schema=_GetActiveConfigArgs.model_json_schema(),
                required_role="admin",
            ),
            _get_handler(spec, storage_provider),
        )
        out[set_id] = (
            make_tool(
                id=set_id,
                toolset_id=SYSTEM_TOOLSET_ID,
                args_schema=spec.set_args.model_json_schema(),
                required_role="admin",
                preview_args=("config",),
            ),
            _set_handler(spec, storage_provider),
        )
    return out


__all__ = ["web_active_config_tools"]
