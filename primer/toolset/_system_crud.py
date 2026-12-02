"""Generic CRUD-tool generators and entity extras for the ``system`` toolset.

Split out of :mod:`primer.toolset.system` (a god-module decomposition). This
module holds the *generative* surface - the per-entity CRUD factory
(``_crud_tools_for``), its example-body hint table, and the entity-specific
extra builders (provider ``fetch_models``, toolset ``list``/``call_tool``/
``describe_tool``, collection search/list, document content/path tools). ``build_system_toolset``
in ``system.py`` wires these into one provider; the generated tool ids (all
f-string-built) are unchanged by the move.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError, create_model

from primer.access.person import Person, person_for_tool, tool_identity
from primer.toolset._collection_access import collection_for
from primer.access.policy import level_of, require, visible_predicate
from primer.access.service import update_keeping_access
from primer.agent.approval import (
    ApprovalContext,
    ApprovalResolver,
    approval_resume_metadata,
    card_baseline_of,
    resolve_preview,
    evaluate_approval_gate,
)
from primer.agent.inner_dispatch import dispatch_inner_tool, inner_role_refusal
from primer.authz import _role_allows
from primer.common.entity_checks import EntityCheckError
from primer.common.line_window import ranged_read
from primer.common.text_caps import check_text_caps
from primer.common.toolset_ids import canonical_toolset_id
from primer.common.user_regex import UserRegexError, UserRegexTimeout
from primer.model.access import Access, AccessLevel
from primer.model.chat import Tool, ToolCallResult, ToolExample
from primer.model.mcp_oauth import McpSignInRequiredError
from primer.model.provider import Toolset
from primer.toolset._describe import make_tool
from primer.toolset._helpers import ok as _ok
from primer.model.collection import Collection, Document
from primer.model.common import Identifiable, dump_for_storage, preserve_masked_secrets, refuse_served_masks
from primer.model.except_ import (
    AccessDeniedError,
    AuthRequiredError,
    BadRequestError,
    ConflictError,
    PrimerError,
    NotFoundError,
    ProviderError,
)
from primer.model.except_ import ValidationError as PrimerValidationError
from primer.model.payload_too_large import PayloadTooLargeError
from primer.knowledge.tree import check_body_size
from primer.knowledge.document_service import MAX_LIST_LIMIT
from primer.model.agent import Agent
from primer.model.storage import (
    Op,
    Predicate,
)
from primer.model.yield_ import ToolContext, Yielded, YieldToWorker
from primer.storage.secret_fields import refuse_secret_fields
from primer.toolset._system_common import (
    SYSTEM_TOOLSET_ID,
    _DeleteByIdArgs,
    _err_from_primer,
    _err_from_validation,
    _FindArgs,
    _GetByIdArgs,
    _PaginationArgs,
    _parse_order_by,
    _parse_page,
)
from primer.toolset._helpers import err as _err
from primer.toolset._system_guards import (
    CrudGuards,
    refuse_create,
    refuse_delete,
    refuse_delete_id,
    refuse_delete_if_referenced,
    refuse_update,
)
from primer.toolset.internal import ToolHandler
from primer.toolset.tool_catalog import (
    ToolEntry,
    list_toolset_entries,
    search_tool_document,
    search_tool_entries,
)
from primer.toolset.oauth.service import ToolsetAuthStatus


if TYPE_CHECKING:
    from primer.api.registries import ProviderRegistry
    from primer.api.registries.semantic_search_registry import SemanticSearchRegistry
    from primer.int.storage_provider import StorageProvider
    from primer.knowledge.document_service import DocumentService
    from primer.knowledge.tree import DocumentTreeService
    from primer.toolset.oauth.service import ToolsetOAuthService


logger = logging.getLogger("primer.toolset.system")


# ===========================================================================
# CRUD description helpers: self-contained create/update schemas + hint table
# ===========================================================================


@dataclass(frozen=True)
class _EntityHint:
    sample_id: str
    create_body: dict  # a MINIMAL VALID body for create/update examples


def _create_schema(model_cls: type) -> dict:
    """Self-contained JSON schema for {entity: <model>} (root-level $defs)."""
    wrapper = create_model(f"_Create_{model_cls.__name__}", entity=(model_cls, ...))
    return wrapper.model_json_schema()


def _update_schema(model_cls: type) -> dict:
    wrapper = create_model(
        f"_Update_{model_cls.__name__}", id=(str, ...), entity=(model_cls, ...)
    )
    return wrapper.model_json_schema()


_ENTITY_HINTS: dict[str, _EntityHint] = {
    "agent": _EntityHint(
        sample_id="code-reviewer",
        create_body={
            "id": "code-reviewer",
            "description": "Reviews diffs",
            "model": {"profile_id": "anthropic-1--claude-sonnet-4-6"},
        },
    ),
    "graph": _EntityHint(
        sample_id="incident-pipeline",
        create_body={
            "id": "incident-pipeline",
            "description": "Begin to End",
            "nodes": [
                {"kind": "begin", "id": "begin"},
                {"kind": "end", "id": "end"},
            ],
            "edges": [{"kind": "static", "from_node": "begin", "to_node": "end"}],
        },
    ),
    "collection": _EntityHint(
        sample_id="kb-1",
        create_body={
            "id": "kb-1",
            "description": "Knowledge base",
        },
    ),
    "model_profile": _EntityHint(
        sample_id="anthropic-1--claude-sonnet-4-6",
        create_body={
            "id": "anthropic-1--claude-sonnet-4-6",
            "description": "Sonnet with reasoning left at the vendor default.",
            "provider_id": "anthropic-1",
            "model_name": "claude-sonnet-4-6",
            "context_length": 200000,
        },
    ),
    "llm_provider": _EntityHint(
        sample_id="anthropic-1",
        create_body={
            "id": "anthropic-1",
            "provider": "anthropic",
            "models": [{"name": "claude-sonnet-4-6", "context_length": 200000}],
            "config": {"api_key": "sk-x"},
            "limits": {"max_concurrency": 4},
        },
    ),
    "embedding_provider": _EntityHint(
        sample_id="hf-1",
        create_body={
            "id": "hf-1",
            "provider": "huggingface",
            "models": [{"name": "all-MiniLM-L6-v2"}],
            "config": {"token": "hf-x"},
            "limits": {"max_concurrency": 4},
        },
    ),
    "cross_encoder_provider": _EntityHint(
        sample_id="ce-1",
        create_body={
            "id": "ce-1",
            "provider": "huggingface",
            "models": [{"name": "BAAI/bge-reranker-v2-m3"}],
            "config": {"token": "hf-x"},
            "limits": {"max_concurrency": 4},
        },
    ),
    "semantic_search_provider": _EntityHint(
        sample_id="ssp-1",
        create_body={
            "id": "ssp-1",
            "provider": "pgvector",
            "config": {
                "hostname": "localhost",
                "username": "primer",
                "password": "secret",
                "database": "primer",
            },
        },
    ),
    "artifact_storage_provider": _EntityHint(
        sample_id="artifact-storage-1",
        create_body={
            "id": "artifact-storage-1",
            "provider": "db",
            "config": {},
        },
    ),
    "toolset": _EntityHint(
        sample_id="github-mcp",
        create_body={
            "id": "github-mcp",
            "provider": "mcp",
            "config": {
                "transport": "http",
                "config": {"url": "https://mcp.example.com"},
            },
        },
    ),
    "document": _EntityHint(
        sample_id="doc-1",
        create_body={
            "id": "doc-1",
            "collection_id": "kb-1",
            "slug": "doc-1.md",
            "path": "doc-1.md",
        },
    ),
    "graph_thread": _EntityHint(
        sample_id="gthread-1",
        create_body={
            "id": "gthread-1",
            "graph_id": "incident-pipeline",
            "created_at": "2026-01-01T00:00:00Z",
            "last_activity_at": "2026-01-01T00:00:00Z",
        },
    ),
    "tool_approval_policy": _EntityHint(
        sample_id="tap-1",
        create_body={
            "id": "tap-1",
            "toolset_id": "system",
            "tool_name": "delete_agent",
            "approval": {"type": "required"},
        },
    ),
    "channel_provider": _EntityHint(
        sample_id="slack-1",
        create_body={
            "id": "slack-1",
            "provider": "slack",
            "config": {"app_token": "xapp-x", "bot_token": "xoxb-x"},
        },
    ),
    "channel": _EntityHint(
        sample_id="chan-1",
        create_body={
            "id": "chan-1",
            "provider_id": "slack-1",
            "provider": "slack",
            "external_id": "C12345",
        },
    ),
}


def _hint(entity_label: str) -> _EntityHint:
    return _ENTITY_HINTS.get(
        entity_label,
        _EntityHint(sample_id=f"{entity_label}-1", create_body={"id": f"{entity_label}-1"}),
    )


# ===========================================================================
# Generic CRUD tool factory — produces 6 tools per entity
# ===========================================================================


_OnMutate = Callable[[str], Awaitable[None]] | None

# The REST routers' pre-create / pre-update validators, as the shared check functions (they raise EntityCheckError): a create hook
# gets the validated entity, an update hook the entity and the stored row.
_PreCreate = Callable[[Any], Awaitable[None]] | None
_PreUpdate = Callable[[Any, Any], Awaitable[None]] | None
_PreDelete = Callable[[Any], Awaitable["ToolCallResult | None"]] | None


def _refuse_unless_admin(ctx: ToolContext | None, note: str) -> ToolCallResult | None:
    """``None`` when the caller may proceed, else a ``forbidden`` tool error carrying ``note``.

    The caller is the run's ``initiated_by`` under the floor's own predicate (:func:`primer.authz._role_allows`: an admin, or the
    internal ``system`` / ``trigger`` actors). A call that carries no ``ToolContext`` has no known role (the MCP endpoint
    dispatches handlers without one), so it is refused: this fails closed, never open.
    """
    if ctx is not None and _role_allows(ctx.initiated_by, "admin"):
        return None
    return _err(note, error_type="forbidden")


def _access_refusal(person: Person, access: Access, need: AccessLevel, what: str) -> ToolCallResult | None:
    """The answer when ``person`` holds less than ``need`` on ``access``; ``None`` when the level clears.

    A row the caller holds no level on answers exactly like a missing one (access-control spec 9); a level below
    ``need`` answers ``forbidden``.
    """
    try:
        require(person, access, need, what=what)
        return None
    except NotFoundError:
        return _err(f"{what} does not exist", error_type="not-found")
    except AccessDeniedError as exc:
        return _err(exc.message, error_type="forbidden")


def _owned_person(ctx: ToolContext | None) -> Person:
    """The person behind an owned-tool call: the run's initiator when a context is present, else the MCP request's actor."""
    return person_for_tool(ctx)


async def _usable_tools(registry: "ProviderRegistry", spelled_id: str, *, ctx: ToolContext | None) -> frozenset[str] | None:
    """The tools of the toolset the run's person may use: ``None`` every tool, a set only those (access-control P4 Task 2)."""
    from primer.access.tools import toolset_use

    return (await toolset_use(registry.storage_provider, _owned_person(ctx), [spelled_id]))[spelled_id]


async def _toolset_read_refusal(
    registry: "ProviderRegistry",
    spelled_id: str,
    *,
    ctx: ToolContext | None,
    not_found_note: str | None = None,
) -> ToolCallResult | None:
    """READ on the toolset row under the id the model spelled; ``None`` when it clears or there is no row to check.

    Reserved and built-in ids have no storage row, so the check skips them: there is no row whose access could be read. A
    row the caller holds no level on answers exactly like a missing one (access spec 9): the door's own not-found words
    (``not_found_note``) when the door has an idiom of its own, the plain "does not exist" otherwise.
    """
    row = await registry.storage_provider.get_storage(Toolset).get(canonical_toolset_id(spelled_id))
    if row is None:
        return None
    person = _owned_person(ctx)
    # A row the person holds no level on still opens to the tools it marks public (access-control P4 Task 2). The door passes, then lists, describes
    # or dispatches only those tools (``_usable_tools``): any other tool of the row is answered as one the toolset does not have.
    if level_of(person, row.access) is None and person.is_full_user and row.access.public_tools:
        return None
    try:
        require(person, row.access, AccessLevel.READ, what=f"Toolset {spelled_id!r}")
        return None
    except NotFoundError:
        return _err(not_found_note or f"Toolset {spelled_id!r} does not exist", error_type="not-found")
    except AccessDeniedError as exc:
        return _err(exc.message, error_type="forbidden")


