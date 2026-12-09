"""Phase-3 knowledge entity routers: Collection + Document.

* Collection — CRUD + Find. ``GET /v1/collections/{id}/documents``
  lists documents belonging to the collection (server-side filter on
  ``collection_id``). ``POST /v1/collections/{id}/search`` runs
  semantic search across the collection's indexed documents using the
  collection's own embedder + the SSP-registry-resolved vector store.
* Document - CRUD + Find. Live ``ingest`` (multipart upload
  chunking) is deferred to a follow-up sub-project; the system
  toolset's ``put_document`` provides an in-process upsert path.

NOTE: ``POST /v1/collections/search`` (no id, in
:mod:`primer.api.routers.internal_collections`) is a different
operation — it searches the *collection metadata* internal index for
the "find collection by description" use case. The per-collection
``/{id}/search`` route here searches the *document contents*.
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

import logging
import tempfile
from typing import Any, Literal

from fastapi import (
    Body,
    Depends,
    File,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field

from primer.model.storage import MAX_OFFSET
from primer.access.person import person_from_request
from primer.access.policy import readable_parent_filter, require
from primer.api.deps import (
    get_collection_storage,
    get_document_service,
    get_document_tree_service,
    get_document_storage,
    get_provider_registry,
    get_semantic_search_registry,
)
from primer.api.route_tools import CrudToolDeclaration
from primer.api.errors import common_responses
from primer.api.registries import ProviderRegistry, SemanticSearchRegistry
from primer.api.routers._cdc_hooks import register_cdc_kind
from primer.api.routers._crud import make_crud_router
from primer.api.routers.access import make_access_router
from primer.int.vector_store import VectorCollectionNotRegisteredError
from primer.model.access import AccessLevel
from primer.model.chat import TextPart
from primer.model.embedding import ExtendedEmbeddingConfig
from primer.model.storage import Predicate
from primer.model.collection import (
    ChunkingConfig,
    Collection,
    CollectionEmbedder,
    CollectionSearchConfig,
    Document,
)
from primer.model.search import CollectionCrossEncoder
from primer.model.except_ import (
    BadRequestError,
    ConfigError,
    ConflictError,
    DimensionMismatchError,
    NotFoundError,
)
from primer.common.entity_checks import EntityCheckError
from primer.common.line_window import ranged_read
from primer.common.user_regex import UserRegexError, UserRegexTimeout
from primer.knowledge.checks import (
    GIT_COLLECTION_READ_ONLY,
    arm_collection_next_fire,
    check_collection_id,
    check_collection_next_fire,
    check_collection_search_unchanged,
    check_collection_search_use,
    check_collection_system_flag,
    check_wiki_layout_reserved,
    git_read_only_message,
    is_git_read_only,
    strip_source_state,
)
from primer.knowledge.git_source import (
    GitCollectionSyncer,
    default_cache_root,
    get_sync_lock,
)
from primer.model.payload_too_large import PayloadTooLargeError
from primer.knowledge.grep import grep_collection
from primer.knowledge import importer
from primer.knowledge.importer import import_zip
from primer.knowledge.tree import (
    BODY_CAP_MESSAGE,
    DOCUMENT_BODY_CAP,
    DocumentTreeService,
    check_body_size,
)
from primer.knowledge.lifecycle import (
    disable_search,
    enable_search,
    purge_collection,
    search_status,
)
from primer.search.run import run_collection_search


logger = logging.getLogger(__name__)


# Register Document in the CDC kinds registry so the kind stays resolvable
# via known_cdc_kinds(). Document has no internal-collections vector index,
# so no CDC event hooks are wired here.
register_cdc_kind("document", Document)


class _DocumentUpsertBody(BaseModel):
    """Body for ``PUT /v1/collections/{id}/documents?path=<p>``."""

    content: str = Field(..., description="The document body to store + index.")
    title: str | None = Field(
        default=None,
        description="Optional display title; defaults to the path leaf when unset.",
    )
    meta: dict[str, Any] | None = Field(
        default=None,
        description="Free-form metadata bag stored on the Document entity.",
    )


class _DocumentMoveBody(BaseModel):
    """Body for ``POST /v1/collections/{id}/documents/move``.

    Uses ``from`` / ``to`` on the wire (matching a filesystem move); ``from``
    is a reserved Python keyword so it is aliased to the ``src`` field.
    """

    model_config = {"populate_by_name": True}

    src: str = Field(..., alias="from", description="Source path to move.")
    dst: str = Field(..., alias="to", description="Destination path.")


class _CollectionSearchBody(BaseModel):
    """Body for ``POST /v1/collections/{id}/search``."""

    query: str = Field(
        ..., min_length=1, description="Free-text query string.",
    )
    top_k: int = Field(
        default=10, ge=1, le=100,
        description="Maximum number of hits to return.",
    )


# ---- Collection router -----------------------------------------------------


def _system_flag_refusal(exc: EntityCheckError) -> HTTPException:
    """The 403 for a client write to ``system``: the plain message as the problem's detail and the stable code in its extensions."""
    return HTTPException(status_code=403, detail={"error": exc.code, "message": exc.message})


def _build_git_syncer(request: Request) -> GitCollectionSyncer:
    """The git sync/push engine for this request's app state (the index hooks re-index changed
    documents when search is on; the secret provider resolves ``source.secret_id``)."""
    from primer.knowledge.indexing import (
        make_document_indexer,
        make_document_path_rewriter,
        make_document_unindexer,
    )

    sp = request.app.state.storage_provider
    ssr = getattr(request.app.state, "semantic_search_registry", None)
    tree = DocumentTreeService(
        sp,
        indexer=make_document_indexer(
            storage_provider=sp,
            provider_registry=getattr(request.app.state, "provider_registry", None),
            semantic_search_registry=ssr,
        ),
        unindexer=make_document_unindexer(storage_provider=sp, semantic_search_registry=ssr),
        path_rewriter=make_document_path_rewriter(storage_provider=sp, semantic_search_registry=ssr),
    )
    return GitCollectionSyncer(
        sp, tree,
        cache_root=default_cache_root(),
        secret_provider=getattr(request.app.state, "secret_provider", None),
        system_collection_rebuilder=getattr(request.app.state, "wiki_rebuilder", None),
    )


