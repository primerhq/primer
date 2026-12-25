"""Path-addressed document service.

A document is two rows that must stay in lockstep: the Document *entity* row (JSONB metadata) and the *content* row (the
body, keyed by the stable document id, with a ``UNIQUE(collection_id, path)`` constraint). The content store is
authoritative for path<->id resolution and path uniqueness. Every mutation writes BOTH rows inside one transaction so a
failure in either write leaves no committed orphan.
"""

from __future__ import annotations

from typing import Any, Protocol
from collections.abc import Awaitable, Callable

from pydantic import BaseModel

from primer.int.document_content import ContentListEntry, DocumentContentStore
from primer.int.storage import Storage
from primer.knowledge.row_writes import bump_pending_changes
from primer.model.collection import Collection, Document, _utcnow
from primer.model.except_ import BadRequestError, ConflictError, NotFoundError
from primer.model.storage import OffsetPage
from primer.storage.q import Q


# Optional best-effort search-indexing hook. Called with the freshly
# persisted document + its body after a successful upsert.
Indexer = Callable[..., Awaitable[None]]
# Best-effort per-document vector cleanup, called with ``document_id=``, ``collection_id=`` after a delete commits.
Unindexer = Callable[..., Awaitable[None]]
# Best-effort chunk path-metadata rewrite, called with ``document_id=``, ``collection_id=``, ``new_path=`` after a move commits.
PathRewriter = Callable[..., Awaitable[None]]


MAX_LIST_LIMIT = 1000
"""Most entries one document listing answers in a page: the default page and the ceiling. An unbounded listing decompressed every body of the collection (review 3.8); a page is bounded, and the truncation signal below says when more rows exist."""


class _TransactionalProvider(Protocol):
    """The slice of ``StorageProvider`` the service relies on: ``transaction()`` as an async context manager yielding a
    backend connection to thread through the entity + content writes.
    """

    def get_storage(self, model_class: type[Document]) -> Storage[Document]: ...

    def get_content_store(self) -> DocumentContentStore: ...

    def transaction(self) -> Any: ...


class ReadResult(BaseModel):
    """A document body together with its entity metadata."""

    document: Document
    content: str


class ListResult(BaseModel):
    """A page of content-store entries.

    ``truncated`` is exact, not a full-page guess: the store is asked for
    one row past the page, so ``truncated`` means more entries exist below
    it. Pass the last entry's ``path`` as ``after_path`` for the next page.
    """

    entries: list[ContentListEntry]
    truncated: bool


def _leaf(path: str) -> str:
    """Return the final path segment (the filename), used as the default name."""
    return path.rsplit("/", 1)[-1]


def _new_document_id() -> str:
    """Mint a fresh ``document-<hex>`` id, reusing the :class:`~primer.model.common.Identifiable` autogeneration at its
    single chokepoint.
    """
    # Minimal placeholder fields; only the generated id is consumed.
    return Document(
        collection_id="_", slug="x", path="x"
    ).id  # type: ignore[return-value]


