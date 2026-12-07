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

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError

from primer.access.person import person_from_request
from primer.access.policy import require
from primer.api.deps import get_secret_storage, get_storage_provider
from primer.api.errors import common_responses
from primer.api.routers._crud import make_crud_router
from primer.api.routers.access import make_access_router
from primer.api.route_tools import CrudToolDeclaration, route_tool
from primer.common.entity_checks import EntityCheckError
from primer.model.access import AccessLevel
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.secret import Secret, prepare_secret_write
from primer.secret.checks import check_secret_name
from primer.secret.usage import rows_referencing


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


def make_secret_references_router() -> APIRouter:
    """The per-secret "rows that reference it" list (spec 5.6).

    ``GET /secrets/{id}/references`` answers the rows - across every spec section 2
    kind - whose credential fields name the secret, scoped to the rows the caller
    may see. It is a console-only read (the Secrets page draws it); there is no new
    agent surface, so the route tool is a ``console_only`` skip. A secret the caller
    may not see answers a 404, exactly like a missing one (spec 9).
    """
    router = APIRouter(tags=["secrets"])

    @router.get(
        "/secrets/{secret_id}/references",
        responses=common_responses(404, 500),
        summary="List the rows that reference a secret",
    )
    @route_tool(mapping_state="skip", skip_code="console_only")
    async def list_secret_references(
        request: Request,
        secret_id: str,
        storage_provider=Depends(get_storage_provider),
    ) -> list[dict[str, str]]:
        """The section-2 rows whose credential field names this secret, scoped to the caller's visibility."""
        person = person_from_request(request)
        storage = storage_provider.get_storage(Secret)
        secret = await storage.get(secret_id)
        if secret is None:
            raise NotFoundError(f"secret {secret_id} does not exist")
        # An invisible secret reads as a missing one (spec 9), so a 404, never a 403 that names it.
        require(person, secret.access, AccessLevel.READ, what=f"secret {secret_id}")
        usages = await rows_referencing(secret.name, storage_provider=storage_provider, person=person)
        return [{"kind": u.kind, "id": u.id, "field": u.field} for u in usages]

    return router


__all__ = ["make_secret_access_router", "make_secret_references_router", "make_secret_router"]
