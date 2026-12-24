"""Generic CRUD + Find router factory: :func:`make_crud_router` serves create, get, replace, delete, list and find.

PUT is a full replace, and the body id must match the path id.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, status
from fastapi.exceptions import RequestValidationError
from primer.common.entity_checks import EntityCheckError
from primer.common.text_caps import check_text_caps
from pydantic import ValidationError as PydanticValidationError

from primer.access.person import person_from_request
from primer.access.policy import require, visible_predicate
from primer.access.service import update_keeping_access
from primer.api.errors import common_responses
from primer.api.route_tools import CrudToolDeclaration, attach_route_tool_metadata
from primer.api.routers import _managed as _managed_mod
from primer.api.routers._references import ReferenceCheck, build_reference_block_hook
from primer.api.pagination import FindRequest, parse_order_by, parse_page
from primer.model.access import Access, AccessLevel
from primer.model.common import Identifiable, preserve_masked_secrets, refuse_served_masks
from primer.model.except_ import ConflictError, NotFoundError
from primer.storage.secret_fields import refuse_secret_fields
from primer.model.storage import (
    CursorPageResponse,
    FieldRef,
    OffsetPageResponse,
    Op,
    OrderBy,
    PageRequest,
    Predicate,
    Value,
)


_ModelT = TypeVar("_ModelT", bound=Identifiable)


# Page response is a runtime union of the two concrete page shapes;
# FastAPI/Pydantic serializes it via the discriminator on ``kind``.
_PageResp = OffsetPageResponse[Any] | CursorPageResponse[Any]


def _escape_like(value: str) -> str:
    """Escape ``%``, ``_`` and the escape char so a query matches literally under the ILIKE renderers' ``ESCAPE``."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_search_predicate(search_fields: Sequence[str], q: str) -> Predicate:
    """OR a case-insensitive substring match of ``q`` across ``search_fields``."""
    pattern = f"%{_escape_like(q)}%"
    terms = [
        Predicate(
            left=FieldRef(name=field),
            op=Op.ILIKE,
            right=Value(value=pattern),
        )
        for field in search_fields
    ]
    combined = terms[-1]
    for term in reversed(terms[:-1]):
        combined = Predicate(left=term, op=Op.OR, right=combined)
    return combined


# ``(entity_id, request) -> row | None``: a create hook may return a refreshed row for the response.
_OnMutateHook = Callable[[str, Request], Awaitable[Any]] | None

# ``(entity, request)``, before the write: raise HTTPException to abort.
_OnPreWriteHook = Callable[[Any, Request], Awaitable[None]] | None

# ``(entity, existing, request)``, before the update, for immutability checks.
_OnPreUpdateHook = (
    Callable[[Any, Any, Request], Awaitable[None]] | None
)

# ``(existing, request)``, before the delete: raise to abort.
_OnPreDeleteHook = Callable[[Any, Request], Awaitable[None]] | None

# ``(entity_id, request)``, before the DELETE lookup, so reserved ids are refused even when no row exists.
_OnPreDeleteIdHook = Callable[[str, Request], Awaitable[None]] | None

# Inherited access. Row guard ``(row, request, write)``: after the load on GET, PUT and DELETE, before any pre-hook.
# List filter: a predicate ANDed into LIST and FIND (None: no filter).
_RowGuardHook = Callable[[Any, Request, bool], Awaitable[None]] | None
_ListFilterHook = Callable[[Request], Awaitable[Predicate | None]] | None


async def preserve_masked_secrets_on_update(entity: Any, existing: Any, request: Request) -> None:
    """``on_pre_update`` hook for rows with ``SecretStr`` fields: GET serves them masked and PUT replaces, so an
    untouched secret would be overwritten by the mask. A model with its own hook calls ``preserve_masked_secrets``
    there.
    """
    preserve_masked_secrets(entity, existing)

