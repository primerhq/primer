"""Per-collection semantic-search lifecycle: enable/backfill/disable/status."""
from __future__ import annotations

import asyncio
import logging
from typing import Literal

from pydantic import BaseModel

from primer.access.person import Person
from primer.common.entity_checks import EntityCheckError
from primer.knowledge.indexing import forget_dimensions, index_documents
from primer.knowledge.indexing_jobs import IndexingJobs
from primer.knowledge.row_writes import write_collection_fields
from primer.knowledge.search_use import search_providers, unusable_search_provider
from primer.model.collection import Collection, CollectionSearchConfig, Document
from primer.model.except_ import ConflictError, NotFoundError, PrimerError, ProviderError
from primer.model.provider import (
    CrossEncoderProvider, EmbeddingProvider, SemanticSearchProvider,
)
from primer.model.storage import OffsetPage
from primer.secret.invalidation import drop_builds
from primer.secret.references import referrer_to_record, secret_not_usable_error
from primer.storage.q import Q

logger = logging.getLogger(__name__)

_BACKFILL_RUNNING_CONFLICT = (
    "a search backfill is already running for this collection; "
    "disable search first to stop it, then enable with the new config"
)

# The two interruption messages a stranded row may carry: a cancel of the backfill (this build's
# :func:`_backfill`) and a boot reset an earlier build wrote. The boot resume matches them through these constants
# instead of retyping them.
INTERRUPTED_MESSAGE = "indexing was interrupted; re-enable search to resume"
RESTART_INTERRUPTED_MESSAGE = (
    "indexing was interrupted by a restart; re-enable search to resume"
)


class SearchStatus(BaseModel):
    state: Literal["ready", "indexing", "error", "disabled"]
    error: str | None = None
    documents_total: int = 0
    documents_indexed: int = 0


async def validate_search_config(
    storage_provider, cfg: CollectionSearchConfig, person: Person | None = None
) -> None:
    """Every provider the config names must be registered, and (with a ``person``) usable by them: a provider they hold
    no use grant on is answered exactly like an unregistered one.
    """
    unusable = await unusable_search_provider(storage_provider, person, cfg) if person is not None else None
    emb = await storage_provider.get_storage(EmbeddingProvider).get(
        cfg.embedder.provider_id
    )
    if emb is None or unusable == (EmbeddingProvider, cfg.embedder.provider_id):
        raise ConflictError(
            f"embedding provider {cfg.embedder.provider_id!r} is not "
            "registered; register it under /v1/embedding_providers (extras "
            "may be required, see GET /v1/capabilities) and retry"
        )
    ssp = await storage_provider.get_storage(SemanticSearchProvider).get(
        cfg.vector_store_provider_id
    )
    if ssp is None or unusable == (SemanticSearchProvider, cfg.vector_store_provider_id):
        raise ConflictError(
            f"semantic search provider {cfg.vector_store_provider_id!r} is "
            "not registered; register it under /v1/ssp and retry"
        )
    if cfg.cross_encoder is not None:
        ce = await storage_provider.get_storage(CrossEncoderProvider).get(
            cfg.cross_encoder.provider_id
        )
        if ce is None or unusable == (CrossEncoderProvider, cfg.cross_encoder.provider_id):
            raise ConflictError(
                f"cross-encoder provider {cfg.cross_encoder.provider_id!r} "
                "is not registered; register it under "
                "/v1/cross_encoder_providers and retry"
            )


async def _collection_documents(
    storage_provider, collection_id: str
) -> list[Document]:
    docs = storage_provider.get_storage(Document)
    predicate = Q(Document).where("collection_id", collection_id).build()
    out: list[Document] = []
    offset, page = 0, 200
    while True:
        resp = await docs.find(predicate, OffsetPage(offset=offset, length=page, want_total=False))
        out.extend(resp.items)
        if len(resp.items) < page:
            return out
        offset += page


async def _write_search(storage_provider, collection: Collection,
                        cfg: CollectionSearchConfig | None) -> Collection:
    # The search block only: a whole-row write of the row as read would undo a sharing change made meanwhile (P3 Decision 8).
    return await write_collection_fields(storage_provider.get_storage(Collection), collection, {"search": cfg})


