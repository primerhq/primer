"""The ``/v1/secrets`` CRUD router and its access sub-resource (spec 2.1, task 1.3).

The value is accepted in plaintext on create and update and sealed by the pre-write hooks (the
shared :func:`primer.model.secret.prepare_secret_write`); every read serves the mask and the
fingerprint instead, so no read of any kind returns a value. The name is unique across the
install (:func:`primer.secret.checks.check_secret_name`): a duplicate answers a 409 conflict, the
tools answer ``type=conflict``. Admins list every row; a non-admin lists what it owns, is granted
or is public (the owned router's access). The access sub-resource is the stock
:func:`primer.api.routers.access.make_access_router` (share with a user at ``read`` or ``full``,
make public), mounted BEFORE the CRUD router per the route-order rule.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError

from primer.api.deps import get_secret_storage, get_storage_provider
from primer.api.routers._crud import make_crud_router
from primer.api.routers.access import make_access_router
from primer.api.route_tools import CrudToolDeclaration
from primer.common.entity_checks import EntityCheckError
from primer.model.except_ import ConflictError
from primer.model.secret import Secret, prepare_secret_write
from primer.secret.checks import check_secret_name


def _as_rest_error(exc: EntityCheckError) -> Exception:
    """The REST twin of a shared-check refusal: a 409 conflict for a taken name, a 422 at the field for a refused value."""
    if exc.kind == "conflict":
        return ConflictError(exc.message)
    if exc.field:
        return RequestValidationError([{"type": "value_error", "loc": ("body", exc.field), "msg": exc.message, "input": None}])
    return RequestValidationError([{"type": "value_error", "loc": ("body",), "msg": exc.message, "input": None}])


async def _on_pre_create(entity: Secret, request: Request) -> None:
    """Seal the value (refusing a create that carries the served mask) and refuse a name another row holds."""
    try:
        prepare_secret_write(entity, None, box=request.app.state.secret_box)
        await check_secret_name(entity, storage_provider=get_storage_provider(request))
    except EntityCheckError as exc:
        raise _as_rest_error(exc) from exc


async def _on_pre_update(entity: Secret, existing: Secret, request: Request) -> None:
    """A replace that carries the served mask keeps the stored value; a new plaintext is sealed; a name another row holds is refused (own name allowed)."""
    try:
        prepare_secret_write(entity, existing, box=request.app.state.secret_box)
        await check_secret_name(entity, storage_provider=get_storage_provider(request), ignore_id=entity.id)
    except EntityCheckError as exc:
        raise _as_rest_error(exc) from exc


def make_secret_router() -> APIRouter:
    # The system toolset curates list/create/update/delete (the value is never a read
    # payload, so there is no get_ or find_ tool of the row's own); the get and find
    # operations are the factory's generated route tools, which serve the masked row.
    return make_crud_router(
        model_cls=Secret,
        storage_dep=get_secret_storage,
        plural="secrets",
        tool_declaration=CrudToolDeclaration(
            resource_id="secrets",
            generated_operations=frozenset({"get", "find"}),
            curated_tool_ids={
                "create": ("system__create_secret",),
                "list": ("system__list_secrets",),
                "update": ("system__update_secret",),
                "delete": ("system__delete_secret",),
            },
        ),
        tag="secrets",
        on_pre_create=_on_pre_create,
        on_pre_update=_on_pre_update,
        owned=True,
    )


def make_secret_access_router() -> APIRouter:
    # GET/PUT /secrets/{id}/access: mounted BEFORE the secrets CRUD router.
    return make_access_router(
        model_cls=Secret,
        plural="secrets",
        storage_dep=get_secret_storage,
        tag="secrets",
        tool_resource_id="secrets",
    )


__all__ = ["make_secret_access_router", "make_secret_router"]