async def _collection_on_create(entity_id: str, request: Request) -> Collection | None:
    """A create with a git source runs the first sync inline (ruling 1): the collection is created
    either way (201); a failing first sync leaves the row with ``status=error`` and the message (the
    sync engine records it) and never a 5xx. Returns the refreshed row so the response carries the
    post-sync state; None for a collection without a source (the created row stands).
    """
    colls = request.app.state.storage_provider.get_storage(Collection)
    coll = await colls.get(entity_id)
    if coll is None or coll.source is None:
        return None
    lock = get_sync_lock(entity_id)
    if lock.locked():
        # A sync of this collection is already running; the response carries the in-flight state.
        return await colls.get(entity_id)
    try:
        async with lock:
            await _build_git_syncer(request).sync(entity_id)
    except Exception:  # noqa: BLE001 - a failing first sync still creates the collection (201), never a 5xx
        logger.exception("first git sync of collection %s failed; the row keeps status=error", entity_id)
    return await colls.get(entity_id)


async def _collection_on_pre_create(entity: Collection, request: Request) -> None:
    """Validate the collection id (422 ``collection_id_invalid`` / ``collection_id_reserved`` at ``body.id``), refuse a create that sets
    the ``system`` flag (403) or gives a non-system collection the wiki layout (422 ``wiki_layout_reserved`` at ``body.source.layout``), and one whose
    ``search`` names a provider the saver may not use (409, the not-registered answer of the enable route)."""
    try:
        check_collection_id(entity)
        check_collection_system_flag(entity)
        check_wiki_layout_reserved(entity)
        check_collection_next_fire(entity)
        await check_collection_search_use(entity, storage_provider=request.app.state.storage_provider, person=person_from_request(request))
    except EntityCheckError as exc:
        if exc.kind == "validation":
            raise RequestValidationError(
                [{"type": exc.code, "loc": ("body", exc.field), "msg": exc.message}]
            ) from exc
        if exc.kind == "conflict":
            raise ConflictError(exc.message) from exc
        raise _system_flag_refusal(exc) from exc
    # After the client-set refusal above: the platform arms the schedule pointer from the source
    # (ruling 3) so the created row is ready for the COLLECTION_SYNC lease, and drops any
    # client-set source state (fix round 1, M1): the state is platform-managed.
    arm_collection_next_fire(entity)
    strip_source_state(entity)


async def _collection_on_pre_update(entity: Collection, existing: Collection, request: Request) -> None:
    """Refuse an update that changes the ``system`` flag (403) or gives a non-system collection the wiki layout (422 ``wiki_layout_reserved``
    at ``body.source.layout``), or the delete guard below is one PUT away from being bypassed, or that changes ``search`` (403; the owner's
    search routes do that)."""
    try:
        check_collection_system_flag(entity, existing)
        check_wiki_layout_reserved(entity)
        check_collection_search_unchanged(entity, existing)
    except EntityCheckError as exc:
        if exc.kind == "validation":
            raise RequestValidationError(
                [{"type": exc.code, "loc": ("body", exc.field), "msg": exc.message}]
            ) from exc
        raise _system_flag_refusal(exc) from exc
    # The platform re-arms the schedule pointer when the update sets or changes
    # source.refresh_minutes (ruling 3), and nulls it when the schedule or the
    # source goes away; an unchanged schedule keeps the armed pointer. The stored
    # source state is kept the same way (fix round 1, M1): a client-set copy is not written.
    arm_collection_next_fire(entity, existing)
    strip_source_state(entity, existing)

async def _collection_on_pre_delete(existing: Collection, request: Request) -> None:
    """Delete what the collection owns BEFORE its row goes (ticket 01a1131f "F"); refuse a system collection (403).

    Runs after the managed-by guard, so a refused delete has emptied nothing. The documents, their content rows and the vector namespace
    are removed first and the row last, so a failure part-way leaves a collection that deleting again finishes. An unreachable vector
    store refuses the delete (502); see :func:`primer.knowledge.lifecycle.purge_collection`. The registry is read off ``app.state`` and
    is only needed for a collection with search configured.
    """
    if existing.system:
        # Read-only through every path, as the document routes already say (``_require_collection``): it is regenerated from platform
        # state, and the cascade below would otherwise empty it.
        raise HTTPException(
            status_code=403,
            detail=(
                f"Collection {existing.id!r} is system-owned and read-only; "
                "it is regenerated from platform state."
            ),
        )
    await purge_collection(
        request.app.state.storage_provider,
        getattr(request.app.state, "semantic_search_registry", None),
        collection=existing,
        indexing_jobs=getattr(request.app.state, "indexing_jobs", None),
    )


# The access sub-resource (GET/PUT /collections/{id}/access) is mounted
# BEFORE the CRUD router (route-order rule in _crud.py).
collection_access_router = make_access_router(
    model_cls=Collection,
    plural="collections",
    storage_dep=get_collection_storage,
    tag="collections",
    tool_resource_id="collections_api",
)


collection_router = make_crud_router(
    model_cls=Collection,
    storage_dep=get_collection_storage,
    plural="collections",
    tool_declaration=CrudToolDeclaration(
        resource_id="collections_api",
        generated_operations=frozenset({"find"}),
        curated_tool_ids={
            "create": ("system__create_collection",),
            "get": ("system__get_collection",),
            "list": ("system__list_collections",),
            "update": ("system__update_collection",),
            "delete": ("system__delete_collection",),
        },
    ),
    tag="collections",
    cdc_kind="collection",
    owned=True,
    on_pre_create=_collection_on_pre_create,
    on_pre_update=_collection_on_pre_update,
    on_pre_delete=_collection_on_pre_delete,
    # A git-backed create runs the first sync inline (ruling 1) and returns the refreshed row so the
    # 201 body carries the sync state (idle + last_commit, or error + the message).
    on_create=_collection_on_create,
    # What the hooks can answer beyond the standard set: 403 (the system flag; a system collection's delete), 409 (a search provider the
    # saver may not use; a writer that keeps adding documents), 502 (a vector store that cannot be reached).
    extra_create_responses=common_responses(403, 409),
    extra_update_responses=common_responses(403),
    extra_delete_responses=common_responses(403, 409, 502),
)




class _DocCreateBody(BaseModel):
    parent: str = Field(default="", description="Parent path; '' = root.")
    slug: str = Field(..., min_length=1)
    title: str | None = None
    body: str = Field(...)


class _DocPatchBody(BaseModel):
    body: str | None = None
    title: str | None = None


