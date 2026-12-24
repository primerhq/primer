"""Vector-store data types: an ``EmbeddingRecord`` is keyed by ``(collection_id, document_id, chunk_id)``, stored apart
from the collection rows.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field




# Plain floats cross the API; backends convert and enforce per-collection dimensionality at insert time.
Vector = list[float]


class EmbeddingRecord(BaseModel):
    """One stored embedding row.

    The composite key is ``(collection_id, document_id, chunk_id)``;
    backends MUST treat that triple as a uniqueness constraint and use
    it as the upsert key for :meth:`primer.int.VectorStore.put`.

    There is no synthetic ``id`` field because the natural key is
    composite; a single string id would either lose information (just
    ``chunk_id`` is not unique across documents) or have to be derived
    from concatenation (loses the structure callers actually want to
    query). Backends that need a single-column primary key derive one
    internally.
    """

    collection_id: str = Field(
        ...,
        min_length=1,
        description="Identifier of the parent Collection.",
    )
    document_id: str = Field(
        ...,
        min_length=1,
        description="Identifier of the parent Document within the collection.",
    )
    chunk_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Identifier of the chunk within the document. Application-defined; "
            "may be a sequence number, a hash, or a logical name."
        ),
    )
    text: str = Field(
        ...,
        description=(
            "The text the embedding was generated from. Stored alongside "
            "the vector so search results can return the original snippet "
            "without a second round-trip to a text store."
        ),
    )
    vector: Vector = Field(
        ...,
        description=(
            "The embedding vector. Length must match the collection's "
            "configured embedding model dimensionality (the vector store "
            "is not aware of that constraint -- backends enforce or the "
            "caller does)."
        ),
    )
    meta: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Free-form metadata. Useful for downstream filtering, "
            "audit, and result decoration. Schema is application-defined."
        ),
    )




class SearchResult(BaseModel):
    """One hit returned by :meth:`primer.int.VectorStore.search`.

    Wraps the matched :class:`EmbeddingRecord` with an optional
    similarity ``score``. Higher scores indicate stronger matches
    regardless of the backend's native metric -- backends that compute
    distance (lower-is-better) MUST invert / transform to similarity
    before returning, so callers see a single, consistent convention.
    """

    record: EmbeddingRecord = Field(
        ...,
        description="The matched embedding record.",
    )
    score: float | None = Field(
        default=None,
        description=(
            "Similarity score (higher = more similar). None if the "
            "backend cannot supply one. Scale is backend-specific; "
            "do not compare scores across stores."
        ),
    )




from typing import Literal  # noqa: E402

from primer.model.common import Identifiable  # noqa: E402


_VectorStoreBackend = Literal["pgvector", "pgvectorscale"]


class VectorStoreConfig(Identifiable):
    """Single-row "active vector store" configuration (legacy, unused).

    This model is retained for reference only. Vector store configuration
    is now managed via :class:`primer.model.provider.SemanticSearchProvider`
    rows, resolved at runtime through :class:`primer.api.registries.SemanticSearchRegistry`.
    """

    backend: _VectorStoreBackend = Field(
        ...,
        description=(
            "Backend implementation. Must match a known concrete "
            "``VectorStoreBackend`` (pgvector / pgvectorscale)."
        ),
    )
    settings: dict[str, Any] = Field(
        ...,
        description=(
            "Backend-specific connection / configuration settings. "
            "Free-form because each backend's config shape differs; the "
            "factory in :mod:`primer.vector.factory` validates the "
            "shape at construction time."
        ),
    )


__all__ = [
    "EmbeddingRecord",
    "SearchResult",
    "Vector",
    "VectorStoreConfig",
]
