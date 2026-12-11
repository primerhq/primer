"""CRUD router for ArtifactStorageProvider (/v1/artifact_storage_providers).

Follows the SemanticSearchProvider pattern: ``make_crud_router`` plus a
PUT/DELETE invalidation hook and a reserved-id guard for the auto-seeded
default provider, and the ``GET /_types`` helper every provider class serves
(form metadata for the console's Register provider menu and form).
"""

from __future__ import annotations

from primer.api.route_tools import CrudToolDeclaration, route_tool

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from primer.access.person import person_from_request
from primer.api.deps import check_secret_references_on_write, get_artifact_storage_provider_storage, stamp_secret_referrer_on_write
from primer.api.errors import common_responses
from primer.api.registries.artifact_storage_registry import (
    DEFAULT_ARTIFACT_PROVIDER_ID,
)
from primer.api.routers._crud import make_crud_router, read_write_routers
from primer.api.routers._probe_text import draft_error
from primer.api.routers.providers import _form_field
from primer.artifact.active import read_active_artifact_store, set_active_artifact_store
from primer.artifact.checks import (
    check_artifact_provider_delete,
    check_artifact_provider_update,
    check_artifact_provider_write,
    filesystem_root_is_new,
    prepare_artifact_provider,
)
from primer.artifact.probe import probe_artifact_provider
from primer.common.entity_checks import EntityCheckError
from primer.model.common import preserve_masked_secrets
from primer.model.except_ import NotFoundError
from primer.model.provider import ArtifactStorageProvider
from primer.model.providers.artifact import ActiveArtifactStorageConfig
from primer.secret.placeholders import resolve_row
from primer.secret.references import referrer_identity


async def _on_update(entity_id: str, request: Request) -> None:
    """Invalidate the cached ArtifactStorage instance after PUT/DELETE."""
    registry = getattr(request.app.state, "artifact_storage_registry", None)
    if registry is not None:
        await registry.invalidate(entity_id)


def _raise_check(exc: EntityCheckError, *, kind: str) -> None:
    status = {"validation": 422, "conflict": 409, "forbidden": 403}[exc.kind]
    detail = {"error": exc.code, "kind": kind, "field": exc.field, "message": exc.message, **exc.extra}
    raise HTTPException(status_code=status, detail=detail) from exc


def _refuse_an_unbuildable_default(entity: ArtifactStorageProvider) -> None:
    """Run the rule the system tools share and preserve its HTTP shape."""
    try:
        check_artifact_provider_write(entity)
    except EntityCheckError as exc:
        _raise_check(exc, kind="artifact_storage_provider")


async def _prepare(entity: ArtifactStorageProvider, existing: ArtifactStorageProvider | None = None) -> None:
    """Prepare a new filesystem root (and its marker), or check the one the stored row already names: 422 ``artifact_root_unusable`` naming
    ``config.root`` when it is unusable."""
    try:
        await prepare_artifact_provider(entity, existing)
    except EntityCheckError as exc:
        _raise_check(exc, kind="artifact_storage_provider")


async def _pre_create(entity: ArtifactStorageProvider, request: Request) -> None:
    """Refuse a create of the reserved default (its row went missing) that names a kind the factory cannot build, then prepare the location.
    A credential field (an S3 access key or secret key) may only name a secret the writer can use (spec 5.2).
    The preparation runs last, so a refused create prepares nothing."""
    _refuse_an_unbuildable_default(entity)
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, None, request)
    await _prepare(entity)


async def _pre_update(entity: ArtifactStorageProvider, existing: ArtifactStorageProvider, request: Request) -> None:
    """Restore masked secrets, refuse a write that leaves the reserved default naming a kind the factory cannot build or that moves a store
    holding artifacts, then prepare the (possibly new) location, last. On the restored value a credential field may only name a secret the
    writer can use (spec 5.2), so the check runs after the restore and before any store is moved, and the
    referrer stamp (spec 5.4) diffs the restored value against the stored row."""
    preserve_masked_secrets(entity, existing)
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, existing, request)
    _refuse_an_unbuildable_default(entity)
    try:
        await check_artifact_provider_update(request.app.state.storage_provider, entity, existing)
    except EntityCheckError as exc:
        _raise_check(exc, kind="artifact_storage_provider")
    await _prepare(entity, existing)


async def _reject_reserved_delete(entity_id: str, request: Request) -> None:
    if entity_id == DEFAULT_ARTIFACT_PROVIDER_ID:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "reserved_id_protected",
                "kind": "artifact_storage_provider",
                "message": (
                    f"id {entity_id!r} is the reserved default artifact "
                    "provider and cannot be deleted"
                ),
            },
        )