#: The kind ``drop_builds`` knows each search provider model by.
_PROVIDER_KINDS = {
    EmbeddingProvider: "embedding_providers",
    SemanticSearchProvider: "semantic_search_providers",
    CrossEncoderProvider: "cross_encoder_providers",
}


async def _record_search_referrers(storage_provider, provider_registry, ssr,
                                   cfg: CollectionSearchConfig, person: Person | None) -> None:
    """Record an admin who switches search on where a named provider's recorded person cannot use its secrets: the
    backfill runs later, as that person. A secret the admin may not use refuses before anything is written.
    """
    if person is None or not person.is_admin:
        return
    secret_provider = getattr(provider_registry, "secret_provider", None)
    changes = []
    for model, provider_id in search_providers(cfg):
        row = await storage_provider.get_storage(model).get(provider_id)
        try:
            referrer = await referrer_to_record(row, person, storage_provider, secret_provider)
        except EntityCheckError as exc:
            raise secret_not_usable_error(exc) from exc
        if referrer is not None:
            changes.append((model, row, referrer))
    for model, row, referrer in changes:
        # Only that field, and only while it still says what was read: a save meanwhile records its own person.
        await storage_provider.get_storage(model).patch_if(
            row.id, {"secret_referrer": referrer}, where={"secret_referrer": [row.secret_referrer]},
        )
    await drop_builds(
        {_PROVIDER_KINDS[model]: [row.id] for model, row, _ in changes},
        provider_registry=provider_registry, semantic_search_registry=ssr,
    )


async def enable_search(storage_provider, provider_registry, ssr, *,
                        collection_id: str,
                        cfg: CollectionSearchConfig,
                        person: Person | None = None,
                        indexing_jobs: IndexingJobs | None = None) -> Collection:
    """Validate, write ``state: "indexing"`` synchronously, and start the backfill. With an ``indexing_jobs`` the
    backfill runs there and this returns at once; without one it runs inline.
    """
    colls = storage_provider.get_storage(Collection)
    collection = await colls.get(collection_id)
    if collection is None:
        raise NotFoundError(f"Collection {collection_id!r} does not exist")
    await validate_search_config(storage_provider, cfg, person)
    if indexing_jobs is None:
        await _record_search_referrers(storage_provider, provider_registry, ssr, cfg, person)
        await _drop_replaced_namespace(ssr, collection, cfg)
        collection = await _write_search(
            storage_provider, collection,
            cfg.model_copy(update={"state": "indexing", "error": None}),
        )
        return await _backfill(storage_provider, provider_registry, ssr, collection, cfg)
    # Held from the running check through start: a second enable (a
    # double-click) sees the first run before it drops a namespace or
    # rewrites the row, so nothing destructive runs on the losing path.
    async with indexing_jobs.lock(collection_id):
        # Re-read inside the lock: the row read above may predate the run this call overlaps with, and comparing that
        # stale config answers the wrong way (a same-config double-click a 409, a real conflict a 200).
        fresh = await colls.get(collection_id)
        if fresh is None:
            raise NotFoundError(f"Collection {collection_id!r} does not exist")
        if indexing_jobs.running(collection_id):
            if not _same_search_config(fresh.search, cfg):
                raise ConflictError(_BACKFILL_RUNNING_CONFLICT)
            return fresh
        await _record_search_referrers(storage_provider, provider_registry, ssr, cfg, person)
        await _drop_replaced_namespace(ssr, fresh, cfg)
        fresh = await _write_search(
            storage_provider, fresh,
            cfg.model_copy(update={"state": "indexing", "error": None}),
        )
        if not indexing_jobs.start(
            collection_id,
            lambda: _backfill(storage_provider, provider_registry, ssr, fresh, cfg, indexing_jobs),
        ):
            # Lost the race to a task started between the check and the
            # start (only reachable without the lock); answer the run that
            # won instead of starting a second one.
            current = await colls.get(collection_id)
            if current is not None and current.search is not None and not _same_search_config(current.search, cfg):
                raise ConflictError(_BACKFILL_RUNNING_CONFLICT)
            return current if current is not None else fresh
        return fresh


