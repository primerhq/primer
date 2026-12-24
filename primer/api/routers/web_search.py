"""REST routes for web search providers (CRUD, ``_test``, ``_types``) and the active-config singleton.

Deleting a provider the active config names is a 409: the id lives inside a union, so a custom pre-delete hook reads the
row where ``ReferenceCheck`` cannot. The PUT's reference check is shared with the ``set_web_search_active_config`` tool.
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError

from primer.access.person import person_from_request
from primer.api.deps import check_secret_references_on_write, stamp_secret_referrer_on_write
from primer.api.errors import common_responses
from primer.llm._failure import scrubbed_event_text
from primer.api.routers._crud import (
    make_crud_router,
    preserve_masked_secrets_on_update,
    read_write_routers,
)
from primer.api.route_tools import CrudToolDeclaration
from primer.api.routers._probe_text import draft_error
from primer.model.web_search import (
    ACTIVE_WEB_SEARCH_CONFIG_ID,
    ActiveWebSearchConfig,
    AggregatedProviderConfig,
    RESERVED_WEB_SEARCH_IDS,
    SingleProviderConfig,
    WebSearchProvider,
)
from primer.secret.placeholders import resolve_row
from primer.web_search.active_config import save_active_config, unknown_ids_message, unknown_provider_ids


logger = logging.getLogger(__name__)


# ---------- Storage deps -----------------------------------------


def _web_search_provider_storage(request: Request):
    return request.app.state.storage_provider.get_storage(WebSearchProvider)


def _active_config_storage(request: Request):
    return request.app.state.storage_provider.get_storage(ActiveWebSearchConfig)


# ---------- Reserved-id guards -----------------------------------


async def _reject_reserved_create(entity, request: Request) -> None:
    """on_pre_create: reject POST at reserved ids."""
    if entity.id in RESERVED_WEB_SEARCH_IDS:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "reserved_id",
                "message": (
                    f"id {entity.id!r} is reserved for the bootstrap-managed "
                    "provider; choose a different id"
                ),
            },
        )
    # The API key may only name a secret the writer can use (the system tools dispatch here too); the stamp records the
    # writer.
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, None, request)


async def _on_pre_update(entity: WebSearchProvider, existing: WebSearchProvider, request: Request) -> None:
    """Restore the served masks first, then check and stamp the value that will be stored."""
    await preserve_masked_secrets_on_update(entity, existing, request)
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, existing, request)


async def _reject_reserved_delete(entity_id: str, request: Request) -> None:
    """on_pre_delete_id: reject DELETE on reserved ids (fires before
    storage lookup so it works even when the row exists)."""
    if entity_id in RESERVED_WEB_SEARCH_IDS:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "reserved_id",
                "message": (
                    f"id {entity_id!r} is reserved; the bootstrap-managed "
                    "provider cannot be deleted"
                ),
            },
        )


# ---------- Cascade-block on delete ------------------------------


async def _cascade_block_on_active_config(
    entity_id: str, request: Request,
) -> None:
    """409 if the active config names the row: the reference is inside a union, beyond ``ReferenceCheck``."""
    storage = _active_config_storage(request)
    row = await storage.get(ACTIVE_WEB_SEARCH_CONFIG_ID)
    if row is None:
        return
    cfg = row.config
    referenced = False
    if isinstance(cfg, SingleProviderConfig):
        referenced = cfg.provider_id == entity_id
    elif isinstance(cfg, AggregatedProviderConfig):
        referenced = entity_id in cfg.provider_ids
    if referenced:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "cascade_blocked",
                "message": (
                    "currently referenced by the active web search "
                    "config; update the active config first"
                ),
                "referenced_by": ACTIVE_WEB_SEARCH_CONFIG_ID,
            },
        )


async def _pre_delete_id_chain(entity_id: str, request: Request) -> None:
    """Compose: reserved-id guard, then cascade-block."""
    await _reject_reserved_delete(entity_id, request)
    await _cascade_block_on_active_config(entity_id, request)


# ---------- Registry invalidation hooks --------------------------


async def _invalidate_registry(entity_id: str, request: Request) -> None:
    """on_update / on_delete: invalidate the cached adapter so the
    next call to ``registry.get(entity_id)`` reconstructs from storage."""
    registry = getattr(request.app.state, "web_search_registry", None)
    if registry is not None:
        await registry.invalidate(entity_id)


# ---------- Routers ----------------------------------------------


# ---------- _test and _types helpers before CRUD ---------------------------
# Mounted BEFORE the CRUD router, or ``/{id}`` swallows ``_test`` and ``_types``.


class _ProviderDraft(BaseModel):
    id: str
    provider_type: str
    config: Any


web_search_providers_helpers_router = APIRouter(tags=["web-search"])


@web_search_providers_helpers_router.post(
    "/web_search_providers/_test",
    responses=common_responses(500),
    summary=(
        "Test a draft provider config by performing a one-shot search. "
        "Builds a transient adapter, runs search(query='primer', count=1, "
        "safe_search='moderate'), then discards. Returns {ok, hits} or "
        "{ok=false, error}."
    ),
)
@route_tool(scoped_id="web_search__test_provider")
async def test_provider(body: _ProviderDraft, request: Request) -> dict[str, Any]:
    from primer.api.registries.web_search_registry import (
        default_web_search_factory,
    )
    from primer.web_search.adapter import (
        WebSearchProviderError,
        WebSearchUnavailable,
    )

    # Reconstruct a draft WebSearchProvider (does discriminator validation).
    try:
        draft = WebSearchProvider.model_validate(body.model_dump())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"invalid draft: {draft_error(exc)}"}
    # A draft credential may be ``${secret:NAME}``: resolve it as the caller before the probe (refused is a 503).
    draft = await resolve_row(
        draft, getattr(request.app.state, "secret_provider", None),
        identity=person_from_request(request),
        site="the draft web-search provider",
    )

    adapter = None
    try:
        adapter = default_web_search_factory(draft)          # inside the try: a factory that raises is a failed probe, with its text cleaned, not a 500
        hits = await adapter.search(
            query="primer", count=1, safe_search="moderate",
        )
    except (WebSearchUnavailable, WebSearchProviderError) as exc:
        return {"ok": False, "error": scrubbed_event_text(str(exc), draft)}
    except Exception as exc:  # noqa: BLE001 — diagnostic-only path
        return {"ok": False, "error": scrubbed_event_text(f"{type(exc).__name__}: {exc}", draft)}
    finally:
        if adapter is not None:
            try:
                await adapter.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning("test_provider: aclose failed: %s", exc)

    return {"ok": True, "hits": [h.model_dump() for h in hits]}


@web_search_providers_helpers_router.get(
    "/web_search_providers/_types",
    summary=(
        "Provider-type metadata for the UI form. Returns the field shape "
        "the operator needs to fill in per provider type."
    ),
)
@route_tool(scoped_id="web_search__list_provider_types")
async def list_provider_types() -> dict[str, dict[str, Any]]:
    return {
        "duckduckgo": {"config_fields": []},
        "tavily": {"config_fields": ["api_key"]},
        "firecrawl": {"config_fields": ["api_key"]},
        "exa": {"config_fields": ["api_key"]},
    }


web_search_providers_router = make_crud_router(
    model_cls=WebSearchProvider,
    storage_dep=_web_search_provider_storage,
    plural="web_search_providers",
    tool_declaration=CrudToolDeclaration(
        resource_id="web_search_providers",
        generated_operations=frozenset({"create", "get", "update", "delete", "list", "find"}),
    ),
    tag="web-search",
    on_pre_create=_reject_reserved_create,
    on_pre_update=_on_pre_update,
    on_pre_delete_id=_pre_delete_id_chain,
    on_update=_invalidate_registry,
    on_delete=_invalidate_registry,
)


# ---------- Singleton: ActiveWebSearchConfig ---------------------


web_search_active_config_router = APIRouter(tags=["web-search"])


async def _validate_referenced_providers(
    config: ActiveWebSearchConfig, request: Request,
) -> None:
    """422 with ``unknown_ids`` if a referenced provider is missing; the check and words the
    ``set_web_search_active_config`` tool runs.
    """
    unknown = await unknown_provider_ids(config.config, _web_search_provider_storage(request))
    if unknown:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "unknown_provider_ids",
                "message": unknown_ids_message(unknown),
                "unknown_ids": unknown,
            },
        )


@web_search_active_config_router.get(
    "/web_search_active_config",
    response_model=ActiveWebSearchConfig,
    responses=common_responses(503, 500),
    summary="Read the singleton active web search config",
)
@route_tool(scoped_id="web_search__get_active_config")
async def get_active_config(request: Request) -> ActiveWebSearchConfig:
    storage = _active_config_storage(request)
    row = await storage.get(ACTIVE_WEB_SEARCH_CONFIG_ID)
    if row is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "subsystem_not_bootstrapped",
                "message": (
                    "active web search config row is missing; bootstrap "
                    "should have created it at startup. Check server "
                    "logs for bootstrap failures."
                ),
            },
        )
    return row


class _ActiveConfigPutBody(BaseModel):
    """Wire body for PUT — wraps the discriminated config so the
    operator doesn't have to include the singleton id in the body."""

    config: Any