async def _pre_delete(entity: ArtifactStorageProvider, request: Request) -> None:
    try:
        await check_artifact_provider_delete(request.app.state.storage_provider, entity.id)
    except EntityCheckError as exc:
        _raise_check(exc, kind="artifact_storage_provider")


# ---------- _types: form metadata for the console's provider form ----------
#
# The provider classes with a console form serve ``GET /v1/{plural}/_types`` (docs/dev/architecture/provider-pattern.md): one entry per provider-type value, ``{label, config_fields, row_fields,
# discoverable}``. This class had none, so the console's Register provider menu said "No kinds available." and no row of the class could be registered from the page (board ticket 01a1214c). The field
# lists mirror the config models in primer/model/providers/artifact.py (tests/api/test_artifact_storage_types.py holds them to the models); a row of this class has no fields of its own, no limits
# block and no model list to discover.
#
# THE LABELS TELL THE TRUTH ABOUT WHAT A ROW DOES. ``build_artifact_storage`` (primer/artifact/factory.py) builds every kind (``db``, ``filesystem`` and ``s3``; ``s3`` needs the ``s3`` extra), and every consumer goes
# through ``ArtifactStorageRegistry.get_default()``, the routing store (primer/artifact/routing.py): a put goes to the ACTIVE provider (``ActiveArtifactStorageConfig``; the database, through the reserved
# ``artifact-storage-default``, until another is selected) and a get or a delete follows the artifact's location record. So a ``db`` row registered here is not the default. A ``filesystem`` root must be ONE folder that every
# server pod mounts at the same path; its label and help say so. The two S3 keys go together (both, or neither for the server's own credentials); their help says so.
#
# This router MUST be mounted before the CRUD router in _app_routes.py, or GET /{id} swallows "_types".


artifact_storage_helpers_router = APIRouter(tags=["artifact-storage-providers"])


class _ArtifactStorageDraft(BaseModel):
    id: str | None = None
    provider: Any = None
    config: Any = None


def _provider_storage(request: Request):
    return request.app.state.storage_provider.get_storage(ArtifactStorageProvider)


@artifact_storage_helpers_router.post(
    "/artifact_storage_providers/_test",
    responses=common_responses(500),
    summary="Test a draft artifact-storage provider with a live round trip.",
)
@route_tool(scoped_id="artifact_storage_providers__test_artifact_storage_draft")
async def test_artifact_storage_draft(
    body: _ArtifactStorageDraft,
    request: Request,
) -> dict[str, Any]:
    stored = None
    try:
        draft = ArtifactStorageProvider.model_validate(
            body.model_dump(exclude_none=True),
        )
        if body.id is not None:
            stored = await _provider_storage(request).get(body.id)
            if stored is not None:
                preserve_masked_secrets(draft, stored)
    except Exception as exc:  # noqa: BLE001 - a partial draft is a 200 diagnostic
        return {"ok": False, "error": f"invalid draft: {draft_error(exc)}"}
    # Spec 2.4: a draft credential may hold ${secret:NAME}; resolve it as the
    # caller before the probe, so the store gets the key, not the
    # placeholder (a refused name is the resolution's ConfigError, 503).
    draft = await resolve_row(
        draft, getattr(request.app.state, "secret_provider", None),
        identity=person_from_request(request),
        site="the draft artifact-storage provider",
    )
    # A draft is tested as it would be saved: a NEW filesystem root is prepared first (created and given its marker), as the create or the
    # edit will. The root the stored row already names is not: the save would only check it, and so does the probe's initialize. The
    # saved-row Test below never prepares: it checks what every process will find.
    return (
        await probe_artifact_provider(
            draft,
            storage_provider=request.app.state.storage_provider,
            prepare=filesystem_root_is_new(draft, stored),
        )
    ).as_dict()