async def _backfill(storage_provider, provider_registry, ssr,
                    collection: Collection, cfg: CollectionSearchConfig,
                    indexing_jobs: IndexingJobs | None = None) -> Collection:
    """The embedding pass and the terminal ``ready`` or ``error`` write, batched across documents."""
    collection_id = collection.id
    try:
        content_store = storage_provider.get_content_store()
        await index_documents(
            documents=await _collection_documents(
                storage_provider, collection_id,
            ),
            collection=collection,
            provider_registry=provider_registry,
            semantic_search_registry=ssr,
            content_store=content_store,
            storage_provider=storage_provider,
        )
    except BaseException as exc:  # noqa: BLE001 - a cancel (a client disconnect, a shutdown, a disable) leaves the state as stuck as an error does
        interrupted = not isinstance(exc, Exception)
        if not interrupted:
            logger.exception("backfill failed for collection %s", collection_id)
        message = INTERRUPTED_MESSAGE if interrupted else str(exc)
        # Shielded: the write must land even though this task was cancelled, or the collection reads "indexing" for ever.
        write = asyncio.shield(_write_search(
            storage_provider, collection, cfg.model_copy(update={"state": "error", "error": message}),
        ))
        if interrupted:
            # The task is going down; whoever stops or restarts the app waits
            # for the registered write instead (IndexingJobs.cancel/aclose).
            if indexing_jobs is not None:
                indexing_jobs.note_terminal_write(collection_id, write)
            raise
        return await write
    return await _write_search(
        storage_provider, collection,
        cfg.model_copy(update={"state": "ready", "error": None}),
    )


def _same_search_config(previous: CollectionSearchConfig | None, cfg: CollectionSearchConfig) -> bool:
    """True when a re-enable keeps the same vector space (embedder provider, model, vector store), so the stored vectors
    stay valid and nothing is dropped.
    """
    return (
        previous is not None
        and previous.embedder.provider_id == cfg.embedder.provider_id
        and previous.embedder.model == cfg.embedder.model
        and previous.vector_store_provider_id == cfg.vector_store_provider_id
    )


async def _drop_replaced_namespace(ssr, collection: Collection, cfg: CollectionSearchConfig) -> None:
    """Re-enabling with another embedder or vector store makes the old vectors wrong: drop the OLD namespace before the
    backfill, best effort as :func:`disable_search` is. A first enable, or the same config, drops nothing.
    """
    previous = collection.search
    if previous is None:
        return
    if _same_search_config(previous, cfg):
        return
    forget_dimensions(collection.id)
    try:
        store = await ssr.get_store(previous.vector_store_provider_id)
        await store.drop_collection(collection.id)
    except PrimerError:
        pass        # provider gone or namespace absent: the backfill starts from nothing anyway
    except Exception:  # noqa: BLE001
        logger.exception("dropping the old vectors of %s failed", collection.id)


def _interrupted(search: CollectionSearchConfig) -> bool:
    """A stranded search state: still ``indexing`` (the previous process died mid-run), or ``error`` carrying one of the
    two interruption messages.
    """
    return search.state == "indexing" or (
        search.state == "error"
        and search.error in (INTERRUPTED_MESSAGE, RESTART_INTERRUPTED_MESSAGE)
    )


