"""Cross-encoder rerankers: one instance per provider, ``model`` chosen per call.

Score scale is provider-specific: use scores only to sort or threshold within one call, never to compare providers.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable


class CrossEncoder(ABC):
    """Provider-agnostic ``(query, document) -> relevance score`` interface."""

    @abstractmethod
    async def list_models(self) -> Iterable[str]:
        """The models this provider serves, lazily if the SDK paginates."""

    @abstractmethod
    async def score(
        self,
        *,
        model: str,
        query: str,
        documents: list[str],
        batch_size: int = 32,
    ) -> list[float]:
        """One score per document, in input order; empty input means no model call. ``batch_size`` may be ignored.

        Raises ``ConfigError`` on an unknown model, ``ProviderError`` or ``NetworkError`` on a remote failure.
        """

    async def aclose(self) -> None:
        """Release backend resources held by this adapter. Default no-op."""
        return


__all__ = ["CrossEncoder"]
