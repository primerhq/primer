"""Per-row WebFetchProvider registry: one adapter per row, built on first use."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from primer.api.registries._per_row import PerRowRegistry
from primer.api.registries.retirement import RETIRE_IDLE_SECONDS
from primer.int.coordinator import InvalidationTopic
from primer.model.web_fetch import WebFetchProvider, WebFetchProviderType
from primer.web_fetch.adapter import WebFetchAdapter, WebFetchProviderError

if TYPE_CHECKING:
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider

logger = logging.getLogger(__name__)


class WebFetchRegistry(PerRowRegistry[WebFetchAdapter]):
    """Cache + lifecycle for per-row WebFetchAdapter instances."""

    _logger = logger

    def __init__(self, *, storage: "Storage[WebFetchProvider]",
                 factory: Callable[[WebFetchProvider], WebFetchAdapter] | None = None,
                 retire_idle_seconds: float = RETIRE_IDLE_SECONDS,
                 secret_provider: "SecretProvider | None" = None,
                 storage_provider: "StorageProvider | None" = None) -> None:
        super().__init__(
            topic=InvalidationTopic.WEB_FETCH_PROVIDER, label="web fetch", storage=storage,
            factory=factory or default_web_fetch_factory, retire_idle_seconds=retire_idle_seconds,
            secret_provider=secret_provider, storage_provider=storage_provider,
        )

    async def get(self, provider_id: str) -> WebFetchAdapter:
        """The row's live adapter, cached per id."""
        return await self._get(provider_id)


def default_web_fetch_factory(provider: WebFetchProvider) -> WebFetchAdapter:
    match provider.provider_type:
        case WebFetchProviderType.LOCAL:
            from primer.web_fetch.local import LocalAdapter
            return LocalAdapter()
        case WebFetchProviderType.JINA:
            from primer.web_fetch.jina import JinaAdapter
            return JinaAdapter(provider.config)
        case WebFetchProviderType.FIRECRAWL:
            from primer.web_fetch.firecrawl import FirecrawlAdapter
            return FirecrawlAdapter(provider.config)
        case WebFetchProviderType.EXA:
            from primer.web_fetch.exa import ExaAdapter
            return ExaAdapter(provider.config)
        case _:
            raise WebFetchProviderError(
                f"no web-fetch adapter for provider_type {provider.provider_type!r}"
            )


__all__ = ["WebFetchRegistry", "default_web_fetch_factory"]
