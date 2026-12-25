"""The web search active-config check and write, shared by the REST PUT route and the system tools: both run
:func:`unknown_provider_ids` before the write and
:func:`save_active_config` to write it, so a tool cannot store what the route refuses. Neither touches the
``WebSearchService`` cache; the new choice reaches every process within the cache's 5 second TTL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from primer.model.web_search import (
    ACTIVE_WEB_SEARCH_CONFIG_ID,
    ActiveProviderConfig,
    ActiveWebSearchConfig,
    AggregatedProviderConfig,
    SingleProviderConfig,
    WebSearchProvider,
)

if TYPE_CHECKING:
    from primer.int.storage import Storage


async def unknown_provider_ids(config: ActiveProviderConfig, providers: "Storage[WebSearchProvider]") -> list[str]:
    """The ids ``config`` names that have no provider row, in the config's order."""
    if isinstance(config, SingleProviderConfig):
        ids = [config.provider_id]
    elif isinstance(config, AggregatedProviderConfig):
        ids = list(config.provider_ids)
    else:
        ids = []
    unknown: list[str] = []
    for pid in ids:
        if await providers.get(pid) is None:
            unknown.append(pid)
    return unknown


def unknown_ids_message(unknown: list[str]) -> str:
    """The refusal both callers give for ``unknown`` (the REST route's 422 ``message``, the tool's ``validation-error``)."""
    return f"active config references unknown provider id(s): {unknown}"


async def save_active_config(config: ActiveProviderConfig, active: "Storage[ActiveWebSearchConfig]") -> ActiveWebSearchConfig:
    """Write ``config`` as the singleton row: create it when it is missing, else replace it. Returns the stored row."""
    row = ActiveWebSearchConfig(id=ACTIVE_WEB_SEARCH_CONFIG_ID, config=config)
    if await active.get(ACTIVE_WEB_SEARCH_CONFIG_ID) is None:
        return await active.create(row)
    return await active.update(row)


__all__ = ["save_active_config", "unknown_ids_message", "unknown_provider_ids"]
