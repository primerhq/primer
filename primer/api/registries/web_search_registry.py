"""Per-row WebSearchProvider registry: one adapter per row, built on first use."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from primer.api.registries._per_row import PerRowRegistry
from primer.api.registries.retirement import RETIRE_IDLE_SECONDS
from primer.int.coordinator import InvalidationTopic
from primer.model.web_search import (
    WebSearchProvider,
    WebSearchProviderType,
)
from primer.web_search.adapter import WebSearchAdapter


if TYPE_CHECKING:
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)


class WebSearchRegistry(PerRowRegistry[WebSearchAdapter]):
    """Cache + lifecycle for per-row WebSearchAdapter instances."""

    _logger = logger

    def __init__(
        self,
        *,
        storage: "Storage[WebSearchProvider]",
        factory: Callable[[WebSearchProvider], WebSearchAdapter] | None = None,
        retire_idle_seconds: float = RETIRE_IDLE_SECONDS,
        secret_provider: "SecretProvider | None" = None,
        storage_provider: "StorageProvider | None" = None,
    ) -> None:
        super().__init__(
            topic=InvalidationTopic.WEB_SEARCH_PROVIDER, label="web search", storage=storage,
            factory=factory or default_web_search_factory, retire_idle_seconds=retire_idle_seconds,
            secret_provider=secret_provider, storage_provider=storage_provider,
        )

    async def get(self, provider_id: str) -> WebSearchAdapter:
        """The row's live adapter, cached per id."""
        return await self._get(provider_id)


def default_web_search_factory(
    provider: WebSearchProvider,
) -> WebSearchAdapter:
    """The adapter for the provider's type, imported lazily so optional ones stay out of the import graph."""
    match provider.provider_type:
        case WebSearchProviderType.DUCKDUCKGO:
            from primer.web_search.duckduckgo import DuckDuckGoAdapter
            return DuckDuckGoAdapter(provider.config)
        case WebSearchProviderType.TAVILY:
            from primer.web_search.tavily import TavilyAdapter
            return TavilyAdapter(provider.config)
        case WebSearchProviderType.FIRECRAWL:
            from primer.web_search.firecrawl import FirecrawlAdapter
            return FirecrawlAdapter(provider.config)
        case WebSearchProviderType.EXA:
            from primer.web_search.exa import ExaAdapter
            return ExaAdapter(provider.config)


__all__ = ["WebSearchRegistry", "default_web_search_factory"]