def _crud_tools_for(
    *,
    entity_label: str,
    entity_label_plural: str,
    model_cls: type[Identifiable],
    storage_provider: "StorageProvider",
    on_create: _OnMutate = None,
    on_update: _OnMutate = None,
    on_delete: _OnMutate = None,
    required_role: str | None = None,
    owned: bool = False,
    grantable: bool = False,
    guards: CrudGuards | None = None,
    pre_create: _PreCreate = None,
    pre_update: _PreUpdate = None,
    cache_note: str | None = None,
    durable_refresh: bool = False,
    admin_when: Callable[[Any, Any | None], bool | str | None] | None = None,
    admin_note: str | None = None,
    delete_note: str | None = None,
    write_note: str | None = None,
    base_predicate: Predicate | None = None,
    access_of: Callable[[Any, ToolContext | None, AccessLevel], Awaitable[Any]] | None = None,
    pre_delete: _PreDelete = None,
    post_delete: _OnMutate = None,
    row_guard: Callable[[Any, ToolContext | None, bool], Awaitable[ToolCallResult | None]] | None = None,
    list_filter: Callable[[ToolContext | None], Awaitable[Predicate | None]] | None = None,
) -> dict[str, tuple[Tool, ToolHandler]]:
    """Build ``list/get/create/update/delete/find_<entity>`` tools.

    ``owned`` enforces the row's ``access`` the way the REST ``owned=True`` router does (access-control Phase 1): the caller
    is the run's ``initiated_by``; a list or find is confined to the caller's visibility predicate (an admin is unconfined);
    get needs ``read`` and answers a row the caller may not read exactly like a missing id; create stamps the caller as sole
    owner (an identity-less run stores an admin-managed row) and ignores any ``access`` in the body; update needs ``full``
    and keeps the stored access; delete needs ``owner``.

    ``guards`` declares what the entity's REST router guards (harness-managed rows, reserved ids, references that block a
    delete; see :mod:`primer.toolset._system_guards`); ``None`` is no guards.

    ``pre_create`` / ``pre_update`` are the entity's REST pre-write validators (the shared functions the router hooks also call):
    they run after the guards, before the write, as the router orders them. A refusal (:class:`EntityCheckError`) is answered as a
    typed error (``conflict`` or ``validation-error`` naming the field) and nothing is stored; ``None`` runs none.

    ``cache_note`` describes asynchronous cache refresh on writes. With ``durable_refresh``
    the post-write hook only publishes a hint: polling repairs a lost hint after cancellation.

    ``admin_when(entity, existing)`` marks the writes that only an admin CALLER may make although the tool's static ``required_role``
    is lower (``existing`` is ``None`` on a create): the handler checks the run's identity itself, because the tool manager's floor
    compares only the static role. It may answer the reason as a string (which then becomes the refusal message) instead of
    ``True``. A refusal is ``type=forbidden`` with that reason, or ``admin_note``, and nothing is stored; the note is also appended
    to the create and update descriptors so the agent knows the rule before it tries. Both must be given together.

    ``pre_delete(existing)`` is the entity's REST ``on_pre_delete`` work (a collection deletes its documents and vectors first): it runs
    after the guards and the reference check and BEFORE the row is deleted, so the row is the last thing to go. It may return a ready
    refusal (a :class:`ToolCallResult`, as the ``refuse_*`` guards do; ``None`` carries on). A refusal (:class:`EntityCheckError`) is a typed error; a :class:`ProviderError` (a vector store that cannot be reached) is
    ``type=provider-error``, a :class:`ConflictError` (a writer that will not stop) ``type=conflict``; either way the row is left alone.
    A delete with a ``pre_delete`` is several durable steps, so it is declared
    NOT interruptible (a Stop between them would leave a half-deleted entity).

    ``write_note`` is appended to the create AND update descriptors: a rule about what a write may set that the agent should read before
    it writes, for an entity whose pre-write check can refuse a field rule: ``type=forbidden`` (a collection's ``system`` flag) or
    ``type=validation-error`` (an agent's id and description, ticket 01a11c1c).

    ``row_guard(row, ctx, write)`` / ``list_filter(ctx)`` serve a kind that inherits its access from a parent row (a document
    from its collection), as the REST router's hooks of the same names do: the guard runs right after the row loads on get
    (``write=False``), update and delete (``write=True``) and answers a ready refusal or ``None``; the filter is ANDed into
    list and find (``None``: no filter).

    ``delete_note`` is appended to the delete descriptor only: what the agent should read before it acts, a consequence of removing the
    row or a refusal the delete answers (an artifact store that is active or still holds files, an agent or graph still in use).

    Create/update use a self-contained wrapper-model schema (built via
    ``_create_schema`` / ``_update_schema``) so the embedded ``$defs``
    resolve at the document root for validation, rather than a generic
    dict.
    """
    storage = storage_provider.get_storage(model_cls)
    cls_name = model_cls.__name__
    tools: dict[str, tuple[Tool, ToolHandler]] = {}
    hint = _hint(entity_label)
    guards = guards or CrudGuards(kind=entity_label)

    async def _visibility(ctx: ToolContext | None) -> Predicate | None:
        """The caller's list filter: owned rows by ``visible_predicate``, inherited rows by ``list_filter``."""
        if owned:
            found = visible_predicate(_owned_person(ctx))
        else:
            found = await list_filter(ctx) if list_filter is not None else None
        if base_predicate is None:
            return found
        return base_predicate if found is None else Predicate(left=base_predicate, op=Op.AND, right=found)

    async def _access_for(row: Any, ctx: ToolContext | None, need: AccessLevel) -> Any:
        """The access an owned check for ``need`` runs against: the row's own, or what ``access_of`` says (a refusal result is returned as is)."""
        return row.access if access_of is None else await access_of(row, ctx, need)

    # ---- list ---------------------------------------------------------
    async def _list_handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _PaginationArgs.model_validate(arguments)
            page = _parse_page(args)
            order_by = _parse_order_by(args.order_by)
        except (ValidationError, ValueError) as exc:
            if isinstance(exc, ValidationError):
                return _err_from_validation(exc)
            return _err(str(exc), error_type="bad-request")
        try:
            refuse_secret_fields(model_cls, order_by=order_by)
        except PrimerValidationError as exc:
            return _err(exc.message, error_type="validation-error")
        try:
            visibility = await _visibility(ctx)
            if visibility is None:
                response = await storage.list(page, order_by=order_by)
            else:
                response = await storage.find(visibility, page, order_by=order_by)
        except BadRequestError as exc:
            # A bad cursor (a forged one, or one that does not belong to this
            # request) is a client error, like the secret-field refusal above,
            # not a storage fault; answer it the same way (ticket 01a1212a nit).
            return _err(exc.message, error_type="validation-error")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok(response)

    tools[f"list_{entity_label_plural}"] = (
        make_tool(
            id=f"list_{entity_label_plural}",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose=(
                f"List {cls_name} rows as a page object (``items``, "
                "``length``, ``total``, ``next_cursor``)."
            ),
            when=(
                "Use when you need to browse or paginate this entity type; "
                f"not for one known id (use ``get_{entity_label}``) or a "
                f"predicate (use ``find_{entity_label_plural}``)."
            ),
            args_schema=_PaginationArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"offset": 0, "limit": 20},
                    returns=f"a page of {entity_label_plural}",
                )
            ],
            required_role=required_role,
        ),
        _list_handler,
    )

    # ---- get ----------------------------------------------------------
    async def _get_handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _GetByIdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        row = await storage.get(args.id)
        if row is None:
            return _err(
                f"{cls_name} {args.id!r} does not exist", error_type="not-found"
            )
        if owned:
            access = await _access_for(row, ctx, AccessLevel.READ)
            if isinstance(access, ToolCallResult):
                return access
            denied = _access_refusal(_owned_person(ctx), access, AccessLevel.READ, f"{cls_name} {args.id!r}")  # type: ignore[attr-defined]
            if denied is not None:
                return denied
        if row_guard is not None:
            denied = await row_guard(row, ctx, False)
            if denied is not None:
                return denied
        return _ok(row)

    tools[f"get_{entity_label}"] = (
        make_tool(
            id=f"get_{entity_label}",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose=f"Fetch one {cls_name} by ``id``; returns the full entity.",
            when="Use when you know the exact id; returns ``type=not-found`` otherwise.",
            args_schema=_GetByIdArgs.model_json_schema(),
            examples=[
                ToolExample(args={"id": hint.sample_id}, returns=f"the {entity_label}")
            ],
            required_role=required_role,
        ),
        _get_handler,
    )

    # ---- create -------------------------------------------------------
    async def _create_handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        body = arguments.get("entity")
        if body is None:
            return _err(
                "missing required argument 'entity'", error_type="bad-request"
            )
        try:
            entity = model_cls.model_validate(body)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if owned:
            # The run's initiator owns the new row; a body-level ``access`` is ignored, and an
            # identity-less run (admin / system) stores the row admin-managed.
            person = _owned_person(ctx)
            entity.access = Access.owned_by(person.user_id) if person.user_id is not None else Access()  # type: ignore[attr-defined]
        elif grantable:
            entity.access = Access()  # type: ignore[attr-defined]  # a new profile or provider is private; the body's access is ignored
        reason = admin_when(entity, None) if admin_when is not None else None
        if reason:
            denied = _refuse_unless_admin(ctx, reason if isinstance(reason, str) else admin_note or "this write requires the admin role")
            if denied is not None:
                return denied
        refusal = refuse_create(guards, entity)
        if refusal is not None:
            return refusal
        try:
            check_text_caps(entity, None)
        except EntityCheckError as exc:               # the REST twin is a 422
            return _err(exc.tool_message(), error_type=exc.tool_error_type)
        # A create has nothing stored to restore a mask from: get_* then create_* under a new id (copy a provider) would store the masks as the values.
        try:
            refuse_served_masks(entity)
        except PrimerValidationError as exc:          # the REST twin is a 422
            return _err(exc.message, error_type="validation-error")
        if pre_create is not None:
            try:
                # A hook that says it takes the person (an agent's or graph's reference checks) is asked as the caller: the saver is checked.
                await pre_create(entity, **({"person": _owned_person(ctx)} if getattr(pre_create, "takes_person", False) else {}))
            except EntityCheckError as exc:
                return _err(exc.tool_message(), error_type=exc.tool_error_type)
        existing = await storage.get(entity.id)
        if existing is not None:
            return _err(
                f"{cls_name} with id {entity.id!r} already exists",
                error_type="conflict",
            )
        try:
            created = await storage.create(entity)
        except (ConflictError, PrimerError) as exc:
            return _err_from_primer(exc, error_type="storage-error")
        if on_create is not None:
            await on_create(created.id)
        return _ok(created)

    create_when = (
        "Use when adding a new row; duplicate id returns "
        "``type=conflict``, a bad body returns ``type=validation-error``. "
        "A body that carries a mask a ``get_`` served (copying a row under a new id) "
        "returns ``type=validation-error`` too: send the real secrets."
    )
    if pre_create is not None:
        create_when += (
            " The same semantic checks as the REST route run before the write: a body the route would refuse "
            "(a clash with a stored row, an unknown reference, an invalid config) returns ``type=conflict`` or "
            "``type=validation-error`` naming the field, and nothing is stored."
        )

    if cache_note:
        create_when += " " + cache_note
    if admin_when is not None and admin_note:
        create_when += f" {admin_note}"
    if write_note:
        create_when += f" {write_note}"

    tools[f"create_{entity_label}"] = (
        make_tool(
            id=f"create_{entity_label}",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose=(
                f"Create a new {cls_name} from the full ``entity`` body; "
                "the ``id`` must be unique."
            ),
            when=create_when,
            args_schema=_create_schema(model_cls),
            examples=[
                ToolExample(
                    args={"entity": hint.create_body},
                    returns=f"the stored {entity_label}",
                )
            ],
            required_role=required_role,
        ),
        _create_handler,
    )

    # ---- update -------------------------------------------------------
    async def _update_handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        entity_id = arguments.get("id")
        body = arguments.get("entity")
        if not entity_id:
            return _err("missing required argument 'id'", error_type="bad-request")
        if body is None:
            return _err(
                "missing required argument 'entity'", error_type="bad-request"
            )
        if isinstance(body, dict) and not body.get("id"):
            body = {**body, "id": entity_id}
        try:
            entity = model_cls.model_validate(body)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if entity.id != entity_id:
            return _err(
                f"path id {entity_id!r} does not match body id {entity.id!r}",
                error_type="conflict",
            )
        existing = await storage.get(entity_id)
        if existing is None:
            return _err(
                f"{cls_name} {entity_id!r} does not exist", error_type="not-found"
            )
        if owned:
            access = await _access_for(existing, ctx, AccessLevel.FULL)
            if isinstance(access, ToolCallResult):
                return access
            denied = _access_refusal(_owned_person(ctx), access, AccessLevel.FULL, f"{cls_name} {entity_id!r}")  # type: ignore[attr-defined]
            if denied is not None:
                return denied
            # The stored access is kept, whatever the body sent.
            entity.access = existing.access  # type: ignore[attr-defined]
        elif grantable:
            entity.access = existing.access  # type: ignore[attr-defined]  # an edit never resets a use grant
        if row_guard is not None:
            denied = await row_guard(existing, ctx, True)
            if denied is not None:
                return denied
        try:
            reason = admin_when(entity, existing) if admin_when is not None else None
        except PrimerValidationError as exc:          # a check that restores a served mask to decide who may write (update_toolset) answers a refusal too
            return _err(exc.message, error_type="validation-error")
        if reason:
            denied = _refuse_unless_admin(ctx, reason if isinstance(reason, str) else admin_note or "this write requires the admin role")
            if denied is not None:
                return denied
        refusal = refuse_update(guards, entity, existing)
        if refusal is not None:
            return refusal
        # get_* serves every SecretStr masked and this is a full replace, so a caller that reads a row and writes it
        # back (an agent changing one field) would store the mask as the credential. The REST routers run the same
        # helper as an on_pre_update hook; a secret the caller really changed still replaces the stored one.
        try:
            preserve_masked_secrets(entity, existing)
        except PrimerValidationError as exc:          # a served mask that cannot be restored (another host or user): the REST twin is a 422
            return _err(exc.message, error_type="validation-error")
        try:
            check_text_caps(entity, existing)
        except EntityCheckError as exc:               # the REST twin is a 422
            return _err(exc.tool_message(), error_type=exc.tool_error_type)
        if pre_update is not None:
            try:
                await pre_update(
                    entity, existing, **({"person": _owned_person(ctx)} if getattr(pre_update, "takes_person", False) else {}),
                )
            except EntityCheckError as exc:
                return _err(exc.tool_message(), error_type=exc.tool_error_type)
        try:
            if owned or grantable:
                # Guarded on the stored sharing's rev (a share changed meanwhile is a conflict, never a resurrected grant).
                updated = await update_keeping_access(storage, entity, existing, what=f"{cls_name} {entity_id!r}")
            else:
                updated = await storage.update(entity)
        except ConflictError as exc:
            return _err(str(exc), error_type="conflict")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        if on_update is not None:
            await on_update(updated.id)
        return _ok(updated)

    update_when = (
        "Use when overwriting a whole row; the body ``id`` must "
        "equal the path ``id``. Unknown id returns ``type=not-found``. "
        "A secret field the matching ``get_`` served masked and you send "
        "back unchanged keeps its stored value, but only for the same origin (scheme, host and port): "
        "when any of them changes (or the user of a URL password), "
        "the mask is refused with ``type=validation-error`` (\"re-enter the secret\") "
        "and nothing is stored; send the secret itself to move it."
    )
    if on_update is not None and cache_note is None:
        update_when += (
            " Mutating provider/toolset/vector-store rows invalidates the "
            "matching cached adapter immediately."
        )
    if pre_update is not None:
        update_when += (
            " The same semantic checks as the REST route run before the write: a body the route would refuse returns "
            "``type=conflict`` or ``type=validation-error`` naming the field, and the stored row is unchanged."
        )
    if cache_note is not None:
        update_when += " " + cache_note
    if admin_when is not None and admin_note:
        update_when += f" {admin_note}"
    if write_note:
        update_when += f" {write_note}"

    tools[f"update_{entity_label}"] = (
        make_tool(
            id=f"update_{entity_label}",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose=(
                f"Replace an existing {cls_name}; pass ``id`` and the full "
                "``entity`` (replaces, does not patch)."
            ),
            when=update_when,
            args_schema=_update_schema(model_cls),
            examples=[
                ToolExample(
                    args={"id": hint.sample_id, "entity": hint.create_body},
                    returns=f"the updated {entity_label}",
                )
            ],
            required_role=required_role,
            # An entity with an ``on_update`` hook is a row write and then the hook that drops the cached adapter: a
            # Stop that cancelled in between would leave the adapter built from the old row. A Stop waits for the
            # call. Without a hook it is one statement in one transaction.
            interruptible=on_update is None or durable_refresh,
        ),
        _update_handler,
    )

    # ---- delete -------------------------------------------------------
    async def _delete_handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _DeleteByIdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # A reserved id is protected whether or not a row exists, so this runs before the lookup (REST's on_pre_delete_id).
        refusal = refuse_delete_id(guards, args.id)
        if refusal is not None:
            return refusal
        existing = await storage.get(args.id)
        if existing is None:
            return _err(
                f"{cls_name} {args.id!r} does not exist", error_type="not-found"
            )
        if owned:
            access = await _access_for(existing, ctx, AccessLevel.OWNER)
            if isinstance(access, ToolCallResult):
                return access
            denied = _access_refusal(_owned_person(ctx), access, AccessLevel.OWNER, f"{cls_name} {args.id!r}")  # type: ignore[attr-defined]
            if denied is not None:
                return denied
        if row_guard is not None:
            denied = await row_guard(existing, ctx, True)
            if denied is not None:
                return denied
        refusal = refuse_delete(guards, existing)
        if refusal is None:
            refusal = await refuse_delete_if_referenced(guards, existing, storage_provider, person_for_tool(ctx))
        if refusal is not None:
            return refusal
        if pre_delete is not None:
            try:
                refusal = await pre_delete(existing)
                if refusal is not None:
                    return refusal
            except EntityCheckError as exc:
                return _err(exc.tool_message(), error_type=exc.tool_error_type)
            except ConflictError as exc:
                return _err_from_primer(exc, error_type="conflict")
            except ProviderError as exc:
                return _err_from_primer(exc, error_type="provider-error")
            except PrimerError as exc:
                return _err_from_primer(exc, error_type="storage-error")
        try:
            await storage.delete(args.id)
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        if on_delete is not None:
            await on_delete(args.id)
        if post_delete is not None:
            await post_delete(args.id)
        return _ok({"deleted": True, "id": args.id})

    delete_when = (
        "Use when removing a row; unknown id returns ``type=not-found``."
    )
    if on_delete is not None and cache_note is None:
        delete_when += (
            " Deleting provider/toolset/vector-store rows invalidates the "
            "matching cached adapter immediately."
        )
    if cache_note is not None:
        delete_when += " " + cache_note
    if delete_note is not None:
        delete_when += " " + delete_note

    tools[f"delete_{entity_label}"] = (
        make_tool(
            id=f"delete_{entity_label}",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose=f"Delete a {cls_name} by ``id``; returns ``{{deleted, id}}``.",
            when=delete_when,
            args_schema=_DeleteByIdArgs.model_json_schema(),
            examples=[
                ToolExample(args={"id": hint.sample_id}, returns="deletion ack")
            ],
            required_role=required_role,
            interruptible=(on_delete is None or durable_refresh) and pre_delete is None and post_delete is None,   # as update_: the row delete, then the hook; a pre_delete is more steps
        ),
        _delete_handler,
    )

    # ---- find ---------------------------------------------------------
    async def _find_handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _FindArgs.model_validate(arguments)
            page = _parse_page(args)
            order_by = _parse_order_by(args.order_by)
            predicate: Predicate | None = None
            if args.predicate is not None:
                predicate = Predicate.model_validate(args.predicate)
        except (ValidationError, ValueError) as exc:
            if isinstance(exc, ValidationError):
                return _err_from_validation(exc)
            return _err(str(exc), error_type="bad-request")
        try:
            refuse_secret_fields(model_cls, predicate=predicate, order_by=order_by)
        except PrimerValidationError as exc:
            return _err(exc.message, error_type="validation-error")
        visibility = await _visibility(ctx)
        if visibility is not None:
            predicate = (
                Predicate(left=predicate, op=Op.AND, right=visibility)
                if predicate is not None else visibility
            )
        try:
            response = await storage.find(predicate, page, order_by=order_by)
        except BadRequestError as exc:
            # A bad cursor / untranslatable predicate is a client error, like
            # the secret-field refusal above, not a storage fault (nit).
            return _err(exc.message, error_type="validation-error")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok(response)

    tools[f"find_{entity_label_plural}"] = (
        make_tool(
            id=f"find_{entity_label_plural}",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose=(
                f"Find {cls_name} rows matching a predicate tree; same "
                f"pagination as ``list_{entity_label_plural}``."
            ),
            when=(
                "Use when filtering by field values; pass ``predicate=null`` "
                f"to match all (equivalent to ``list_{entity_label_plural}``)."
            ),
            args_schema=_FindArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "id"},
                            "op": "=",
                            "right": {"kind": "value", "value": hint.sample_id},
                        }
                    },
                    returns="rows whose id equals the sample",
                )
            ],
            required_role=required_role,
        ),
        _find_handler,
    )

    if hint.create_body:
        model_cls.model_validate(hint.create_body)  # fail fast on a bad example body

    return tools


