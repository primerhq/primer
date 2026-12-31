"""CRUD router for ``SemanticSearchProvider`` (``/v1/ssp``), plus ``_types`` and reachability ``_test`` probes.

A delete is not blocked by collections that point here: the broken reference shows in their search block. Probes only
connect (lance: check access) and never call ``initialize()``, which would create schemas and extensions in a database
the operator is only trying out.
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

import os
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request
from pydantic import BaseModel, ValidationError

from primer.access.person import person_from_request
from primer.api.deps import check_admin_row_references_on_write, get_semantic_search_registry, get_semantic_search_storage
from primer.api.errors import common_responses
from primer.api.registries.provider_registry import RESERVED_SSP_IDS
from primer.model.providers.vector import ssp_save_violation
from primer.api.routers._probe_text import draft_error, probe_error
from primer.api.routers._crud import make_crud_router, preserve_masked_secrets_on_update
from primer.api.route_tools import CrudToolDeclaration
from primer.api.routers.providers import _form_field
from primer.secret.placeholders import resolve_row
from primer.secret.references import referrer_identity
from primer.model.except_ import NotFoundError
from primer.model.provider import (
    LanceConfig,
    PgVectorConfig,
    PgVectorScaleConfig,
    SemanticSearchProvider,
    SemanticSearchProviderType,
)


# ---------------------------------------------------------------------------
# Reserved-id protection hooks
# ---------------------------------------------------------------------------


def _refuse_out_of_range(entity) -> None:
    """422 for an HNSW setting pgvector refuses: saved, it would fail every vector operation of the provider."""
    sentence = ssp_save_violation(entity)
    if sentence is not None:
        raise HTTPException(status_code=422, detail={"code": "hnsw_out_of_range", "message": sentence})


async def _pre_update(entity, existing, request: Request) -> None:
    await preserve_masked_secrets_on_update(entity, existing, request)
    _refuse_out_of_range(entity)
    await check_admin_row_references_on_write(entity, existing, request)


async def _reject_reserved_ssp_create(entity, request: Request) -> None:
    """Reject POST /v1/ssp with a reserved SSP id (409), and an out-of-range HNSW setting (422)."""
    _refuse_out_of_range(entity)
    if entity.id in RESERVED_SSP_IDS:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "reserved_id",
                "kind": "ssp",
                "reserved": sorted(RESERVED_SSP_IDS),
                "message": (
                    f"id {entity.id!r} is reserved and cannot be "
                    "created via the API"
                ),
            },
        )
    await check_admin_row_references_on_write(entity, None, request)


async def _reject_reserved_ssp_delete(entity_id: str, request: Request) -> None:
    """Reject DELETE /v1/ssp/<reserved-id> (403)."""
    if entity_id in RESERVED_SSP_IDS:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "reserved_id_protected",
                "kind": "ssp",
                "message": (
                    f"id {entity_id!r} is a reserved SSP and cannot be deleted"
                ),
            },
        )


# ---------------------------------------------------------------------------
# CRUD hook: on_create (no-op — no adapter to warm)
# ---------------------------------------------------------------------------


async def _on_create(entity_id: str, request: Request) -> None:
    """No-op: SemanticSearchRegistry lazy-constructs on first use."""


# ---------------------------------------------------------------------------
# CRUD hook: on_update — invalidate cached adapter
# ---------------------------------------------------------------------------


async def _on_update(entity_id: str, request: Request) -> None:
    """Drop the cached ``VectorStoreProvider``; the next ``get_provider`` rebuilds it from the row."""
    registry = getattr(request.app.state, "semantic_search_registry", None)
    if registry is not None:
        await registry.invalidate(entity_id)


# ---------------------------------------------------------------------------
# ``_types`` and ``_test`` MUST be mounted before the CRUD router (``_app_routes.py``), or ``/ssp/{entity_id}`` swallows
# them.
# ---------------------------------------------------------------------------


def _postgres_family_fields() -> list[dict[str, Any]]:
    """The pgvector / pgvectorscale connection fields; tuning knobs have defaults and are left off."""
    return [
        _form_field("hostname", "Host", "text", required=True),
        _form_field("port", "Port", "number"),
        _form_field("username", "Username", "text", required=True),
        _form_field("password", "Password", "password", required=True),
        _form_field("database", "Database", "text", required=True),
        _form_field(
            "tls", "Encryption (TLS)", "enum", options=["disable", "prefer", "require", "verify-full"],
            help_="Unset: the PGSSLMODE variable, else prefer. verify-full also checks the server's certificate and name.",
        ),
        _form_field(
            "tls_ca", "CA certificate", "text",
            help_="PEM text or a file path, used with verify-full. Empty: the system's CAs.",
        ),
    ]


semantic_search_provider_helpers_router = APIRouter(tags=["semantic-search-providers"])


@semantic_search_provider_helpers_router.get(
    "/ssp/_types",
    summary="Provider-type metadata for the SSP register form",
)
@route_tool(scoped_id="semantic_search_providers__list_semantic_search_provider_types")
async def list_semantic_search_provider_types() -> dict[str, dict[str, Any]]:
    return {
        SemanticSearchProviderType.PGVECTOR.value: {
            "label": "pgvector",
            "config_fields": _postgres_family_fields(),
            "row_fields": [],
            # No vector store has a list-models analogue.
            "discoverable": False,
        },
        SemanticSearchProviderType.PGVECTORSCALE.value: {
            "label": "pgvectorscale",
            "config_fields": _postgres_family_fields(),
            "row_fields": [],
            "discoverable": False,
        },
        SemanticSearchProviderType.LANCE.value: {
            "label": "LanceDB (embedded)",
            "config_fields": [
                _form_field(
                    "path", "Storage directory", "text", required=True,
                    placeholder="/var/lib/primer/lance",
                ),
            ],
            "row_fields": [],
            "discoverable": False,
        },
    }


class _SspTestDraft(BaseModel):
    """Body for ``POST /ssp/_test``: a draft config, never persisted."""

    provider: str
    config: dict[str, Any]


def _validate_ssp_draft(provider: str, config: dict[str, Any]) -> SemanticSearchProvider:
    """A transient row for the probe, so a bad shape is ``{ok: false, error}``, not a crash."""
    try:
        return SemanticSearchProvider.model_validate({
            "id": f"_probe_{uuid4().hex[:8]}",
            "provider": provider,
            "config": config,
        })
    except ValidationError as exc:
        # pydantic's own text prints the INPUT of the field that failed (a missing field makes it the whole config dict, password included): the layout without it.
        raise ValueError(f"draft SSP config failed validation: {draft_error(exc)}") from exc


async def _run_ssp_probe(row: SemanticSearchProvider) -> dict[str, Any]:
    """Reachability per backend, changing nothing: Postgres runs a no-op query, lance only checks access."""
    cfg = row.config
    try:
        if isinstance(cfg, (PgVectorConfig, PgVectorScaleConfig)):
            await _probe_postgres_reachable(cfg)
        elif isinstance(cfg, LanceConfig):
            _probe_lance_path(cfg)
        else:  # pragma: no cover - defensive, the discriminator guards this
            return {"ok": False, "error": f"unknown SSP config type: {type(cfg)}"}
    except Exception as exc:  # noqa: BLE001 - diagnostic-only path
        return {"ok": False, "error": probe_error(exc, cfg)}          # with the config: its password is masked too, wherever the driver's text prints it
    return {"ok": True}


async def _probe_postgres_reachable(config: PgVectorConfig | PgVectorScaleConfig) -> None:
    """The shared probe (also bootstrap's): no ``CREATE SCHEMA`` or ``CREATE EXTENSION``."""
    from primer.vector.pgvector import probe_postgres_reachable

    await probe_postgres_reachable(config)


def _probe_lance_path(config: LanceConfig) -> None:
    """Access check only: a missing path is fine if its parent is writable (lance creates it on first use)."""
    target = config.path if config.path.exists() else config.path.parent
    if not target.exists():
        raise ValueError(f"neither {config.path} nor its parent directory exists")
    if not os.access(target, os.W_OK):
        raise ValueError(f"{target} is not writable by the primer process")


@semantic_search_provider_helpers_router.post(
    "/ssp/_test",
    responses=common_responses(500),
    summary=(
        "Test a draft SSP config's reachability. No schema/filesystem "
        "mutation. Returns {ok: true} or {ok: false, error}."
    ),
)
@route_tool(scoped_id="semantic_search_providers__test_semantic_search_provider_draft")
async def test_semantic_search_provider_draft(
    request: Request,
    body: _SspTestDraft = Body(...),
) -> dict[str, Any]:
    try:
        draft = _validate_ssp_draft(body.provider, body.config)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    # A draft credential may be ``${secret:NAME}``: resolve it as the caller before connecting (refused is a 503).
    draft = await resolve_row(
        draft, getattr(request.app.state, "secret_provider", None),
        identity=person_from_request(request),
        site="the draft semantic-search provider",
    )
    return await _run_ssp_probe(draft)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


semantic_search_router = make_crud_router(
    model_cls=SemanticSearchProvider,
    grantable=True,
    storage_dep=get_semantic_search_storage,
    plural="ssp",
    tool_declaration=CrudToolDeclaration(
        resource_id="semantic_search_providers",
        generated_operations=frozenset({"list", "find"}),
        curated_tool_ids={
            "create": ("system__create_semantic_search_provider",),
            "get": ("system__get_semantic_search_provider",),
            "update": ("system__update_semantic_search_provider",),
            "delete": ("system__delete_semantic_search_provider",),
        },
    ),
    tag="semantic-search-providers",
    on_create=_on_create,
    on_update=_on_update,
    on_delete=_on_update,
    on_pre_create=_reject_reserved_ssp_create,
    on_pre_update=_pre_update,
    on_pre_delete_id=_reject_reserved_ssp_delete,
)


@semantic_search_router.post(
    "/ssp/{entity_id}/invalidate",
    status_code=204,
    summary="Invalidate cached SemanticSearch adapter",
    responses=common_responses(500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__invalidate_semantic_search_provider",))
async def invalidate_semantic_search_provider(
    entity_id: str = Path(..., description="SemanticSearchProvider id"),
    registry=Depends(get_semantic_search_registry),
) -> None:
    await registry.invalidate(entity_id)


@semantic_search_router.get(
    "/ssp/{entity_id}/_test",
    responses=common_responses(404, 500),
    summary=(
        "Test a saved SSP's reachability using its stored (unredacted) "
        "config. No schema/filesystem mutation. Returns {ok: true} or "
        "{ok: false, error}."
    ),
)
@route_tool(scoped_id="semantic_search_providers__test_semantic_search_provider_saved")
async def test_semantic_search_provider_saved(
    request: Request,
    entity_id: str = Path(..., description="SemanticSearchProvider id"),
    storage=Depends(get_semantic_search_storage),
) -> dict[str, Any]:
    """Two-endpoint shape mirroring the LLM family
    (discover_llm_models / discover_saved_llm_models,
    primer/api/routers/providers.py): the draft variant above cannot
    serve a saved provider's detail page, since a GET the console holds
    has its password redacted (SecretStr's default json-mode masking).
    Reading the stored row server-side keeps the real password where it
    belongs -- this route never receives it over the wire at all, in
    either direction.

    The stored password may hold ``${secret:NAME}``: the row is
    resolved as its recorded referrer
    BEFORE the probe opens a connection -- a referrer who may not use a
    name is the probe's own ``ConfigError`` (naming the secret), and no
    connection is opened.
    """
    row = await storage.get(entity_id)
    if row is None:
        raise NotFoundError(f"SemanticSearchProvider {entity_id!r} does not exist")
    row = await resolve_row(
        row, getattr(request.app.state, "secret_provider", None),
        identity=await referrer_identity(
            row, getattr(request.app.state, "storage_provider", None),
            site=f"semantic-search provider {entity_id!r}",
        ),
        site=f"semantic-search provider {entity_id!r}",
    )
    return await _run_ssp_probe(row)


__all__ = ["semantic_search_provider_helpers_router", "semantic_search_router"]