# ``(page, request) -> page`` after LIST, for the current page only: keep it N+1-free (see model_profiles.py).
_OnListEnrichHook = Callable[[Any, Request], Awaitable[Any]] | None


def _refuse_oversized(entity: Any, existing: Any | None) -> None:
    """422 at the field when a free-text field is over its cap and is not the stored row's own value (D21, GI-26)."""
    try:
        check_text_caps(entity, existing)
    except EntityCheckError as exc:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("body", exc.field or ""), "msg": exc.message, "input": None}]
        ) from exc


def make_crud_router(
    *,
    model_cls: type[_ModelT],
    storage_dep: Callable[..., Any],
    plural: str,
    tag: str,
    on_create: _OnMutateHook = None,
    on_update: _OnMutateHook = None,
    on_delete: _OnMutateHook = None,
    on_pre_create: _OnPreWriteHook = None,
    on_pre_update: _OnPreUpdateHook = None,
    on_pre_delete: _OnPreDeleteHook = None,
    on_pre_delete_id: _OnPreDeleteIdHook = None,
    extra_get_responses: dict[int, dict[str, Any]] | None = None,
    extra_create_responses: dict[int, dict[str, Any]] | None = None,
    extra_update_responses: dict[int, dict[str, Any]] | None = None,
    extra_delete_responses: dict[int, dict[str, Any]] | None = None,
    scope_field: str | None = None,
    parent_path_segment: str | None = None,
    managed_by_field: str | None = None,
    references: Sequence[ReferenceCheck] = (),
    cdc_kind: str | None = None,
    search_fields: list[str] | None = None,
    enrich_list: _OnListEnrichHook = None,
    owned: bool = False,
    grantable: bool = False,
    row_guard: _RowGuardHook = None,
    list_filter: _ListFilterHook = None,
    base_predicate: Predicate | None = None,
    access_of: Callable[[Any, Request, AccessLevel], Awaitable["Access"]] | None = None,
    tool_declaration: CrudToolDeclaration | None = None,
) -> APIRouter:
    """Build a CRUD + Find APIRouter for ``model_cls``, stored through ``storage_dep``, mounted at ``/<plural>``.

    ``on_create/on_update/on_delete`` run after the write (a create hook may return a refreshed row). ``on_pre_*`` run
    before it and abort by raising; ``on_pre_delete_id`` runs before the lookup, so reserved ids are refused even with
    no row. ``row_guard`` and ``list_filter`` give a kind access inherited from a parent row. ``extra_*_responses`` only
    document.

    Parameters
    ----------
    scope_field / parent_path_segment
        Set together (else ValueError): routes nest under ``/{parent_path_segment}/{parent_id}`` and the row must match.
    managed_by_field
        CREATE rejects a non-null value (422); UPDATE and DELETE of a managed row are 409.
    references
        Pre-delete reference checks, run before the caller's hook.
    cdc_kind
        Registers the kind, so storage emits CRUD events and ``system-cdc`` converges the system collection.
    owned
        Unscoped routes enforce :mod:`primer.access`: the creator is owner and the body's ``access`` ignored; GET needs
        read (none is a 404), PUT full, DELETE owner; LIST and FIND filter in the query.
    grantable
        Infrastructure behind an admin router: create stamps a private ``access``, update keeps the stored one.
    base_predicate / access_of
        A predicate ANDed into every LIST and FIND; and the access an ``owned`` check runs against, for a row that
        answers to another row's.
    enrich_list / search_fields
        A per-page hook (keep it N+1-free), and the fields ``?q=`` matches case-insensitively.
    """

    # Validate scope params: both must be set together or not at all.
    _scoped = scope_field is not None or parent_path_segment is not None
    if _scoped:
        if scope_field is None:
            raise ValueError(
                "scope_field must be provided when parent_path_segment is set"
            )
        if parent_path_segment is None:
            raise ValueError(
                "parent_path_segment must be provided when scope_field is set"
            )
    if (owned or row_guard is not None or list_filter is not None) and scope_field is not None:
        raise ValueError(
            "owned and scope_field are mutually exclusive: a scoped router is "
            "nested under a parent whose own access gates the subtree"
        )

    # Auto-wire managed_by_field guards. User-supplied hooks are appended
    # after so they compose on top of the built-in protections.
    if managed_by_field is not None:
        _auto_pre_create = _managed_mod.reject_if_body_sets_field(managed_by_field)
        _auto_pre_update = _managed_mod.on_pre_update_reject_if_managed_factory(
            managed_by_field
        )
        _auto_pre_delete = _managed_mod.reject_if_managed_factory(
            managed_by_field, for_action="delete"
        )

        _user_pre_create = on_pre_create
        _user_pre_update = on_pre_update
        _user_pre_delete = on_pre_delete

        async def _chained_pre_create(entity, request: Request) -> None:
            await _auto_pre_create(entity, request)
            if _user_pre_create is not None:
                await _user_pre_create(entity, request)

        async def _chained_pre_update(entity, existing, request: Request) -> None:
            await _auto_pre_update(entity, existing, request)
            if _user_pre_update is not None:
                await _user_pre_update(entity, existing, request)

        async def _chained_pre_delete(existing, request: Request) -> None:
            await _auto_pre_delete(existing, request)
            if _user_pre_delete is not None:
                await _user_pre_delete(existing, request)

        on_pre_create = _chained_pre_create
        on_pre_update = _chained_pre_update
        on_pre_delete = _chained_pre_delete

    # Auto-wire reference-block hook. The generated hook runs BEFORE the
    # user-supplied on_pre_delete so reference checks always fire first.
    if references:
        _ref_hook = build_reference_block_hook(references)
        _user_pre_delete_ref = on_pre_delete

        async def _pre_delete_with_refs(existing: Any, request: Request) -> None:
            await _ref_hook(existing, request)
            if _user_pre_delete_ref is not None:
                await _user_pre_delete_ref(existing, request)

        on_pre_delete = _pre_delete_with_refs

    # Registered at import: storage emits <kind>.created/updated/deleted, and ``system-cdc`` converges the system
    # collection.
    if cdc_kind is not None:
        from primer.api.routers._cdc_hooks import (  # noqa: PLC0415
            register_cdc_kind,
        )

        register_cdc_kind(cdc_kind, model_cls)

    router = APIRouter(tags=[tag])

    async def _access_predicate(request: Request) -> Predicate | None:
        """The caller's list filter: owned rows by ``visible_predicate``, inherited rows by ``list_filter``; ``base_predicate`` is ANDed in."""
        found: Predicate | None = None
        if owned:
            found = visible_predicate(person_from_request(request))
        elif list_filter is not None:
            found = await list_filter(request)
        if base_predicate is None:
            return found
        return base_predicate if found is None else Predicate(left=base_predicate, op=Op.AND, right=found)

    async def _access_for(row: Any, request: Request, need: AccessLevel) -> "Access":
        return row.access if access_of is None else await access_of(row, request, need)

    if scope_field is not None and parent_path_segment is not None:
        # SCOPED routes: /v1/{parent_path_segment}/{parent_id}/{plural}/...

        # ---- POST /{parent_path_segment}/{parent_id}/{plural}  (create) --
        @router.post(
            f"/{parent_path_segment}/{{parent_id}}/{plural}",
            response_model=model_cls,
            status_code=status.HTTP_201_CREATED,
            summary=f"Create {model_cls.__name__}",
            responses=common_responses(409, 422, 500),
        )
        async def _scoped_create(
            request: Request,
            parent_id: str = Path(..., description="Parent resource id."),
            entity: model_cls = Body(..., description=f"{model_cls.__name__} body"),  # type: ignore[valid-type,assignment]
            storage=Depends(storage_dep),
        ) -> _ModelT:
            # Enforce scope_field matches parent_id from path.
            body_scope = getattr(entity, scope_field)
            if body_scope != parent_id:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"{scope_field} in body ({body_scope!r}) does not match "
                        f"parent_id in path ({parent_id!r})"
                    ),
                )
            existing = await storage.get(entity.id)
            if existing is not None:
                raise ConflictError(
                    f"{model_cls.__name__} with id {entity.id!r} already exists"
                )
            refuse_served_masks(entity)
            _refuse_oversized(entity, None)
            if on_pre_create is not None:
                await on_pre_create(entity, request)
            created = await storage.create(entity)
            if on_create is not None:
                # A hook may return a refreshed row; None keeps the created one.
                refreshed = await on_create(created.id, request)
                if refreshed is not None:
                    created = refreshed
            return created

        _scoped_create.__annotations__["entity"] = model_cls

        # ---- GET /{parent_path_segment}/{parent_id}/{plural}/{id}  (read) -
        get_responses = common_responses(404, 500)
        if extra_get_responses:
            get_responses = {**get_responses, **extra_get_responses}

        @router.get(
            f"/{parent_path_segment}/{{parent_id}}/{plural}/{{entity_id}}",
            response_model=model_cls,
            summary=f"Get {model_cls.__name__} by id",
            responses=get_responses,
        )
        async def _scoped_get(
            parent_id: str = Path(..., description="Parent resource id."),
            entity_id: str = Path(..., description="Entity id."),
            storage=Depends(storage_dep),
        ) -> _ModelT:
            row = await storage.get(entity_id)
            if row is None or getattr(row, scope_field) != parent_id:
                raise NotFoundError(
                    f"{model_cls.__name__} {entity_id!r} does not exist"
                )
            return row

        # ---- PUT /{parent_path_segment}/{parent_id}/{plural}/{id}  --------
        @router.put(
            f"/{parent_path_segment}/{{parent_id}}/{plural}/{{entity_id}}",
            response_model=model_cls,
            summary=f"Replace {model_cls.__name__}",
            responses=common_responses(404, 409, 422, 500),
        )
        async def _scoped_update(
            request: Request,
            parent_id: str = Path(..., description="Parent resource id."),
            body: dict[str, Any] = Body(..., description=f"{model_cls.__name__} body"),
            entity_id: str = Path(..., description="Entity id."),
            storage=Depends(storage_dep),
        ) -> _ModelT:
            if not body.get("id"):
                body = {**body, "id": entity_id}
            try:
                entity = model_cls.model_validate(body)
            except PydanticValidationError as exc:
                raise RequestValidationError(exc.errors()) from exc
            if entity.id != entity_id:
                raise ConflictError(
                    f"path id {entity_id!r} does not match body id {entity.id!r}"
                )
            existing = await storage.get(entity_id)
            if existing is None or getattr(existing, scope_field) != parent_id:
                raise NotFoundError(
                    f"{model_cls.__name__} {entity_id!r} does not exist"
                )
            if on_pre_update is not None:
                await on_pre_update(entity, existing, request)
            updated = await storage.update(entity)
            if on_update is not None:
                await on_update(updated.id, request)
            return updated

        # ---- DELETE /{parent_path_segment}/{parent_id}/{plural}/{id}  -----
        @router.delete(
            f"/{parent_path_segment}/{{parent_id}}/{plural}/{{entity_id}}",
            status_code=status.HTTP_204_NO_CONTENT,
            summary=f"Delete {model_cls.__name__}",
            responses=common_responses(404, 500),
        )
        async def _scoped_delete(
            request: Request,
            parent_id: str = Path(..., description="Parent resource id."),
            entity_id: str = Path(..., description="Entity id."),
            storage=Depends(storage_dep),
        ) -> None:
            if on_pre_delete_id is not None:
                await on_pre_delete_id(entity_id, request)
            existing = await storage.get(entity_id)
            if existing is None or getattr(existing, scope_field) != parent_id:
                raise NotFoundError(
                    f"{model_cls.__name__} {entity_id!r} does not exist"
                )
            if on_pre_delete is not None:
                await on_pre_delete(existing, request)
            # The row goes first, then the hook: a cache the hook drops is not refilled from the row before it is gone (GS-23).
            await storage.delete(entity_id)
            if on_delete is not None:
                await on_delete(entity_id, request)

        # ---- GET /{parent_path_segment}/{parent_id}/{plural}  (list) ------
        _scope_predicate = Predicate(
            left=FieldRef(name=scope_field),
            op=Op.EQ,
            right=Value(value="{parent_id}"),  # placeholder; overridden in closure
        )

        @router.get(
            f"/{parent_path_segment}/{{parent_id}}/{plural}",
            summary=f"List {model_cls.__name__}",
            responses=common_responses(400, 422, 500),
        )
        async def _scoped_list(
            parent_id: str = Path(..., description="Parent resource id."),
            page: PageRequest = Depends(parse_page),
            order_by: list[OrderBy] | None = Depends(parse_order_by),
            storage=Depends(storage_dep),
        ) -> _PageResp:
            refuse_secret_fields(model_cls, order_by=order_by)
            predicate = Predicate(
                left=FieldRef(name=scope_field),
                op=Op.EQ,
                right=Value(value=parent_id),
            )
            return await storage.find(predicate, page, order_by=order_by)

        # ---- POST /{parent_path_segment}/{parent_id}/{plural}/find  -------
        @router.post(
            f"/{parent_path_segment}/{{parent_id}}/{plural}/find",
            summary=f"Find {model_cls.__name__} with predicate",
            responses=common_responses(400, 422, 500),
        )
        async def _scoped_find(
            parent_id: str = Path(..., description="Parent resource id."),
            body: FindRequest = Body(...),
            storage=Depends(storage_dep),
        ) -> _PageResp:
            refuse_secret_fields(model_cls, predicate=body.predicate, order_by=body.order_by)
            scope_pred = Predicate(
                left=FieldRef(name=scope_field),
                op=Op.EQ,
                right=Value(value=parent_id),
            )
            combined = (
                Predicate(left=scope_pred, op=Op.AND, right=body.predicate)
                if body.predicate is not None
                else scope_pred
            )
            return await storage.find(combined, body.page, order_by=body.order_by)

    else:
        # UNSCOPED routes

        # ---- POST /<plural>  (create) ------------------------------------
        @router.post(
            f"/{plural}",
            response_model=model_cls,
            status_code=status.HTTP_201_CREATED,
            summary=f"Create {model_cls.__name__}",
            responses={**common_responses(409, 422, 500), **(extra_create_responses or {})},
        )
        async def _create(
            request: Request,
            entity: model_cls = Body(..., description=f"{model_cls.__name__} body"),  # type: ignore[valid-type,assignment]
            storage=Depends(storage_dep),
        ) -> _ModelT:
            existing = await storage.get(entity.id)
            if existing is not None:
                raise ConflictError(
                    f"{model_cls.__name__} with id {entity.id!r} already exists"
                )
            refuse_served_masks(entity)
            _refuse_oversized(entity, None)
            if owned:
                # The creator is stamped as owner and the body's access ignored: access is never writable through
                # create.
                person = person_from_request(request)
                entity.access = (
                    Access.owned_by(person.user_id)
                    if person.user_id is not None
                    else Access()
                )
            if grantable:
                entity.access = Access()
            if on_pre_create is not None:
                await on_pre_create(entity, request)
            created = await storage.create(entity)
            if on_create is not None:
                # A hook may return a refreshed row; None keeps the created one.
                refreshed = await on_create(created.id, request)
                if refreshed is not None:
                    created = refreshed
            return created

        # ``from __future__ import annotations`` made the annotation the string "model_cls", which FastAPI cannot
        # resolve in a closure: bind the class.
        _create.__annotations__["entity"] = model_cls

        # ---- GET /<plural>/{id}  (read) ----------------------------------
        get_responses = common_responses(404, 500)
        if extra_get_responses:
            get_responses = {**get_responses, **extra_get_responses}

        @router.get(
            f"/{plural}/{{entity_id}}",
            response_model=model_cls,
            summary=f"Get {model_cls.__name__} by id",
            responses=get_responses,
        )
        async def _get(
            request: Request,
            entity_id: str = Path(..., description="Entity id."),
            storage=Depends(storage_dep),
        ) -> _ModelT:
            row = await storage.get(entity_id)
            if row is None:
                raise NotFoundError(
                    f"{model_cls.__name__} {entity_id!r} does not exist"
                )
            if owned:
                # No level raises the SAME text as a missing row: out-of-access reads are 404.
                require(
                    person_from_request(request),
                    await _access_for(row, request, AccessLevel.READ),
                    AccessLevel.READ,
                    what=f"{model_cls.__name__} {entity_id!r}",
                )
            if row_guard is not None:
                await row_guard(row, request, False)
            return row

        # ---- PUT /<plural>/{id}  (replace) -------------------------------
        @router.put(
            f"/{plural}/{{entity_id}}",
            response_model=model_cls,
            summary=f"Replace {model_cls.__name__}",
            responses={**common_responses(404, 409, 422, 500), **(extra_update_responses or {})},
        )
        async def _update(
            request: Request,
            body: dict[str, Any] = Body(..., description=f"{model_cls.__name__} body"),
            entity_id: str = Path(..., description="Entity id."),
            storage=Depends(storage_dep),
        ) -> _ModelT:
            if not body.get("id"):
                body = {**body, "id": entity_id}
            try:
                entity = model_cls.model_validate(body)
            except PydanticValidationError as exc:
                raise RequestValidationError(exc.errors()) from exc
            if entity.id != entity_id:
                raise ConflictError(
                    f"path id {entity_id!r} does not match body id {entity.id!r}"
                )
            existing = await storage.get(entity_id)
            if existing is None:
                raise NotFoundError(
                    f"{model_cls.__name__} {entity_id!r} does not exist"
                )
            if owned:
                require(
                    person_from_request(request),
                    await _access_for(existing, request, AccessLevel.FULL),
                    AccessLevel.FULL,
                    what=f"{model_cls.__name__} {entity_id!r}",
                )
                # The body's access is ignored: the stored one is kept.
                entity.access = existing.access
            if grantable:
                entity.access = existing.access
            if row_guard is not None:
                await row_guard(existing, request, True)
            _refuse_oversized(entity, existing)
            if on_pre_update is not None:
                await on_pre_update(entity, existing, request)  # a managed row answers its own 409 first
            if owned or grantable:
                # Guarded on the stored sharing's rev: a share changed meanwhile answers 409, never a resurrected grant.
                updated = await update_keeping_access(
                    storage, entity, existing, what=f"{model_cls.__name__} {entity_id!r}"
                )
            else:
                updated = await storage.update(entity)
            if on_update is not None:
                await on_update(updated.id, request)
            return updated

        # ---- DELETE /<plural>/{id} ---------------------------------------
        @router.delete(
            f"/{plural}/{{entity_id}}",
            status_code=status.HTTP_204_NO_CONTENT,
            summary=f"Delete {model_cls.__name__}",
            responses={**common_responses(404, 500), **(extra_delete_responses or {})},
        )
        async def _delete(
            request: Request,
            entity_id: str = Path(..., description="Entity id."),
            storage=Depends(storage_dep),
        ) -> None:
            if on_pre_delete_id is not None:
                await on_pre_delete_id(entity_id, request)
            existing = await storage.get(entity_id)
            if existing is None:
                raise NotFoundError(
                    f"{model_cls.__name__} {entity_id!r} does not exist"
                )
            if owned:
                # on_pre_delete_id ran first (it has no row); a 404 for an
                # unreadable id still comes from require.
                require(
                    person_from_request(request),
                    await _access_for(existing, request, AccessLevel.OWNER),
                    AccessLevel.OWNER,
                    what=f"{model_cls.__name__} {entity_id!r}",
                )
            if row_guard is not None:
                await row_guard(existing, request, True)
            if on_pre_delete is not None:
                await on_pre_delete(existing, request)
            # The row goes first, then the hook: a cache the hook drops is not refilled from the row before it is gone (GS-23).
            await storage.delete(entity_id)
            if on_delete is not None:
                await on_delete(entity_id, request)

        # ---- GET /<plural>  (list) ---------------------------------------
        @router.get(
            f"/{plural}",
            summary=f"List {model_cls.__name__}",
            responses=common_responses(400, 422, 500),
        )
        async def _list(
            request: Request,
            page: PageRequest = Depends(parse_page),
            order_by: list[OrderBy] | None = Depends(parse_order_by),
            q: str | None = Query(
                default=None,
                description=(
                    "Case-insensitive substring match over the entity's "
                    "searchable fields. Ignored when the entity declares no "
                    "searchable fields."
                ),
            ),
            storage=Depends(storage_dep),
        ) -> _PageResp:
            refuse_secret_fields(model_cls, order_by=order_by)
            # Filtered in storage, never a fetched page in Python; admins get None.
            access_pred = await _access_predicate(request)
            # q on a searchable entity: ILIKE find, with the same paging and response shape.
            if q and q.strip() and search_fields:
                predicate = _build_search_predicate(search_fields, q)
                if access_pred is not None:
                    predicate = Predicate(left=predicate, op=Op.AND, right=access_pred)
                resp = await storage.find(predicate, page, order_by=order_by)
            elif access_pred is not None:
                resp = await storage.find(access_pred, page, order_by=order_by)
            else:
                resp = await storage.list(page, order_by=order_by)
            if enrich_list is not None:
                resp = await enrich_list(resp, request)
            return resp

        # ---- POST /<plural>/find  (find with predicate) ------------------
        @router.post(
            f"/{plural}/find",
            summary=f"Find {model_cls.__name__} with predicate",
            responses=common_responses(400, 422, 500),
        )
        async def _find(
            request: Request,
            body: FindRequest,
            storage=Depends(storage_dep),
        ) -> _PageResp:
            refuse_secret_fields(model_cls, predicate=body.predicate, order_by=body.order_by)
            # ANDed, so a body predicate can only narrow the visible set (a predicate on access included).
            access_pred = await _access_predicate(request)
            predicate = (
                Predicate(left=body.predicate, op=Op.AND, right=access_pred)
                if access_pred is not None and body.predicate is not None
                else (access_pred or body.predicate)
            )
            return await storage.find(predicate, body.page, order_by=body.order_by)

    operation_by_endpoint = {
        "_create": "create",
        "_get": "get",
        "_update": "update",
        "_delete": "delete",
        "_list": "list",
        "_find": "find",
    }
    if tool_declaration is not None:
        for route in router.routes:
            operation = operation_by_endpoint.get(getattr(route.endpoint, "__name__", ""))
            if operation is not None:
                attach_route_tool_metadata(
                    route.endpoint,
                    tool_declaration.metadata_for(operation),
                )

    return router


def read_write_routers(router: APIRouter) -> tuple[APIRouter, APIRouter]:
    """Split a router into GET (read) and other (write) routes, to mount each under its own tier.

    ``POST /<plural>/find`` stays in the write part. Never mount the parts on the same app as the original router.
    """
    read = APIRouter(tags=list(router.tags))
    write = APIRouter(tags=list(router.tags))
    for route in router.routes:
        # A GET route carries HEAD too (Starlette adds it), so the read test
        # admits both; everything else is a write.
        methods = getattr(route, "methods", None) or set()
        (read if methods <= {"GET", "HEAD"} else write).routes.append(route)
    return read, write


__all__ = ["make_crud_router", "preserve_masked_secrets_on_update", "read_write_routers"]