class DocumentService:
    """Path-addressed create/read/list/delete/move over entity + content rows, written in ONE transaction so the two
    never diverge.
    """

    def __init__(
        self,
        storage_provider: _TransactionalProvider,
        *,
        indexer: Indexer | None = None,
        unindexer: Unindexer | None = None,
        path_rewriter: PathRewriter | None = None,
    ) -> None:
        self._sp = storage_provider
        self._docs: Storage[Document] = storage_provider.get_storage(Document)
        self._content: DocumentContentStore = storage_provider.get_content_store()
        # Optional async callable(document=..., content=...) invoked after a
        # successful write to (re)index the body for search. ``None`` disables
        # indexing (the unit-test / search-off configuration).
        self._indexer = indexer
        # The matching hooks for a delete and a move (``None`` disables them, as for the indexer).
        self._unindexer = unindexer
        self._path_rewriter = path_rewriter

    async def _emit_document_event(
        self, event_type: str, *, collection_id: str, path: str,
        document_id: str,
    ) -> None:
        """Action event beside the CRUD event, carrying the collection addressing the raw
        document.created/updated/deleted lacks. Post-commit and swallow-on-failure.
        """
        from primer.events.recorder import recorder_for

        await recorder_for(self._sp).emit(
            event_type,
            entity_kind="document",
            entity_id=document_id,
            payload={"collection_id": collection_id, "path": path},
        )

    async def upsert(
        self,
        *,
        collection_id: str,
        path: str,
        content: str,
        title: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> Document:
        """Create or replace the document at ``(collection_id, path)``; returns the stored :class:`Document`.

        ``resolve_id`` runs INSIDE the transaction. If two upserts for the same path still race, the second's content
        ``upsert`` hits ``UNIQUE(collection_id, path)`` and raises :class:`ConflictError`; we catch it, re-resolve the
        now-existing id, and retry once as an UPDATE so both callers converge.
        """
        try:
            doc = await self._upsert_once(
                collection_id=collection_id,
                path=path,
                content=content,
                title=title,
                meta=meta,
            )
        except ConflictError:
            # Lost the create race: another upsert took this path. Re-resolve
            # and retry as an update against the now-existing document id.
            doc = await self._upsert_once(
                collection_id=collection_id,
                path=path,
                content=content,
                title=title,
                meta=meta,
            )
        await self._emit_document_event(
            "collection.document_pushed",
            collection_id=collection_id, path=path, document_id=doc.id,
        )
        await bump_pending_changes(self._sp.get_storage(Collection), collection_id, +1)
        return doc

    async def _upsert_once(
        self,
        *,
        collection_id: str,
        path: str,
        content: str,
        title: str | None,
        meta: dict[str, Any] | None,
    ) -> Document:
        async with self._sp.transaction() as conn:
            existing_id = await self._content.resolve_id(
                collection_id, path, conn=conn
            )
            doc_id = existing_id or _new_document_id()
            stored = await self._docs.get(existing_id, conn=conn) if existing_id else None
            if stored is not None:
                # An update keeps every field the body does not set (parent, created_at ...): the row just read, with only the
                # title and meta the caller named, in the same transaction.
                doc = stored.model_copy(update={
                    "title": stored.title if title is None else title,
                    "meta": stored.meta if meta is None else meta,
                    "updated_at": _utcnow(),
                })
                await self._docs.update(doc, conn=conn)
            else:
                doc = Document(
                    id=doc_id,
                    collection_id=collection_id,
                    parent_id=await self._parent_id(collection_id, path, conn=conn),
                    slug=path.rsplit("/", 1)[-1],
                    path=path,
                    title=title,
                    meta=meta or {},
                )
                await self._docs.create(doc, conn=conn)
            await self._content.upsert(
                document_id=doc_id,
                collection_id=collection_id,
                path=path,
                content=content,
                conn=conn,
            )
        if self._indexer is not None:
            await self._indexer(document=doc, content=content)
        return doc

    async def write_body_at(
        self, *, document_id: str, path: str, content: str, meta_set: dict[str, Any] | None = None,
    ) -> Document | None:
        """Replace the body of document ``document_id``, only while it is still at ``path``; never creates a document.
        Returns the stored document, or ``None`` when the guard failed.
        """
        async with self._sp.transaction() as conn:
            doc = await self._docs.patch_if(
                document_id, {"updated_at": _utcnow().isoformat()}, where={"path": [path]},
                set_paths={("meta", k): v for k, v in (meta_set or {}).items()}, conn=conn,
            )
            if doc is None:
                return None
            await self._content.upsert(document_id=document_id, collection_id=doc.collection_id, path=doc.path, content=content, conn=conn)
        if self._indexer is not None:
            await self._indexer(document=doc, content=content)
        return doc

    async def _parent_id(self, collection_id: str, path: str, *, conn: Any = None) -> str | None:
        """The id of the document at ``path``'s parent path; ``None`` for a root path or a parent that holds no
        document.
        """
        if "/" not in path:
            return None
        return await self._content.resolve_id(collection_id, path.rsplit("/", 1)[0], conn=conn)

    async def read(self, *, collection_id: str, path: str) -> ReadResult:
        """Return the body + entity for ``(collection_id, path)``. The content store is the ONLY body location. Raises
        :class:`NotFoundError` when no content row exists at that path, or when its entity row is missing.
        """
        row = await self._content.get_by_path(collection_id, path)
        if row is None:
            raise NotFoundError(
                f"no document at path {path!r} in collection {collection_id!r}"
            )
        doc = await self._docs.get(row.document_id)
        if doc is None:
            # Content row without an entity row: a torn write the atomic
            # path is designed to prevent. Surface as not-found rather
            # than returning a half-populated result.
            raise NotFoundError(
                f"document entity {row.document_id!r} missing for path {path!r}"
            )
        return ReadResult(document=doc, content=row.content)

    async def list(
        self,
        *,
        collection_id: str,
        prefix: str | None = None,
        limit: int | None = None,
        after_path: str | None = None,
    ) -> ListResult:
        """List entries under an optional path prefix WITHOUT loading bodies, in path order, paged by keyset on
        ``after_path``; :attr:`ListResult.truncated` says whether more entries remain below the page.
        """
        if limit is None:
            limit = MAX_LIST_LIMIT
        if not 1 <= limit <= MAX_LIST_LIMIT:
            raise BadRequestError(
                f"limit must be between 1 and {MAX_LIST_LIMIT}"
            )
        entries = await self._content.list(
            collection_id,
            prefix=prefix,
            limit=limit + 1,
            after_path=after_path,
        )
        truncated = len(entries) > limit
        return ListResult(entries=entries[:limit], truncated=truncated)

    async def delete(self, *, collection_id: str, path: str) -> None:
        """Delete the entity + body at ``(collection_id, path)`` atomically. Raises :class:`NotFoundError` when no
        document lives at that path.
        """
        doc_id = await self._content.resolve_id(collection_id, path)
        if doc_id is None:
            raise NotFoundError(
                f"no document at path {path!r} in collection {collection_id!r}"
            )
        async with self._sp.transaction() as conn:
            await self._docs.delete(doc_id, conn=conn)
            await self._content.delete(doc_id, conn=conn)
        await self._emit_document_event(
            "collection.document_deleted",
            collection_id=collection_id, path=path, document_id=doc_id,
        )
        # The rows are gone; now the document's chunks, so it stops being returned by collection search. Best-effort: the hook logs and
        # swallows its own failure.
        if self._unindexer is not None:
            await self._unindexer(document_id=doc_id, collection_id=collection_id)
        await bump_pending_changes(self._sp.get_storage(Collection), collection_id, -1)

    async def move(self, *, collection_id: str, src: str, dst: str) -> None:
        """Move the document from ``src`` to ``dst`` within a collection, carrying its subtree, in one transaction.
        Raises :class:`NotFoundError` when ``src`` does not exist and :class:`ConflictError` when ``dst`` is taken, both
        before anything changes.
        """
        from primer.knowledge.tree import DocumentTreeService

        if await self._content.resolve_id(collection_id, src) is None:
            raise NotFoundError(
                f"no document at path {src!r} in collection {collection_id!r}"
            )
        parent_path, _, leaf = dst.rpartition("/")
        await DocumentTreeService(self._sp, path_rewriter=self._path_rewriter).move(  # type: ignore[arg-type]
            collection_id=collection_id, path=src, new_parent=parent_path, new_slug=leaf, strict_slugs=False, allow_missing_parent=True,
        )


__all__ = ["DocumentService", "ReadResult"]
