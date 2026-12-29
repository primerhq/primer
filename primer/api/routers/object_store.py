"""CRUD router for ObjectStoreProvider, with cache invalidation, a reserved-id guard and ``GET /_types``."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from primer.access.person import person_from_request
from primer.api.deps import check_secret_references_on_write, get_object_store_provider_storage, stamp_secret_referrer_on_write
from primer.api.errors import common_responses
from primer.api.registries.object_store_registry import (
    DEFAULT_OBJECT_STORE_ID,
)
from primer.api.route_tools import CrudToolDeclaration, route_tool
from primer.api.routers._crud import make_crud_router, read_write_routers
from primer.api.routers._probe_text import draft_error
from primer.api.routers.providers import _form_field
from primer.model.object_store_health import ObjectStoreHealth
from primer.object_store.active import read_active_object_store, set_active_object_store
from primer.object_store.checks import (
    check_object_store_provider_delete,
    check_object_store_provider_update,
    check_object_store_provider_write,
    filesystem_root_is_new,
    prepare_object_store_provider,
)
from primer.object_store.health import current_problems
from primer.object_store.probe import probe_object_store_provider
from primer.common.entity_checks import EntityCheckError
from primer.model.common import preserve_masked_secrets
from primer.model.except_ import NotFoundError
from primer.model.provider import ObjectStoreProvider
from primer.model.providers.object_store import ActiveObjectStoreConfig
from primer.secret.placeholders import resolve_row
from primer.secret.references import referrer_identity


async def _on_update(entity_id: str, request: Request) -> None:
    """Invalidate the cached ObjectStore instance after PUT/DELETE."""
    registry = getattr(request.app.state, "object_store_registry", None)
    if registry is not None:
        await registry.invalidate(entity_id)


def _raise_check(exc: EntityCheckError, *, kind: str) -> None:
    status = {"validation": 422, "conflict": 409, "forbidden": 403}[exc.kind]
    detail = {"error": exc.code, "kind": kind, "field": exc.field, "message": exc.message, **exc.extra}
    raise HTTPException(status_code=status, detail=detail) from exc


def _refuse_an_unbuildable_default(entity: ObjectStoreProvider) -> None:
    """Run the rule the system tools share and preserve its HTTP shape."""
    try:
        check_object_store_provider_write(entity)
    except EntityCheckError as exc:
        _raise_check(exc, kind="object_store_provider")


async def _prepare(entity: ObjectStoreProvider, existing: ObjectStoreProvider | None = None) -> None:
    """Prepare a new filesystem root (and its marker), or check the one the stored row already names: 422 ``object_store_root_unusable`` naming
    ``config.root`` when it is unusable."""
    try:
        await prepare_object_store_provider(entity, existing)
    except EntityCheckError as exc:
        _raise_check(exc, kind="object_store_provider")


async def _pre_create(entity: ObjectStoreProvider, request: Request) -> None:
    """Refuse a reserved default of an unbuildable kind and a secret the writer cannot use; the location is prepared
    last.
    """
    _refuse_an_unbuildable_default(entity)
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, None, request)
    await _prepare(entity)


async def _pre_update(entity: ObjectStoreProvider, existing: ObjectStoreProvider, request: Request) -> None:
    """Restore masked secrets, then check kind, secrets and moves of a store holding artifacts; prepare the location
    last.
    """
    preserve_masked_secrets(entity, existing)
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, existing, request)
    _refuse_an_unbuildable_default(entity)
    try:
        await check_object_store_provider_update(request.app.state.storage_provider, entity, existing)
    except EntityCheckError as exc:
        _raise_check(exc, kind="object_store_provider")
    await _prepare(entity, existing)


async def _reject_reserved_delete(entity_id: str, request: Request) -> None:
    if entity_id == DEFAULT_OBJECT_STORE_ID:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "reserved_id_protected",
                "kind": "object_store_provider",
                "message": (
                    f"id {entity_id!r} is the reserved default artifact "
                    "provider and cannot be deleted"
                ),
            },
        )


async def _pre_delete(entity: ObjectStoreProvider, request: Request) -> None:
    try:
        await check_object_store_provider_delete(request.app.state.storage_provider, entity.id)
    except EntityCheckError as exc:
        _raise_check(exc, kind="object_store_provider")


# ---------- _types: form metadata for the console's provider form ----------
# The field lists mirror primer/model/providers/object_store.py (test_object_store_types holds them to it). A registered
# row is not the default store: puts go to the ACTIVE provider, gets and deletes follow the artifact's location record.
# Mount BEFORE the CRUD router, or GET /{id} swallows "_types".


object_store_helpers_router = APIRouter(tags=["object-store-providers"])


class _ObjectStoreDraft(BaseModel):
    id: str | None = None
    provider: Any = None
    config: Any = None


def _provider_storage(request: Request):
    return request.app.state.storage_provider.get_storage(ObjectStoreProvider)


@object_store_helpers_router.post(
    "/object_store_providers/_test",
    responses=common_responses(500),
    summary="Test a draft object-store provider with a live round trip.",
)
@route_tool(scoped_id="object_store_providers__test_object_store_draft")
async def test_object_store_draft(
    body: _ObjectStoreDraft,
    request: Request,
) -> dict[str, Any]:
    stored = None
    try:
        draft = ObjectStoreProvider.model_validate(
            body.model_dump(exclude_none=True),
        )
        if body.id is not None:
            stored = await _provider_storage(request).get(body.id)
            if stored is not None:
                preserve_masked_secrets(draft, stored)
    except Exception as exc:  # noqa: BLE001 - a partial draft is a 200 diagnostic
        return {"ok": False, "error": f"invalid draft: {draft_error(exc)}"}
    # A draft credential may hold ${secret:NAME}; resolve it as the caller before the probe.
    draft = await resolve_row(
        draft, getattr(request.app.state, "secret_provider", None),
        identity=person_from_request(request),
        site="the draft object-store provider",
    )
    # A draft is tested as it would be saved, so a NEW filesystem root is prepared first; the saved-row Test never
    # prepares.
    return (
        await probe_object_store_provider(
            draft,
            storage_provider=request.app.state.storage_provider,
            prepare=filesystem_root_is_new(draft, stored),
        )
    ).as_dict()


@object_store_helpers_router.post(
    "/object_store_providers/{provider_id}/_test",
    responses=common_responses(404, 500),
    summary="Test a saved object-store provider with a live round trip.",
)
@route_tool(scoped_id="object_store_providers__test_saved_object_store_provider")
async def test_saved_object_store_provider(
    provider_id: str,
    request: Request,
) -> dict[str, Any]:
    row = await _provider_storage(request).get(provider_id)
    if row is None:
        raise NotFoundError(
            f"ObjectStoreProvider {provider_id!r} does not exist",
        )
    # The probe skips the registry, so resolve secrets here as the row's recorded referrer; a name they may not use
    # fails.
    row = await resolve_row(
        row, getattr(request.app.state, "secret_provider", None),
        identity=await referrer_identity(
            row, getattr(request.app.state, "storage_provider", None),
            site=f"object store provider {provider_id!r}",
        ),
        site=f"object store provider {provider_id!r}",
    )
    return (
        await probe_object_store_provider(
            row,
            storage_provider=request.app.state.storage_provider,
        )
    ).as_dict()


@object_store_helpers_router.get(
    "/object_store_providers/_types",
    summary="Provider-type metadata for the catalog's object-store form.",
)
@route_tool(scoped_id="object_store_providers__list_object_store_types")
async def list_object_store_types() -> dict[str, dict[str, Any]]:
    return {
        "db": {
            "label": "Database (in primer's own database)",
            "config_fields": [],
            "row_fields": [],
            "discoverable": False,
        },
        "filesystem": {
            "label": "Filesystem (a folder shared by every server pod)",
            "config_fields": [
                _form_field(
                    "root", "Root directory", "text", required=True,
                    help_=(
                        "Absolute path of a folder that the API and every worker read and write: one shared volume, mounted at this path in every pod. "
                        "It is created if missing."
                    ),
                    placeholder="/var/lib/primer/artifacts",
                ),
            ],
            "row_fields": [],
            "discoverable": False,
        },
        "s3": {
            "label": "S3 or S3-compatible object store (AWS, MinIO)",
            "config_fields": [
                _form_field("bucket", "Bucket", "text", required=True, help_="Target bucket name."),
                _form_field("prefix", "Key prefix", "text", help_="Put in front of every object key; end it with / to use a folder. Blank for the bucket root."),
                _form_field("endpoint_url", "Endpoint URL", "url", help_="For an S3-compatible server such as MinIO; blank for AWS.", placeholder="https://s3.example.com"),
                _form_field("region", "Region", "text", help_="Bucket region."),
                _form_field("addressing_style", "Addressing style", "enum", options=["auto", "path", "virtual"], help_="auto: path-style when an endpoint URL is set (MinIO and most S3-compatible servers), virtual-hosted on AWS."),
                _form_field("access_key", "Access key id", "password", help_="Blank, with the secret key blank too, to use the server's own credentials."),
                _form_field("secret_key", "Secret access key", "password", help_="Blank, with the access key id blank too, to use the server's own credentials."),
            ],
            "row_fields": [],
            "discoverable": False,
        },
    }


object_store_router = make_crud_router(
    model_cls=ObjectStoreProvider,
    storage_dep=get_object_store_provider_storage,
    plural="object_store_providers",
    tool_declaration=CrudToolDeclaration(
        resource_id="object_store_providers",
        generated_operations=frozenset({"find"}),
        curated_tool_ids={
            "create": ("system__create_object_store_provider",),
            "get": ("system__get_object_store_provider",),
            "list": ("system__list_object_store_providers",),
            "update": ("system__update_object_store_provider",),
            "delete": ("system__delete_object_store_provider",),
        },
    ),
    tag="object-store-providers",
    on_update=_on_update,
    on_delete=_on_update,
    on_pre_create=_pre_create,
    on_pre_update=_pre_update,
    on_pre_delete=_pre_delete,
    on_pre_delete_id=_reject_reserved_delete,
    extra_delete_responses=common_responses(403, 409),
    extra_update_responses=common_responses(409, 422),
)


#: Its own router: unlike the other reads here it is for admins only, since it names hosts and folders.
object_store_health_router = APIRouter(tags=["object-store-providers"])


@object_store_health_router.get(
    "/object_store_health",
    response_model=list[ObjectStoreHealth],
    responses=common_responses(403, 500),
    summary="Problems with the object stores",
)
@route_tool(scoped_id="object_store_providers__list_object_store_problems")
async def list_object_store_problems(request: Request) -> list[ObjectStoreHealth]:
    return await current_problems(request.app.state.storage_provider, now=datetime.now(UTC))


object_store_active_config_router = APIRouter(tags=["object-store-providers"])


class _ActiveObjectStorePutBody(BaseModel):
    provider_id: str = Field(..., min_length=1)


@object_store_active_config_router.get(
    "/object_store_active_config",
    response_model=ActiveObjectStoreConfig,
    responses=common_responses(500),
    summary="Read the active object store.",
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__get_active_object_store",))
async def get_active_object_store_config(request: Request) -> ActiveObjectStoreConfig:
    return await read_active_object_store(request.app.state.storage_provider)


@object_store_active_config_router.put(
    "/object_store_active_config",
    response_model=ActiveObjectStoreConfig,
    responses=common_responses(409, 422, 500),
    summary="Select the object store used for new writes.",
)
@route_tool(scoped_id="object_store_providers__put_active_object_store_config")
async def put_active_object_store_config(
    body: _ActiveObjectStorePutBody,
    request: Request,
) -> ActiveObjectStoreConfig:
    try:
        return await set_active_object_store(request.app.state.storage_provider, body.provider_id)
    except EntityCheckError as exc:
        _raise_check(exc, kind="object_store_active_config")


# Global settings: the read parts mount at the user tier with secrets masked, the writes stay admin.
object_store_read_router, object_store_write_router = read_write_routers(
    object_store_router,
)
object_store_helpers_read_router, object_store_helpers_write_router = read_write_routers(
    object_store_helpers_router,
)
object_store_active_config_read_router, object_store_active_config_write_router = read_write_routers(
    object_store_active_config_router,
)


__all__ = [
    "object_store_active_config_read_router",
    "object_store_active_config_router",
    "object_store_active_config_write_router",
    "object_store_health_router",
    "object_store_helpers_read_router",
    "object_store_helpers_router",
    "object_store_helpers_write_router",
    "object_store_read_router",
    "object_store_write_router",
]