# ===========================================================================
# Provider-specific extras: fetch_models
# ===========================================================================


class _ProviderIdArgs(BaseModel):
    """Reference to a provider row by id."""

    provider_id: str = Field(
        ..., min_length=1, description="Id of the provider row to query."
    )


def _fetch_models_tool(
    *,
    label: str,
    pretty: str,
    registry: "ProviderRegistry",
    fetch_method: str | None = None,
    fetch_models: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    registered_models: str = "the configured ``models`` field on the provider row",
) -> tuple[str, tuple[Tool, ToolHandler]]:
    """Build a ``fetch_<label>_models`` tool."""

    if (fetch_method is None) == (fetch_models is None):
        raise ValueError("supply exactly one model-list fetch strategy")

    async def _handler(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            args = _ProviderIdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        try:
            if fetch_models is not None:
                payload = await fetch_models(args.provider_id)
            else:
                adapter = await getattr(registry, fetch_method)(args.provider_id)
                models = await adapter.list_models()
                payload = {"models": list(models)}
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="provider-error")
        except AttributeError:
            logger.exception(
                "%s provider model-list integration raised AttributeError",
                pretty,
                extra={"provider_id": args.provider_id},
            )
            return _err(
                f"{pretty} provider {args.provider_id!r} could not list models "
                "because its model-list integration is unavailable.",
                error_type="provider-error",
            )
        return _ok(payload)

    name = f"fetch_{label}_models"
    return name, (
        make_tool(
            id=name,
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose=(
                f"Fetch the live model list reported by a configured "
                f"{pretty} provider."
            ),
            when=(
                "Use when you need the model identifiers the provider "
                "currently exposes; differs from "
                f"{registered_models} (what the app is permitted to send) "
                f"and from ``get_{label}`` (the stored "
                "config row)."
            ),
            args_schema=_ProviderIdArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"provider_id": "anthropic-1"},
                    returns="the provider's available model catalogue",
                )
            ],
            required_role="admin",
        ),
        _handler,
    )


# ===========================================================================
# Toolset extras: list_toolset_tools, call_tool
# ===========================================================================


# Neither tool takes a ``principal`` argument (pivot P1). An MCP toolset's
# OAuth sign-in is shared by every caller, and the provider is handed only the
# principal the dispatch layer put on the run's context
# (``ToolContext.principal``). An extra model-supplied ``principal`` key is
# ignored, as any unknown key is.
class _ToolsetIdArgs(BaseModel):
    toolset_id: str = Field(
        ..., min_length=1, description="Id of the toolset to query."
    )


class _CallToolArgs(BaseModel):
    tool: str = Field(
        ...,
        min_length=1,
        description=(
            "The scoped_id the tool to run is listed under: '<toolset_id>__<tool>' "
            "as describe_tool and list_toolset_tools give it, for example "
            "'misc__get_datetime'."
        ),
    )
    arguments: dict[str, Any] = Field(
        default_factory=dict, description="Argument object for the call."
    )


def _list_toolset_tools_tool(
    registry: "ProviderRegistry",
) -> tuple[str, tuple[Tool, ToolHandler]]:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _ToolsetIdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # READ on the toolset row: a row the run holds no level on answers exactly like a missing one (access spec 9).
        refusal = await _toolset_read_refusal(registry, args.toolset_id, ctx=ctx)
        if refusal is not None:
            return refusal
        usable = await _usable_tools(registry, args.toolset_id, ctx=ctx)
        try:
            provider = await registry.get_toolset(args.toolset_id)
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="provider-error")
        tools_out: list[dict[str, Any]] = []
        # The run's own principal, as call_tool hands its inner provider (never one from the arguments).
        try:
            principal = ctx.principal if ctx is not None else None
            async for tool in provider.list_tools(principal=principal):
                if usable is None or tool.id in usable:
                    tools_out.append(tool.model_dump(mode="json"))
        except McpSignInRequiredError as exc:
            return _err(str(exc), error_type="sign-in-required")
        return _ok({"tools": tools_out})

    return "list_toolset_tools", (
        make_tool(
            id="list_toolset_tools",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose="Enumerate the tools a toolset currently exposes.",
            when=(
                "Use when you want to discover what a toolset offers "
                "before dispatching to it via ``call_tool``. Calls the "
                "live provider, so OAuth-protected MCP toolsets may return "
                "``is_error=true`` ``type=sign-in-required``."
            ),
            args_schema=_ToolsetIdArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"toolset_id": "system"},
                    returns=(
                        "``{'tools': [Tool, ...]}`` where each Tool carries "
                        "its id, description, schema, and toolset_id"
                    ),
                )
            ],
            required_role="user",
        ),
        _handler,
    )


