"""Shared entry point for running a collection's document search: the REST route ``POST /v1/collections/{id}/search``
and the agent tool ``system__search_collection`` run the same semantics. A collection whose
:attr:`Collection.search` block sets no ``cross_encoder`` runs a plain vector search; one that does runs the
:class:`CollectionSearcher` pipeline.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from primer.search.searcher import CollectionSearcher


if TYPE_CHECKING:
    from primer.int.cross_encoder import CrossEncoder
    from primer.int.embedder import Embedder
    from primer.int.vector_store import VectorStore
    from primer.model.collection import Collection
    from primer.model.vector import SearchResult, Vector


class _CrossEncoderResolver(Protocol):
    """Minimal slice of :class:`ProviderRegistry` this helper needs, kept as a Protocol so callers pass the live
    registry without this module importing the API package.
    """

    async def get_cross_encoder(self, provider_id: str) -> "CrossEncoder": ...


async def run_collection_search(
    *,
    collection: "Collection",
    embedder: "Embedder",
    store: "VectorStore",
    query: str,
    top_k: int,
    cross_encoder_resolver: "_CrossEncoderResolver",
    query_vector: "Vector | None" = None,
) -> list["SearchResult"]:
    """Run ``query`` against ``collection`` honouring its ``search`` config.

    When ``collection.search.cross_encoder`` is unset this is exactly a ``store.search(...)`` call (using
    ``query_vector`` when the caller already embedded the query, so we don't double-embed); when it is set the
    :class:`CollectionSearcher` pipeline runs instead, resolving the
    :class:`CrossEncoder` from ``cross_encoder_resolver``.

    The caller catches the "collection not indexed yet" :class:`BadRequestError` the vector store raises before anything
    is indexed; this helper does not swallow it.
    """
    if top_k <= 0:
        from primer.model.except_ import BadRequestError

        raise BadRequestError(f"top_k must be > 0, got {top_k!r}")

    search_cfg = collection.search
    if search_cfg is None:
        from primer.model.except_ import BadRequestError

        raise BadRequestError("collection has no search config")
    cer_cfg = search_cfg.cross_encoder

    # Fast path: no reranking configured -> plain vector search, reusing the caller's vector.
    if cer_cfg is None:
        vector = query_vector
        if vector is None:
            from primer.model.chat import TextPart
            from primer.model.embedding import ExtendedEmbeddingConfig

            response = await embedder.embed(
                model=search_cfg.embedder.model,
                inputs=[TextPart(text=query)],
                config=ExtendedEmbeddingConfig(task_type="retrieval_query"),
            )
            vector = list(response.embeddings[0].vector)
        return await store.search(collection.id, vector, top_k)

    # Reranking path: the searcher embeds the query itself, so query/index vectors share dimensionality + metric.
    cross_encoder: "CrossEncoder | None" = None
    if cer_cfg is not None:
        cross_encoder = await cross_encoder_resolver.get_cross_encoder(
            cer_cfg.provider_id
        )

    searcher = CollectionSearcher(
        collection=collection,
        embedder=embedder,
        vector_store=store,
        cross_encoder=cross_encoder,
    )
    return await searcher.search(query, top_k)


__all__ = ["run_collection_search"]
