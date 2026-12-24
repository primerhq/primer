"""Embedding providers: bound to one configured provider, ``model`` chosen per call.

An adapter that cannot take an input modality MUST raise a typed error, never drop the input.
"""

from abc import ABC, abstractmethod
from collections.abc import Iterable

from primer.model.embedding import (
    EmbeddingPart,
    EmbedResponse,
    ExtendedEmbeddingConfig,
)


class Embedder(ABC):
    """Provider-agnostic embedding interface."""

    @abstractmethod
    async def list_models(self) -> Iterable[str]:
        """The models this provider serves, lazily if the SDK paginates."""

    @abstractmethod
    async def embed(
        self,
        *,
        model: str,
        inputs: list[EmbeddingPart],
        output_dimensions: int | None = None,
        config: ExtendedEmbeddingConfig | None = None,
    ) -> EmbedResponse:
        """One vector per input, in input order; validate ``model`` against :meth:`list_models`.

        Raise a typed error for a part the provider cannot take. ``output_dimensions`` (Matryoshka) is ignored where
        unsupported.
        """

    async def aclose(self) -> None:
        """Release backend resources held by this adapter. Default no-op."""
        return
