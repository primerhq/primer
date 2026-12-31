"""Per-row SemanticSearchProvider registry: one ``VectorStoreProvider`` per row, built on first use."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from primer.api.registries._per_row import PerRowRegistry
from primer.api.registries.retirement import RETIRE_IDLE_SECONDS
from primer.int.coordinator import InvalidationTopic

if TYPE_CHECKING:
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider
    from primer.int.vector_store import VectorStore
    from primer.int.vector_store_provider import VectorStoreProvider
    from primer.model.provider import SemanticSearchProvider


logger = logging.getLogger(__name__)


def _default_factory(row: "SemanticSearchProvider") -> "VectorStoreProvider":  # pragma: no cover
    """Build the row's VectorStoreProvider through the existing factory (same backend enum and config classes)."""
    # VectorStoreProviderConfig and Type are internal shapes that bridge the row to the factory.
    from primer.model.provider import (
        VectorStoreProviderConfig,
        VectorStoreProviderType,
    )
    from primer.vector.factory import VectorStoreProviderFactory

    config = VectorStoreProviderConfig(
        provider=VectorStoreProviderType(row.provider.value),
        config=row.config,
    )
    return VectorStoreProviderFactory.create(config)


class SemanticSearchRegistry(PerRowRegistry["VectorStoreProvider"]):
    """Per-row VectorStoreProvider cache; ``invalidate`` drops and closes the instance."""

    _logger = logger

    def __init__(
        self,
        *,
        storage: "Storage",
        factory: Callable[["SemanticSearchProvider"], "VectorStoreProvider"] | None = None,
        retire_idle_seconds: float = RETIRE_IDLE_SECONDS,
        secret_provider: "SecretProvider | None" = None,
        storage_provider: "StorageProvider | None" = None,
    ) -> None:
        super().__init__(
            topic=InvalidationTopic.SEMANTIC_SEARCH_PROVIDER, label="semantic search", storage=storage,
            factory=factory or _default_factory, retire_idle_seconds=retire_idle_seconds,
            secret_provider=secret_provider, storage_provider=storage_provider,
        )

    async def get_provider(self, ssp_id: str) -> "VectorStoreProvider":
        """The row's live VectorStoreProvider, cached per id."""
        return await self._get(ssp_id)

    def open_providers(self) -> dict[str, "VectorStoreProvider"]:
        """The providers this process has built, by row id. Builds none."""
        return dict(self._instances)

    async def get_store(self, ssp_id: str) -> "VectorStore":
        """Convenience: resolve provider + return its VectorStore. Use when only the VectorStore interface is needed and provider lifecycle is managed elsewhere."""
        p = await self.get_provider(ssp_id)
        return p.get_vector_store()

    async def _build(self, row: "SemanticSearchProvider") -> "VectorStoreProvider":
        provider = await super()._build(row)
        await provider.initialize()
        return provider

    def _retire_label(self, key: str) -> str:
        return repr(key)

    def _warn_loser_close(self, key: str, candidate: "VectorStoreProvider", exc: Exception) -> None:
        logger.warning("SemanticSearchRegistry: aclose() on race-loser instance for %r failed: %s", key, candidate)