@web_search_active_config_router.put(
    "/web_search_active_config",
    response_model=ActiveWebSearchConfig,
    responses=common_responses(422, 500),
    summary="Replace the singleton active web search config",
)
@route_tool(scoped_id="web_search__put_active_config")
async def put_active_config(
    request: Request,
    body: _ActiveConfigPutBody,
) -> ActiveWebSearchConfig:
    try:
        new_row = ActiveWebSearchConfig(
            id=ACTIVE_WEB_SEARCH_CONFIG_ID,
            config=body.config,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_active_config",
                "message": "active web search config failed validation",
                "errors": exc.errors(include_url=False),
            },
        )
    await _validate_referenced_providers(new_row, request)
    new_row = await save_active_config(new_row.config, _active_config_storage(request))
    service = getattr(request.app.state, "web_search_service", None)
    if service is not None:
        service.invalidate_active_config()
    return new_row


# Reads (types, list / get, active config) mount at the user tier with secrets masked by ``SecretStr``; every write, the
# ``_test`` probe and POST /find stay admin.
web_search_providers_read_router, web_search_providers_write_router = read_write_routers(
    web_search_providers_router,
)
web_search_providers_helpers_read_router, web_search_providers_helpers_write_router = read_write_routers(
    web_search_providers_helpers_router,
)
web_search_active_config_read_router, web_search_active_config_write_router = read_write_routers(
    web_search_active_config_router,
)


__all__ = [
    "web_search_active_config_read_router",
    "web_search_active_config_router",
    "web_search_active_config_write_router",
    "web_search_providers_helpers_read_router",
    "web_search_providers_helpers_router",
    "web_search_providers_helpers_write_router",
    "web_search_providers_read_router",
    "web_search_providers_write_router",
]