async def resume_interrupted_indexing(
    storage_provider, provider_registry, ssr, indexing_jobs: IndexingJobs,
) -> list[str]:
    """Boot: a collection whose search backfill was interrupted is resumed, not marked error. A resume that fails leaves
    the collection in ``error`` and boot carries on; a real failure (not an interruption) is NOT resumed at the next
    boot.
    """
    colls = storage_provider.get_storage(Collection)
    resumed: list[str] = []
    offset = 0
    while True:
        page = await colls.list(OffsetPage(offset=offset, length=200, want_total=False))
        for row in page.items:
            if row.search is None or not _interrupted(row.search):
                continue
            try:
                await enable_search(
                    storage_provider, provider_registry, ssr,
                    collection_id=row.id, cfg=row.search, indexing_jobs=indexing_jobs,
                )
            except Exception as exc:  # noqa: BLE001 - a cancel is a BaseException, so this cannot swallow the shutdown; boot must never fail on one collection
                # The config's provider no longer exists, the store is
                # unreachable or the write itself failed: leave the error
                # naming the cause and carry on with the next collection.
                await _write_search(
                    storage_provider, row,
                    row.search.model_copy(update={"state": "error", "error": str(exc)}),
                )
                logger.warning("search backfill of %s cannot resume: %s", row.id, exc)
                continue
            resumed.append(row.id)
            logger.info("resumed the interrupted search backfill of collection %s", row.id)
        if len(page.items) < 200:
            return resumed
        offset += 200


async def disable_search(storage_provider, ssr, *, collection_id: str,
                         indexing_jobs: IndexingJobs | None = None) -> Collection:
    colls = storage_provider.get_storage(Collection)
    collection = await colls.get(collection_id)
    if collection is None:
        raise NotFoundError(f"Collection {collection_id!r} does not exist")
    if indexing_jobs is None:
        return await _disable_row(storage_provider, ssr, collection)
    # The SAME per-collection lock as enable, held from the cancel through
    # the write below: an enable mid-flight (between its row write and its
    # start, or earlier) cannot start a backfill this cancel misses, so the
    # disable is always the last word.
    async with indexing_jobs.lock(collection_id):
        # Re-read inside the lock: an enable that just finished in it
        # replaced the row, and the drop below must use the row's CURRENT
        # vector store, not one read before the wait.
        collection = await colls.get(collection_id)
        if collection is None:
            raise NotFoundError(f"Collection {collection_id!r} does not exist")
        # Stop the backfill first and let its terminal write land, so the
        # disable below is the last word and the state ends disabled (not a
        # late error from the run being stopped).
        await indexing_jobs.cancel(collection_id)
        return await _disable_row(storage_provider, ssr, collection)


async def _disable_row(storage_provider, ssr, collection: Collection) -> Collection:
    """Drop the collection's vectors (best effort, as disable always works) and write the disabled state."""
    if collection.search is not None:
        try:
            store = await ssr.get_store(collection.search.vector_store_provider_id)
            await store.drop_collection(collection.id)
        except PrimerError:
            pass  # provider gone or namespace absent: disable always works
        except Exception:  # noqa: BLE001
            logger.exception("dropping vectors for %s failed", collection.id)
    return await _write_search(storage_provider, collection, None)


async def _drop_vector_namespace(ssr, collection: Collection) -> None:
    """Drop the collection's vector namespace, FAILING CLOSED: a namespace left behind is found by the next collection
    created under the same id. Only "there is nothing to drop" is tolerated.
    """
    if collection.search is None:
        return
    if ssr is None:
        logger.warning(
            "collection %s has search configured but this process has no semantic-search registry; its vectors are not dropped",
            collection.id,
        )
        return
    try:
        store = await ssr.get_store(collection.search.vector_store_provider_id)
        await store.drop_collection(collection.id)
    except NotFoundError:
        return
    except Exception as exc:  # noqa: BLE001 - any other failure must stop the delete, not be swallowed
        raise ProviderError(
            f"could not drop the vectors of collection {collection.id!r} from vector store provider "
            f"{collection.search.vector_store_provider_id!r} ({type(exc).__name__}: {exc}); nothing was deleted. "
            f"Retry once the store is reachable, or disable the collection's search first "
            f"(DELETE /v1/collections/{collection.id}/search always works) and delete it again.",
            cause=exc,
        ) from exc


# One transaction per batch: a collection of any size is removed without one unbounded transaction, and a failure
# part-way leaves a smaller collection that deleting again finishes. Matches the 200-row page the rest of this module
# reads.
_PURGE_BATCH = 200

# How many times the purge empties the collection, drops the namespace and looks again before it gives up on a writer
# that keeps adding documents. Three is generous for a burst and still bounded.
_PURGE_ROUNDS = 3


