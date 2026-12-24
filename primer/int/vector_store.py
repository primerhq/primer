"""Vector stores: ``EmbeddingRecord`` rows keyed by ``(collection_id, document_id, chunk_id)``; ``put`` writes one row,
``get`` / ``delete`` a document.

Ranking is backend-specific: compare scores only within one result list.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Literal

from primer.model.except_ import BadRequestError, PrimerError
from primer.model.vector import EmbeddingRecord, SearchResult, Vector


class VectorCollectionNotRegisteredError(BadRequestError):
    """The backend catalogue has no entry for the requested collection."""


class VectorStore(ABC):
    """A vector index over one backend, partitioned by ``collection_id``."""

    @abstractmethod
    async def create_collection(
        self,
        collection_id: str,
        *,
        dimensions: int,
        distance: Literal["cosine", "l2", "ip"] | None = None,
    ) -> None:
        """Register a collection; idempotent, but new dimensions after data, or another metric, is a ``ConflictError``.

        ``distance=None`` takes the provider's default; the knowledge layer then continues under the stored metric.
        A backend that derives names from the id MUST limit them to ``[A-Za-z0-9_-]``, else ``BadRequestError``.
        """

    @abstractmethod
    async def put(self, record: EmbeddingRecord) -> None:
        """Upsert one row by its key triple, replacing it whole; concurrent puts are last-write-wins."""

    async def put_many(self, records: list[EmbeddingRecord]) -> None:
        """Upsert many rows; the default loops :meth:`put`, backends override it with one write."""
        for record in records:
            await self.put(record)

    #: How many times the default :meth:`replace_document` put is attempted after a store failure:
    #: the vectors are in hand, so a retry costs storage work only.
    _REPLACE_PUT_ATTEMPTS = 3

    async def replace_document(
        self,
        collection_id: str,
        document_id: str,
        records: list[EmbeddingRecord],
        *,
        stored_count: int | None = None,
    ) -> None:
        """Replace a document's chunks (ids ``str(idx)`` from 0): upsert only unless it shrank, else delete then put
        (retrying the put).

        Not atomic by default; transactional backends override it. A given ``stored_count`` skips the re-read, and the
        caller owns its freshness.
        """
        records = list(records or [])
        stored = stored_count if stored_count is not None else len(await self.list_chunk_texts(collection_id, document_id))
        if stored and len(records) < stored:
            try:
                await self.delete(collection_id, document_id)
            except PrimerError:
                # Some stores raise when deleting from an empty collection; create_collection already registered it.
                pass
        if not records:
            return
        last: Exception | None = None
        for _ in range(self._REPLACE_PUT_ATTEMPTS):
            try:
                await self.put_many(records)
                return
            except Exception as exc:  # noqa: BLE001 - a blip must not strand the document unindexed; the vectors are in hand
                last = exc
        raise last

    async def list_chunk_texts(
        self, collection_id: str, document_id: str | None = None,
    ) -> list[tuple[str, str, str, str | None]]:
        """``(document_id, chunk_id, text, embedder)`` of every stored chunk, without vectors; backends override with a
        projection.
        """
        if document_id is None:
            records = await self.search_by_meta(collection_id, {})
        else:
            records = await self.get(collection_id, document_id)
        return [(r.document_id, r.chunk_id, r.text, (r.meta or {}).get("embedder")) for r in records]

    @abstractmethod
    async def search(
        self,
        collection_id: str,
        vector: Vector,
        k: int,
    ) -> list[SearchResult]:
        """The top ``k`` records of ONE collection, best first (maybe fewer), scores normalised higher-is-better.

        A vector of the wrong length raises ``BadRequestError``; to search several collections, call once each and
        merge.
        """

    @abstractmethod
    async def search_by_meta(
        self,
        collection_id: str,
        meta: dict[str, Any],
    ) -> list[EmbeddingRecord]:
        """Records whose ``meta`` contains every given key and value (recursively; empty matches all), ordered by
        ``(document_id, chunk_id)``.

        Raises ``BadRequestError`` for a collection not created.
        """

    @abstractmethod
    async def count_documents(self, collection_id: str) -> int:
        """Distinct documents indexed, without loading records (``search_status`` calls it often); ``BadRequestError``
        if not created.
        """

    @abstractmethod
    async def get(
        self,
        collection_id: str,
        document_id: str,
    ) -> list[EmbeddingRecord]:
        """A document's chunks ordered by ``chunk_id``; an empty list, not an error, when none."""

    @abstractmethod
    async def delete(
        self,
        collection_id: str,
        document_id: str,
    ) -> None:
        """Remove a document's chunks; a no-op when there are none."""

    @abstractmethod
    async def drop_collection(self, collection_id: str) -> None:
        """Drop the collection and its vectors (no-op if absent), needed to switch embedding models, whose vectors do
        not compare.
        """