@artifact_storage_helpers_router.post(
    "/artifact_storage_providers/{provider_id}/_test",
    responses=common_responses(404, 500),
    summary="Test a saved artifact-storage provider with a live round trip.",
)
@route_tool(scoped_id="artifact_storage_providers__test_saved_artifact_storage_provider")
async def test_saved_artifact_storage_provider(
    provider_id: str,
    request: Request,
) -> dict[str, Any]:
    row = await _provider_storage(request).get(provider_id)
    if row is None:
        raise NotFoundError(
            f"ArtifactStorageProvider {provider_id!r} does not exist",
        )
    # Spec 2.4: an S3 credential may hold ${secret:NAME}; the registry's get
    # resolves it as the row's recorded referrer (spec 5.3) before building
    # the store -- the probe skips the registry, so it resolves here, the
    # same shape. A referrer who may not use a name is the probe's own
    # ConfigError (naming the secret), and nothing reaches the store.
    row = await resolve_row(
        row, getattr(request.app.state, "secret_provider", None),
        identity=await referrer_identity(
            row, getattr(request.app.state, "storage_provider", None),
            site=f"artifact storage provider {provider_id!r}",
        ),
        site=f"artifact storage provider {provider_id!r}",
    )
    return (
        await probe_artifact_provider(
            row,
            storage_provider=request.app.state.storage_provider,
        )
    ).as_dict()


@artifact_storage_helpers_router.get(
    "/artifact_storage_providers/_types",
    summary="Provider-type metadata for the catalog's artifact-storage form.",
)
@route_tool(scoped_id="artifact_storage_providers__list_artifact_storage_types")
async def list_artifact_storage_types() -> dict[str, dict[str, Any]]:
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


artifact_storage_router = make_crud_router(
    model_cls=ArtifactStorageProvider,
    storage_dep=get_artifact_storage_provider_storage,
    plural="artifact_storage_providers",
    tool_declaration=CrudToolDeclaration(
        resource_id="artifact_storage_providers",
        generated_operations=frozenset({"find"}),
        curated_tool_ids={
            "create": ("system__create_artifact_storage_provider",),
            "get": ("system__get_artifact_storage_provider",),
            "list": ("system__list_artifact_storage_providers",),
            "update": ("system__update_artifact_storage_provider",),
            "delete": ("system__delete_artifact_storage_provider",),
        },
    ),
    tag="artifact-storage-providers",
    on_update=_on_update,
    on_delete=_on_update,
    on_pre_create=_pre_create,
    on_pre_update=_pre_update,
    on_pre_delete=_pre_delete,
    on_pre_delete_id=_reject_reserved_delete,
    extra_delete_responses=common_responses(403, 409),
    extra_update_responses=common_responses(409, 422),
)


artifact_storage_active_config_router = APIRouter(tags=["artifact-storage-providers"])


class _ActiveArtifactStoragePutBody(BaseModel):
    provider_id: str = Field(..., min_length=1)


@artifact_storage_active_config_router.get(
    "/artifact_storage_active_config",
    response_model=ActiveArtifactStorageConfig,
    responses=common_responses(500),
    summary="Read the active artifact store.",
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__get_active_artifact_store",))
async def get_active_artifact_storage_config(request: Request) -> ActiveArtifactStorageConfig:
    return await read_active_artifact_store(request.app.state.storage_provider)


@artifact_storage_active_config_router.put(
    "/artifact_storage_active_config",
    response_model=ActiveArtifactStorageConfig,
    responses=common_responses(409, 422, 500),
    summary="Select the artifact store used for new writes.",
)
@route_tool(scoped_id="artifact_storage_providers__put_active_artifact_storage_config")
async def put_active_artifact_storage_config(
    body: _ActiveArtifactStoragePutBody,
    request: Request,
) -> ActiveArtifactStorageConfig:
    try:
        return await set_active_artifact_store(request.app.state.storage_provider, body.provider_id)
    except EntityCheckError as exc:
        _raise_check(exc, kind="artifact_storage_active_config")


# ACL-P4 Task 9: global settings readable by everyone - the read parts (the
# _types metadata, the provider list/get, the active-config read) mount at
# the user tier with secrets masked; the write parts (create / update /
# delete, the _test probes, POST /find, the active-config PUT) stay admin.
artifact_storage_read_router, artifact_storage_write_router = read_write_routers(
    artifact_storage_router,
)
artifact_storage_helpers_read_router, artifact_storage_helpers_write_router = read_write_routers(
    artifact_storage_helpers_router,
)
artifact_storage_active_config_read_router, artifact_storage_active_config_write_router = read_write_routers(
    artifact_storage_active_config_router,
)


__all__ = [
    "artifact_storage_active_config_read_router",
    "artifact_storage_active_config_router",
    "artifact_storage_active_config_write_router",
    "artifact_storage_helpers_read_router",
    "artifact_storage_helpers_router",
    "artifact_storage_helpers_write_router",
    "artifact_storage_read_router",
    "artifact_storage_write_router",
]