class _DocMoveBody(BaseModel):
    path: str = Field(..., min_length=1)
    new_parent: str = Field(default="")
    new_slug: str | None = None


async def _require_collection(
    request: Request, collections, collection_id: str, level: AccessLevel,
    *, git_read_only_guard: bool = True,
) -> Collection:
    """Load the collection and enforce ``level`` on it (plan P3 Decision 6); return the row.

    Its documents inherit its access: ``read`` reads and searches them, ``full`` writes them, ``owner`` deletes the
    collection, shares it and turns search on or off. A missing row, or one the caller holds no level on, answers the
    same 404 (spec 9); too low a level answers 403 ``access_denied``. Any write to a ``system`` collection is refused
    (403), whoever asks.

    ``git_read_only_guard`` (default True) applies the spec 3.2 read-only refusal on the ``full`` document doors. The
    sync door passes False: sync is the sync engine applying the remote tree, not a user document write, and it is the
    only way a read-only git collection's documents change.
    """
    what = f"Collection {collection_id!r}"
    coll = await collections.get(collection_id)
    if coll is None:
        raise NotFoundError(f"{what} does not exist")
    person, access = person_from_request(request), coll.access
    require(person, access, level, what=what)
    if level is not AccessLevel.READ and coll.system:
        raise HTTPException(
            status_code=403,
            detail=(
                f"Collection {collection_id!r} is system-owned and "
                "read-only; it is regenerated from platform state."
            ),
        )
    if git_read_only_guard and level is AccessLevel.FULL and is_git_read_only(coll):
        # The git read-only refusal (spec 3.2), on the document doors only: every FULL door of this router is a document
        # write (the search toggles are OWNER, and collection management -- incl. editing the source settings, spec 3.1 --
        # never runs through here), so guarding FULL leaves reads and search management open.
        raise HTTPException(
            status_code=403,
            detail={"error": GIT_COLLECTION_READ_ONLY, "message": git_read_only_message()},
        )
    return coll


def _check_body_cap(body: str) -> None:
    if len(body.encode("utf-8")) > DOCUMENT_BODY_CAP:
        raise RequestValidationError(errors=[{
            "type": "value_error", "loc": ("body", "body"),
            "msg": BODY_CAP_MESSAGE, "input": "<omitted>",
        }])


def _doc_json(document) -> dict:
    return document.model_dump(mode="json")


