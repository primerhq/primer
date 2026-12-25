"""Chunk, embed, and index user-collection documents into the vector store.

A Document created or updated through the REST CRUD routes is split into chunks, each embedded with the collection's
configured embedder and upserted as :class:`EmbeddingRecord` rows. System (``system=True``) collections are skipped.
Indexing is best-effort: a failure is logged and swallowed so the storage row still persists.
"""

from __future__ import annotations

import asyncio
import logging
import re as _re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from primer.int.document_content import DocumentContentStore
from primer.model.chat import TextPart
from primer.model.collection import Collection, Document
from primer.model.except_ import ConflictError, DimensionMismatchError, PrimerError
from primer.model.vector import EmbeddingRecord

logger = logging.getLogger(__name__)

# Target chunk size in characters. Paragraph-aware: paragraphs are packed
# up to this size, and any single paragraph longer than the hard cap is
# split on character boundaries so one huge block still embeds.

# Number of chunks embedded per embedder call. Mirrors
# the previous ingester's default so user-collection ingestion and
# the system collection's indexing batch identically.
_EMBED_BATCH_SIZE = 32

# The width of an embedder's vectors, per (collection, embedder, model): every write used to spend an embedder call
# asking. The ttl bounds a provider whose width was edited in place (M5).
_DIMENSIONS_TTL_SECONDS = 600.0
_dimensions: dict[tuple[str, str, str], tuple[float, int]] = {}


def forget_dimensions(collection_id: str | None = None) -> None:
    """Drop the cached embedder widths (of one collection, or all): call when a collection is recreated or its embedder
    is edited.
    """
    if collection_id is None:
        _dimensions.clear()
        return
    for key in [k for k in _dimensions if k[0] == collection_id]:
        del _dimensions[key]


def _dimensions_key(collection: Collection) -> tuple[str, str, str]:
    embedder = collection.search.embedder  # type: ignore[union-attr]
    return (collection.id, embedder.provider_id, embedder.model)


# One lock per (collection, document) in this process (KN-9): the read-embed-replace of an index write and the delete of
# a removal are not atomic on the vector store, so two indexers of one document could interleave and leave the OLDER
# body's chunks, or chunks of a document that is gone. Process-local: another process is a peer writer the post-embed
# re-read catches.
_doc_locks: dict[tuple[str, str], list] = {}


