"""The internal-collections REST surface: the singleton activation config and the bootstrap that indexes it.

The config row is the system collection's search toggle. DELETE disables that search and drops the four reserved
collections, not custom ones, so a new embedding model can rebuild cleanly. ``GET /config?allow_missing=true`` answers
``{"configured": false}`` instead of a 404 console error.
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

import logging
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from primer.access.person import person_from_request
from primer.api.deps import (
    get_internal_collections_bootstrap_status_storage,
    get_internal_collections_config_storage,
)
from primer.api.errors import (
    common_responses,
)
from primer.model.except_ import NotFoundError
from primer.model.internal import (
    INTERNAL_COLLECTION_IDS,
    INTERNAL_COLLECTIONS_CONFIG_ID,
    InternalCollectionsConfig,
)
from primer.model.provider import SemanticSearchProvider
from primer.model.search import CollectionCrossEncoder


logger = logging.getLogger(__name__)


router = APIRouter(tags=["internal-collections"])


# Request bodies


class InternalCollectionsConfigBody(BaseModel):
    """Activation request body for the internal collections subsystem."""

    embedding_provider_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Id of the configured EmbeddingProvider to use for every "
            "internal collection. Must reference an existing provider "
            "row at activation time."
        ),
    )
    embedding_model: str = Field(
        ...,
        min_length=1,
        description=(
            "Provider-side embedding model name. Must be one of the "
            "models permitted on the referenced provider."
        ),
    )
    search_provider_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Id of the SemanticSearchProvider that backs the four reserved "
            "internal collections. Must reference an existing SSP row."
        ),
    )
    cross_encoder: CollectionCrossEncoder | None = Field(
        default=None,
        description="Optional cross-encoder reranker config.",
    )


# Helpers


# Config endpoints


@router.put(
    "/internal_collections/config",
    summary="Activate / re-configure the internal collections subsystem",
    response_model=InternalCollectionsConfig,
    responses=common_responses(404, 422, 500),
)
@route_tool(
    scoped_id="internal_collections__put_config",
    preview_args=(
        "body.embedding_provider_id",
        "body.embedding_model",
        "body.search_provider_id",
        "body.cross_encoder",
    ),
    preview_lead=(
        "body.embedding_provider_id",
        "body.embedding_model",
        "body.search_provider_id",
    ),
)
async def put_config(
    request: Request,
    body: InternalCollectionsConfigBody,
    storage=Depends(get_internal_collections_config_storage),
) -> InternalCollectionsConfig:
    # Validate that search_provider_id references an existing SSP row.
    storage_provider = request.app.state.storage_provider
    ssp_storage = storage_provider.get_storage(SemanticSearchProvider)
    ssp_row = await ssp_storage.get(body.search_provider_id)
    if ssp_row is None:
        raise NotFoundError(
            f"search_provider_id {body.search_provider_id!r} does not refer "
            "to a known SemanticSearchProvider."
        )

    existing = await storage.get(INTERNAL_COLLECTIONS_CONFIG_ID)

    # Vector-space fields (embedding model and provider, SSP) are frozen once embeddings exist, as incompatible vectors
    # cannot be compared: DELETE, PUT and bootstrap is the way. cross_encoder only reranks, so it stays editable.
    if existing is not None and existing.activated_at is not None:
        frozen_diffs = []
        if body.embedding_provider_id != existing.embedding_provider_id:
            frozen_diffs.append("embedding_provider_id")
        if body.embedding_model != existing.embedding_model:
            frozen_diffs.append("embedding_model")
        if body.search_provider_id != existing.search_provider_id:
            frozen_diffs.append("search_provider_id")
        if frozen_diffs:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "subsystem_active",
                    "message": (
                        f"Cannot change {', '.join(frozen_diffs)} while the "
                        "subsystem is active — these fields define the vector "
                        "space and mixing them would corrupt search results. "
                        "Deactivate the subsystem first (DELETE "
                        "/v1/internal_collections/config), then re-configure "
                        "and re-bootstrap."
                    ),
                    "frozen_fields": frozen_diffs,
                },
            )

    cfg = InternalCollectionsConfig(
        id=INTERNAL_COLLECTIONS_CONFIG_ID,
        embedding_provider_id=body.embedding_provider_id,
        embedding_model=body.embedding_model,
        search_provider_id=body.search_provider_id,
        cross_encoder=body.cross_encoder,
        activated_at=None,
    )
    if existing is None:
        await storage.create(cfg)
    else:
        # Preserve the prior activated_at so an update doesn't appear
        # to deactivate the subsystem.
        cfg = cfg.model_copy(update={"activated_at": existing.activated_at})
        await storage.update(cfg)
    return cfg


class InternalCollectionsNotConfigured(BaseModel):
    """The ``GET /internal_collections/config?allow_missing=true`` answer when the subsystem has no config row."""

    configured: Literal[False] = Field(
        default=False, description="Always false: no config row exists, so the subsystem is off.",
    )


@router.get(
    "/internal_collections/config",
    summary="Read the internal collections subsystem config",
    response_model=InternalCollectionsConfig | InternalCollectionsNotConfigured,
    responses=common_responses(404, 500),
)
@route_tool(
    scoped_id="internal_collections__get_config",
)
async def get_config(
    allow_missing: bool = Query(
        default=False,
        description=(
            "Answer 200 {\"configured\": false} instead of 404 when the subsystem is not configured. For a caller (the console) that "
            "probes this route on every open and treats \"not configured\" as an ordinary state: a 404 is logged by the browser as an "
            "error. Does not change the answer for a configured subsystem."
        ),
    ),
    storage=Depends(get_internal_collections_config_storage),
) -> InternalCollectionsConfig | InternalCollectionsNotConfigured:
    row = await storage.get(INTERNAL_COLLECTIONS_CONFIG_ID)
    if row is None and allow_missing:
        return InternalCollectionsNotConfigured()
    if row is None:
        raise NotFoundError(
            "internal collections subsystem is not configured; PUT "
            "/v1/internal_collections/config to activate."
        )
    return row


@router.delete(
    "/internal_collections/config",
    summary="Clear the internal collections subsystem config",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=common_responses(404, 500),
)
@route_tool(
    scoped_id="internal_collections__delete_config",
    # A zero-argument write: the card is an intentional bounded card - it names the call and shows no value.
    preview_args=(),
)
async def delete_config(
    request: Request,
    storage=Depends(get_internal_collections_config_storage),
) -> None:
    row = await storage.get(INTERNAL_COLLECTIONS_CONFIG_ID)
    if row is None:
        raise NotFoundError(
            "internal collections subsystem is not configured; nothing "
            "to delete."
        )
    # Deactivating also disables search on the system collection and drops its vectors, so no stale dimensions surface.
    from primer.knowledge.lifecycle import disable_search
    from primer.knowledge.system_collection import SYSTEM_COLLECTION_ID

    try:
        await disable_search(
            request.app.state.storage_provider,
            request.app.state.semantic_search_registry,
            collection_id=SYSTEM_COLLECTION_ID,
            indexing_jobs=request.app.state.indexing_jobs,
        )
    except NotFoundError:
        pass  # nothing to disable

    # Drop the reserved collections from the SSP, or a re-PUT with another model would hit a dimension mismatch.
    # Idempotent; a failed drop is logged and does not strand the config row.
    semantic_search_registry = getattr(
        request.app.state, "semantic_search_registry", None,
    )
    if semantic_search_registry is not None:
        try:
            store = await semantic_search_registry.get_store(
                row.search_provider_id
            )
        except Exception as exc:  # noqa: BLE001 - tolerate registry errors
            logger.warning(
                "ic deactivate: cannot resolve store for ssp %r: %s; "
                "skipping collection drops (operator must wipe manually)",
                row.search_provider_id, exc,
            )
            store = None
        if store is not None:
            for coll_id in INTERNAL_COLLECTION_IDS.values():
                try:
                    await store.drop_collection(coll_id)
                    logger.info(
                        "ic deactivate: dropped collection %r from ssp %r",
                        coll_id, row.search_provider_id,
                    )
                except Exception as exc:  # noqa: BLE001 - best-effort
                    logger.warning(
                        "ic deactivate: drop_collection(%r) on ssp %r failed: %s",
                        coll_id, row.search_provider_id, exc,
                    )
    # The config row goes last, so a partial failure can be retried.
    await storage.delete(INTERNAL_COLLECTIONS_CONFIG_ID)


# Bootstrap endpoints


def _now() -> datetime:
    return datetime.now(timezone.utc)


@router.post(
    "/internal_collections/bootstrap",
    summary="Start (or restart) the bootstrap pipeline",
    responses=common_responses(404, 409, 500),
)
@route_tool(
    scoped_id="internal_collections__bootstrap",
    # A zero-argument write: the card is an intentional bounded card - it names the call and shows no value.
    preview_args=(),
)
async def bootstrap(
    request: Request,
    config_storage=Depends(get_internal_collections_config_storage),
    status_storage=Depends(get_internal_collections_bootstrap_status_storage),
) -> dict:
    """Enable semantic search on the system collection and index it.

    Enabling writes ``indexing`` and starts the embedding pass in the app-owned registry,
    so this answers at once and bootstrap_status carries the outcome as
    the run lands. A second call while the run goes starts nothing (the
    same config) or answers 409 (a different config). The system
    collection itself is regenerated unconditionally at startup and is
    readable without any of this; this toggle governs vectorisation only.
    """
    cfg = await config_storage.get(INTERNAL_COLLECTIONS_CONFIG_ID)
    if cfg is None:
        raise NotFoundError(
            "internal collections subsystem is not configured; PUT "
            "/v1/internal_collections/config first."
        )

    # "bootstrap" is "enable semantic search on the system collection"; the collection itself is regenerated at startup
    # regardless.
    from primer.knowledge.lifecycle import enable_search
    from primer.knowledge.system_collection import SYSTEM_COLLECTION_ID
    from primer.model.collection import CollectionEmbedder, CollectionSearchConfig

    search_cfg = CollectionSearchConfig(
        embedder=CollectionEmbedder(
            provider_id=cfg.embedding_provider_id, model=cfg.embedding_model,
        ),
        vector_store_provider_id=cfg.search_provider_id,
        cross_encoder=cfg.cross_encoder,
    )
    updated = await enable_search(
        request.app.state.storage_provider,
        request.app.state.provider_registry,
        request.app.state.semantic_search_registry,
        collection_id=SYSTEM_COLLECTION_ID,
        cfg=search_cfg,
        # The acting admin is who the providers' secrets are checked against and, where needed, recorded as.
        person=person_from_request(request),
        indexing_jobs=request.app.state.indexing_jobs,
    )
    # Only a start that was accepted freezes the vector space, the one it started with; the guard keeps the first time.
    await config_storage.patch_if(
        cfg.id, {"activated_at": _now().isoformat()},
        where={
            "activated_at": [None],
            "embedding_provider_id": [cfg.embedding_provider_id],
            "embedding_model": [cfg.embedding_model],
            "search_provider_id": [cfg.search_provider_id],
        },
    )
    state = updated.search.state if updated.search else "disabled"
    return {
        # The backfill runs in the app-owned registry, so the answer says the
        # run started; bootstrap_status carries the outcome as it lands.
        "status": {"ready": "succeeded", "indexing": "running"}.get(state, "failed"),
        "state": state,
        "collection_id": SYSTEM_COLLECTION_ID,
        "error": updated.search.error if updated.search else None,
        "search": updated.search.model_dump(mode="json") if updated.search else None,
    }


@router.get(
    "/internal_collections/bootstrap/status",
    summary="Current bootstrap progress / lifecycle state",
    responses=common_responses(500),
)
@route_tool(
    scoped_id="internal_collections__bootstrap_status",
)
async def bootstrap_status(
    request: Request,
    status_storage=Depends(get_internal_collections_bootstrap_status_storage),
) -> dict:
    """Return the singleton status row.

    Always returns 200 — when no bootstrap has ever run, a synthetic
    ``status='idle'`` row is returned so the UI doesn't need to
    distinguish "no row yet" from "row says idle".
    """
    from primer.knowledge.lifecycle import search_status
    from primer.knowledge.system_collection import SYSTEM_COLLECTION_ID

    status = await search_status(
        request.app.state.storage_provider,
        request.app.state.semantic_search_registry,
        collection_id=SYSTEM_COLLECTION_ID,
    )
    body = status.model_dump(mode="json")
    # ``status`` mirrors the lifecycle state in the terminal vocabulary the
    # console already polls on; ``state`` is the authoritative field.
    body["status"] = {
        "ready": "succeeded", "error": "failed",
        "indexing": "running", "disabled": "idle",
    }[status.state]
    return body


__all__ = [
    "InternalCollectionsConfigBody",
    "router",
]
