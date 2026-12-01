"""``harness`` internal toolset — mirrors the Harness REST API.

Exposes 9 tools that an agent can use to manage harnesses in-process
without going through HTTP:

* ``harness__list``           — list with optional slug/status filters.
* ``harness__get``            — fetch one row by id.
* ``harness__register``       — create a DRAFT harness.
* ``harness__update``         — update mutable metadata.
* ``harness__update_overrides`` — validate + store overrides.
* ``harness__fetch``          — enqueue FETCH.
* ``harness__install``        — enqueue INSTALL.
* ``harness__sync``           — enqueue SYNC.
* ``harness__uninstall``      — enqueue UNINSTALL.

Every handler mirrors the logic in
:mod:`primer.api.routers.harness` without the HTTP layer.

The tools that write or act require the admin role, like the REST routes: an install writes agents, graphs, collections,
documents and toolsets (a stdio MCP toolset included), and a fetch runs git with the harness's token (security review
2026-10-08, AUTHZ-03 / FS-01). ``harness__list`` and ``harness__get`` stay user-tier.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel, Field, SecretStr, ValidationError

from primer.access.person import person_for_tool
from primer.access.policy import level_of, visible_predicate
from primer.model.access import Access
from primer.model.chat import Tool, ToolCallResult, ToolExample
from primer.toolset._describe import make_tool
from primer.model.common import dump_for_storage, refuse_served_masks
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.except_ import ValidationError as PrimerValidationError
from primer.harness.enqueue import announce_enqueued
from primer.harness.hashes import hash_overrides, operation_input_digests
from primer.model.harness import (
    Harness,
    HarnessDirection,
    HarnessOperation,
    HarnessRendering,
    GitUrlMaskRefused,
    HarnessStatus,
    apply_git_token_update,
    refuse_served_git_url,
    validate_git_ref,
    validate_git_url,
)
from primer.model.principal import PrincipalRef
from primer.model.yield_ import ToolContext
from primer.model.storage import (
    FieldRef,
    OffsetPage,
    Op,
    Predicate,
    Value,
)
from primer.toolset._helpers import err as _err, ok_json as _ok
from primer.toolset._system_common import _err_from_validation
from primer.toolset.admin_gates import apply_admin_gate_previews
from primer.toolset.internal import InternalToolsetProvider, ToolHandler


if TYPE_CHECKING:
    from primer.bus.in_memory import InMemoryEventBus
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)

HARNESS_TOOLSET_ID = "harness"


# ---------------------------------------------------------------------------
# Helpers (``_ok`` / ``_err`` are the shared toolset result builders, imported
# above as aliases over :mod:`primer.toolset._helpers`).
# ---------------------------------------------------------------------------


def _harness_dict(harness: Harness) -> dict:
    """Serialize harness to JSON-safe dict with SecretStr redacted."""
    return harness.model_dump(mode="json")


def _requester(ctx: ToolContext | None) -> PrincipalRef | None:
    """Who asked for an install or sync, for the worker's toolset admin rule.

    An agent run carries it on ``ctx.initiated_by``. The MCP endpoint dispatches with no ``ToolContext``, but it has resolved
    the caller into :data:`primer.mcp.server.current_actor` for the duration of the call, so that caller is recorded. Neither
    known records nobody, which fails closed for a bundle that would write a stdio toolset.
    """
    if ctx is not None:
        return ctx.initiated_by
    from primer.mcp.server import current_actor  # noqa: PLC0415 - the MCP SDK import stays off the toolset's import path

    actor = current_actor.get()
    return PrincipalRef.from_principal(actor) if actor is not None else None


def _refuse_if_outbound(harness: Harness, operation: str) -> ToolCallResult | None:
    """The REST routes' 409 ``direction_mismatch``: fetch, install and sync are inbound operations.

    Checked right after the harness is found, before anything else, as the routes do. The worker has its own direction guard
    (``run_one_harness_operation``), but it runs after the claim and releases the harness as ERROR: refusing here answers
    the caller and leaves the harness as it was.
    """
    if harness.direction == HarnessDirection.OUTBOUND:
        return _err(
            f"Harness {harness.id!r} is outbound; {operation} is an inbound operation",
            error_type="direction-mismatch",
        )
    return None


# ---------------------------------------------------------------------------
# Tool descriptors
# ---------------------------------------------------------------------------

TOOL_LIST = make_tool(
    id="list",
    toolset_id=HARNESS_TOOLSET_ID,
    purpose=(
        "List harnesses, optionally filtered, as a paginated response "
        "(``items``, ``total``, ``offset``, ``length``)."
    ),
    when=(
        "Use when you need to enumerate or filter harnesses; not for "
        "fetching one known id (use ``harness__get``)."
    ),
    args_schema={
        "type": "object",
        "properties": {
            "slug": {"type": "string", "description": "Filter by exact slug."},
            "status": {
                "type": "string",
                "enum": ["draft", "ready", "installed", "outdated", "error"],
                "description": "Filter by harness status.",
            },
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "length": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
        },
    },
    examples=[
        ToolExample(args={}, returns="first page of harnesses"),
        ToolExample(args={"status": "installed", "length": 20}, returns="installed only"),
    ],
    required_role="user",
)

TOOL_GET = make_tool(
    id="get",
    toolset_id=HARNESS_TOOLSET_ID,
    purpose="Get a single harness by id, returning the full row.",
    when=(
        "Use when you have a known harness id; not for searching or "
        "filtering (use ``harness__list``). Returns ``is_error=true`` "
        "``type=not-found`` when the id is unknown."
    ),
    args_schema={
        "type": "object",
        "required": ["id"],
        "properties": {
            "id": {"type": "string", "description": "The harness id (e.g. hns_abc123)."},
        },
    },
    examples=[
        ToolExample(args={"id": "hns-1"}, returns="the harness row or not-found"),
    ],
    required_role="user",
)

TOOL_REGISTER = make_tool(
    id="register",
    toolset_id=HARNESS_TOOLSET_ID,
    purpose="Register a new git-backed harness, creating it in status DRAFT.",
    when=(
        "Use when onboarding a new harness from a git repo; the row starts "
        "as DRAFT, so call ``harness__fetch`` next to load its schema. Slug "
        "must be unique (returns ``type=conflict`` otherwise)."
    ),
    args_schema={
        "type": "object",
        "required": ["name", "slug", "git_url"],
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 200},
            "slug": {
                "type": "string",
                "pattern": "^[a-z][a-z0-9-]{1,63}$",
                "description": "Unique kebab-case identifier.",
            },
            "git_url": {"type": "string", "minLength": 1, "description": "An https:// URL with a host."},
            "ref": {
                "type": "string",
                "minLength": 1,
                "description": "Branch, tag or commit; may not start with '-'. Defaults to 'main'.",
            },
            "subpath": {"type": "string", "description": "Subdirectory within the repo."},
            "git_token": {"type": "string", "description": "Personal access token (stored encrypted)."},
            "description": {"type": "string", "maxLength": 2000},
        },
    },
    examples=[
        ToolExample(
            args={"name": "My Harness", "slug": "my-harness", "git_url": "https://github.com/acme/h"},
            returns="DRAFT harness",
            note="call harness__fetch next",
        ),
    ],
    required_role="admin",
)

TOOL_UPDATE = make_tool(
    id="update",
    toolset_id=HARNESS_TOOLSET_ID,
    purpose="Update mutable metadata on a harness (name, description, ref, subpath, git_token).",
    when=(
        "Use when changing a harness's metadata; not for changing override "
        "values (use ``harness__update_overrides``). Changing ``ref`` or "
        "``subpath`` marks overrides dirty."
    ),
    args_schema={
        "type": "object",
        "required": ["id"],
        "properties": {
            "id": {"type": "string"},
            "name": {"type": "string", "minLength": 1, "maxLength": 200},
            "description": {"type": "string", "maxLength": 2000},
            "ref": {"type": "string", "minLength": 1, "description": "Branch, tag or commit; may not start with '-'."},
            "subpath": {"type": "string"},
            "git_token": {"type": "string", "description": "New token; '' clears it, the served mask keeps it."},
        },
    },
    examples=[
        ToolExample(args={"id": "hns-1", "description": "new text"}, returns="updated row"),
    ],
    required_role="admin",
)

TOOL_UPDATE_OVERRIDES = make_tool(
    id="update_overrides",
    toolset_id=HARNESS_TOOLSET_ID,
    purpose="Validate overrides against the cached schema and store them.",
    when=(
        "Use when setting a harness's override values; not for metadata "
        "(use ``harness__update``). Returns ``type=overrides-invalid`` if "
        "validation fails, or ``type=overrides-schema-missing`` if no schema "
        "is cached yet (run ``harness__fetch`` first)."
    ),
    args_schema={
        "type": "object",
        "required": ["id", "overrides"],
        "properties": {
            "id": {"type": "string"},
            "overrides": {"type": "object", "description": "Override values dict."},
        },
    },
    examples=[
        ToolExample(
            args={"id": "hns-1", "overrides": {"some_key": "value"}},
            returns="stored overrides",
            note="validated against cached schema",
        ),
    ],
    required_role="admin",
)

TOOL_FETCH = make_tool(
    id="fetch",
    toolset_id=HARNESS_TOOLSET_ID,
    # The harness row's pending_operation, then its claim lease (announce_enqueued): two writes with no transaction. A
    # cancel between leaves an operation nothing claims. A Stop waits for the call (same for install, sync, uninstall).
    interruptible=False,
    purpose="Enqueue a FETCH operation to load the harness bundle and overrides schema.",
    when=(
        "Use when you need to load or refresh a harness's bundle/schema "
        "(e.g. right after registering); not to apply it (use "
        "``harness__install``). Returns ``type=conflict`` if an operation is "
        "already pending."
    ),
    args_schema={
        "type": "object",
        "required": ["id"],
        "properties": {
            "id": {"type": "string"},
        },
    },
    examples=[
        ToolExample(args={"id": "hns-1"}, returns="enqueued FETCH"),
    ],
    required_role="admin",
)

# An install or sync names the overrides it applies (ticket 01a16a29): they are on its approval card, so the person who approves the call sees
# what will be rendered, and the call is refused when they are not the stored ones. Once it is enqueued the worker refuses it if any input
# changes before it runs, and the harness cannot be edited through these tools until it has.
_OVERRIDES_ARG: dict[str, Any] = {
    "type": "object",
    "description": "The harness's stored overrides, exactly as harness__get shows them: what this operation applies.",
}
_OVERRIDES_NOTE = (
    "Pass ``overrides`` equal to the stored ones (``harness__get``; change them first with ``harness__update_overrides``): a "
    "different value returns ``type=conflict`` and nothing is enqueued. The call is gated for approval when its policy row is enabled (the shipped row is seeded disabled) and its card shows "
    "them. Once enqueued, the operation applies the inputs it was asked for or nothing: the harness cannot be updated until it ends, "
    "and the worker refuses it if anything it renders from changed."
)

TOOL_INSTALL = make_tool(
    id="install",
    toolset_id=HARNESS_TOOLSET_ID,
    interruptible=False,
    purpose="Enqueue an INSTALL operation to apply the harness.",
    when=(
        "Use when activating a fetched harness; requires status in "
        "[draft, ready, outdated] and an overrides schema cached "
        "(run ``harness__fetch`` first). Returns ``type=conflict`` or "
        "``type=overrides-schema-missing`` when preconditions are unmet. "
        + _OVERRIDES_NOTE
    ),
    args_schema={
        "type": "object",
        "required": ["id", "overrides"],
        "properties": {
            "id": {"type": "string"},
            "overrides": _OVERRIDES_ARG,
        },
    },
    examples=[
        ToolExample(
            args={"id": "hns-1", "overrides": {"some_key": "value"}},
            returns="enqueued INSTALL",
            note="requires status draft/ready/outdated + overrides cached; overrides equal to the stored ones",
        ),
    ],
    required_role="admin",
)

TOOL_SYNC = make_tool(
    id="sync",
    toolset_id=HARNESS_TOOLSET_ID,
    interruptible=False,
    purpose="Enqueue a SYNC operation to reconcile an installed harness.",
    when=(
        "Use when re-applying an already-installed harness; requires status "
        "in [installed, outdated] and a fetched bundle. Returns "
        "``type=conflict`` or ``type=fetch-required`` when preconditions are "
        "unmet; not for first activation (use ``harness__install``). "
        + _OVERRIDES_NOTE
    ),
    args_schema={
        "type": "object",
        "required": ["id", "overrides"],
        "properties": {
            "id": {"type": "string"},
            "overrides": _OVERRIDES_ARG,
        },
    },
    examples=[
        ToolExample(
            args={"id": "hns-1", "overrides": {"some_key": "value"}},
            returns="enqueued SYNC",
            note="requires status installed/outdated; overrides equal to the stored ones",
        ),
    ],
    required_role="admin",
)

TOOL_UNINSTALL = make_tool(
    id="uninstall",
    toolset_id=HARNESS_TOOLSET_ID,
    interruptible=False,
    purpose="Enqueue an UNINSTALL operation to remove an installed harness.",
    when=(
        "Use when tearing down a harness; not to pause/refresh it (use "
        "``harness__sync``). Returns ``type=conflict`` if an operation is "
        "already pending."
    ),
    args_schema={
        "type": "object",
        "required": ["id"],
        "properties": {
            "id": {"type": "string"},
        },
    },
    examples=[
        ToolExample(args={"id": "hns-1"}, returns="enqueued UNINSTALL"),
    ],
    required_role="admin",
)


def _refuse_other_overrides(harness: Harness, arguments: dict[str, Any]) -> ToolCallResult | None:
    """Refuse an install or sync whose ``overrides`` argument is missing or is not the stored overrides (ticket 01a16a29).

    The argument is what the call's approval card shows, so the overrides the worker renders are the ones a person approved.
    """
    named = arguments.get("overrides")
    if not isinstance(named, dict):
        return _err(
            "pass overrides: the harness's stored overrides, as harness__get shows them (they are what this operation applies, and "
            "its approval card shows them)",
            error_type="bad-request",
        )
    if hash_overrides(named) != hash_overrides(harness.overrides):
        return _err(
            f"the overrides passed are not the ones harness {harness.id!r} holds: read them with harness__get (change them first "
            "with harness__update_overrides) and pass them unchanged",
            error_type="conflict",
        )
    return None


def _refuse_while_pending(harness: Harness, what: str) -> ToolCallResult | None:
    """Refuse a change to a harness that has an operation pending (ticket 01a16a29): an enqueued install or sync applies the inputs it
    was asked for, so they may not move under it."""
    if harness.pending_operation is None:
        return None
    return _err(
        f"Harness {harness.id!r} has a pending {harness.pending_operation.value!r} operation; {what} it after the operation "
        "ends (an enqueued install or sync applies the inputs it was asked for)",
        error_type="conflict",
    )


async def _write_fields(
    storage: Any, harness: Harness, changes: dict[str, Any], *, fenced: tuple[str, ...] = ("pending_operation",),
) -> Harness | None:
    """Write ``changes`` (field name to new value) alone, iff the ``fenced`` fields still hold what ``harness`` read (AG-L5).

    Every caller refused a pending operation on its read. A whole-row write from that read put ``pending_operation`` back over one
    enqueued in between (its lease left on a row the worker never runs) and undid any other field written meanwhile. ``None``: the
    fence was refused, nothing was written.
    """
    read, dumped = dump_for_storage(harness), dump_for_storage(harness.model_copy(update=changes))
    return await storage.patch_if(harness.id, {f: dumped[f] for f in changes}, where={f: [read[f]] for f in fenced})


def _changed_meanwhile(harness_id: str) -> ToolCallResult:
    return _err(
        f"Harness {harness_id!r} changed while this call ran (an operation was enqueued, or its overrides changed); nothing was "
        "changed, retry",
        error_type="conflict",
    )


# ---------------------------------------------------------------------------
# Argument models: the types the handlers read (AG-M14). A missing or ill-typed argument is a validation-error answer, not a KeyError or a
# TypeError out of the handler. Only types (and the page bounds OffsetPage enforces): what a call could do before it still does. ``overrides``
# stays a raw read, the handlers already answer a missing or wrong one.
# ---------------------------------------------------------------------------


class _IdArgs(BaseModel):
    id: str


class _ListArgs(BaseModel):
    slug: str | None = None
    status: str | None = None
    offset: int = Field(0, ge=0)
    length: int = Field(50, ge=1, le=200)


class _RegisterArgs(BaseModel):
    name: str
    slug: str
    git_url: str
    ref: str | None = None
    subpath: str | None = None
    git_token: str | None = None
    description: str | None = None


class _UpdateArgs(_IdArgs):
    name: str | None = None
    description: str | None = None
    ref: str | None = None
    subpath: str | None = None
    git_token: str | None = None


# ---------------------------------------------------------------------------
# Handler factories
# ---------------------------------------------------------------------------


def _make_list_handler(storage_provider: "StorageProvider") -> ToolHandler:
    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _ListArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        storage = storage_provider.get_storage(Harness)
        slug, status_raw = args.slug, args.status
        page = OffsetPage(offset=args.offset, length=args.length)

        predicates: list[Predicate] = []
        if slug is not None:
            predicates.append(
                Predicate(left=FieldRef(name="slug"), op=Op.EQ, right=Value(value=slug))
            )
        if status_raw is not None:
            predicates.append(
                Predicate(
                    left=FieldRef(name="status"),
                    op=Op.EQ,
                    right=Value(value=status_raw),
                )
            )

        # Listed to those who can read it, in the storage query (access-control P3 Decision 2); an admin sees every harness.
        visible = visible_predicate(person_for_tool(ctx))
        if visible is not None:
            predicates.insert(0, visible)

        if not predicates:
            result = await storage.list(page)
        else:
            pred = predicates[0]
            for p in predicates[1:]:
                pred = Predicate(left=pred, op=Op.AND, right=p)
            result = await storage.find(pred, page)

        items = [_harness_dict(h.served_to(person_for_tool(ctx))) for h in result.items]
        return _ok({"items": items, "total": result.total, "offset": result.offset, "length": result.length})

    return _handler


def _make_get_handler(storage_provider: "StorageProvider") -> ToolHandler:
    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            harness_id = _IdArgs.model_validate(arguments).id
        except ValidationError as exc:
            return _err_from_validation(exc)
        storage = storage_provider.get_storage(Harness)
        harness = await storage.get(harness_id)
        # A harness the caller cannot read answers exactly as a missing one.
        if harness is None or level_of(person_for_tool(ctx), harness.access) is None:
            return _err(f"Harness {harness_id!r} does not exist", error_type="not-found")
        return _ok(_harness_dict(harness.served_to(person_for_tool(ctx))))

    return _handler


def _make_register_handler(storage_provider: "StorageProvider") -> ToolHandler:
    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _RegisterArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        storage = storage_provider.get_storage(Harness)

        name, slug, git_url = args.name, args.slug, args.git_url
        ref: str = args.ref or "main"
        subpath, git_token_raw, description = args.subpath, args.git_token, args.description

        # The REST body's rules: https only, no value git could read as an option (AUTHZ-04).
        try:
            validate_git_url(git_url)
            validate_git_ref(ref)
            # The copy-a-harness move (harness__get, then a new slug): the served url carries a mask, and there is no stored url to restore it from (01a11d32).
            refuse_served_git_url(git_url)
        except (ValueError, GitUrlMaskRefused) as exc:
            return _err(str(exc), error_type="validation-error")

        # Enforce slug uniqueness
        slug_pred = Predicate(
            left=FieldRef(name="slug"),
            op=Op.EQ,
            right=Value(value=slug),
        )
        existing_page = await storage.find(slug_pred, OffsetPage(offset=0, length=1))
        items = list(getattr(existing_page, "items", []))
        if items:
            return _err(
                f"A harness with slug {slug!r} already exists",
                error_type="conflict",
            )

        harness_id = f"hns_{uuid4().hex[:12]}"
        try:
            harness = Harness(
                id=harness_id,
                slug=slug,
                name=name,
                description=description,
                git_url=git_url,
                git_token=SecretStr(git_token_raw) if git_token_raw else None,
                ref=ref,
                subpath=subpath,
                status=HarnessStatus.DRAFT,
                created_at=datetime.now(timezone.utc),
                # The registering admin owns it (an id-less admin or the system principal: admin-managed).
                access=Access.owned_by(owner_id) if (owner_id := person_for_tool(ctx).user_id) is not None else Access(),
            )
        except ValidationError as exc:  # the row's own bounds (slug and name length, ...)
            return _err_from_validation(exc)
        # A create has nothing stored to restore a mask from: the copy-a-harness move (harness__get, a new slug, harness__register) would store the served git_token mask as the token, as
        # POST /v1/harnesses refuses to (01a1212a, round 3 of #711).
        try:
            refuse_served_masks(harness)
        except PrimerValidationError as exc:
            return _err(exc.message, error_type="validation-error")
        created = await storage.create(harness)
        return _ok(_harness_dict(created))

    return _handler


def _make_update_handler(storage_provider: "StorageProvider") -> ToolHandler:
    async def _handler(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            args = _UpdateArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        harness_id = args.id
        storage = storage_provider.get_storage(Harness)
        harness = await storage.get(harness_id)
        if harness is None:
            return _err(f"Harness {harness_id!r} does not exist", error_type="not-found")
        refusal = _refuse_while_pending(harness, "update")
        if refusal is not None:
            return refusal

        name, description, ref, subpath, git_token_raw = args.name, args.description, args.ref, args.subpath, args.git_token

        if ref is not None:
            try:
                validate_git_ref(ref)
            except ValueError as exc:
                return _err(str(exc), error_type="validation-error")
        changes: dict[str, Any] = {"overrides_dirty": harness.overrides_dirty}
        # This tool cannot move git_url, so only the token half of the REST rule applies: the served mask means "unchanged".
        edited = harness.model_copy()
        apply_git_token_update(edited, git_url_set=False, git_url=None, git_token=git_token_raw)
        if edited.git_token is not harness.git_token:
            changes["git_token"] = edited.git_token

        if name is not None:
            changes["name"] = name
        if description is not None:
            changes["description"] = description
        if ref is not None and ref != harness.ref:
            changes.update(ref=ref, overrides_dirty=True)
        if subpath is not None and subpath != harness.subpath:
            changes.update(subpath=subpath, overrides_dirty=True)

        # overrides_dirty is written as read (or True), so it is fenced too: an overrides change in between is not undone.
        updated = await _write_fields(storage, harness, changes, fenced=("pending_operation", "overrides_dirty"))
        if updated is None:
            return _changed_meanwhile(harness_id)
        return _ok(_harness_dict(updated))

    return _handler


def _make_update_overrides_handler(storage_provider: "StorageProvider") -> ToolHandler:
    async def _handler(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            harness_id = _IdArgs.model_validate(arguments).id
        except ValidationError as exc:
            return _err_from_validation(exc)
        overrides_body: dict[str, Any] = arguments.get("overrides", {})

        storage = storage_provider.get_storage(Harness)
        harness = await storage.get(harness_id)
        if harness is None:
            return _err(f"Harness {harness_id!r} does not exist", error_type="not-found")
        refusal = _refuse_while_pending(harness, "change the overrides of")
        if refusal is not None:
            return refusal

        if harness.overrides_schema is None:
            return _err(
                "No overrides schema cached for this harness",
                error_type="overrides-schema-missing",
            )

        # Validate against the cached schema
        try:
            import jsonschema

            jsonschema.validate(instance=overrides_body, schema=harness.overrides_schema)
        except Exception as exc:
            errors = []
            if hasattr(exc, "message"):
                errors.append(str(exc.message))
            else:
                errors.append(str(exc))
            return _err(
                "Overrides validation failed: " + "; ".join(errors),
                error_type="overrides-invalid",
            )

        overrides_hash = hash_overrides(overrides_body)

        # Recompute overrides_dirty against the HarnessRendering snapshot
        rendering_storage = storage_provider.get_storage(HarnessRendering)
        rendering = await rendering_storage.get(harness_id)
        overrides_dirty = rendering is not None and overrides_hash != rendering.overrides_hash

        updated = await _write_fields(
            storage, harness, {"overrides": overrides_body, "overrides_hash": overrides_hash, "overrides_dirty": overrides_dirty},
        )
        if updated is None:
            return _changed_meanwhile(harness_id)
        return _ok(_harness_dict(updated))

    return _handler


def _make_enqueue_handler(
    storage_provider: "StorageProvider",
    event_bus: Any,
    claim_engine: Any,
    operation: HarnessOperation,
) -> ToolHandler:
    """Build a handler for FETCH or UNINSTALL (simple enqueue with 409 guard)."""

    async def _handler(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            harness_id = _IdArgs.model_validate(arguments).id
        except ValidationError as exc:
            return _err_from_validation(exc)
        storage = storage_provider.get_storage(Harness)
        harness = await storage.get(harness_id)
        if harness is None:
            return _err(f"Harness {harness_id!r} does not exist", error_type="not-found")

        # Fetch is inbound only; the delete route does not guard uninstall by direction.
        if operation == HarnessOperation.FETCH:
            refusal = _refuse_if_outbound(harness, "fetch")
            if refusal is not None:
                return refusal

        if harness.pending_operation is not None:
            return _err(
                f"Harness {harness_id!r} already has a pending operation: "
                f"{harness.pending_operation.value!r}",
                error_type="conflict",
            )

        changes: dict[str, Any] = {"pending_operation": operation}
        if operation == HarnessOperation.UNINSTALL:
            # As the delete route's default: an inbound harness removes the objects it installed, an outbound one keeps
            # the objects it merely tracks. The model default (False) would leave everything an agent's uninstall
            # was meant to remove.
            changes["uninstall_cascade"] = harness.direction == HarnessDirection.INBOUND
        updated = await _write_fields(storage, harness, changes)
        if updated is None:
            return _changed_meanwhile(harness_id)
        await announce_enqueued(harness_id=harness_id, event_bus=event_bus, claim_engine=claim_engine)
        return _ok(_harness_dict(updated))

    return _handler


def _make_install_handler(
    storage_provider: "StorageProvider", event_bus: Any, claim_engine: Any,
) -> ToolHandler:
    _INSTALL_ALLOWED = {HarnessStatus.DRAFT, HarnessStatus.READY, HarnessStatus.OUTDATED}

    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            harness_id = _IdArgs.model_validate(arguments).id
        except ValidationError as exc:
            return _err_from_validation(exc)
        storage = storage_provider.get_storage(Harness)
        harness = await storage.get(harness_id)
        if harness is None:
            return _err(f"Harness {harness_id!r} does not exist", error_type="not-found")

        refusal = _refuse_if_outbound(harness, "install")
        if refusal is not None:
            return refusal

        if harness.pending_operation is not None:
            return _err(
                f"Harness {harness_id!r} already has a pending operation: "
                f"{harness.pending_operation.value!r}",
                error_type="conflict",
            )

        if harness.status not in _INSTALL_ALLOWED:
            return _err(
                f"Harness {harness_id!r} status is {harness.status.value!r}; "
                f"install requires one of {[s.value for s in _INSTALL_ALLOWED]}",
                error_type="conflict",
            )

        if harness.overrides_schema is None:
            return _err(
                "No overrides schema cached; run harness__fetch first",
                error_type="overrides-schema-missing",
            )

        # Always validate the current overrides against the schema — even
        # for empty {} (the schema may declare required fields, in which
        # case empty input is invalid input, not a no-op).
        try:
            import jsonschema

            jsonschema.validate(
                instance=harness.overrides, schema=harness.overrides_schema,
            )
        except Exception as exc:
            errors = []
            if hasattr(exc, "message"):
                errors.append(str(exc.message))
            else:
                errors.append(str(exc))
            return _err(
                "Current overrides are invalid: " + "; ".join(errors),
                error_type="overrides-invalid",
            )

        refusal = _refuse_other_overrides(harness, arguments)
        if refusal is not None:
            return refusal

        updated = await _write_fields(storage, harness, {
            "pending_operation": HarnessOperation.INSTALL,
            "operation_requested_by": _requester(ctx),
            "operation_inputs": operation_input_digests(harness),
        })
        if updated is None:
            return _changed_meanwhile(harness_id)
        await announce_enqueued(harness_id=harness_id, event_bus=event_bus, claim_engine=claim_engine)
        return _ok(_harness_dict(updated))

    return _handler


def _make_sync_handler(
    storage_provider: "StorageProvider", event_bus: Any, claim_engine: Any,
) -> ToolHandler:
    _SYNC_ALLOWED = {HarnessStatus.INSTALLED, HarnessStatus.OUTDATED}

    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            harness_id = _IdArgs.model_validate(arguments).id
        except ValidationError as exc:
            return _err_from_validation(exc)
        storage = storage_provider.get_storage(Harness)
        harness = await storage.get(harness_id)
        if harness is None:
            return _err(f"Harness {harness_id!r} does not exist", error_type="not-found")

        refusal = _refuse_if_outbound(harness, "sync")
        if refusal is not None:
            return refusal

        if harness.pending_operation is not None:
            return _err(
                f"Harness {harness_id!r} already has a pending operation: "
                f"{harness.pending_operation.value!r}",
                error_type="conflict",
            )

        if harness.status not in _SYNC_ALLOWED:
            return _err(
                f"Harness {harness_id!r} status is {harness.status.value!r}; "
                f"sync requires one of {[s.value for s in _SYNC_ALLOWED]}",
                error_type="conflict",
            )

        if harness.available_bundle_hash is None:
            return _err(
                "No bundle fetched yet; run harness__fetch first",
                error_type="fetch-required",
            )

        refusal = _refuse_other_overrides(harness, arguments)
        if refusal is not None:
            return refusal

        updated = await _write_fields(storage, harness, {
            "pending_operation": HarnessOperation.SYNC,
            "operation_requested_by": _requester(ctx),
            "operation_inputs": operation_input_digests(harness),
        })
        if updated is None:
            return _changed_meanwhile(harness_id)
        await announce_enqueued(harness_id=harness_id, event_bus=event_bus, claim_engine=claim_engine)
        return _ok(_harness_dict(updated))

    return _handler


# ---------------------------------------------------------------------------
# Public factory
# ---------------------------------------------------------------------------


def build_harness_toolset_provider(
    *,
    storage_provider: "StorageProvider",
    event_bus: Any = None,
    claim_engine: Any = None,
    toolset_id: str = HARNESS_TOOLSET_ID,
) -> InternalToolsetProvider:
    """Construct the ``harness`` internal toolset.

    ``claim_engine`` is what makes an enqueued operation CLAIMABLE: the worker claims harness work only through lease rows,
    so a toolset built without one still writes ``pending_operation`` and publishes, but nothing will run the operation.
    The API lifespan passes the live engine; ``None`` is for standalone builds and tests.
    """
    registry: dict[str, tuple[Tool, ToolHandler]] = {
        "list": (TOOL_LIST, _make_list_handler(storage_provider)),
        "get": (TOOL_GET, _make_get_handler(storage_provider)),
        "register": (TOOL_REGISTER, _make_register_handler(storage_provider)),
        "update": (TOOL_UPDATE, _make_update_handler(storage_provider)),
        "update_overrides": (
            TOOL_UPDATE_OVERRIDES,
            _make_update_overrides_handler(storage_provider),
        ),
        "fetch": (
            TOOL_FETCH,
            _make_enqueue_handler(storage_provider, event_bus, claim_engine, HarnessOperation.FETCH),
        ),
        "install": (
            TOOL_INSTALL, _make_install_handler(storage_provider, event_bus, claim_engine),
        ),
        "sync": (TOOL_SYNC, _make_sync_handler(storage_provider, event_bus, claim_engine)),
        "uninstall": (
            TOOL_UNINSTALL,
            _make_enqueue_handler(storage_provider, event_bus, claim_engine, HarnessOperation.UNINSTALL),
        ),
    }
    # Install, sync and uninstall ship a gate, seeded disabled (ticket 01a16a29): their approval cards name the harness.
    apply_admin_gate_previews(toolset_id, registry)
    logger.info(
        "harness toolset assembled with %d tools (id=%s)",
        len(registry),
        toolset_id,
    )
    return InternalToolsetProvider(toolset_id=toolset_id, registry=registry)


__all__ = ["HARNESS_TOOLSET_ID", "build_harness_toolset_provider"]