@asynccontextmanager
async def _document_lock(collection_id: str, document_id: str) -> AsyncIterator[None]:
    entry = _doc_locks.setdefault((collection_id, document_id), [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            _doc_locks.pop((collection_id, document_id), None)


def embedder_fingerprint(collection: Collection) -> str:
    """Who embedded a chunk: the embedding provider and model of the collection. Stored in each chunk's meta."""
    embedder = collection.search.embedder  # type: ignore[union-attr]
    return f"{embedder.provider_id}|{embedder.model}"


async def _stored_chunk_texts(
    store, collection_id: str, document_id: str | None = None,
) -> dict[str, dict[str, tuple[str, str | None]]]:
    """``{document_id: {chunk_id: (text, fingerprint)}}`` of what the index holds, without decoding vectors where the
    store can avoid it. A chunk with no fingerprint carries ``None``.
    """
    out: dict[str, dict[str, tuple[str, str | None]]] = {}
    try:
        lister = getattr(store, "list_chunk_texts", None)
        if lister is not None:
            rows = await lister(collection_id, document_id)
        elif document_id is not None:
            rows = [(r.document_id, r.chunk_id, r.text, (r.meta or {}).get("embedder")) for r in await store.get(collection_id, document_id)]
        else:
            rows = [(r.document_id, r.chunk_id, r.text, (r.meta or {}).get("embedder")) for r in await store.search_by_meta(collection_id, {})]
    except Exception:  # noqa: BLE001 - absent index reads as empty
        return {}
    for row in rows:
        doc_id, chunk_id, text = row[:3]
        out.setdefault(doc_id, {})[chunk_id] = (text, row[3] if len(row) > 3 else None)
    return out


def _is_current(stored: dict[str, tuple[str, str | None]] | None, chunks: list[str], fingerprint: str) -> bool:
    """Whether the stored chunks are exactly these texts, embedded by this embedder. A chunk with no fingerprint is NOT
    current: it is re-embedded once.
    """
    return stored == {str(i): (c, fingerprint) for i, c in enumerate(chunks)}


def _parse_stored_dim(conflict_message: str, *, fallback: int) -> int:
    """Extract the stored vector dimension from a ConflictError message (``dimensions=<N>``); returns ``fallback`` when
    the pattern is absent.
    """
    # Match the FIRST "dimensions=<N>" occurrence -- that is the stored dim.
    m = _re.search(r"dimensions=(\d+)", conflict_message)
    if m:
        return int(m.group(1))
    return fallback


async def _ensure_collection(store, collection_id: str, dimensions: int) -> None:
    """Register/validate the collection in the store.

    A collection that already exists keeps the metric stored at creation, so a pure distance-metric drift is not an
    error; only a dimension mismatch is a DimensionMismatchError.
    """
    try:
        await store.create_collection(collection_id, dimensions=dimensions)
    except ConflictError as exc:
        if _parse_stored_dim(str(exc), fallback=dimensions) == dimensions:
            return
        stored_dim = _parse_stored_dim(str(exc), fallback=0)
        raise DimensionMismatchError(
            f"Embedder output dimension ({dimensions}) does not match the "
            f"vector store dimension ({stored_dim}) recorded for collection "
            f"{collection_id!r}. The collection was indexed with a different "
            f"embedding model. To fix: delete all documents from this "
            f"collection, then re-create it with the correct embedder, and "
            f"re-ingest the documents.",
            embedder_dim=dimensions,
            collection_dim=stored_dim,
            collection_id=collection_id,
            cause=exc,
        ) from exc


async def probe_dimensions(*, collection: Collection, provider_registry) -> int:
    """Ask the collection's embedder how wide its vectors are; one cheap call, split out so a backfill does it once for
    the whole collection instead of once per document.
    """
    if collection.search is None:  # pragma: no cover -- callers check first
        raise PrimerError(f"collection {collection.id!r} has no search config")
    embedder = await provider_registry.get_embedder(
        collection.search.embedder.provider_id
    )
    response = await embedder.embed(
        model=collection.search.embedder.model,
        inputs=[TextPart(text="dimensionality probe")],
    )
    if not response.embeddings:
        raise PrimerError(
            f"embedder returned no embedding for dimensionality probe "
            f"(collection {collection.id!r})"
        )
    return len(response.embeddings[0].vector)


async def _refuse_unless_an_owner_may_use(storage_provider, collection: Collection) -> None:
    """Fail closed when no owner of ``collection`` may use the providers its search names. No storage: no check."""
    from primer.knowledge.search_use import owners_may_use

    if storage_provider is not None and not await owners_may_use(storage_provider, collection):
        raise PrimerError(
            f"indexing refused: no owner of collection {collection.id!r} may use the search providers it names; "
            "an admin can grant their use, then re-enable search"
        )


_REINDEX_ATTEMPTS = 5


async def index_document(
    *,
    document: Document,
    collection: Collection,
    provider_registry,
    semantic_search_registry,
    content_store: DocumentContentStore,
    dimensions: int | None = None,
    storage_provider=None,
    force: bool = False,
) -> int:
    """Chunk, embed and upsert ``document`` (see :func:`_index_document_once`), serialised per document in this process
    and re-run when the body changed while it was being embedded (KN-9).
    """
    if collection.search is None:
        return 0
    async with _document_lock(collection.id, document.id):
        count = 0
        for _ in range(_REINDEX_ATTEMPTS):
            count, again = await _index_document_once(
                document=document, collection=collection, provider_registry=provider_registry,
                semantic_search_registry=semantic_search_registry, content_store=content_store, dimensions=dimensions,
                storage_provider=storage_provider, force=force,
            )
            if not again:
                break
        return count


async def _index_document_once(
    *,
    document: Document,
    collection: Collection,
    provider_registry,
    semantic_search_registry,
    content_store: DocumentContentStore,
    dimensions: int | None = None,
    storage_provider=None,
    force: bool = False,
) -> tuple[int, bool]:
    """Chunk, embed, and upsert ``document``; returns the number of chunks indexed.

    Re-indexing embeds the new chunks FIRST and only then replaces the existing chunks, so a failed re-embed leaves the
    prior index intact. A collection with no search config is skipped (returns 0); system collections are NOT. Stored
    chunks that are the same texts from the same embedder are not re-embedded; ``force`` never skips.
    """
    if collection.search is None:
        return 0, False
    await _refuse_unless_an_owner_may_use(storage_provider, collection)
    cfg = collection.search

    body = await content_store.get(document.id)
    text = "" if body is None else body
    from primer.knowledge.splitter import split_text

    chunks = split_text(
        text,
        max_chars=cfg.chunking.max_chars,
        overlap=cfg.chunking.overlap,
    )

    embedder = await provider_registry.get_embedder(
        cfg.embedder.provider_id
    )
    store = await semantic_search_registry.get_store(
        cfg.vector_store_provider_id
    )

    # Probe the embedder's output dimensionality with a single cheap call BEFORE embedding all chunks, so a mismatch
    # surfaces here and not after a full embedding pass.
    probe_dim = dimensions
    if probe_dim is None:
        cached = _dimensions.get(_dimensions_key(collection))
        if cached is not None and cached[0] > time.monotonic():
            probe_dim = cached[1]
    if probe_dim is None:
        probe_response = await embedder.embed(
            model=cfg.embedder.model,
            inputs=[TextPart(text="dimensionality probe")],
        )
        if not probe_response.embeddings:
            raise PrimerError(
                f"embedder returned no embedding for dimensionality probe "
                f"(collection {collection.id!r})"
            )
        probe_dim = len(probe_response.embeddings[0].vector)
        _dimensions[_dimensions_key(collection)] = (time.monotonic() + _DIMENSIONS_TTL_SECONDS, probe_dim)
    # A dimension mismatch surfaces HERE (before any embedding): the store adopts the collection or raises;
    # _ensure_collection turns a real dimension drift into a DimensionMismatchError (a pure metric drift is tolerated:
    # deferred X2.4).
    await _ensure_collection(store, collection.id, probe_dim)

    # A document whose chunks are exactly what is stored has nothing to do: no embedding, no write. It must have been
    # embedded by this collection's embedder too: after a model change the same text is stale (an explicit reindex never
    # skips).
    fingerprint = embedder_fingerprint(collection)
    stored = (await _stored_chunk_texts(store, collection.id, document.id)).get(document.id)
    if chunks and not force and _is_current(stored, chunks, fingerprint):
        return len(chunks), False

    # Embed FIRST: if the embedder fails, the replace below has not run yet, so a failure leaves the prior index intact
    # and the document still searchable. Batch the chunk embeddings (up to ``_EMBED_BATCH_SIZE`` chunks per call, one
    # embedding per input in order): collapses N embedder round-trips into ceil(N / 32). The dimension probe above is
    # untouched.
    records: list[EmbeddingRecord] = []
    for batch_start in range(0, len(chunks), _EMBED_BATCH_SIZE):
        batch = chunks[batch_start : batch_start + _EMBED_BATCH_SIZE]
        response = await embedder.embed(
            model=cfg.embedder.model,
            inputs=[TextPart(text=chunk) for chunk in batch],
        )
        if len(response.embeddings) != len(batch):
            raise PrimerError(
                f"embedder returned {len(response.embeddings)} embeddings "
                f"for {len(batch)} chunk(s) of document {document.id!r}"
            )
        for offset, (chunk, emb) in enumerate(
            zip(batch, response.embeddings, strict=True)
        ):
            idx = batch_start + offset
            records.append(
                EmbeddingRecord(
                    collection_id=collection.id,
                    document_id=document.id,
                    chunk_id=str(idx),
                    text=chunk,
                    vector=list(emb.vector),
                    meta={"path": document.path, "embedder": fingerprint},
                )
            )

    # The body may have moved while the embedder worked (a peer wrote v2, or the document was deleted): re-read it. A changed body is embedded again
    # by the caller's loop; a deleted one leaves no chunks (KN-9).
    now = await content_store.get(document.id)
    if now != body:
        if now is None:
            try:
                await store.delete(collection.id, document.id)
            except PrimerError:
                pass
            return 0, False
        return 0, True

    if not chunks:
        # An empty body replaces the stored chunks with nothing: the old set goes, and there is
        # nothing to write back.
        if stored:
            try:
                await store.delete(collection.id, document.id)
            except PrimerError:
                pass
        return 0, False

    # Idempotent: the probe already registered the collection above. Calling again is a no-op for all compliant backends (a metric drift the probe settled stays settled).
    await _ensure_collection(store, collection.id, len(records[0].vector))
    # The store owns the replacement ordering (VectorStore.replace_document: the destructive step only when the new set
    # is shorter than the stored one; pgvector runs delete + upsert in one transaction, so a failed replace never leaves
    # the document unsearchable). The stored count comes from the read above, so the store does not re-read it.
    await store.replace_document(
        collection.id, document.id, records, stored_count=len(stored or {}),
    )

    logger.info(
        "indexed document %s into collection %s (%d chunks)",
        document.id, collection.id, len(records),
    )
    return len(records), False


async def index_documents(
    *,
    documents,
    collection: Collection,
    provider_registry,
    semantic_search_registry,
    content_store: DocumentContentStore,
    storage_provider=None,
    force: bool = False,
) -> int:
    """Index many documents in one pass; returns how many it actually (re)indexed.

    Chunks are batched ACROSS documents, so the number of calls tracks total chunks rather than document count.
    Documents whose stored chunks already match are skipped; documents absent from the index or whose text moved on are
    re-embedded. A document's chunks are replaced as soon as ALL its vectors are in hand, so a failure part-way leaves
    the prior vectors of the documents not reached intact.
    """
    if collection.search is None:
        return 0
    await _refuse_unless_an_owner_may_use(storage_provider, collection)
    cfg = collection.search
    fingerprint = embedder_fingerprint(collection)
    from primer.knowledge.splitter import split_text

    embedder = await provider_registry.get_embedder(cfg.embedder.provider_id)
    store = await semantic_search_registry.get_store(
        cfg.vector_store_provider_id
    )

    # What the index already holds, read once for the whole pass. An
    # unregistered collection means "nothing", which is the first run.
    existing = await _stored_chunk_texts(store, collection.id)

    # (document, chunk_index, text) flattened across the documents that
    # actually need work.
    flat: list[tuple[str, int, str]] = []
    stale: list[str] = []
    bodies: dict[str, str | None] = {}
    expected: dict[str, int] = {}
    for doc in documents:
        body = await content_store.get(doc.id)
        bodies[doc.id] = body
        chunks = split_text(
            body or "",
            max_chars=cfg.chunking.max_chars,
            overlap=cfg.chunking.overlap,
        )
        if not force and _is_current(existing.get(doc.id, {}), chunks, fingerprint):
            continue
        stale.append(doc.id)
        expected[doc.id] = len(chunks)
        flat.extend((doc.id, idx, chunk) for idx, chunk in enumerate(chunks))

    # The chunks of documents that are no longer in the collection (KN-8).
    present = {doc.id for doc in documents}
    for gone in [doc_id for doc_id in existing if doc_id not in present]:
        async with _document_lock(collection.id, gone):
            try:
                await store.delete(collection.id, gone)
            except PrimerError:
                pass

    if not stale:
        logger.info(
            "collection %s already indexed; nothing to backfill", collection.id,
        )
        return 0

    dimensions = await probe_dimensions(
        collection=collection, provider_registry=provider_registry,
    )
    # A dimension mismatch surfaces HERE, before embedding the batch (the helper tolerates only a pure metric drift: the collection keeps its stored metric, deferred X2.4).
    await _ensure_collection(store, collection.id, dimensions)

    # Paths for the record meta, keyed by id so the loop below need not
    # carry the Document objects around.
    paths = {doc.id: doc.path for doc in documents}

    pending: dict[str, list[EmbeddingRecord]] = {}
    flushed = 0

    async def flush(doc_id: str) -> None:
        """Replace one document's chunks now that all its vectors are in hand, unless its body moved on."""
        nonlocal flushed
        # Popped the moment the document is flushed, not read: a backfill must not hold the already-written vectors of every document in memory until the pass ends (3.1).
        records = pending.pop(doc_id, None)
        async with _document_lock(collection.id, doc_id):
            now = await content_store.get(doc_id)
            if now != bodies[doc_id]:
                if now is None:
                    try:
                        await store.delete(collection.id, doc_id)
                    except PrimerError:
                        pass
                return
            await store.replace_document(
                collection.id, doc_id, records,
                stored_count=len(existing.get(doc_id) or {}),
            )
            flushed += 1

    for doc_id in [d for d in stale if expected[d] == 0]:       # an empty body replaces the old chunks with nothing
        await flush(doc_id)
    total_chunks = 0
    for start in range(0, len(flat), _EMBED_BATCH_SIZE):
        batch = flat[start : start + _EMBED_BATCH_SIZE]
        response = await embedder.embed(
            model=cfg.embedder.model,
            inputs=[TextPart(text=chunk) for _, _, chunk in batch],
        )
        if len(response.embeddings) != len(batch):
            raise PrimerError(
                f"embedder returned {len(response.embeddings)} embeddings "
                f"for {len(batch)} chunk(s) of collection {collection.id!r}"
            )
        finished: list[str] = []
        for (doc_id, idx, chunk), emb in zip(
            batch, response.embeddings, strict=True
        ):
            pending.setdefault(doc_id, []).append(EmbeddingRecord(
                collection_id=collection.id,
                document_id=doc_id,
                chunk_id=str(idx),
                text=chunk,
                vector=list(emb.vector),
                meta={"path": paths.get(doc_id, ""), "embedder": fingerprint},
            ))
            total_chunks += 1
            if len(pending[doc_id]) == expected[doc_id]:
                finished.append(doc_id)
        for doc_id in finished:
            await flush(doc_id)

    logger.info(
        "indexed %d document(s) into collection %s (%d chunks)",
        flushed, collection.id, total_chunks,
    )
    return flushed


async def remove_document_index(
    *,
    document_id: str,
    collection: Collection,
    semantic_search_registry,
) -> None:
    """Delete every indexed chunk for a document. Best-effort, idempotent."""
    if collection.search is None:
        return
    store = await semantic_search_registry.get_store(
        collection.search.vector_store_provider_id
    )
    async with _document_lock(collection.id, document_id):
        try:
            await store.delete(collection.id, document_id)
        except PrimerError:
            pass


# Write-through hooks A document written into a search-enabled collection has to reach the vector store, whichever path
# wrote it: the REST document routes, the collections toolset, and the startup pass. They live here, keyed off
# registries rather than a Request, so the non-HTTP callers use them.


def make_document_indexer(
    *, storage_provider, provider_registry, semantic_search_registry,
):
    """Best-effort ``(document, content) -> None`` index-on-write hook. A missing collection is a no-op and a dimension
    mismatch propagates; anything else is logged and swallowed.
    """

    async def _indexer(*, document: Document, content: str) -> None:
        collection = await storage_provider.get_storage(Collection).get(
            document.collection_id
        )
        if collection is None:
            return
        try:
            await index_document(
                document=document,
                collection=collection,
                provider_registry=provider_registry,
                semantic_search_registry=semantic_search_registry,
                content_store=storage_provider.get_content_store(),
                storage_provider=storage_provider,
            )
        except DimensionMismatchError:
            raise
        except Exception:  # noqa: BLE001 - best-effort indexing
            logger.exception(
                "document %s: indexing failed; row persisted but not searchable",
                document.id,
            )

    return _indexer


def make_document_unindexer(*, storage_provider, semantic_search_registry):
    """Best-effort per-document vector cleanup for deletes."""

    async def _unindexer(*, document_id: str, collection_id: str) -> None:
        collection = await storage_provider.get_storage(Collection).get(
            collection_id
        )
        if collection is None:
            return
        try:
            await remove_document_index(
                document_id=document_id, collection=collection,
                semantic_search_registry=semantic_search_registry,
            )
        except Exception:  # noqa: BLE001 - best-effort cleanup
            logger.exception(
                "document %s: unindexing failed; chunks may linger", document_id,
            )

    return _unindexer


def make_document_path_rewriter(*, storage_provider, semantic_search_registry):
    """Best-effort chunk path-metadata rewrite after a move."""

    async def _rewriter(
        *, document_id: str, collection_id: str, new_path: str
    ) -> None:
        collection = await storage_provider.get_storage(Collection).get(
            collection_id
        )
        if collection is None:
            return
        try:
            await rewrite_document_path_meta(
                document_id=document_id, collection=collection,
                semantic_search_registry=semantic_search_registry,
                new_path=new_path,
            )
        except Exception:  # noqa: BLE001 - best-effort rewrite
            logger.exception(
                "document %s: path-meta rewrite failed; stale paths may "
                "linger in the index", document_id,
            )

    return _rewriter




async def rewrite_document_path_meta(
    *,
    document_id: str,
    collection: Collection,
    semantic_search_registry,
    new_path: str,
) -> None:
    """Rewrite each stored chunk's meta path after a move. Metadata only: vectors are reused verbatim, so no embedder
    runs.
    """
    if collection.search is None:
        return
    store = await semantic_search_registry.get_store(
        collection.search.vector_store_provider_id
    )
    try:
        records = await store.get(collection.id, document_id)
        for record in records:
            await store.put(record.model_copy(
                update={"meta": {**record.meta, "path": new_path}}
            ))
    except PrimerError:
        pass


__all__ = [
    "index_document",
    "index_documents",
    "make_document_indexer",
    "make_document_path_rewriter",
    "make_document_unindexer",
    "probe_dimensions",
    "remove_document_index",
    "rewrite_document_path_meta",
]
