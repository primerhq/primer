"""Per-row WebSearchProvider registry.

Caches one ``WebSearchAdapter`` instance per ``WebSearchProvider`` row
id, lazy-constructs from the row config, invalidates on demand.

Mirrors :class:`primer.api.registries.semantic_search_registry.SemanticSearchRegistry`
exactly: same get / invalidate / aclose triad scoped per id; same
race-resilience pattern (concurrent gets for one id may construct
twice but only one wins the cache; the loser is aclose()'d).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from primer.api.registries._invalidation import BusInvalidated
from primer.api.registries.retirement import RETIRE_IDLE_SECONDS, AdapterRetirement
from primer.int.coordinator import InvalidationTopic
from primer.model.except_ import NotFoundError
from primer.model.web_search import (
    WebSearchProvider,
    WebSearchProviderType,
)
from primer.secret.placeholders import resolve_row
from primer.secret.references import referrer_identity
from primer.web_search.adapter import WebSearchAdapter


if TYPE_CHECKING:
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)


class WebSearchRegistry(BusInvalidated):
    """Cache + lifecycle for per-row WebSearchAdapter instances."""

    def __init__(
        self,
        *,
        storage: "Storage[WebSearchProvider]",
        factory: Callable[[WebSearchProvider], WebSearchAdapter] | None = None,
        retire_idle_seconds: float = RETIRE_IDLE_SECONDS,
        secret_provider: "SecretProvider | None" = None,
        storage_provider: "StorageProvider | None" = None,
    ) -> None:
        self._retirement = AdapterRetirement(retire_idle_seconds)
        self._init_invalidation(InvalidationTopic.WEB_SEARCH_PROVIDER)
        self._storage = storage
        self._factory = factory or default_web_search_factory
        self._secret_provider = secret_provider
        # The full storage provider, for the referrer's live user row (spec 5.3); None on an unwired install.
        self._storage_provider = storage_provider
        self._instances: dict[str, WebSearchAdapter] = {}
        self._lock = asyncio.Lock()
        # Bumped by every eviction and flush: a get that read its row before one never caches what it built (GX-4).
        self._generation = 0

    async def get(self, provider_id: str) -> WebSearchAdapter:
        """Resolve a row to its live adapter instance.

        Cached per id. Slow I/O (storage lookup, factory call) runs
        OUTSIDE ``self._lock`` so concurrent calls for different ids
        don't serialise. Concurrent calls for the SAME id may
        construct twice but only one wins the cache; the loser is
        aclose()'d to avoid leaking resources.
        """
        # Fast path: cache hit under the lock.
        async with self._lock:
            cached = self._instances.get(provider_id)
            if cached is not None:
                return cached

        # Slow path: storage + construct OUTSIDE the lock.
        generation = self._generation
        row = await self._storage.get(provider_id)
        if row is None:
            raise NotFoundError(
                f"web search provider {provider_id!r} does not exist"
            )
        # Spec 2.4: the provider's api_key may hold ${secret:NAME}; the build
        # is the process's one moment of knowing the value.
        row = await resolve_row(
            row, self._secret_provider,
            identity=await referrer_identity(row, self._storage_provider, site=f"web search provider {provider_id!r}"),
            site=f"web search provider {provider_id!r}",
        )
        candidate = self._retirement.track(self._factory(row))

        # Insert under the lock with a re-check.
        async with self._lock:
            winner = self._instances.get(provider_id)
            if winner is None:
                if self._generation == generation:
                    self._instances[provider_id] = candidate
                else:
                    self._retirement.retire(candidate)  # built from a row read before an eviction: for this caller only
                return candidate

        # Race-loser path: close our candidate, return the winner.
        try:
            await candidate.aclose()
        except Exception as exc:  # noqa: BLE001 — non-fatal
            logger.warning(
                "WebSearchRegistry: race-loser aclose failed: %s", exc,
            )
        return winner

    async def _invalidate_local(self, provider_id: str) -> None:
        """Drop the cached instance for one id (this process); retire it."""
        async with self._lock:
            self._generation += 1
            inst = self._instances.pop(provider_id, None)
        if inst is not None:
            self._retirement.retire(inst)         # closed once its in-flight calls are done (GX-1)

    def _flush_local(self) -> None:
        """A bus reconnect may have dropped evictions: retire every cached adapter (in-flight calls finish), so the next get rebuilds."""
        self._generation += 1
        instances, self._instances = list(self._instances.values()), {}
        for inst in instances:
            self._retirement.retire(inst)

    async def aclose(self) -> None:
        """Unsubscribe, then drop + aclose every cached instance."""
        await self._unbind_invalidation_bus()
        async with self._lock:
            instances = list(self._instances.values())
            self._instances.clear()
        for inst in instances:
            try:
                await inst.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "WebSearchRegistry.aclose: instance close failed: %s",
                    exc,
                )
        await self._retirement.close_all()


def default_web_search_factory(
    provider: WebSearchProvider,
) -> WebSearchAdapter:
    """Construct the right adapter for the provider's type.

    Lazy imports keep the optional API-key-bearing adapters (Tavily,
    Firecrawl, Exa) out of the import graph for installs that don't
    use them.
    """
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