def _toolset_auth_status_tool(
    *,
    storage_provider: "StorageProvider",
    oauth: "ToolsetOAuthService | None",
    built_in_ids: frozenset[str],
) -> tuple[str, tuple[Tool, ToolHandler]]:
    storage = storage_provider.get_storage(Toolset)

    async def _handler(arguments: dict[str, Any], *, ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _ToolsetIdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)

        if args.toolset_id in built_in_ids:
            status = ToolsetAuthStatus(
                toolset_id=args.toolset_id,
                mode="none",
                state="not_applicable",
            )
            return _ok(status.model_dump(mode="json"))

        toolset = await storage.get(args.toolset_id)
        if toolset is None:
            return _err(
                f"Toolset {args.toolset_id!r} does not exist",
                error_type="not-found",
            )
        # The run's person's own sign-in (the shared one for client credentials), for a person who may use the toolset: one who may not
        # gets exactly the missing answer (access-control P5 Task 3).
        person = _owned_person(ctx)
        from primer.access.tools import may_use_toolset

        if not await may_use_toolset(storage_provider, person, args.toolset_id):
            return _err(
                f"Toolset {args.toolset_id!r} does not exist",
                error_type="not-found",
            )
        if oauth is None:
            return _err(
                "the MCP OAuth service is unavailable in this process",
                error_type="unavailable",
            )
        status = await oauth.status(toolset, person)
        return _ok(status.model_dump(mode="json"))

    name = "get_toolset_auth_status"
    return name, (
        make_tool(
            id=name,
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose=(
                "Read a toolset's sign-in status for the person this run "
                "acts for: connected, needs_sign_in, error or "
                "not_applicable, with the reason and expiry."
            ),
            when=(
                "Use when a tool of an MCP toolset failed with 'needs the "
                "person this run acts for to sign in' or 'needs an operator "
                "to reconnect it', or before relying on an OAuth-protected "
                "MCP toolset. Read-only: the person connects a browser "
                "sign-in for themselves in the console (Toolsets > the "
                "toolset > Connect); a client-credentials sign-in is "
                "connected by someone with full access on the toolset."
            ),
            args_schema=_ToolsetIdArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"toolset_id": "github-mcp"},
                    returns="the person's sign-in mode, state, reason and expiry, and per_user",
                )
            ],
            required_role="user",
        ),
        _handler,
    )


# How long ``call_tool`` keeps a toolset's listing, per toolset id and principal string, before it lists again: the lookup runs on every call, and
# an MCP toolset's listing is a ``tools/list`` round trip (a stdio one may start a process). A name the kept listing does not have is listed again at
# once, so a tool the toolset gained meanwhile is found; a tool it lost meanwhile fails at the call, as before the lookup existed.
CALL_TOOL_LISTING_TTL_S = 30.0

# The most listings kept at once (one per toolset and principal string); past it the expired ones go, then the oldest.
_LISTINGS_KEPT = 256

# How many of a toolset's tool names an unknown-tool answer lists (``describe_tool`` names the same number).
_UNKNOWN_TOOL_NAMES_LISTED = 30