async def _delete_documents(storage_provider, collection_id: str) -> int:
    """Remove the collection's documents and their content rows, batch by batch; returns how many documents were
    removed.
    """
    docs = storage_provider.get_storage(Document)
    content = storage_provider.get_content_store()
    predicate = Q(Document).where("collection_id", collection_id).build()
    removed = 0
    previous_first: str | None = None
    while True:
        # Always the first page: the rows of the previous batch are gone, so offset 0 is the next batch.
        page = await docs.find(predicate, OffsetPage(offset=0, length=_PURGE_BATCH))
        if not page.items:
            return removed
        if page.items[0].id == previous_first:
            # The batch we just deleted is back: a delete that removes nothing would otherwise loop here for ever. Not a ProviderError:
            # that reads as a 502 blaming the vector store, and this is our own storage.
            raise PrimerError(
                f"deleting the documents of collection {collection_id!r} made no progress (document {previous_first!r} is still "
                "there after its batch was deleted); the collection was not deleted"
            )
        previous_first = page.items[0].id
        async with storage_provider.transaction() as conn:
            for document in page.items:
                try:
                    await docs.delete(document.id, conn=conn)
                except NotFoundError:
                    pass  # someone else deleted it between our read and this delete: it is gone, which is what we want
                await content.delete(document.id, conn=conn)
        removed += len(page.items)


async def _has_documents(storage_provider, collection_id: str) -> bool:
    page = await storage_provider.get_storage(Document).find(
        Q(Document).where("collection_id", collection_id).build(), OffsetPage(offset=0, length=1),
    )
    return bool(page.items)


async def purge_collection(storage_provider, ssr, *, collection: Collection,
                           indexing_jobs: IndexingJobs | None = None) -> int:
    """Remove everything a collection owns except its own row; returns how many documents were removed. Called BEFORE
    the collection row is deleted, so a failure part-way leaves a collection the caller can delete again. A writer in
    flight can recreate the namespace, so it is dropped AGAIN after the documents, for up to ``_PURGE_ROUNDS`` rounds; a
    writer that outlasts them gets a ConflictError.
    """
    if indexing_jobs is None:
        return await _purge_collection(storage_provider, ssr, collection)
    async with indexing_jobs.lock(collection.id):
        await indexing_jobs.cancel(collection.id)
        return await _purge_collection(storage_provider, ssr, collection)


async def _purge_collection(storage_provider, ssr, collection: Collection) -> int:
    """The purge body, so :func:`purge_collection` can hold the per-collection lock around the cancel and the drop."""
    await _drop_vector_namespace(ssr, collection)
    removed = 0
    for _ in range(_PURGE_ROUNDS):
        removed += await _delete_documents(storage_provider, collection.id)
        await _drop_vector_namespace(ssr, collection)
        if not await _has_documents(storage_provider, collection.id):
            await storage_provider.get_content_store().delete_collection(collection.id)
            return removed
    raise ConflictError(
        f"documents keep being added to collection {collection.id!r} while it is deleted; stop whatever is writing to it and delete it again "
        "(the documents already removed stay removed, and its vector index is empty until then)"
    )


async def search_status(storage_provider, ssr, *, collection_id: str) -> SearchStatus:
    colls = storage_provider.get_storage(Collection)
    collection = await colls.get(collection_id)
    if collection is None:
        raise NotFoundError(f"Collection {collection_id!r} does not exist")
    docs = await _collection_documents(storage_provider, collection_id)
    if collection.search is None:
        return SearchStatus(state="disabled", documents_total=len(docs))
    indexed = 0
    try:
        store = await ssr.get_store(collection.search.vector_store_provider_id)
        # Cheap distinct-document count: search_by_meta({}) would pull
        # the whole namespace (texts + vectors) just to render N/M docs.
        indexed = await store.count_documents(collection_id)
    except Exception:  # noqa: BLE001 - status is best-effort
        indexed = 0
    return SearchStatus(
        state=collection.search.state, error=collection.search.error,
        documents_total=len(docs), documents_indexed=indexed,
    )


__all__ = [
    "SearchStatus", "disable_search", "enable_search", "purge_collection",
    "search_status", "validate_search_config",
]