@collection_router.get(
    "/collections/{collection_id}/docs",
    summary="Read one document by slug path, or list the tree under a parent",
    responses=common_responses(404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("collections__collection_tree", "collections__read_document"))
async def get_or_list_docs(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    path: str | None = Query(
        default=None,
        description="Read the single document at this slug path.",
    ),
    parent: str | None = Query(
        default=None,
        description="List the tree under this parent path ('' = root).",
    ),
    depth: int = Query(default=1, ge=1, le=10),
    collections=Depends(get_collection_storage),
    service=Depends(get_document_tree_service),
) -> dict:
    """Read a node (body + children) or walk the tree under a parent."""
    await _require_collection(request, collections, collection_id, AccessLevel.READ)
    if path is not None:
        res = await service.read(collection_id=collection_id, path=path)
        return {
            "document": _doc_json(res.document),
            "body": res.body,
            "children": [c.model_dump() for c in res.children],
        }
    nodes = await service.tree(
        collection_id=collection_id, parent=parent or "", depth=depth,
    )
    return {"nodes": [n.model_dump() for n in nodes]}


@collection_router.post(
    "/collections/{collection_id}/docs",
    status_code=201,
    summary="Create a document node under a parent",
    responses=common_responses(403, 404, 409, 422, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("collections__create_document",))
async def create_doc(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    body: _DocCreateBody = Body(...),
    collections=Depends(get_collection_storage),
    service=Depends(get_document_tree_service),
) -> dict:
    await _require_collection(request, collections, collection_id, AccessLevel.FULL)
    _check_body_cap(body.body)
    doc = await service.create(
        collection_id=collection_id, parent=body.parent, slug=body.slug,
        body=body.body, title=body.title,
    )
    return {"document": _doc_json(doc)}


@collection_router.patch(
    "/collections/{collection_id}/docs",
    summary="Update a document's body and/or title",
    responses=common_responses(403, 404, 422, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("collections__update_document",))
async def patch_doc(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    path: str = Query(..., description="Slug path of the document"),
    body: _DocPatchBody = Body(...),
    collections=Depends(get_collection_storage),
    service=Depends(get_document_tree_service),
) -> dict:
    await _require_collection(request, collections, collection_id, AccessLevel.FULL)
    if body.body is not None:
        _check_body_cap(body.body)
    doc = await service.update(
        collection_id=collection_id, path=path, body=body.body, title=body.title,
    )
    return {"document": _doc_json(doc)}


@collection_router.post(
    "/collections/{collection_id}/docs/move",
    summary="Move a document (and its subtree) to a new parent and/or slug",
    responses=common_responses(400, 403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("collections__move_document",))
async def move_doc(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    body: _DocMoveBody = Body(...),
    collections=Depends(get_collection_storage),
    service=Depends(get_document_tree_service),
) -> dict:
    await _require_collection(request, collections, collection_id, AccessLevel.FULL)
    doc = await service.move(
        collection_id=collection_id, path=body.path,
        new_parent=body.new_parent, new_slug=body.new_slug,
    )
    return {"document": _doc_json(doc)}


@collection_router.delete(
    "/collections/{collection_id}/docs",
    status_code=204,
    summary="Delete a document, optionally with its subtree",
    responses=common_responses(403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("collections__delete_document",))
async def delete_doc(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    path: str = Query(..., description="Slug path of the document"),
    recursive: bool = Query(default=False),
    collections=Depends(get_collection_storage),
    service=Depends(get_document_tree_service),
) -> None:
    await _require_collection(request, collections, collection_id, AccessLevel.FULL)
    await service.delete(
        collection_id=collection_id, path=path, recursive=recursive,
    )


@collection_router.get(
    "/collections/{collection_id}/grep",
    summary="Regex line search across the collection's document bodies",
    responses=common_responses(400, 404, 500),
)
@route_tool(scoped_id="collections_api__grep_docs")
async def grep_docs(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    q: str = Query(..., min_length=1, description="Regex pattern"),
    path_prefix: str | None = Query(default=None),
    max_results: int = Query(default=50, ge=1, le=500),
    collections=Depends(get_collection_storage),
) -> dict:
    await _require_collection(request, collections, collection_id, AccessLevel.READ)
    result = await grep_collection(
        request.app.state.storage_provider.get_content_store(),
        collection_id=collection_id, pattern=q,
        path_prefix=path_prefix, max_results=max_results,
    )
    return result.model_dump(mode="json")


@collection_router.get(
    "/collections/{collection_id}/documents",
    summary="Read one document by path, or list documents under a prefix",
    responses=common_responses(400, 404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__get_document_content", "system__list_documents"))
async def get_or_list_collection_documents(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    path: str | None = Query(
        default=None,
        description=(
            "When set, return the single document at this path (body + "
            "metadata), or 404. The ?path= query form avoids slash-in-path "
            "segment routing issues, matching the workspace files/read "
            "convention."
        ),
    ),
    prefix: str | None = Query(
        default=None,
        description=(
            "Optional path prefix to scope the listing. Ignored when "
            "``path`` is set."
        ),
    ),
    limit: int | None = Query(
        default=None,
        ge=1,
        description=(
            "Page size for the listing: at most this many entries, 1 to "
            "1000. Omit for the default page (1000). For the ?path= read "
            "it is the line window's max lines; omit for no cap."
        ),
    ),
    offset: int = Query(
        default=0,
        ge=0,
        description=(
            "For the ?path= read: the first line to return, 0-indexed "
            "(the workspace__read offset). Ignored for the listing."
        ),
    ),
    pattern: str | None = Query(
        default=None,
        description=(
            "For the ?path= read: only the window's lines that match this "
            "regular expression are returned. Ignored for the listing."
        ),
    ),
    after_path: str | None = Query(
        default=None,
        description=(
            "Page cursor for the listing: the ``next_after_path`` of the "
            "previous page (its last entry). Omit for the first page. "
            "Ignored when ``path`` is set."
        ),
    ),
    collections=Depends(get_collection_storage),
    service=Depends(get_document_service),
) -> dict:
    """Path-addressed read + list, reconciled onto one GET.

    * ``?path=<p>`` set -> return the single document at that path as
      ``{"document": {...}, "content": "..."}`` (404 if missing). With
      ``offset``/``limit``/``pattern`` the content is the line window (and
      only its matching lines, when a pattern is set) and the answer adds
      ``total_lines``, ``start_line``, ``end_line``, ``truncated`` and,
      with a pattern, ``matches``; with none set it is the whole body, as
      before.
    * no ``path`` -> list entries under the optional ``?prefix=`` as
      ``{"documents": [{path, document_id, size}, ...], "next_after_path":
      <cursor or null>}``, NO bodies, in path order. One page holds at most
      1000 entries (``limit`` outside 1..1000 is a 400); ``next_after_path``
      is the page's last path, null on the last page, and is passed back as
      ``?after_path=`` for the next page, so a caller never silently loses
      rows. The listing is sourced from the content store, which is
      authoritative for ``(collection_id, path)`` resolution.
    """
    await _require_collection(request, collections, collection_id, AccessLevel.READ)

    if path is not None:
        # DocumentService.read raises NotFoundError -> 404 via the handler.
        result = await service.read(collection_id=collection_id, path=path)
        try:
            ranged = ranged_read(
                result.content, offset=offset, limit=limit, pattern=pattern
            )
        except UserRegexError as exc:
            raise BadRequestError(f"pattern: {exc}") from None
        except UserRegexTimeout as exc:
            raise BadRequestError(str(exc)) from exc
        out: dict[str, Any] = {
            "document": result.document.model_dump(mode="json"),
            "content": ranged["text"],
        }
        out.update({key: value for key, value in ranged.items() if key != "text"})
        return out

    page = await service.list(
        collection_id=collection_id, prefix=prefix,
        limit=limit, after_path=after_path,
    )
    return {
        "documents": [e.model_dump(mode="json") for e in page.entries],
        "next_after_path": page.entries[-1].path if page.truncated else None,
    }


@collection_router.put(
    "/collections/{collection_id}/documents",
    summary="Create or replace a document at a path",
    responses=common_responses(403, 404, 413, 422, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__put_document",))
async def put_collection_document(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    path: str = Query(..., description="Path to create/replace within the collection"),
    body: _DocumentUpsertBody = Body(...),
    collections=Depends(get_collection_storage),
    service=Depends(get_document_service),
) -> dict:
    """Upsert the document at ``(collection_id, path)``.

    Writes the entity + body atomically, then (search on in P1) re-indexes
    the body via the service's indexer after the write commits. Returns the
    stored document metadata.
    """
    await _require_collection(request, collections, collection_id, AccessLevel.FULL)
    check_body_size(body.content)  # 413, the cap POST/PATCH /docs answer 422 for (KN-12, D5)

    doc = await service.upsert(
        collection_id=collection_id,
        path=path,
        content=body.content,
        title=body.title,
        meta=body.meta,
    )
    return {"document": doc.model_dump(mode="json")}


@collection_router.delete(
    "/collections/{collection_id}/documents",
    summary="Delete a document by path",
    status_code=204,
    responses=common_responses(403, 404, 500),
)
@route_tool(scoped_id="collections_api__delete_collection_document")
async def delete_collection_document(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    path: str = Query(..., description="Path to delete within the collection"),
    collections=Depends(get_collection_storage),
    service=Depends(get_document_service),
) -> None:
    """Delete the entity + body at ``(collection_id, path)`` atomically.

    Raises 404 (via NotFoundError) when no document lives at that path.
    """
    await _require_collection(request, collections, collection_id, AccessLevel.FULL)
    await service.delete(collection_id=collection_id, path=path)


@collection_router.post(
    "/collections/{collection_id}/documents/move",
    summary="Move a document from one path to another",
    status_code=204,
    responses=common_responses(403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__move_document",))
async def move_collection_document(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    body: _DocumentMoveBody = Body(...),
    collections=Depends(get_collection_storage),
    service=Depends(get_document_service),
) -> None:
    """Move ``from`` -> ``to`` within the collection.

    404 (NotFoundError) when ``from`` does not exist; 409 (ConflictError)
    when ``to`` is already occupied.
    """
    await _require_collection(request, collections, collection_id, AccessLevel.FULL)
    await service.move(collection_id=collection_id, src=body.src, dst=body.dst)


class _SearchEnableBody(BaseModel):
    """CollectionSearchConfig as the API accepts it: state and error are
    lifecycle-owned, never client-set."""

    embedder: CollectionEmbedder
    vector_store_provider_id: str = Field(..., min_length=1)
    cross_encoder: CollectionCrossEncoder | None = None
    chunking: ChunkingConfig = Field(default_factory=ChunkingConfig)


@collection_router.put(
    "/collections/{collection_id}/search",
    summary="Enable semantic search and backfill the collection",
    responses=common_responses(403, 404, 409, 422, 500),
)
@route_tool(scoped_id="collections_api__enable_collection_search")
async def enable_collection_search(
    collection_id: str = Path(..., description="Collection id"),
    body: _SearchEnableBody = Body(...),
    collections=Depends(get_collection_storage),
    registry: ProviderRegistry = Depends(get_provider_registry),
    ssr=Depends(get_semantic_search_registry),
    request: Request = None,  # noqa: RUF013 - FastAPI fills this
) -> dict:
    """Turn semantic search on and index what is already there.

    The call answers at once with the collection in ``indexing``: the
    backfill runs in the app-owned registry, so read the collection (or
    its search state) until it says ``ready`` or ``error`` rather than
    expecting the outcome here. A failure leaves the partial index intact
    and the state in ``error``; re-issuing the same PUT retries. A second
    enable while a run goes starts nothing (the same config) or answers
    409 (a different config).
    """
    await _require_collection(request, collections, collection_id, AccessLevel.OWNER)
    cfg = CollectionSearchConfig(**body.model_dump())
    updated = await enable_search(
        request.app.state.storage_provider, registry, ssr,
        collection_id=collection_id, cfg=cfg, person=person_from_request(request),
        indexing_jobs=request.app.state.indexing_jobs,
    )
    return updated.model_dump(mode="json")


@collection_router.delete(
    "/collections/{collection_id}/search",
    status_code=204,
    summary="Disable semantic search and drop the collection's vectors",
    responses=common_responses(403, 404, 500),
)
@route_tool(scoped_id="collections_api__disable_collection_search")
async def disable_collection_search(
    collection_id: str = Path(..., description="Collection id"),
    collections=Depends(get_collection_storage),
    ssr=Depends(get_semantic_search_registry),
    request: Request = None,  # noqa: RUF013 - FastAPI fills this
) -> None:
    """Always succeeds: a missing provider or namespace still disables. A running backfill is stopped, and the state ends disabled."""
    await _require_collection(request, collections, collection_id, AccessLevel.OWNER)
    await disable_search(
        request.app.state.storage_provider, ssr, collection_id=collection_id,
        indexing_jobs=request.app.state.indexing_jobs,
    )


@collection_router.get(
    "/collections/{collection_id}/search",
    summary="Report search state and indexing progress",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="collections_api__get_collection_search_status")
async def get_collection_search_status(
    collection_id: str = Path(..., description="Collection id"),
    collections=Depends(get_collection_storage),
    ssr=Depends(get_semantic_search_registry),
    request: Request = None,  # noqa: RUF013 - FastAPI fills this
) -> dict:
    await _require_collection(request, collections, collection_id, AccessLevel.READ)
    status = await search_status(
        request.app.state.storage_provider, ssr, collection_id=collection_id,
    )
    return status.model_dump(mode="json")


@collection_router.post(
    "/collections/{collection_id}/import",
    summary="Import a zip archive's directory structure into the tree",
    responses=common_responses(400, 403, 404, 409, 413, 500),
)
@route_tool(scoped_id="collections_api__import_collection_zip")
async def import_collection_zip(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    file: UploadFile = File(...),
    parent: str = Query(default="", description="Parent path to import under"),
    conflict: Literal["fail", "skip", "overwrite"] = Query(default="fail"),
    collections=Depends(get_collection_storage),
) -> dict:
    """Map an archive's directories onto the document tree.

    Directory segments and filenames are slugified, extensions dropped;
    binary or non-UTF-8 entries are reported rather than failing the whole
    import. ``conflict`` selects what happens at an existing path.

    The archive is written without per-file embedding: one batched index
    pass over the collection (the same pass turning search on runs) runs
    after the writes, so search picks the import up from that pass rather
    than from one embedder call per entry inside this request.

    Size caps answer 413 (FS-04): an upload over ``MAX_ARCHIVE_BYTES``
    (32 MiB), an archive listing more than ``MAX_ENTRIES`` entries, or one
    inflating past ``MAX_UNCOMPRESSED_BYTES``; nothing is written then.
    """
    coll = await _require_collection(request, collections, collection_id, AccessLevel.FULL)
    cap = importer.MAX_ARCHIVE_BYTES
    sp = request.app.state.storage_provider
    # Copy the upload in chunks into a spool that moves to disk past 1 MiB, refusing it the moment
    # it passes the cap, rather than reading the whole of it into memory before checking.
    with tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as spool:
        size = 0
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > cap:
                raise PayloadTooLargeError(
                    f"uploaded archive is over the {cap}-byte cap", limit_bytes=cap,
                )
            spool.write(chunk)
        if size == 0:
            raise BadRequestError("uploaded archive is empty")
        spool.seek(0)
        # The tree service here has no indexer: a per-file embedder call inside the request
        # outlives any proxy timeout on a large archive, and the batch pass below is the import's
        # indexing (the per-file hook is the single-write path's way of reaching the same store).
        report = await import_zip(
            DocumentTreeService(sp), collection_id=collection_id, data=spool,
            parent=parent, conflict=conflict,
        )
    from primer.knowledge.indexing import index_documents
    from primer.knowledge.lifecycle import _collection_documents

    try:
        await index_documents(
            documents=await _collection_documents(sp, collection_id),
            collection=coll,
            provider_registry=get_provider_registry(request),
            semantic_search_registry=get_semantic_search_registry(request),
            content_store=sp.get_content_store(),
            storage_provider=sp,
        )
    except DimensionMismatchError:
        # Operator-configuration error: surface as 422 like the single-write indexer does.
        raise
    except Exception:  # noqa: BLE001 - best-effort indexing: the rows are written, the index catches up on the next pass
        logger.exception(
            "import into %s: indexing failed; rows persisted but not searchable",
            collection_id,
        )
        report.index_failed = True
    return report.model_dump(mode="json")


@collection_router.post(
    "/collections/{collection_id}/sync",
    summary="Sync a git-backed collection from its source now (Fetch now)",
    responses=common_responses(400, 403, 404, 409, 500),
)
@route_tool(
    mapping_state="curated",
    curated_tool_ids=("system__sync_collection",),
    purpose="Sync a git-backed collection from its source repository now: clone or fetch the configured branch and make the collection's documents equal the repository tree. Returns the sync report and the updated collection.",
    use_when="Use when the user asks to refresh, fetch, pull, or update a git-backed collection's documents from its repository, or right after the remote repository changed.",
)
async def sync_collection_git(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    collections=Depends(get_collection_storage),
) -> dict:
    """Run one sync inline (spec 3.2) and return the sync report plus the updated collection (its
    ``source.state``). Manual and scheduled syncs of one collection share one in-process lock; a second
    sync while one runs answers 409.
    """
    coll = await _require_collection(
        request, collections, collection_id, AccessLevel.FULL,
        git_read_only_guard=False,  # sync is the sync engine, not a user document write
    )
    if coll.source is None:
        raise BadRequestError(f"collection {collection_id!r} has no git source to sync")
    lock = get_sync_lock(collection_id)
    if lock.locked():
        raise ConflictError("a sync of this collection is already running")
    async with lock:
        report = await _build_git_syncer(request).sync(collection_id)
    fresh = await collections.get(collection_id)
    return {
        "report": report.to_dict(),
        "collection": fresh.model_dump(mode="json") if fresh is not None else None,
    }


class _PushBody(BaseModel):
    message: str | None = Field(
        default=None, description="The commit message; one is generated when omitted.",
    )


@collection_router.post(
    "/collections/{collection_id}/push",
    summary="Push a writable git collection's pending documents back to its source",
    responses=common_responses(400, 403, 404, 409, 500),
)
@route_tool(
    mapping_state="curated",
    curated_tool_ids=("system__push_collection",),
    purpose="Push a writable git-backed collection's local document changes back to its source: one commit of the pending documents, then a direct commit to the branch or a pull request against it. Returns the push report. Refused on a read-only collection.",
    use_when="Use when the user asks to push, publish, or send a writable git-backed collection's local edits to its repository.",
)
async def push_collection_git(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    body: _PushBody | None = Body(default=None),
    collections=Depends(get_collection_storage),
) -> dict:
    """Commit the pending documents of a writable collection and push them (spec 3.4). A read-only
    collection is refused 403 (the git read-only answer); a non-fast-forward push is a 409 conflict that
    asks for a sync first; both are RFC 7807 problems.
    """
    # The FULL door applies the spec 3.2 read-only refusal (a read-only git collection is forbidden).
    coll = await _require_collection(request, collections, collection_id, AccessLevel.FULL)
    report = await _build_git_syncer(request).push(collection_id, message=body.message if body else None)
    return report.to_dict()


@collection_router.post(
    "/collections/{collection_id}/search",
    summary="Semantic search within a collection's documents",
    responses=common_responses(404, 422, 502, 503),
)
@route_tool(mapping_state="curated", curated_tool_ids=("collections__search", "system__search_collection"))
async def search_collection(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    body: _CollectionSearchBody = Body(...),
    collections=Depends(get_collection_storage),
    registry: ProviderRegistry = Depends(get_provider_registry),
    ssr: SemanticSearchRegistry = Depends(get_semantic_search_registry),
) -> dict:
    """Vectorise ``body.query`` with the collection's embedder and run a
    similarity search against the collection's vector store (both
    resolved from ``Collection.search``), scoped to this collection.
    Returns ``{"hits": [{document_id, chunk_id, score, text, path,
    meta}, ...]}``.

    The collection must have semantic search enabled: without a search
    block this answers 409. An enabled collection with nothing indexed
    yet returns an empty hits list. The embedder is the one declared on
    ``Collection.search.embedder``, the same one the ingest pipeline
    used when storing chunks, so query and index vectors live in the
    same embedding space.
    """
    coll = await _require_collection(request, collections, collection_id, AccessLevel.READ)

    if coll.search is None:
        raise ConflictError(
            f"semantic search is not enabled on collection {collection_id!r}; "
            "enable it with PUT /v1/collections/{id}/search. grep and the "
            "document tree remain available."
        )
    # The person searching must be able to use the providers the collection's search names (access-control P4 Task 6).
    from primer.knowledge.search_use import unusable_search_provider

    searcher = person_from_request(request)
    if not searcher.is_admin and await unusable_search_provider(request.app.state.storage_provider, searcher, coll.search) is not None:
        raise ConflictError(
            f"semantic search is not available to you on collection {collection_id!r}; grep and the document tree remain available."
        )
    if coll.search.state == "error":
        raise ConfigError(
            f"semantic search on {collection_id!r} is in error state: "
            f"{coll.search.error}"
        )

    # Vectorise the query with the collection's own embedder so query
    # and index vectors agree on dimensionality + distance metric.
    embedder = await registry.get_embedder(coll.search.embedder.provider_id)
    response = await embedder.embed(
        model=coll.search.embedder.model,
        inputs=[TextPart(text=body.query)],
        config=ExtendedEmbeddingConfig(task_type="retrieval_query"),
    )
    vector = list(response.embeddings[0].vector)

    store = await ssr.get_store(coll.search.vector_store_provider_id)
    # The vector store registers the collection when its first chunk is
    # indexed. Until then an existing collection has no search hits.
    #
    # run_collection_search honours the collection's cross-encoder when
    # configured and runs a plain vector search otherwise, reusing the
    # query vector we already embedded so that path does not double-embed.
    try:
        hits = await run_collection_search(
            collection=coll,
            embedder=embedder,
            store=store,
            query=body.query,
            top_k=body.top_k,
            cross_encoder_resolver=registry,
            query_vector=vector,
        )
    except VectorCollectionNotRegisteredError:
        hits = []
    return {
        "hits": [
            {
                "document_id": h.record.document_id,
                "chunk_id": h.record.chunk_id,
                "score": h.score,
                "text": h.record.text,
                "path": h.record.meta.get("path"),
                "meta": h.record.meta,
            }
            for h in hits
        ],
    }


@collection_router.get(
    "/collections/{collection_id}/indexed_documents",
    summary="List entries indexed in a collection's vector store",
    responses=common_responses(404, 500, 502, 503),
)
@route_tool(scoped_id="collections_api__list_indexed_documents")
async def list_indexed_documents(
    request: Request,
    collection_id: str = Path(..., description="Collection id"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    document_id: str | None = Query(
        default=None,
        description=(
            "When set, return only the chunks belonging to this document "
            "id. Used by the 'view chunks of a document' UI."
        ),
    ),
    collections=Depends(get_collection_storage),
    ssr: SemanticSearchRegistry = Depends(get_semantic_search_registry),
) -> dict:
    """Enumerate everything the vector store has for this collection.

    Internal (``system=True``) collections store their content directly
    in the vector index — no ``Document`` rows back them — so the regular
    ``GET /collections/{id}/documents`` endpoint always returns empty
    for them. This endpoint surfaces the actual indexed entries by
    calling the vector store's ``search_by_meta({})`` primitive (which
    matches every record), then slicing client-side for the requested
    ``offset`` / ``limit`` window.

    Works for user-owned collections too; just returns whatever has been
    ingested into the vector store regardless of whether Document rows
    also exist in storage.

    When ``document_id`` is supplied, the result is filtered to that
    single document's chunks before the offset/limit window is applied,
    so the UI can show "all chunks of this document".

    Pagination today is in-process (the vector-store ABC has no native
    offset/limit). The records list is sorted deterministically by
    ``(document_id, chunk_id)`` so a slice is stable across calls.
    """
    coll = await _require_collection(request, collections, collection_id, AccessLevel.READ)

    if coll.search is None:
        raise ConflictError(
            f"semantic search is not enabled on collection {collection_id!r}; "
            "enable it with PUT /v1/collections/{id}/search. grep and the "
            "document tree remain available."
        )
    store = await ssr.get_store(coll.search.vector_store_provider_id)
    # An existing collection can have no catalogue entry until its first ingest.
    try:
        records = await store.search_by_meta(collection_id, meta={})
    except VectorCollectionNotRegisteredError:
        records = []
    if document_id is not None:
        records = [r for r in records if r.document_id == document_id]
    total = len(records)
    window = records[offset:offset + limit]
    items = [
        {
            "document_id": r.document_id,
            "chunk_id": r.chunk_id,
            "text": r.text,
            "meta": r.meta,
        }
        for r in window
    ]
    return {
        "items": items,
        "total": total,
        "offset": offset,
        "limit": limit,
        "truncated": (offset + limit) < total,
    }


# ---- Document router -------------------------------------------------------


# Extensions / content types whose content IS already markdown or plain
# text. We short-circuit conversion for these because (a) it can't
# reliably detect the format from raw bytes with no filename hint and
# fails on .md; (b) running text through a markdown converter just to
# get markdown back is wasteful.
_TEXT_PASSTHROUGH_EXTENSIONS = (".md", ".markdown", ".txt", ".text")
_TEXT_PASSTHROUGH_CONTENT_TYPES = (
    "text/markdown",
    "text/x-markdown",
    "text/plain",
)
def build_document_unindexer(request: Request):
    """Best-effort per-document vector cleanup for tree deletes."""
    from primer.knowledge.indexing import make_document_unindexer

    return make_document_unindexer(
        storage_provider=request.app.state.storage_provider,
        semantic_search_registry=get_semantic_search_registry(request),
    )


def build_document_path_rewriter(request: Request):
    """Best-effort chunk path-metadata rewrite after a tree move."""
    from primer.knowledge.indexing import make_document_path_rewriter

    return make_document_path_rewriter(
        storage_provider=request.app.state.storage_provider,
        semantic_search_registry=get_semantic_search_registry(request),
    )


async def _reject_system_collection(
    collection_id: str, request: Request, *, verb: str,
) -> None:
    """Raise BadRequestError if ``collection_id`` names a system collection.

    System (internal) collections are owned and maintained entirely by
    their internal subsystem (agents / graphs / tools / collections
    catalogs). Operators must not hand-ingest documents into them; their
    content is reconciled from the source entities via CDC. This guard
    backs the UI which also hides the create button for system rows.
    """
    storage_provider = request.app.state.storage_provider
    collection_storage = storage_provider.get_storage(Collection)
    coll = await collection_storage.get(collection_id)
    # A missing collection is left to referential-integrity handling
    # elsewhere; we only block the system-collection case here.
    if coll is not None and getattr(coll, "system", False):
        preposition = "from" if verb == "deleted" else "into"
        raise BadRequestError(
            f"Collection {collection_id!r} is system-managed; documents "
            f"cannot be {verb} {preposition} it. Internal collections are "
            f"reconciled automatically from their source entities."
        )


def build_document_indexer(request: Request):
    """Return the best-effort indexer the path-addressed routes wire into
    :class:`DocumentService`.

    The returned async callable ``(document=..., content=...)`` is invoked by
    the service AFTER its atomic entity + content write commits, so the body
    is durable in the content store before any embedding work begins. It
    mirrors the CRUD ``_index_document_hook`` best-effort contract: a missing
    collection is a no-op, a dimension mismatch surfaces as 422, and any
    other embedder/store failure is logged and swallowed so the write still
    succeeds. There is no double-index risk: the path-addressed routes do not
    go through ``make_crud_router``, so the Document CDC hook never fires for
    these writes.
    """
    from primer.knowledge.indexing import make_document_indexer

    return make_document_indexer(
        storage_provider=request.app.state.storage_provider,
        provider_registry=get_provider_registry(request),
        semantic_search_registry=get_semantic_search_registry(request),
    )


async def _require_document_collection(
    request: Request, collection_id: str, level: AccessLevel, *, what: str,
) -> None:
    """A document inherits its collection's access (plan P3 Decision 6): enforce ``level`` on ``collection_id``.

    No level, or a collection that is gone, answers ``what``'s missing-row 404; too low a level 403 ``access_denied``.
    Admins pass without a lookup (a dangling ``collection_id`` stays theirs to clean up).
    """
    person = person_from_request(request)
    if person.is_admin and level is AccessLevel.READ:
        return
    coll = await request.app.state.storage_provider.get_storage(Collection).get(collection_id)
    if coll is None:
        if person.is_admin:
            return
        raise NotFoundError(f"{what} does not exist")
    if not person.is_admin:
        require(person, coll.access, level, what=what)


async def _document_row_guard(row: Document, request: Request, write: bool) -> None:
    """row_guard: read a document with read on its collection, write or delete it with full; refusals name the document."""
    level = AccessLevel.FULL if write else AccessLevel.READ
    await _require_document_collection(request, row.collection_id, level, what=f"Document {row.id!r}")


async def _readable_documents(request: Request) -> Predicate | None:
    """list_filter: ``collection_id IN <collections the caller can read>`` (``None`` for admins)."""
    sp = request.app.state.storage_provider
    return await readable_parent_filter(sp.get_storage(Collection), Collection, person_from_request(request), "collection_id")


async def _document_pre_create(entity: Document, request: Request) -> None:
    """on_pre_create hook: creating needs full on the collection; block ingestion into system collections."""
    await _require_document_collection(
        request, entity.collection_id, AccessLevel.FULL, what=f"Collection {entity.collection_id!r}",
    )
    await _reject_system_collection(
        entity.collection_id, request, verb="created",
    )


async def _document_pre_update(
    entity: Document, existing: Document, request: Request
) -> None:
    """on_pre_update hook: the place in the tree and the collection are immutable through this door - the content row lives at the path, and only the tree move route writes it (the system document tool's update answers the same refusal); block edits that target a system collection."""
    for field in ("path", "slug", "parent_id", "collection_id"):
        if getattr(entity, field) != getattr(existing, field):
            raise BadRequestError(
                f"a document's {field} cannot be changed here; use the move route to relocate it"
            )
    await _reject_system_collection(
        entity.collection_id, request, verb="updated",
    )


def build_document_indexer(request: Request):
    """Return the best-effort indexer the path-addressed routes wire into
    :class:`DocumentService`.

    The returned async callable ``(document=..., content=...)`` is invoked by
    the service AFTER its atomic entity + content write commits, so the body
    is durable in the content store before any embedding work begins. It
    mirrors the CRUD ``_index_document_hook`` best-effort contract: a missing
    collection is a no-op, a dimension mismatch surfaces as 422, and any
    other embedder/store failure is logged and swallowed so the write still
    succeeds. There is no double-index risk: the path-addressed routes do not
    go through ``make_crud_router``, so the Document CDC hook never fires for
    these writes.
    """
    from primer.knowledge.indexing import index_document

    storage_provider = request.app.state.storage_provider

    async def _indexer(*, document: Document, content: str) -> None:
        collection = await storage_provider.get_storage(Collection).get(
            document.collection_id
        )
        if collection is None:
            return
        try:
            provider_registry = get_provider_registry(request)
            ssr = get_semantic_search_registry(request)
            await index_document(
                document=document,
                collection=collection,
                provider_registry=provider_registry,
                semantic_search_registry=ssr,
                content_store=storage_provider.get_content_store(),
                storage_provider=storage_provider,
            )
        except DimensionMismatchError:
            # Operator-configuration error: surface as 422, do not swallow.
            raise
        except Exception:  # noqa: BLE001 - best-effort indexing
            logger.exception(
                "document %s: indexing failed; row persisted but not searchable",
                document.id,
            )

    return _indexer


async def _index_document_hook(document_id: str, request: Request) -> None:
    """on_create / on_update hook: chunk, embed, and index the document.

    Best-effort: an embedder/store failure is logged but does not fail
    the CRUD write, so the Document row still persists when the embedding
    backend is misconfigured or down. System collections are skipped by
    the indexer itself.
    """
    from primer.knowledge.indexing import index_document

    storage_provider = request.app.state.storage_provider
    doc = await storage_provider.get_storage(Document).get(document_id)
    if doc is None:
        return
    collection = await storage_provider.get_storage(Collection).get(
        doc.collection_id
    )
    if collection is None:
        return
    try:
        from primer.api.deps import (
            get_provider_registry,
            get_semantic_search_registry,
        )

        provider_registry = get_provider_registry(request)
        ssr = get_semantic_search_registry(request)
        await index_document(
            document=doc,
            collection=collection,
            provider_registry=provider_registry,
            semantic_search_registry=ssr,
            content_store=storage_provider.get_content_store(),
            storage_provider=storage_provider,
        )
    except DimensionMismatchError:
        # Dimension mismatches are operator-configuration errors that must
        # surface to the caller as 422, not be swallowed. Re-raise so the
        # FastAPI error handler can render the RFC 7807 problem response.
        raise
    except Exception:  # noqa: BLE001 - best-effort indexing
        logger.exception(
            "document %s: indexing failed; row persisted but not searchable",
            document_id,
        )


async def _unindex_document_hook(
    stored: Document, request: Request
) -> None:
    """on_pre_delete hook: drop the document's indexed chunks before the
    row is removed. Best-effort."""
    from primer.knowledge.indexing import remove_document_index

    storage_provider = request.app.state.storage_provider
    collection = await storage_provider.get_storage(Collection).get(
        stored.collection_id
    )
    if collection is None:
        return
    try:
        from primer.api.deps import get_semantic_search_registry

        ssr = get_semantic_search_registry(request)
        await remove_document_index(
            document_id=stored.id,
            collection=collection,
            semantic_search_registry=ssr,
        )
    except Exception:  # noqa: BLE001 - best-effort cleanup
        logger.exception(
            "document %s: unindexing failed; chunks may linger",
            stored.id,
        )


async def _document_pre_delete(
    stored: Document, request: Request
) -> None:
    """on_pre_delete hook: block deleting documents of system collections, then drop the document's indexed chunks and its body row before the entity row is removed. The entity and content rows never diverge: a body row left behind keeps its path taken (409 on create, 404 on resolve) and still shows in listings and grep, so the body is dropped here and a failure aborts the delete rather than orphaning it (unlike the derived index, which is best-effort)."""
    await _reject_system_collection(
        stored.collection_id, request, verb="deleted",
    )
    await _unindex_document_hook(stored, request)
    await request.app.state.storage_provider.get_content_store().delete(stored.id)


document_router = make_crud_router(
    model_cls=Document,
    storage_dep=get_document_storage,
    plural="documents",
    tool_declaration=CrudToolDeclaration(
        resource_id="documents",
        generated_operations=frozenset({"list", "update", "find"}),
        curated_tool_ids={
            "create": ("system__create_document",),
            "get": ("system__get_document",),
            "delete": ("system__delete_document",),
        },
    ),
    tag="documents",
    row_guard=_document_row_guard,
    list_filter=_readable_documents,
    on_pre_create=_document_pre_create,
    on_pre_update=_document_pre_update,
    on_create=_index_document_hook,
    on_update=_index_document_hook,
    on_pre_delete=_document_pre_delete,
)


__all__ = [
    "collection_router",
    "document_router",
]