class _ListingCache:
    """The listings ``call_tool`` made, keyed ``(toolset id, principal string)``, each kept :data:`CALL_TOOL_LISTING_TTL_S` seconds."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str | None], tuple[float, dict[str, Tool]]] = {}

    def get(self, key: tuple[str, str | None]) -> dict[str, Tool] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry[0] <= time.monotonic():
            del self._entries[key]
            return None
        return entry[1]

    def put(self, key: tuple[str, str | None], tools: dict[str, Tool]) -> None:
        now = time.monotonic()
        self._entries.pop(key, None)
        if len(self._entries) >= _LISTINGS_KEPT:
            for stale in [k for k, (expires, _) in self._entries.items() if expires <= now]:
                del self._entries[stale]
            while len(self._entries) >= _LISTINGS_KEPT:
                del self._entries[next(iter(self._entries))]
        self._entries[key] = (now + CALL_TOOL_LISTING_TTL_S, tools)


async def _listed_tool(
    provider: Any, *, toolset_id: str, tool_name: str, ctx: ToolContext | None, cache: _ListingCache,
    allowed: frozenset[str] | None = None,
) -> Tool | ToolCallResult:
    """The descriptor ``provider`` lists for ``tool_name``, or the refusal ``call_tool`` answers instead (audit G6-8).

    The listing is made as the run's own principal string (``ctx.principal``, the one the call itself is made with) and kept in ``cache`` for
    :data:`CALL_TOOL_LISTING_TTL_S`. It is bounded by the clock a turn gives the same listing (``tool_listing.TURN_TOOLSET_LIST_TIMEOUT_S``, read at
    call time; generous because a stdio MCP server's cold start takes tens of seconds), and the listing's async generator is closed however the
    iteration ends. A name the toolset does not list is ``not-found``, naming the toolset's first tool ids; a toolset that needs a sign-in is
    ``sign-in-required`` (as ``list_toolset_tools`` answers it); one that fails to list (with a primer error or a bare exception, as
    ``list_toolset_entries`` reads them) or does not answer in time is ``provider-error``. :class:`AuthRequiredError` propagates: its consent URL is
    for the person, as for ``describe_tool``.
    """
    principal = ctx.principal if ctx is not None else None
    key = (toolset_id, principal)
    kept = cache.get(key)
    if kept is not None and tool_name in kept and (allowed is None or tool_name in allowed):
        return kept[tool_name]
    # Function-local: the turn's listing module is read at call time so a test can lower its clock.
    from primer.agent import tool_listing

    timeout_s = tool_listing.TURN_TOOLSET_LIST_TIMEOUT_S
    try:
        async with asyncio.timeout(timeout_s):
            async with contextlib.aclosing(provider.list_tools(principal=principal)) as stream:
                listed = {tool.id: tool async for tool in stream}
    except AuthRequiredError:
        raise
    except McpSignInRequiredError as exc:
        return _err(str(exc), error_type="sign-in-required")
    except NotFoundError as exc:
        # A "not found" from the listing is the toolset failing, not an unknown tool or toolset (``list_toolset_entries`` reads it the same way).
        return _err(f"toolset {toolset_id!r} could not list its tools: {exc.message}", error_type="provider-error")
    except PrimerError as exc:
        return _err_from_primer(exc, error_type="provider-error")
    except TimeoutError:
        return _err(f"toolset {toolset_id!r} did not list its tools within {timeout_s:g} seconds", error_type="provider-error")
    except Exception as exc:  # noqa: BLE001 - an adapter that fails with a bare exception is a provider failure to the caller
        return _err(f"toolset {toolset_id!r} could not list its tools: {type(exc).__name__}: {exc}", error_type="provider-error")
    cache.put(key, listed)
    # Only the tools the person may use are said to exist (access-control P4 Task 2): a sibling of a public tool is answered as missing, and its name is not offered.
    if allowed is not None:
        listed = {name: tool for name, tool in listed.items() if name in allowed}
    if tool_name in listed:
        return listed[tool_name]
    names = ", ".join(sorted(listed)[:_UNKNOWN_TOOL_NAMES_LISTED])
    return _err(f"no tool {tool_name!r} in toolset {toolset_id!r}; its tools: {names}", error_type="not-found")


# The scope separator, spelled the way ``primer.agent.tool_manager`` spells it: a bare
# tool id may not contain it, so the LAST occurrence in a scoped id is the boundary
# (a toolset id may contain it).
_SCOPED_TOOL_SEP = "__"
_SCOPED_TOOL_EXPECTED_FORM = (
    "tool must be '<toolset_id>__<tool>', for example 'misc__get_datetime'"
)


def _call_tool_scoped(arguments: dict[str, Any]) -> tuple[str | None, ToolCallResult | None]:
    """(The scoped id a ``call_tool`` call names, a tool error, or both None).

    The advertised shape is one ``tool``; a legacy call that still spells
    ``toolset_id`` and ``tool_name`` and no ``tool`` is normalised to the
    same id, so user-written prompts and old transcripts keep working (it is
    not advertised in the schema). Both shapes at once with conflicting
    values is a tool error. An empty ``tool`` is the expected-form tool
    error; a ``tool`` that is not a string yields no name here and fails
    the schema's validation instead.
    """
    tool = arguments.get("tool")
    legacy_toolset = arguments.get("toolset_id")
    legacy_tool_name = arguments.get("tool_name")
    legacy = (
        isinstance(legacy_toolset, str) and isinstance(legacy_tool_name, str)
    )
    if isinstance(tool, str) and legacy:
        spelled = f"{legacy_toolset}{_SCOPED_TOOL_SEP}{legacy_tool_name}"
        if spelled != tool:
            return None, _err(
                f"conflicting shapes: 'tool' is {tool!r} but "
                f"toolset_id/tool_name spell {spelled!r}; send one shape; "
                f"{_SCOPED_TOOL_EXPECTED_FORM}",
                error_type="bad-request",
            )
    if isinstance(tool, str):
        if not tool:
            return None, _err(_SCOPED_TOOL_EXPECTED_FORM, error_type="bad-request")
        return tool, None
    if tool is None and legacy:
        return f"{legacy_toolset}{_SCOPED_TOOL_SEP}{legacy_tool_name}", None
    return None, None


def _call_tool_tool(
    registry: "ProviderRegistry",
    approval_resolver: "ApprovalResolver | None" = None,
) -> tuple[str, tuple[Tool, ToolHandler]]:
    # The listings the inner-tool lookup made, for this toolset build (one per app): see ``_listed_tool``.
    listings = _ListingCache()

    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult | Yielded:
        raw = arguments if isinstance(arguments, dict) else {}
        scoped, shape_error = _call_tool_scoped(raw)
        if shape_error is not None:
            return shape_error
        if scoped is not None:
            raw = {**raw, "tool": scoped}
        try:
            args = _CallToolArgs.model_validate(raw)
        except ValidationError as exc:
            return _err_from_validation(exc)

        # The scoped id the model spelled, split at the LAST separator (a bare tool id may not contain it, a
        # toolset id may): a value with no separator, or an empty side, is a tool error naming the expected form.
        head, _sep, tail = args.tool.rpartition(_SCOPED_TOOL_SEP)
        if not head or not tail:
            return _err(_SCOPED_TOOL_EXPECTED_FORM, error_type="bad-request")

        # The toolset as the platform knows it. The registry runs ONE provider for a retired id and its current one (``_system`` is ``system``), so
        # everything decided below is about the tool that RUNS: the approval policy, the role message, the park the card and the resume read. Looked up
        # under the id the model spelled, a policy on ``system::x`` let ``call_tool(tool="_system__x")`` run the same tool ungated.
        toolset_id = canonical_toolset_id(head)
        listed_name = tail

        # READ on the toolset row, BEFORE the dispatch: a run holding no level on the toolset never reaches its inner
        # provider (access spec 9). The registry answers the missing row under this same canonical id.
        refusal = await _toolset_read_refusal(registry, toolset_id, ctx=ctx)
        if refusal is not None:
            return refusal
        usable = await _usable_tools(registry, toolset_id, ctx=ctx)

        try:
            provider = await registry.get_toolset(toolset_id)
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="provider-error")

        # The inner tool, as the toolset LISTS it, before anything is decided about it (audit G6-8). An unknown name used to reach the role
        # check, where it fails closed to ``admin``: a user-role run that mistyped a tool was told it "requires the 'admin' role", and a policy
        # was looked up on a name nothing runs. Everything below (the role, the gate, the park, the dispatch) uses the LISTED name.
        listed = await _listed_tool(provider, toolset_id=toolset_id, tool_name=listed_name, ctx=ctx, cache=listings, allowed=usable)
        if isinstance(listed, ToolCallResult):
            return listed
        tool_name = listed.id

        # The INNER tool's role, against the run's principal (pivot P1). This tool is role user, and the tool manager's RBAC floor only
        # ever sees it, never the tool it runs: without this check a user-role run reaches every admin tool through it. It runs BEFORE
        # the approval gate, so a call the run may not make never draws an approval card an admin could approve on its behalf. A call
        # with no context (or a context that names no initiator) ranks as an ordinary user (``run_principal``).
        refusal = inner_role_refusal(
            provider, toolset_id=toolset_id, tool_name=tool_name, ctx=ctx,
        )
        if refusal is not None:
            return refusal

        # Approval gate - enforced BEFORE dispatch so a gated tool invoked
        # through this meta-dispatch path cannot bypass the operator's
        # ToolApprovalPolicy. Mirrors the agent-loop dispatch gate
        # (primer.agent.tool_manager): resolve the policy for the INNER
        # (toolset_id, tool_name), evaluate it, and on a "required" verdict
        # park for approval by yielding ``_approval`` exactly as the agent
        # loop does. The resume path re-dispatches the inner tool via its
        # owning toolset provider (see resume_call_tool_dispatch) on
        # approve, or returns an error on reject/timeout/cancel.
        #
        # ``ctx`` is None only when there is no session/chat to park onto
        # (e.g. an out-of-loop dispatch, or the MCP endpoint). Without a park
        # surface we cannot safely run a gated tool, so fail closed with an
        # error rather than bypass the gate. The gate is EVALUATED first, as
        # the MCP endpoint's own gate does (no agent, no session): a
        # conditional policy that lets this call through (the shipped Rego
        # gate on create_toolset passes an http or sse body) must not refuse
        # it here while the direct door runs it (review of #860, R860-3).
        if approval_resolver is not None and ctx is None:
            policy = await approval_resolver.find(
                toolset_id=toolset_id, tool_name=tool_name,
            )
            verdict = None
            if policy is not None and policy.enabled:
                verdict = await evaluate_approval_gate(
                    policy=policy,
                    context=ApprovalContext(
                        tool_name=tool_name, toolset_id=toolset_id, arguments=args.arguments or {},
                        agent_id=None, session_id=None, chat_id=None, requested_at=datetime.now(UTC),
                        # The MCP caller acting directly, as the MCP endpoint's own gate names it.
                        identity=await tool_identity(None, registry.storage_provider),
                    ),
                    provider_registry=registry,
                )
            if verdict is not None and verdict.required:
                return _err(
                    f"tool {tool_name!r} in toolset "
                    f"{toolset_id!r} requires approval but there is "
                    "no session or chat to park for it; invoke it through "
                    "an agent session or chat.",
                    error_type="approval-required",
                )
        if approval_resolver is not None and ctx is not None:
            policy = await approval_resolver.find(
                toolset_id=toolset_id, tool_name=tool_name,
            )
            if policy is not None and policy.enabled:
                approval_ctx = ApprovalContext(
                    tool_name=tool_name,
                    toolset_id=toolset_id,
                    arguments=args.arguments or {},
                    # The run's agent, as the direct gate reads it off the bound session (the manager put it on the context): a Rego or
                    # LLM-judge policy keyed on ``input.agent_id`` decides the call through the door as it decides the direct one (G6-7).
                    agent_id=ctx.agent_id,
                    session_id=ctx.session_id,
                    chat_id=ctx.chat_id,
                    requested_at=datetime.now(UTC),
                    # The run's person and actor, as the direct gate builds them (P4 Task 1).
                    identity=await tool_identity(ctx, registry.storage_provider),
                )
                verdict = await evaluate_approval_gate(
                    policy=policy,
                    context=approval_ctx,
                    provider_registry=registry,
                )
                if verdict.required:
                    # Lazy import: avoids a circular import with
                    # primer.graph (which imports primer.agent.tool_manager,
                    # a sibling of this dispatch path, at package-init
                    # time). See primer.graph._node_identity's docstring.
                    from primer.graph._node_identity import (
                        current_graph_node_id,
                    )

                    session_or_chat = (
                        ctx.session_id or ctx.chat_id or "unknown"
                    )
                    # Raise YieldToWorker directly (rather than returning a
                    # Yielded sentinel) so the parked tool_name stays
                    # ``_approval``: the InternalToolsetProvider would
                    # otherwise re-stamp a returned Yielded with this tool's
                    # own name (``call_tool``), and the worker resume path
                    # keys the approval re-dispatch on ``_approval``. This is
                    # exactly how the agent loop parks for approval.
                    # 01a0518f: fold in the ambient graph node instance id
                    # the same way tool_manager.py's approval gate does -
                    # see that call site's comment for the full rationale.
                    node_scope = current_graph_node_id()
                    event_key = (
                        f"tool_approval:{session_or_chat}:{node_scope}:"
                        f"{ctx.tool_call_id}"
                        if node_scope is not None
                        else f"tool_approval:{session_or_chat}:"
                        f"{ctx.tool_call_id}"
                    )
                    raise YieldToWorker(
                        Yielded(
                            tool_name="_approval",
                            event_key=event_key,
                            timeout=policy.timeout_seconds,
                            # The one shared builder: it stamps who may
                            # decide the gate (``approvers``), which this
                            # park used to leave out, so the respond route
                            # and the channel inbox could not enforce it.
                            resume_metadata=approval_resume_metadata(
                                policy=policy,
                                verdict=verdict,
                                original_call={
                                    "id": ctx.tool_call_id,
                                    "name": tool_name,
                                    "arguments": args.arguments or {},
                                },
                                # Inner call re-dispatched via the owning
                                # toolset provider on approve (not the agent
                                # tool surface, which may not list this tool).
                                # No principal: the re-run takes the run's own,
                                # never one stored with the park.
                                via_call_tool={
                                    "toolset_id": toolset_id,
                                    "tool_name": tool_name,
                                },
                                # The card filters the INNER call's arguments by the INNER tool's allowlist (design 01a11cd3-66b0), read off the
                                # descriptor the lookup above listed.
                                preview=resolve_preview(
                                    policy=policy, tool=listed, arguments=args.arguments,
                                    baseline=await card_baseline_of(
                                        approval_resolver, toolset_id=toolset_id, tool_name=tool_name, arguments=args.arguments,
                                    ),
                                ),
                            ),
                        ),
                        tool_call_id=ctx.tool_call_id,
                    )

        # The caller's own context goes to the inner tool, unchanged: a pausing tool parks under THIS call's id, an owner-dependent tool
        # sees the run's identity, and the provider's principal is the context's (never one a model chose). A pause propagates.
        try:
            result = await dispatch_inner_tool(
                provider=provider,
                toolset_id=toolset_id,
                tool_name=tool_name,
                arguments=args.arguments,
                ctx=ctx,
                storage_provider=registry.storage_provider,
            )
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="tool-call-error")
        return ToolCallResult(
            output=result.output,
            is_error=result.is_error,
            extended=result.extended,
        )

    return "call_tool", (
        make_tool(
            id="call_tool",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose="Meta-dispatch: invoke any tool from any toolset by id.",
            when=(
                "Use when you have discovered a tool via "
                "``list_toolset_tools`` and want to execute it without "
                "going through the dedicated agent toolset wiring. The "
                "dispatched tool's own ``output`` and ``is_error`` are "
                "passed through unchanged so you can act on them. The "
                "tool runs as this run: one whose required role is above "
                "this run's principal is refused with ``type=forbidden``. "
                "If the dispatched tool has an approval policy that is enabled, this call "
                "parks for approval just like a normal agent tool call. "
                "The session file tools (``workspace__*``) and the client "
                "tools are not reachable through it; call them directly. "
                "The legacy shape (``toolset_id`` and ``tool_name`` "
                "instead of ``tool``) is still accepted; send the scoped "
                "name."
            ),
            args_schema=_CallToolArgs.model_json_schema(),
            # An approval card for a gate on call_tool itself shows which tool it runs; the inner arguments are shown by the INNER tool's
            # paths (ToolExecutionManager adds them as arguments.<path>).
            preview_args=("tool",),
            examples=[
                ToolExample(
                    args={"tool": "misc__get_datetime", "arguments": {}},
                    returns="the dispatched tool's output and is_error",
                )
            ],
            # Still yielding (it may park for approval, and a pausing inner tool pauses through it), so it is never exposable over MCP
            # (tests/mcp/test_required_role_completeness.py pins that).
            yields=True,
            # The door to every tool for a user-role run: the handler checks the INNER tool's role against the run's principal.
            required_role="user",
        ),
        _handler,
    )


class _DescribeToolArgs(BaseModel):
    toolset_id: str = Field(
        ...,
        min_length=1,
        description="Id of the toolset the tool is in. ``workspace`` names the session file tools and ``client`` the client tool.",
    )
    tool_name: str = Field(
        ...,
        min_length=1,
        description="The tool's wire id inside its toolset, as ``list_toolset_tools`` shows it (``create_agent``, not ``crud__create_agent``).",
    )


class _SearchToolsArgs(BaseModel):
    query: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="Words to match against every tool's call name and its description (plain words, no regex).",
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=50,
        description="At most this many ranked tools to return; total still counts every match.",
    )


# How many of a toolset's tool names an unknown-tool answer lists.
_DESCRIBE_TOOL_NAMES_LISTED = 30


async def _live_approval_gate(approval_resolver: "ApprovalResolver | None", entry: ToolEntry) -> dict[str, Any]:
    """The approval gate on the tool NOW, as ``describe_tool`` reports it.

    The answer is the ``ApprovalResolver``'s for ``(toolset_id, tool_name)``: the lookup the agent loop and ``call_tool`` gate with, so an operator's edit (a policy
    added, retuned, disabled) shows here exactly when it starts to bind (within the resolver's cache TTL, or at once after the operator's ``/invalidate``). Not the
    shipped default (``tool_catalog.default_gate``): that is what a fresh install does. With no resolver wired nothing is gated, as in ``call_tool``.
    """
    if approval_resolver is None:
        return {"gated": False}
    policy = await approval_resolver.find(toolset_id=entry.toolset_id, tool_name=entry.tool.id)
    if policy is None or not policy.enabled:
        return {"gated": False}
    return {"gated": True, "type": policy.approval.type.value, "policy_id": policy.id}


def _description_document(entry: ToolEntry, approval: dict[str, Any]) -> dict[str, Any]:
    """The ``describe_tool`` document of one catalog entry (the keys are a contract: the agents read them).

    ``reference`` is the path of the tool's page in the platform wiki (``reference/tools/<toolset>/<tool>``, pivot P1 slices 6-7). A deployment that has not built the wiki has no
    such page, so the path may lead nowhere.
    """
    tool = entry.tool
    arguments = tool.examples[0].args if tool.examples else {}
    if entry.via_call_tool:
        call: dict[str, Any] = {
            "via": "call_tool",
            "example": {"tool": entry.scoped_id, "arguments": arguments},
        }
    else:
        # The session file tools and the client tool are no registry's, so ``call_tool`` cannot reach them: the model calls them by their scoped id.
        call = {"via": "direct", "example": {"name": entry.scoped_id, "arguments": arguments}}
    return {
        "scoped_id": entry.scoped_id,
        "toolset_id": entry.toolset_id,
        "tool_name": tool.id,
        "description": tool.description,
        "args_schema": tool.args_schema,
        "examples": [{"args": example.args, "returns": example.returns, "note": example.note} for example in tool.examples],
        "required_role": entry.required_role,
        "pauses_turn": entry.pauses_turn,
        "needs_workspace": entry.needs_workspace,
        "call": call,
        "approval": approval,
        "reference": f"reference/tools/{entry.toolset_id}/{tool.id}",
    }


def _describe_tool_tool(
    registry: "ProviderRegistry",
    approval_resolver: "ApprovalResolver | None" = None,
) -> tuple[str, tuple[Tool, ToolHandler]]:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _DescribeToolArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # READ on the toolset row: a row the run holds no level on answers exactly like a missing one, in this door's own
        # words ("no toolset <id>") (access spec 9).
        refusal = await _toolset_read_refusal(
            registry, args.toolset_id, ctx=ctx, not_found_note=f"no toolset {args.toolset_id!r}",
        )
        if refusal is not None:
            return refusal
        usable = await _usable_tools(registry, args.toolset_id, ctx=ctx)
        try:
            # One listing answers all three outcomes (found, no such tool with the toolset's names to offer, no such toolset). It is made as the run's own
            # principal, as ``list_toolset_tools`` and ``call_tool`` hand their inner provider, so a toolset with per-user OAuth state answers for the person
            # the run is for: ``ToolContext.principal``, which the dispatch layer put there (never an argument a model chose). A call with no context lists anonymously.
            entries = await list_toolset_entries(registry, args.toolset_id, principal=ctx.principal if ctx is not None else None)
        except NotFoundError:
            return _err(f"no toolset {args.toolset_id!r}", error_type="not-found")
        except AuthRequiredError:
            raise  # the consent URL is for the person: the run parks for it, exactly as for list_toolset_tools
        except McpSignInRequiredError as exc:
            # As ``list_toolset_tools`` and ``call_tool`` answer it (ticket 01a16f1d ruling 6): it is a PrimerError, so it used to fall through
            # to ``provider-error`` below, with the same message.
            return _err(str(exc), error_type="sign-in-required")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="provider-error")
        if usable is not None:
            entries = [e for e in entries if e.tool.id in usable]  # a tool the person may not use is described as missing, its name not offered
        entry = next((e for e in entries if e.tool.id == args.tool_name), None)
        if entry is None:
            names = ", ".join(sorted(e.tool.id for e in entries)[:_DESCRIBE_TOOL_NAMES_LISTED])
            return _err(f"no tool {args.tool_name!r} in toolset {args.toolset_id!r}; its tools: {names}", error_type="not-found")
        return _ok(_description_document(entry, await _live_approval_gate(approval_resolver, entry)))

    return "describe_tool", (
        make_tool(
            id="describe_tool",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose=(
                "Describe one tool: its argument schema, the role that may run it, whether it pauses the turn, its current approval gate and a "
                "ready-to-send call."
            ),
            when=(
                "Use when you know which tool you want and need its exact arguments before calling it; it is far smaller than "
                "``list_toolset_tools``, which returns a whole toolset. ``call.example`` is the call to make: ``call_tool`` arguments for a "
                "toolset's tool, or a direct call by scoped id for the session file tools (toolset ``workspace``) and the client tool "
                "(toolset ``client``), which ``call_tool`` cannot reach. ``approval`` is the gate on the tool now. ``reference`` is the path of the "
                "tool's page in the platform wiki; the page exists once the wiki is built, so until then it may be absent. Describing a tool "
                "does not mean this run may call it: ``required_role`` is the role it needs, and ``call_tool`` refuses a tool above this run's "
                "role with ``type=forbidden``. An unknown toolset or tool returns ``type=not-found``, naming the toolset's tools. An MCP "
                "toolset that needs a sign-in returns ``type=sign-in-required``, as ``list_toolset_tools`` and ``call_tool`` do."
            ),
            args_schema=_DescribeToolArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"toolset_id": "crud", "tool_name": "create_agent"},
                    returns="its schema, role, current approval gate and the ``call_tool`` arguments to send",
                ),
                ToolExample(
                    args={"toolset_id": "workspace", "tool_name": "read"},
                    returns="the same, with a direct call: the session file tools are not reachable through ``call_tool``",
                ),
            ],
            required_role="user",
        ),
        _handler,
    )


def _search_tools_tool(
    registry: "ProviderRegistry",
) -> tuple[str, tuple[Tool, ToolHandler]]:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _SearchToolsArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # The catalogue read, as ``describe_tool`` reads it - but anonymous: the catalogue is the static
        # built-in one the wiki documents, so no per-user OAuth state is touched and no consent can park the run.
        # A toolset that cannot list (a sign-in required) is left out, as the wiki build leaves it out.
        try:
            matched = await search_tool_entries(registry, args.query)
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="provider-error")
        return _ok({
            "tools": [search_tool_document(entry) for entry in matched[: args.limit]],
            "total": len(matched),
        })

    return "search_tools", (
        make_tool(
            id="search_tools",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose=(
                "Find the tools that do what you need: a few words of query, the best matches first."
            ),
            when=(
                "Use when you do not know which tool does something and do not want to walk a whole toolset "
                "(``list_toolset_tools``) or wiki-search the generated reference pages: the query words are "
                "lower-cased and split on anything but letters and digits, a word longer than three letters "
                "is also tried with one trailing ``s`` removed (``agents`` finds ``create_agent``), and a "
                "word found in a tool's full call name ``<toolset>__<tool>`` (split on ``_``) scores 3 "
                "against its description scoring 1; the tools that score zero are dropped, and the rest are "
                "ranked by score, then call name. Plain words only: no regex from you here. The next step "
                "is ``describe_tool`` on the tool you choose, then ``call_tool`` (or a direct call by "
                "scoped id for the session file tools, toolset ``workspace``, and the client tool, toolset "
                "``client``, which ``call_tool`` cannot reach). Every tool is listed, whatever the "
                "caller's role: ``required_role`` says the role it needs, and ``call_tool`` refuses a tool "
                "above this run's role with ``type=forbidden``. A toolset that "
                "cannot list its tools (one that needs a sign-in) is left out "
                "of the catalogue, as the wiki build leaves it out."
            ),
            args_schema=_SearchToolsArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"query": "agent memory"},
                    returns=(
                        "the ranked tools whose call name or description carries the words, each with "
                        "its scoped id and a one-sentence summary"
                    ),
                ),
                ToolExample(
                    args={"query": "agents", "limit": 5},
                    returns="at most five agent tools, best match first; total counts every match",
                ),
            ],
            required_role="user",
        ),
        _handler,
    )


# ===========================================================================
# Collection extras: list_documents, find_by_meta, search, refresh
# ===========================================================================


class _CollectionDocumentsListArgs(_PaginationArgs):
    collection_id: str = Field(
        ..., min_length=1, description="Collection id."
    )


class _CollectionFindByMetaArgs(_PaginationArgs):
    collection_id: str = Field(
        ..., min_length=1, description="Collection id."
    )
    meta_filter: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Key/value pairs to match against ``Document.meta``. "
            "Equality only — for richer predicates use ``find_documents``."
        ),
    )


class _CollectionSearchArgs(BaseModel):
    collection_id: str = Field(
        ..., min_length=1, description="Collection id."
    )
    query: str = Field(..., min_length=1, description="Free-text query string.")
    top_k: int = Field(
        default=10, ge=1, le=100, description="Maximum number of hits to return."
    )


class _CollectionIdArgs(BaseModel):
    collection_id: str = Field(
        ..., min_length=1, description="Collection id."
    )


def _collection_extras(
    *,
    storage_provider: "StorageProvider",
    provider_registry: "ProviderRegistry",
    semantic_search_registry: "SemanticSearchRegistry | None" = None,
) -> dict[str, tuple[Tool, ToolHandler]]:
    collections = storage_provider.get_storage(Collection)
    _memory_agents = storage_provider.get_storage(Agent)
    documents = storage_provider.get_storage(Document)

    out: dict[str, tuple[Tool, ToolHandler]] = {}

    # ---- list_collection_documents -----------------------------------
    async def _list_docs(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _CollectionDocumentsListArgs.model_validate(arguments)
            page = _parse_page(args)
            order_by = _parse_order_by(args.order_by)
        except (ValidationError, ValueError) as exc:
            if isinstance(exc, ValidationError):
                return _err_from_validation(exc)
            return _err(str(exc), error_type="bad-request")
        try:
            _, denied = await collection_for(collections, person_for_tool(ctx), args.collection_id, AccessLevel.READ, agents=_memory_agents)
        except PrimerError as exc:
            # A fault in the lookup is a storage fault, like one in the find below.
            return _err_from_primer(exc, error_type="storage-error")
        if denied is not None:
            return denied
        from primer.model.storage import FieldRef, Op, Value

        predicate = Predicate(
            left=FieldRef(name="collection_id"),
            op=Op.EQ,
            right=Value(value=args.collection_id),
        )
        try:
            response = await documents.find(predicate, page, order_by=order_by)
        except BadRequestError as exc:
            # A bad cursor is a client error, answered like the entity tools.
            return _err(exc.message, error_type="validation-error")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok(response)

    out["list_collection_documents"] = (
        make_tool(
            id="list_collection_documents",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose="List documents belonging to a collection.",
            when=(
                "Use when you want every document under a collection id "
                "(server-side filter on ``Document.collection_id``); same "
                "pagination contract as the entity ``list`` tools. Returns "
                "``type=not-found`` if the collection itself does not exist."
            ),
            args_schema=_CollectionDocumentsListArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"collection_id": "kb-1", "limit": 20},
                    returns="a page of documents in the collection",
                )
            ],
            required_role="user",
        ),
        _list_docs,
    )

    # ---- find_collection_documents_by_meta ---------------------------
    async def _find_by_meta(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _CollectionFindByMetaArgs.model_validate(arguments)
            page = _parse_page(args)
            order_by = _parse_order_by(args.order_by)
        except (ValidationError, ValueError) as exc:
            if isinstance(exc, ValidationError):
                return _err_from_validation(exc)
            return _err(str(exc), error_type="bad-request")
        try:
            _, denied = await collection_for(collections, person_for_tool(ctx), args.collection_id, AccessLevel.READ, agents=_memory_agents)
        except PrimerError as exc:
            # A fault in the lookup is a storage fault, like one in the find below.
            return _err_from_primer(exc, error_type="storage-error")
        if denied is not None:
            return denied
        from primer.model.storage import FieldRef, Op, Value

        node: Predicate = Predicate(
            left=FieldRef(name="collection_id"),
            op=Op.EQ,
            right=Value(value=args.collection_id),
        )
        for key, value in args.meta_filter.items():
            equality = Predicate(
                left=FieldRef(name=f"meta.{key}"),
                op=Op.EQ,
                right=Value(value=value),
            )
            node = Predicate(left=node, op=Op.AND, right=equality)

        try:
            response = await documents.find(node, page, order_by=order_by)
        except BadRequestError as exc:
            # A bad cursor is a client error, answered like the entity tools.
            return _err(exc.message, error_type="validation-error")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok(response)

    out["find_collection_documents_by_meta"] = (
        make_tool(
            id="find_collection_documents_by_meta",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose="Find documents in a collection by metadata equality.",
            when=(
                "Use when you want exact metadata matching (``meta_filter`` "
                "is a flat dict of ``{key: value}`` joined with AND); not "
                "for free-text relevance (use ``search_collection``) nor "
                "richer predicates like range/OR/IN (use ``find_documents`` "
                "with a hand-built Predicate)."
            ),
            args_schema=_CollectionFindByMetaArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"collection_id": "kb-1", "meta_filter": {"source": "web"}},
                    returns="documents whose meta.source equals 'web'",
                )
            ],
            required_role="user",
        ),
        _find_by_meta,
    )

    # ---- search_collection --------------------------------------------
    async def _search(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _CollectionSearchArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # Access first: a collection the caller cannot read answers not-found whatever this process can search.
        coll, denied = await collection_for(collections, person_for_tool(ctx), args.collection_id, AccessLevel.READ, agents=_memory_agents)
        if denied is not None:
            return denied
        if semantic_search_registry is None:
            return _err(
                "semantic search is unavailable: no SemanticSearchRegistry "
                "wired into this process; use "
                "``find_collection_documents_by_meta`` for metadata "
                "filtering instead.",
                error_type="unavailable",
            )
        # Mirror POST /v1/collections/{id}/search (the console / SSP path):
        # vectorise the query with the collection's OWN embedder so query
        # and index vectors share dimensionality + metric, then run the
        # similarity search against the collection's vector store.
        from primer.model.chat import TextPart
        from primer.model.embedding import ExtendedEmbeddingConfig
        from primer.model.except_ import BadRequestError
        from primer.search.run import run_collection_search

        if coll.search is None:
            return _err(
                "semantic search is not enabled on this collection; grep "
                "and the document tree remain available",
                error_type="conflict",
            )
        # The searcher must be able to use the providers the search names, as on the REST route and the collections tool (P4 Task 6).
        from primer.knowledge.search_use import unusable_search_provider

        if await unusable_search_provider(storage_provider, person_for_tool(ctx), coll.search) is not None:
            return _err(
                f"semantic search is not available to you on collection {args.collection_id!r}; grep and the document tree "
                "remain available.",
                error_type="conflict",
            )

        try:
            embedder = await provider_registry.get_embedder(
                coll.search.embedder.provider_id
            )
            response = await embedder.embed(
                model=coll.search.embedder.model,
                inputs=[TextPart(text=args.query)],
                config=ExtendedEmbeddingConfig(task_type="retrieval_query"),
            )
            vector = list(response.embeddings[0].vector)
            store = await semantic_search_registry.get_store(
                coll.search.vector_store_provider_id
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="provider-error")
        # SSP registration is lazy: a collection with Document rows but no
        # indexed vectors yet is unknown to the store catalogue and search
        # raises BadRequestError("...is not registered..."). Treat that as
        # "nothing indexed yet" -> empty hits (matches the REST route).
        #
        # run_collection_search applies the collection's `search` config
        # (cross-encoder rerank + MMR) when set, reusing the query vector
        # we already embedded so the no-config path does not double-embed.
        try:
            hits = await run_collection_search(
                collection=coll,
                embedder=embedder,
                store=store,
                query=args.query,
                top_k=args.top_k,
                cross_encoder_resolver=provider_registry,
                query_vector=vector,
            )
        except BadRequestError as exc:
            if "is not registered" not in str(exc):
                return _err_from_primer(exc, error_type="search-error")
            hits = []
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="search-error")
        return _ok(
            {
                "hits": [
                    {
                        "document_id": h.record.document_id,
                        "chunk_id": h.record.chunk_id,
                        "score": h.score,
                        "text": h.record.text,
                        "meta": h.record.meta,
                    }
                    for h in hits
                ],
            }
        )

    out["search_collection"] = (
        make_tool(
            id="search_collection",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose="Run semantic search over a collection's document contents.",
            when=(
                "Use when you want free-text relevance ranking over "
                "document content; for exact metadata matching use "
                "``find_collection_documents_by_meta`` instead. Returns "
                "ranked chunk hits ``{document_id, chunk_id, score, text, "
                "meta}`` scoped to the collection."
            ),
            args_schema=_CollectionSearchArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"collection_id": "kb-1", "query": "onboarding"},
                    returns=(
                        "``{'hits': [{document_id, chunk_id, score, text, "
                        "meta}, ...]}`` ranked most-relevant first; an empty "
                        "list when nothing is indexed yet"
                    ),
                )
            ],
            required_role="user",
        ),
        _search,
    )

    # ---- refresh_collection (deferred — stubbed) ----------------------
    async def _refresh(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _CollectionIdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # Re-indexing is search management: owner, like enabling or disabling search (P3 Decision 6).
        _, denied = await collection_for(collections, person_for_tool(ctx), args.collection_id, AccessLevel.OWNER, agents=_memory_agents)
        if denied is not None:
            return denied
        return _err(
            "refresh re-vectorises every document in the collection "
            "and requires the SearchService ingestion pipeline; not "
            "yet implemented at the API layer.",
            error_type="not-implemented",
        )

    out["refresh_collection"] = (
        make_tool(
            id="refresh_collection",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose="Re-embed every document in a collection.",
            when=(
                "Use when you have swapped the embedder and want existing "
                "documents re-vectorised against the new model."
            ),
            args_schema=_CollectionIdArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"collection_id": "kb-1"},
                    returns="a refresh acknowledgement once implemented",
                    note=(
                        "STUB: returns ``is_error=true`` "
                        "``type=not-implemented`` until the SearchService "
                        "ingestion pipeline lands."
                    ),
                )
            ],
            required_role="user",
        ),
        _refresh,
    )

    return out


# ===========================================================================
# Document extras: get_document_content, put_document
# ===========================================================================


class _GetDocumentArgs(BaseModel):
    """Address a document by its path within a collection, and its line window."""

    collection_id: str = Field(
        ..., min_length=1, description="Parent collection id."
    )
    path: str = Field(
        ...,
        min_length=1,
        description="Document path within the collection, e.g. ``concepts/slo.md``.",
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="The first line to return, 0-indexed (the ``workspace__read`` offset).",
    )
    limit: int | None = Field(
        default=None,
        ge=1,
        description="At most this many lines to return; omit for no cap.",
    )
    pattern: str | None = Field(
        default=None,
        description=(
            "Regular expression: only the window's lines that match it are "
            "returned, and listed in ``matches`` with their line numbers, at "
            "most 500. An invalid or over-budget pattern is a bad request."
        ),
    )


class _PutDocumentArgs(BaseModel):
    """Upsert a document body at a path within a collection.

    The body is written to the content store (addressed by
    ``(collection_id, path)``), NOT to ``Document.meta``. Repeated puts on
    the same path update the same entity. When the collection has search on,
    the write is followed by a best-effort re-index.
    """

    collection_id: str = Field(
        ..., min_length=1, description="Parent collection id."
    )
    path: str = Field(
        ...,
        min_length=1,
        description="Document path within the collection, e.g. ``concepts/slo.md``.",
    )
    content: str = Field(
        ...,
        description=(
            "Raw text body, stored in the content store keyed by path. "
            "An empty string is allowed (creates or clears a document body)."
        ),
    )
    title: str | None = Field(
        default=None,
        description=(
            "Optional human-readable title; defaults to the path's final "
            "segment when omitted."
        ),
    )
    meta: dict[str, Any] | None = Field(
        default=None,
        description="Optional application-defined metadata stored on the entity.",
    )


class _ListDocumentsArgs(BaseModel):
    """List documents under an optional path prefix (no bodies)."""

    collection_id: str = Field(
        ..., min_length=1, description="Parent collection id."
    )
    prefix: str | None = Field(
        default=None,
        description=(
            "Optional path prefix filter, e.g. ``concepts/``. Omit to list "
            "every document in the collection."
        ),
    )
    limit: int | None = Field(
        default=None,
        ge=1,
        le=MAX_LIST_LIMIT,
        description=(
            "Page size: at most this many entries (1 to "
            f"{MAX_LIST_LIMIT}). Omit for the default page "
            f"({MAX_LIST_LIMIT})."
        ),
    )
    after_path: str | None = Field(
        default=None,
        description=(
            "Page cursor: the ``next_after_path`` of the previous page "
            "(its last path). Omit for the first page."
        ),
    )


class _MoveDocumentArgs(BaseModel):
    """Move a document from one path to another within a collection."""

    collection_id: str = Field(
        ..., min_length=1, description="Parent collection id."
    )
    src: str = Field(
        ..., min_length=1, alias="from", description="Current document path."
    )
    dst: str = Field(
        ..., min_length=1, alias="to", description="Destination document path."
    )

    model_config = {"populate_by_name": True}


def _document_service_factory(
    *,
    storage_provider: "StorageProvider",
    provider_registry: "ProviderRegistry",
    semantic_search_registry: "SemanticSearchRegistry | None",
) -> "Callable[[], DocumentService]":
    """Return a lazily-memoised builder for the toolset's :class:`DocumentService`.

    Construction is deferred to first use so building the system toolset over
    a storage provider that has no content store (in-memory unit-test fakes)
    does not touch ``get_content_store`` / ``transaction`` until a document
    tool is actually invoked.

    Mirrors :func:`primer.api.deps.get_document_tree_service`: when a
    SemanticSearchRegistry is wired (search on) the service gets a
    best-effort indexer that re-embeds the body AFTER the atomic entity +
    content write commits, so a ``put_document`` into a search-on collection
    still indexes the document. With no registry (search off / unit tests)
    the indexer is ``None`` and ``put_document`` is a pure storage write.
    """
    cached: dict[str, "DocumentService"] = {}

    def _build() -> "DocumentService":
        if "svc" in cached:
            return cached["svc"]
        from primer.knowledge.document_service import DocumentService

        indexer = None
        if semantic_search_registry is not None:
            from primer.knowledge.indexing import index_document

            async def indexer(*, document: Document, content: str) -> None:  # noqa: F811
                collection = await storage_provider.get_storage(Collection).get(
                    document.collection_id
                )
                if collection is None:
                    return
                try:
                    await index_document(
                        document=document,
                        collection=collection,
                        provider_registry=provider_registry,
                        semantic_search_registry=semantic_search_registry,
                        content_store=storage_provider.get_content_store(),
                        storage_provider=storage_provider,
                    )
                except Exception:  # noqa: BLE001 - best-effort indexing
                    logger.exception(
                        "document %s: indexing failed; row persisted but not "
                        "searchable",
                        document.id,
                    )

        unindexer = rewriter = None
        if semantic_search_registry is not None:
            from primer.knowledge.indexing import make_document_path_rewriter, make_document_unindexer

            # The same best-effort hooks the tree service gets (ticket 01a1131f), so a delete or a move through this service
            # reaches the vector store. Today the tools use it for put_document, move_document (its move) and the reads; the
            # delete tools go through the tree service, but nothing should have to remember to add the hooks when one starts
            # calling this service's delete.
            unindexer = make_document_unindexer(
                storage_provider=storage_provider, semantic_search_registry=semantic_search_registry,
            )
            rewriter = make_document_path_rewriter(
                storage_provider=storage_provider, semantic_search_registry=semantic_search_registry,
            )
        svc = DocumentService(storage_provider, indexer=indexer, unindexer=unindexer, path_rewriter=rewriter)
        cached["svc"] = svc
        return svc

    return _build


def _document_tree_factory(
    *,
    storage_provider: "StorageProvider",
    provider_registry: "ProviderRegistry",
    semantic_search_registry: "SemanticSearchRegistry | None",
) -> "Callable[[], DocumentTreeService]":
    """Return a lazily-memoised builder for the :class:`DocumentTreeService` the document write tools delegate to.

    Wired like the collections toolset's: with a SemanticSearchRegistry (search on) the service gets the best-effort indexer,
    unindexer and path rewriter of :mod:`primer.knowledge.indexing`, so a write through a tool reaches the vector store the
    way the REST tree routes' does. Construction is deferred to first use, like :func:`_document_service_factory`, so building
    the toolset over a provider with no content store (in-memory unit-test fakes) never touches ``get_content_store``.
    """
    cached: dict[str, "DocumentTreeService"] = {}

    def _build() -> "DocumentTreeService":
        if "svc" in cached:
            return cached["svc"]
        from primer.knowledge.indexing import (
            make_document_indexer,
            make_document_path_rewriter,
            make_document_unindexer,
        )
        from primer.knowledge.tree import DocumentTreeService

        indexer = unindexer = rewriter = None
        if semantic_search_registry is not None:
            unindexer = make_document_unindexer(
                storage_provider=storage_provider, semantic_search_registry=semantic_search_registry,
            )
            rewriter = make_document_path_rewriter(
                storage_provider=storage_provider, semantic_search_registry=semantic_search_registry,
            )
            indexer = make_document_indexer(
                storage_provider=storage_provider,
                provider_registry=provider_registry,
                semantic_search_registry=semantic_search_registry,
            )
        svc = DocumentTreeService(
            storage_provider, indexer=indexer, unindexer=unindexer, path_rewriter=rewriter,
        )
        cached["svc"] = svc
        return svc

    return _build


def _document_error(exc: PrimerError) -> ToolCallResult:
    if isinstance(exc, NotFoundError):
        return _err_from_primer(exc, error_type="not-found")
    if isinstance(exc, ConflictError):
        return _err_from_primer(exc, error_type="conflict")
    if isinstance(exc, BadRequestError):
        return _err_from_primer(exc, error_type="bad-request")
    return _err_from_primer(exc, error_type="storage-error")


def _document_write_tools(
    *,
    storage_provider: "StorageProvider",
    tree_factory: "Callable[[], DocumentTreeService]",
) -> dict[str, tuple[Tool, ToolHandler]]:
    """``create_document`` / ``update_document`` / ``delete_document``, delegating to the document tree service.

    These replace the generic row-level CRUD tools of the same ids, which wrote only the ``Document`` entity row and so left a
    created document unreadable, unlisted and unindexed, and a deleted one behind as a ghost (its content row and chunks stayed,
    and its path could never be written again). Ruling for task 01a111d1 (D3): create ignores the caller's id (the service mints
    it), update changes title and meta only, and all three refuse system collections and harness-managed rows, as the REST
    routes do.
    """
    docs = storage_provider.get_storage(Document)
    collections = storage_provider.get_storage(Collection)
    _memory_agents = storage_provider.get_storage(Agent)
    out: dict[str, tuple[Tool, ToolHandler]] = {}

    async def _refuse_unwritable(
        ctx: ToolContext | None, collection_id: str, *, harness_id: str | None, what: str, dangling_ok: bool = True,
    ) -> ToolCallResult | None:
        """Full access on the collection (the document inherits it; P3 Decision 6), no system collection, no harness row."""
        _, denied = await collection_for(
            collections, person_for_tool(ctx), collection_id, AccessLevel.FULL, what=what, dangling_ok=dangling_ok, agents=_memory_agents)
        if denied is not None:
            return denied
        if harness_id is not None:
            return _err(
                f"this document is managed by harness {harness_id!r}; change it through the harness",
                error_type="conflict",
            )
        return None

    # ---- create -------------------------------------------------------
    async def _create(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        body = arguments.get("entity")
        if body is None:
            return _err("missing required argument 'entity'", error_type="bad-request")
        try:
            entity = Document.model_validate(body)
        except ValidationError as exc:
            return _err_from_validation(exc)
        refusal = await _refuse_unwritable(
            ctx, entity.collection_id, harness_id=None, what=f"collection {entity.collection_id!r}", dangling_ok=False,
        )
        if refusal is not None:
            return refusal
        if entity.harness_id is not None:
            return _err(
                "harness_id is set by the harness that manages a document and cannot be set here",
                error_type="bad-request",
            )
        parent_path = ""
        if entity.parent_id is not None:
            parent = await docs.get(entity.parent_id)
            if parent is None:
                return _err(f"parent document {entity.parent_id!r} does not exist", error_type="not-found")
            if parent.collection_id != entity.collection_id:
                return _err("the parent document is in another collection", error_type="bad-request")
            parent_path = parent.path
        expected = f"{parent_path}/{entity.slug}" if parent_path else entity.slug
        if entity.path != expected:
            return _err(
                f"path is derived from parent_id and slug: expected {expected!r}, got {entity.path!r}",
                error_type="bad-request",
            )
        try:
            doc = await tree_factory().create(
                collection_id=entity.collection_id, parent=parent_path, slug=entity.slug,
                body="", title=entity.title, meta=entity.meta,
            )
        except PrimerError as exc:
            return _document_error(exc)
        return _ok(doc)

    out["create_document"] = (
        make_tool(
            id="create_document",
            toolset_id=SYSTEM_TOOLSET_ID,
            # DocumentTreeService.create: a transaction over the entity and content rows, then the indexer on another store.
            # A Stop waits for the call.
            interruptible=False,
            purpose=(
                "Create an EMPTY document at ``parent_id``/``slug`` in a collection and return it; "
                "the service assigns the id."
            ),
            when=(
                "Use when you want a document node with no body yet (put the text in afterwards with "
                "``put_document``, or create it with its body in one call using ``put_document`` alone). "
                "Any ``id`` in ``entity`` is IGNORED: read the id from the result. ``path`` must equal the parent's path "
                "plus ``/slug`` (or just ``slug`` at the root), ``slug`` matches ``[a-z0-9-]+``, and ``harness_id`` must "
                "be unset. ``type=conflict`` when the path exists, ``type=not-found`` for an unknown collection or "
                "parent, ``type=forbidden`` for a system-owned collection."
            ),
            args_schema=_create_schema(Document),
            examples=[
                ToolExample(
                    args={"entity": {"collection_id": "kb-1", "slug": "notes", "path": "notes", "title": "Notes"}},
                    returns="the created Document, with its assigned id",
                ),
            ],
            required_role="user",
        ),
        _create,
    )

    # ---- update -------------------------------------------------------
    async def _update(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        entity_id = arguments.get("id")
        body = arguments.get("entity")
        if not entity_id:
            return _err("missing required argument 'id'", error_type="bad-request")
        if body is None:
            return _err("missing required argument 'entity'", error_type="bad-request")
        if isinstance(body, dict) and not body.get("id"):
            body = {**body, "id": entity_id}
        try:
            entity = Document.model_validate(body)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if entity.id != entity_id:
            return _err(
                f"path id {entity_id!r} does not match body id {entity.id!r}", error_type="conflict",
            )
        existing = await docs.get(entity_id)
        if existing is None:
            return _err(f"Document {entity_id!r} does not exist", error_type="not-found")
        refusal = await _refuse_unwritable(
            ctx, existing.collection_id, harness_id=existing.harness_id, what=f"Document {entity_id!r}",
        )
        if refusal is not None:
            return refusal
        for field in ("path", "slug", "parent_id", "collection_id"):
            if getattr(entity, field) != getattr(existing, field):
                return _err(
                    f"a document's {field} cannot be changed here; use move_document to relocate it",
                    error_type="bad-request",
                )
        if entity.harness_id != existing.harness_id:
            return _err(
                "harness_id is set by the harness that manages a document and cannot be changed here",
                error_type="bad-request",
            )
        # The changed fields alone, fenced on the place in the tree just checked (AG-L5): a whole-row write from this read undid a
        # move_document that landed in between.
        read = dump_for_storage(existing)
        changed = dump_for_storage(
            existing.model_copy(update={"title": entity.title, "meta": entity.meta, "updated_at": datetime.now(UTC)}),
        )
        try:
            updated = await docs.patch_if(
                entity_id, {f: changed[f] for f in ("title", "meta", "updated_at")},
                where={f: [read[f]] for f in ("path", "slug", "parent_id", "collection_id", "harness_id")},
            )
        except PrimerError as exc:
            return _document_error(exc)
        if updated is None:
            return _err(
                f"Document {entity_id!r} was moved (or taken over by a harness) while it was being updated; nothing was "
                "changed, retry",
                error_type="conflict",
            )
        return _ok(updated)

    out["update_document"] = (
        make_tool(
            id="update_document",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose="Change a document's ``title`` and ``meta`` by ``id``; the body, path and place in the tree are untouched.",
            when=(
                "Use when renaming or re-labelling a document: send the full entity you read with ``get_document``. A "
                "changed ``path``, ``slug``, ``parent_id`` or ``collection_id`` is refused (``type=bad-request``): use "
                "``move_document``. The body is written with ``put_document``. ``type=forbidden`` for a system-owned "
                "collection, ``type=conflict`` for a harness-managed document, ``type=not-found`` for an unknown id."
            ),
            args_schema=_update_schema(Document),
            examples=[
                ToolExample(
                    args={
                        "id": "document-0123456789ab",
                        "entity": {
                            "id": "document-0123456789ab", "collection_id": "kb-1", "slug": "notes", "path": "notes",
                            "title": "Meeting notes", "meta": {"owner": "ops"},
                        },
                    },
                    returns="the updated Document",
                ),
            ],
            required_role="user",
        ),
        _update,
    )

    # ---- delete -------------------------------------------------------
    async def _delete(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _DeleteByIdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        doc = await docs.get(args.id)
        if doc is None:
            return _err(f"Document {args.id!r} does not exist", error_type="not-found")
        refusal = await _refuse_unwritable(ctx, doc.collection_id, harness_id=doc.harness_id, what=f"Document {args.id!r}")
        if refusal is not None:
            return refusal
        tree = tree_factory()
        try:
            try:
                resolved = await tree.resolve(collection_id=doc.collection_id, path=doc.path)
            except NotFoundError:
                resolved = None
            if resolved is None or resolved.id != doc.id:
                # An entity row with no content row of its own (what the old create_document left behind; the path may even
                # belong to a real document now): remove only that row, never the document the PATH resolves to.
                await docs.delete(doc.id)
            else:
                try:
                    await tree.delete(collection_id=doc.collection_id, path=doc.path, recursive=False)
                except ConflictError:
                    return _err(
                        f"document {doc.path!r} has child documents; delete them first (the collections toolset's "
                        "delete_document can delete a whole subtree with recursive=true)",
                        error_type="conflict",
                    )
        except PrimerError as exc:
            return _document_error(exc)
        return _ok({"deleted": True, "id": args.id})

    out["delete_document"] = (
        make_tool(
            id="delete_document",
            toolset_id=SYSTEM_TOOLSET_ID,
            # DocumentTreeService.delete: a transaction over the entity and content rows, then the unindexer on another store.
            # A Stop waits for the call.
            interruptible=False,
            purpose="Delete a document by ``id``: its entity, its body and its search index entries; returns ``{deleted, id}``.",
            when=(
                "Use when removing one document. A document with child documents is refused (``type=conflict``): delete "
                "the children first. ``type=forbidden`` for a system-owned collection, ``type=conflict`` for a "
                "harness-managed document, ``type=not-found`` for an unknown id."
            ),
            args_schema=_DeleteByIdArgs.model_json_schema(),
            examples=[ToolExample(args={"id": "document-0123456789ab"}, returns="{deleted: true, id: ...}")],
            required_role="user",
        ),
        _delete,
    )
    return out


def _document_extras(
    *,
    service_factory: "Callable[[], DocumentService]",
    storage_provider: "StorageProvider",
    tree_factory: "Callable[[], DocumentTreeService]",
) -> dict[str, tuple[Tool, ToolHandler]]:
    out: dict[str, tuple[Tool, ToolHandler]] = {}
    out.update(_document_write_tools(storage_provider=storage_provider, tree_factory=tree_factory))

    collections = storage_provider.get_storage(Collection)
    _memory_agents = storage_provider.get_storage(Agent)

    async def _get_content(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _GetDocumentArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        _, denied = await collection_for(collections, person_for_tool(ctx), args.collection_id, AccessLevel.READ, agents=_memory_agents)
        if denied is not None:
            return denied
        try:
            res = await service_factory().read(
                collection_id=args.collection_id, path=args.path
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        try:
            ranged = ranged_read(res.content, offset=args.offset, limit=args.limit, pattern=args.pattern)
        except UserRegexError as exc:
            return _err(f"pattern: {exc}", error_type="bad-request")
        except UserRegexTimeout as exc:
            return _err(str(exc), error_type="bad-request")
        out = {
            "id": res.document.id,
            "collection_id": res.document.collection_id,
            "path": res.document.path,
            "title": res.document.title,
            "content": ranged["text"],
        }
        out.update({key: value for key, value in ranged.items() if key != "text"})
        return _ok(out)

    out["get_document_content"] = (
        make_tool(
            id="get_document_content",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose="Fetch a document's text content by path, or a line window of it.",
            when=(
                "Use when you need the raw body of a document addressed by "
                "``(collection_id, path)``; the body is read from the content "
                "store. Returns ``type=not-found`` if no document lives at "
                "that path. ``offset`` (0-indexed, the ``workspace__read`` "
                "meaning) and ``limit`` return a line window; ``pattern`` "
                "keeps only the window's matching lines. Nothing set returns "
                "the whole body as ``content`` alone; anything set adds "
                "``total_lines``, ``start_line``, ``end_line`` (1-indexed) "
                "and ``truncated``, and ``pattern`` also adds ``matches`` "
                "(the window's matching lines with their line numbers, at "
                "most 500). An invalid or over-budget pattern is a bad "
                "request."
            ),
            args_schema=_GetDocumentArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"collection_id": "kb-1", "path": "concepts/slo.md"},
                    returns="``{id, collection_id, path, title, content}``",
                ),
                ToolExample(
                    args={"collection_id": "kb-1", "path": "concepts/slo.md", "offset": 5, "limit": 10, "pattern": "SLO"},
                    returns=(
                        "the lines 6-15 as ``content`` (only the ones matching "
                        "SLO), plus total_lines, start_line, end_line, "
                        "truncated and the matching lines in matches"
                    ),
                ),
            ],
            required_role="user",
        ),
        _get_content,
    )

    async def _put_document(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _PutDocumentArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        _, denied = await collection_for(collections, person_for_tool(ctx), args.collection_id, AccessLevel.FULL, agents=_memory_agents)
        if denied is not None:
            return denied
        try:
            check_body_size(args.content)
            doc = await service_factory().upsert(
                collection_id=args.collection_id,
                path=args.path,
                content=args.content,
                title=args.title,
                meta=args.meta,
            )
        except PayloadTooLargeError as exc:
            return _err_from_primer(exc, error_type="validation-error")
        except ConflictError as exc:
            return _err_from_primer(exc, error_type="conflict")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok(doc)

    out["put_document"] = (
        make_tool(
            id="put_document",
            toolset_id=SYSTEM_TOOLSET_ID,
            # DocumentService.upsert: a transaction, then the indexer on another store. A Stop waits for the call.
            interruptible=False,
            purpose="Upsert a document body at a path within a collection.",
            when=(
                "Use when you have raw text to store at a path; the body is "
                "written to the content store addressed by "
                "``(collection_id, path)`` (not ``meta``) and the entity is "
                "created or replaced at that path. When the collection has "
                "search on, the document is re-indexed best-effort after the "
                "write. Use ``create_document`` / ``update_document`` for raw "
                "row-level CRUD without content semantics."
            ),
            args_schema=_PutDocumentArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={
                        "collection_id": "kb-1",
                        "path": "onboarding.md",
                        "content": "Welcome to the team.",
                        "title": "Onboarding Guide",
                    },
                    returns="the stored Document entity",
                )
            ],
            required_role="user",
        ),
        _put_document,
    )

    async def _list_documents(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _ListDocumentsArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        _, denied = await collection_for(collections, person_for_tool(ctx), args.collection_id, AccessLevel.READ, agents=_memory_agents)
        if denied is not None:
            return denied
        try:
            page = await service_factory().list(
                collection_id=args.collection_id, prefix=args.prefix,
                limit=args.limit, after_path=args.after_path,
            )
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok(
            {
                "documents": [
                    {"path": e.path, "document_id": e.document_id, "size": e.size}
                    for e in page.entries
                ],
                "next_after_path": (
                    page.entries[-1].path if page.truncated else None
                ),
            }
        )

    out["list_documents"] = (
        make_tool(
            id="list_documents",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose="List a collection's documents by path (no bodies).",
            when=(
                "Use when you want the path hierarchy of a collection; pass "
                "an optional ``prefix`` to scope to a subtree. Returns at "
                f"most {MAX_LIST_LIMIT} entries per page as "
                "``{documents: [{path, document_id, size}], "
                "next_after_path}`` (``next_after_path`` is null on the last "
                "page; pass it back as ``after_path`` for the next page) "
                "without loading any body; use ``get_document_content`` to "
                "read a body."
            ),
            args_schema=_ListDocumentsArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={"collection_id": "kb-1", "prefix": "concepts/"},
                    returns=(
                        "``{documents: [{path, document_id, size}, ...], "
                        "next_after_path: null}``"
                    ),
                )
            ],
            required_role="user",
        ),
        _list_documents,
    )

    async def _move_document(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _MoveDocumentArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        _, denied = await collection_for(collections, person_for_tool(ctx), args.collection_id, AccessLevel.FULL, agents=_memory_agents)
        if denied is not None:
            return denied
        try:
            await service_factory().move(
                collection_id=args.collection_id, src=args.src, dst=args.dst
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except ConflictError as exc:
            return _err_from_primer(exc, error_type="conflict")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok(
            {
                "moved": True,
                "collection_id": args.collection_id,
                "from": args.src,
                "to": args.dst,
            }
        )

    out["move_document"] = (
        make_tool(
            id="move_document",
            toolset_id=SYSTEM_TOOLSET_ID,
            purpose="Move a document from one path to another within a collection.",
            when=(
                "Use when you want to rename or relocate a document; the same "
                "entity keeps its id and body, only the path changes. Returns "
                "``type=not-found`` if ``from`` does not exist and "
                "``type=conflict`` if ``to`` is already taken."
            ),
            args_schema=_MoveDocumentArgs.model_json_schema(),
            examples=[
                ToolExample(
                    args={
                        "collection_id": "kb-1",
                        "from": "draft.md",
                        "to": "concepts/final.md",
                    },
                    returns="``{moved: true, collection_id, from, to}``",
                )
            ],
            required_role="user",
        ),
        _move_document,
    )

    return out
