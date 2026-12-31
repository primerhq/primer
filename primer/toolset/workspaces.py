"""``workspaces`` reserved internal toolset: providers, templates, workspaces, sessions, files and the workspace log.

Always available, built once at app startup like ``system``. ``watch_files`` and ``invoke_graph`` belong to the
``workspace_ext`` reserved toolset; their handlers and resume hooks are defined here and imported by that module.
"""

from __future__ import annotations

import asyncio
import base64
from functools import cache
import json
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, ValidationError, ValidationInfo, field_validator, model_validator
from pydantic_core import PydanticCustomError

from primer.access.person import person_for_tool
from primer.access.policy import readable_parent_filter, require, visible_predicate
from primer.access.workspaces import require_workspace, workspace_level
from primer.bus.watch_notify import wake_watchers_best_effort
from primer.agent.inner_dispatch import run_principal
from primer.common.entity_checks import EntityCheckError
from primer.common.validation_errors import without_input
from primer.model.access import Access, AccessLevel
from primer.model.chat import Tool, ToolCallResult
from primer.model.common import preserve_masked_secrets, refuse_served_masks
from primer.model.except_ import (
    AccessDeniedError,
    BadRequestError,
    ConfigError,
    ConflictError,
    PrimerError,
    NotFoundError,
)
from primer.model.except_ import ValidationError as PrimerValidationError
from primer.model.principal import person_ref
from primer.model.storage import (
    CursorPage,
    FieldRef,
    OffsetPage,
    Op,
    OrderBy,
    Predicate,
    Value,
)
from primer.secret.references import check_secret_references, secret_referrer_after_write
from primer.storage.secret_fields import refuse_secret_fields
from primer.model.workspace import (
    WORKSPACE_ID_PATTERN,
    Workspace as WorkspaceRow,
    WorkspaceProvider,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
    env_uses_secret,
)
from primer.model.workspace_refusal import ReservedWorkspaceError, WorkspaceNotImplementedError, WorkspaceRefusedError
from primer.model.work_priority import SessionPriorityRequest
from primer.model.workspace_session import (
    SessionBinding,
    SessionState,
    SessionStatus,
    WorkspaceSession,
    session_state_predicate,
)
from primer.model.yield_ import ToolContext, Yielded, scoped_event_key
from primer.session.peer_messages import (
    REFUSE_RESTART_NEEDS_INPUT,
    PeerMessageRefused,
    PeerSendResult,
    list_child_session_summaries,
    list_workspace_session_summaries,
    send_peer_message,
)
from primer.session.title import TITLE_MAX_CHARS
from primer.tap.cursor import TapCursor
from primer.tap.reader import read_batch
from primer.tap.selector import TapSelector, TapSelectorError, TapSelectorTimeout, check_selector
from primer.session.slot_view import overlay_row_on_slot_info, overlay_rows_on_infos
from primer.session.children import NotAChildError, resolve_child
from primer.toolset._describe import make_tool
from primer.toolset._helpers import err as _err, ok as _ok
from primer.toolset._system_guards import (
    CrudGuards,
    ToolReference,
    refuse_create,
    refuse_delete,
    refuse_delete_id,
    refuse_delete_if_referenced,
    refuse_update,
)
from primer.toolset.internal import InternalToolsetProvider, ToolHandler
from primer.workspace.provider_choices import list_provider_choices
from primer.workspace.reserved import reserved_tree, reserved_tree_for_resolved, reserved_trees
from primer.workspace.row_writes import write_workspace_fields
from primer.workspace.search import workspace_search_predicate
from primer.workspace.template_privilege import (
    admin_only_override_fields,
    admin_only_settings_held,
    admin_only_template_changes,
    held_refusal_message,
    refusal_message,
)
from primer.workspace.template_secrets import restore_template_secrets


if TYPE_CHECKING:
    from primer.api.registries import WorkspaceRegistry
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage_provider import StorageProvider
    from primer.model.runner import RunnerMachine
    from primer.tap.router import WorkspaceTapRouter
    from primer.worker.yield_resume_registry import ResumeContext


logger = logging.getLogger(__name__)


WORKSPACES_TOOLSET_ID = "workspaces"


# ===========================================================================
# JSON / error helpers
# ===========================================================================


def _err_from_validation(exc: ValidationError) -> ToolCallResult:
    return _err(
        "argument validation failed: " + json.dumps(without_input(exc.errors()), default=str),
        error_type="validation-error",
    )


def _err_from_primer(exc: PrimerError, *, error_type: str) -> ToolCallResult:
    return _err(getattr(exc, "message", str(exc)), error_type=error_type)


def _caller_is_admin(ctx: ToolContext | None) -> bool:
    """Whether the caller of this tool call is an admin: the ONE rule for every admin check in this toolset.

    The caller is :func:`~primer.access.person.person_for_tool`'s person, the one every access check of this toolset
    asks: a ToolContext's ``initiated_by`` (a context with no initiator is an unknown caller, NOT the request's); with
    no context a delegated (sub)agent run, which is unattributed even when an admin started it over MCP; then the acting
    person; then the MCP request's actor. An unknown caller is no admin (fail closed); the internal ``system`` actor is.
    """
    return person_for_tool(ctx).is_admin


def _mcp_caller_ref():
    """The MCP request's actor as a persisted ref (a call with no ToolContext is the MCP endpoint), else ``None``.

    A session started over MCP runs as the account behind the token, so it can use what that account can read; with no
    known caller it stays unattributed (an ordinary user that reads only public rows)."""
    from primer.mcp.server import current_actor
    from primer.model.principal import PrincipalRef

    actor = current_actor.get()
    if actor is None or actor.type == "system":
        return None
    return PrincipalRef.from_principal(actor)


def _trusted_mcp_steer_input(ctx: ToolContext | None, args: "_SteerArgs"):
    """Return authority only for one authenticated, direct MCP invocation."""
    if ctx is not None:
        return None
    from hashlib import sha256

    from primer.agent.invoke import _RUN_ID
    from primer.mcp.server import current_actor, current_mcp_invocation
    from primer.model.principal import PrincipalRef, person_ref
    from primer.session.responder_wake_intent import TrustedResponderInput

    if _RUN_ID.get() is not None:
        return None
    actor = current_actor.get()
    invocation = current_mcp_invocation.get()
    person = person_ref(PrincipalRef.from_principal(actor)) if actor is not None else None
    if person is None or invocation is None:
        return None
    request_identity, accepted_at, occurrence_nonce = invocation
    payload_digest = sha256(args.instruction.encode()).hexdigest()
    occurrence = sha256(
        (
            "mcp-steer-responder-v1\0"
            + request_identity
            + "\0"
            + occurrence_nonce
            + "\0"
            + person.type
            + "\0"
            + person.id
            + "\0"
            + args.workspace_id
            + "\0"
            + args.session_id
            + "\0"
            + payload_digest
        ).encode()
    ).hexdigest()[:32]
    return TrustedResponderInput(
        person=person,
        domain="mcp_steer",
        occurrence=occurrence,
        accepted_at=accepted_at,
    )


def _caller_actor(ctx: ToolContext | None) -> str:
    """The actor an event raised by this tool call is attributed to: the run's initiator, or, on the MCP endpoint (no ToolContext), the
    request's actor; ``system`` when neither is known."""
    from primer.events.recorder import actor_of

    if ctx is not None:
        return actor_of(ctx.initiated_by)
    from primer.mcp.server import current_actor

    return actor_of(current_actor.get())


def _unknown_workspace(workspace_id: str) -> NotFoundError:
    """What a workspace that does not exist answers, in the registry's words (``WorkspaceRegistry.get_workspace_row``): an out-of-reach workspace
    answers exactly this, so its id is never confirmed."""
    return NotFoundError(f"Workspace {workspace_id!r} does not exist")


_CHILD_OUTSIDE_A_SESSION = "child: true works only from inside a session, whose child sessions it means"


def _session_not_on_workspace(args: "_WorkspaceSessionArgs") -> str:
    return f"Session {args.session_id!r} does not exist on workspace {args.workspace_id!r}"


def _outside_a_workspace_session(tool_name: str) -> ToolCallResult:
    """The refusal of a session-scoped tool called with no calling workspace session: no tool context at all (what the MCP endpoint dispatches with),
    or a context with no session or no workspace (a chat). ``list_my_sessions`` and ``message_session`` take WHO is calling from the context and
    nowhere else, so without one there is nothing to list or to send from."""
    return _err(f"{tool_name} works only inside a workspace session", error_type="unsupported-surface")


async def _refuse_reserved_read(
    ws: Any, path: str, ctx: ToolContext | None,
) -> ToolCallResult | None:
    """A ``forbidden`` error when a non-admin names a path in the runtime's
    ``.state`` / ``.tmp`` trees, else ``None``."""
    if _caller_is_admin(ctx):
        return None
    tree = await reserved_tree_for_resolved(ws, path)  # resolved as the backend does, links included
    if tree is None:
        return None
    return _err(
        f"{path!r} is inside the workspace runtime's reserved {tree!r} tree; "
        "only an admin may read it",
        error_type="forbidden",
    )


def _refuse_non_admin(fields: list[str], ctx: ToolContext | None) -> ToolCallResult | None:
    """The REST rule on admin-only template fields: refuse a non-admin that writes them."""
    if fields and not _caller_is_admin(ctx):
        return _err(refusal_message(fields), error_type="forbidden")
    return None


def _template_delete_refusal(
    _entity: None, existing: WorkspaceTemplate, ctx: ToolContext | None,
) -> ToolCallResult | None:
    """Deleting a template that holds admin-only settings is admin-only too, as on REST."""
    held = admin_only_settings_held(existing)
    if held and not _caller_is_admin(ctx):
        return _err(held_refusal_message(held, "delete"), error_type="forbidden")
    return None


def _template_refusal(
    entity: WorkspaceTemplate, existing: WorkspaceTemplate | None, ctx: ToolContext | None,
) -> ToolCallResult | None:
    """Admin-only template fields first, then the Kubernetes overlay allowlist, which binds admins too.

    A stored template that HOLDS an admin-only value is not user-editable at all, as on REST.
    """
    held = admin_only_settings_held(existing)
    if held and not _caller_is_admin(ctx):
        return _err(held_refusal_message(held), error_type="forbidden")
    refusal = _refuse_non_admin(admin_only_template_changes(entity, existing), ctx)
    if refusal is not None:
        return refusal
    from primer.workspace.k8s.backend import _validate_template_overrides
    try:
        _validate_template_overrides(entity)
    except ConfigError as exc:
        return _err(str(exc), error_type="validation-error")
    return None


def _restore_template_secrets(entity: WorkspaceTemplate, existing: WorkspaceTemplate | None, ctx: ToolContext | None) -> None:
    """The REST rule on the masks of a served template body: an admin's password comes back for the same origin and user, a non-admin's only for the whole unchanged URL."""
    restore_template_secrets(entity, existing, admin=_caller_is_admin(ctx))


#: Work carried on after its caller was cancelled. A strong reference: asyncio keeps tasks weakly, so without this a
#: teardown could be garbage-collected half done.
_CARRIED_ON: set[asyncio.Task] = set()


async def _carry_on(work: Awaitable[Any], *, what: str) -> Any:
    """Await ``work`` as its own task that runs to its end even when the caller is cancelled.

    A cancel of the caller is raised here at once, so the cancellation semantics are unchanged, but ``work`` is not
    cancelled with it: a multi-step teardown (the instance, then its sessions, then the row) must not stop between two
    steps and leave a row pointing at a dead instance. If ``work`` then fails, nobody is awaiting it, so the failure is
    logged here rather than lost.
    """
    task = asyncio.ensure_future(work)
    _CARRIED_ON.add(task)
    task.add_done_callback(_CARRIED_ON.discard)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            task.add_done_callback(lambda t: _log_carried_on_outcome(t, what=what))
        raise


def _log_carried_on_outcome(task: asyncio.Task, *, what: str) -> None:
    if task.cancelled() or task.exception() is None:
        return
    logger.error("%s: failed after its caller was cancelled", what, exc_info=task.exception())


# ===========================================================================
# Argument models
# ===========================================================================


class _PaginationArgs(BaseModel):
    limit: int = Field(default=20, ge=1, le=200)
    offset: int | None = Field(default=None, ge=0)
    cursor: str | None = Field(default=None)
    order_by: list[str] | None = Field(default=None)


class _ListWorkspacesArgs(_PaginationArgs):
    retention: Literal["kept", "throwaway"] | None = Field(default=None, description="Only rows with this retention marker.")
    q: str | None = Field(
        default=None, max_length=500, description="Case-insensitive substring match over name and purpose.",
    )


class _IdArgs(BaseModel):
    id: str = Field(..., min_length=1, description="Entity id.")


class _RemoteMachineArgs(BaseModel):
    """The id of a remote workspace provider whose machine status is read."""

    id: str = Field(..., min_length=1, description="Id of the remote workspace provider.")


class _DeleteWorkspaceArgs(_IdArgs):
    forget: bool = Field(
        default=False, description="Drop the workspace of an offline machine and leave its files on that machine.",
    )


class _NoArgs(BaseModel):
    """A tool that takes no arguments."""


class _CreateProviderArgs(BaseModel):
    entity: WorkspaceProvider = Field(..., description="WorkspaceProvider body.")


class _CreateTemplateArgs(BaseModel):
    entity: WorkspaceTemplate = Field(..., description="WorkspaceTemplate body.")


class _UpdateTemplateArgs(BaseModel):
    id: str = Field(..., min_length=1)
    entity: WorkspaceTemplate = Field(...)


class _CreateWorkspaceArgs(BaseModel):
    # Same rule as REST (WorkspaceCreateBody.id): the id names a directory
    # under the workspace root, so a traversal id must not reach the backend.
    id: str | None = Field(default=None, pattern=WORKSPACE_ID_PATTERN)
    template_id: str = Field(..., min_length=1)
    overrides: WorkspaceTemplateOverrides | None = Field(default=None)
    purpose: str | None = Field(
        default=None, max_length=500, description="What the workspace is for, in one or two sentences.",
    )
    retention: Literal["kept", "throwaway"] = Field(
        default="throwaway",
        description="'kept': a reusable component you curate and reuse. 'throwaway': one-off work (default).",
    )


class _UpdateWorkspaceArgs(BaseModel):
    """Only the fields present in the call change; the rest are left as they are (as the REST PATCH body)."""

    id: str = Field(..., min_length=1, description="Id of the Workspace to update.")
    name: str | None = Field(default=None, description="New human-readable label; empty or null clears it.")
    purpose: str | None = Field(default=None, max_length=500, description="What the workspace is for; empty or null clears it.")
    retention: Literal["kept", "throwaway"] | None = Field(default=None)


class _CreateSessionArgs(SessionPriorityRequest):
    workspace_id: str = Field(..., min_length=1)
    binding: SessionBinding
    name: str | None = Field(
        default=None,
        max_length=TITLE_MAX_CHARS,
        description=(
            "Optional short name for the session: a few words that say the "
            "task, never an id or a paste of the instructions. Given, the "
            "session is titled with it instead of deriving a title from "
            "the first instruction."
        ),
    )
    initial_instructions: str | None = None
    base_prompt: str | None = Field(
        default=None,
        description=(
            "Optional launch-time base prompt: standing instructions this "
            "session's own agent(s) follow on every turn, assembled at the "
            "head of the session's system prompt. Set once here and never "
            "written again (no steer, restart or update touches it)."
        ),
    )
    base_runbook: str | None = Field(
        default=None,
        description=(
            "Optional system runbook to seed the session with: the slug "
            "path of a page under runbooks/ in the platform wiki (for "
            "example runbooks/plan-a-large-task). The server copies the "
            "page text verbatim into the session base prompt, ahead of a "
            "base_prompt given alongside it, and records the page with the "
            "wiki content hash on the row. Set once here and never written "
            "again. Only runbooks/ paths may be named (any other path is "
            "refused); a page that is missing is a not-found."
        ),
    )
    auto_start: bool = True
    autonomous: bool | None = None
    graph_input: Any | None = None
    child: bool = Field(
        default=True,
        description=(
            "When true (the default) and the call is made from a session, the new session is that session's child: "
            "its row records the caller as its parent. False starts an independent session."
        ),
    )
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _refuse_report_back(cls, data: Any) -> Any:
        # Ignored like other unknown arguments, it would leave an agent with old instructions waiting for a report for ever.
        if isinstance(data, dict) and data.get("report_back"):
            raise PydanticCustomError(
                "report_back_removed",
                "report_back no longer exists: nothing reports by itself. Leave it out, and subscribe to your children's "
                "events with system__wait_for_event (wiki page sessions/parent-and-child-sessions)",
            )
        return data

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        # mode="before": the strip lands before the max_length check, so the
        # cap counts the stripped name (padding around a near-limit name is
        # not part of it); a blank name becomes None so the row falls back
        # to the title derivation instead of a blank.
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


_CHILD_TARGET = (
    "True when the target is a session below yours (a child, a child's child and so on); workspace_id is then not "
    "needed, and any other session is refused as not-a-child."
)


class _WorkspaceSessionArgs(BaseModel):
    child: bool = Field(default=False, description=_CHILD_TARGET)
    # Declared after ``child``, which its check reads.
    workspace_id: str | None = Field(
        default=None, min_length=1, validate_default=True, description="The session's workspace. Required unless child is true.",
    )
    session_id: str = Field(..., min_length=1)

    @field_validator("workspace_id")
    @classmethod
    def _required_without_child(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None and not info.data.get("child"):
            raise PydanticCustomError("missing", "Field required")
        return value


class _GroupSessionArgs(_WorkspaceSessionArgs):
    with_children: bool = Field(
        default=False,
        description=(
            "True to act on the session and everything below it, at any depth; full access to every workspace in the "
            "group is needed. The answer is then {session, children: [{session_id, workspace_id, result}]}, result "
            "done or skipped."
        ),
    )


class _SessionMessagesArgs(_WorkspaceSessionArgs):
    after_seq: int | None = Field(
        default=None, ge=0,
        description="Return only records with seq above this (poll with the last seq you saw).",
    )
    limit: int = Field(default=200, ge=1, le=1000)
    offset: int = Field(
        default=0, ge=0,
        description="Skip this many records (from the end when ``tail`` is true), as the REST route.",
    )
    tail: bool = Field(
        default=False,
        description="Return the most recent ``limit`` records instead of the oldest.",
    )


class _SteerArgs(_WorkspaceSessionArgs):
    instruction: str = Field(..., min_length=1)


class _RestartArgs(_WorkspaceSessionArgs):
    input: str | None = Field(
        default=None,
        description="Optional new initial input for the re-opened session.",
    )


class _WorkspaceListSessionsArgs(BaseModel):
    workspace_id: str = Field(..., min_length=1)
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class _FindSessionsArgs(BaseModel):
    workspace_id: str | None = Field(None, min_length=1)
    agent_id: str | None = Field(None, min_length=1)
    state: SessionState | None = None
    initiated_by: str | None = Field(
        None,
        min_length=1,
        description="The initiating principal's id (PrincipalRef.id)",
    )
    ended_after: datetime | None = Field(
        None,
        description="ISO 8601; only sessions that ended at or after this instant (naive means UTC).",
    )
    ended_before: datetime | None = Field(
        None,
        description="ISO 8601; only sessions that ended strictly before this instant (naive means UTC).",
    )
    offset: int = Field(
        0,
        ge=0,
        description="How many matching rows to skip; page past the first 200.",
    )
    limit: int = Field(20, ge=1, le=200)
    child: bool = Field(
        default=False,
        description="Only your own child sessions (the direct ones), with child_count on each row.",
    )


class _ListMySessionsArgs(BaseModel):
    state: SessionState | None = Field(
        default=None,
        description="Only the sessions in this state (waiting, running, parked or ended); omit it for all of them.",
    )
    limit: int = Field(default=50, ge=1, le=200, description="How many sessions to return, newest first.")
    child: bool = Field(
        default=False,
        description="Your child sessions (the direct ones) in every workspace, instead of your workspace's sessions.",
    )


class _MessageSessionArgs(BaseModel):
    session_id: str = Field(
        ...,
        min_length=1,
        description=(
            "The session to message: an id from list_my_sessions (your own workspace) or, with full access to the target's workspace, "
            "from find_sessions (any workspace)."
        ),
    )
    text: str = Field(
        ...,
        min_length=1,
        description="The message. Write larger outputs to a file and send its path.",
    )
    child: bool = Field(
        default=False,
        description="True to refuse (not-a-child) a session that is not below yours, before anything is sent.",
    )
    mode: Literal["auto", "if_idle"] = Field(
        default="auto",
        description=(
            "auto delivers by the session's state (an idle session starts its next turn with it, a busy one reads it at its next turn boundary). "
            "if_idle sends only when the session would start a turn now, and is refused (conflict) when it is busy, waiting or paused."
        ),
    )


class _WorkspacePathArgs(BaseModel):
    workspace_id: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)


# Bounds a recursive=True walk's own cost, same magnitude and
# reasoning as the HTTP files route's _MAX_RECURSIVE_WALK_ENTRIES
# (primer/api/routers/workspaces.py) - a private module
# constant each, not shared, since these are unrelated call sites that
# happen to want the same safety margin.
_MAX_RECURSIVE_WALK_ENTRIES = 10_000


class _ListFilesArgs(BaseModel):
    workspace_id: str = Field(..., min_length=1)
    path: str = Field(default=".")
    recursive: bool = Field(default=False)
    limit: int = Field(default=200, ge=1, le=2000)
    offset: int = Field(default=0, ge=0)


class _ReadFileArgs(_WorkspacePathArgs):
    encoding: str = Field(
        default="text",
        description="``text`` (UTF-8 decode) or ``base64`` (binary as base64).",
    )


class _WriteFileArgs(_WorkspacePathArgs):
    content: str = Field(..., description="File content; encoding selects interpretation.")
    encoding: str = Field(
        default="text",
        description="``text`` (UTF-8 encoded as-is) or ``base64`` (decoded to raw bytes).",
    )


class _LogArgs(BaseModel):
    workspace_id: str = Field(..., min_length=1)
    limit: int = Field(default=50, ge=1, le=500)


class _InvokeGraphArgs(BaseModel):
    graph_id: str = Field(..., min_length=1, description="Graph to run.")
    input: str = Field(..., min_length=1, description="Input for the graph.")


class _WorkspaceTapArgs(BaseModel):
    """Arguments for the ``workspace_tap`` drain tool.

    ``selector`` is a raw :class:`~primer.tap.selector.TapSelector` JSON
    object (``{sessions?, events?}``); ``cursor`` is the opaque
    batch-level resume token returned as ``next_cursor`` by a prior call
    (NOT the per-event ``cursor`` placeholder).
    """

    workspace_id: str = Field(..., min_length=1)
    selector: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional TapSelector as a JSON object with optional "
            "``sessions`` / ``events`` predicates. Scopes which sessions "
            "and events the drain returns. Malformed → a tool error. An "
            "``events`` LIKE / ILIKE pattern is at most 1000 characters, "
            "and one drain may spend 1 s matching them."
        ),
    )
    cursor: str | None = Field(
        default=None,
        description=(
            "Opaque resume token from a prior call's ``next_cursor``. "
            "Absent / empty / garbage decodes to a fresh drain from the "
            "start. This is the batch-level cursor — NOT the per-event "
            "``cursor`` field, which is only a reader placeholder."
        ),
    )
    limit: int = Field(
        default=200,
        ge=1,
        le=1000,
        description="Maximum events to return in one drain (1..1000).",
    )
    wait_seconds: float = Field(
        default=0.0,
        ge=0.0,
        le=30.0,
        description=(
            "Bounded long-poll. When the immediate drain is empty and "
            "``wait_seconds > 0``, wait up to this many seconds for a new "
            "tick, then drain ONCE more (may still be empty). ``0`` (the "
            "default) is non-blocking."
        ),
    )


# ===========================================================================
# Pagination helpers
# ===========================================================================


def _parse_page(args: _PaginationArgs) -> OffsetPage | CursorPage:
    if args.offset is not None and args.cursor is not None:
        raise ValueError("supply either ``offset`` or ``cursor``, not both")
    if args.cursor is not None:
        return CursorPage(cursor=args.cursor, length=args.limit)
    return OffsetPage(offset=args.offset or 0, length=args.limit)


def _parse_order_by(spec: list[str] | None) -> list[OrderBy] | None:
    if spec is None:
        return None
    parsed: list[OrderBy] = []
    for entry in spec:
        if ":" in entry:
            field, direction = entry.split(":", 1)
            direction = direction.strip().lower() or "asc"
            if direction not in ("asc", "desc"):
                raise ValueError(
                    f"invalid order_by direction {direction!r} in {entry!r}"
                )
        else:
            field, direction = entry, "asc"
        parsed.append(OrderBy(field=field.strip(), direction=direction))  # type: ignore[arg-type]
    return parsed


# ===========================================================================
# Generic CRUD helpers
# ===========================================================================


_OnMutate = Callable[[str], Awaitable[None]] | None
#: ``(entity, existing or None, ctx) -> refusal or None``: a write rule that depends on who the caller is.
_PrivilegeCheck = Callable[[Any, Any, "ToolContext | None"], ToolCallResult | None] | None
#: ``(entity, existing, ctx) -> None``: puts the stored secrets back into a full-replace body (raises ``ValidationError`` for a mask that cannot be restored); the default is ``preserve_masked_secrets``.
_RestoreSecrets = Callable[[Any, Any, "ToolContext | None"], None] | None
#: ``(ctx) -> Access``: the ``access`` a create stores on the row, whatever the body sent (ownership stamping).
_StampAccess = Callable[["ToolContext | None"], Access] | None


#: ``(page or row, ctx) -> payload``: what a list or get tool serves instead of the stored page or row (a response-only field added to each row).
_Served = Callable[[Any, "ToolContext | None"], Awaitable[Any]] | None
#: ``ctx -> predicate or None``: the rows a caller's listing is confined to, ``None`` for every row (the access of the calling person).
_ListScope = Callable[["ToolContext | None"], Awaitable[Predicate | None]] | None
#: ``(ctx, id) -> bool``: whether the caller may see the row ``id``; a row it may not is answered exactly as a row that does not exist.
_GetScope = Callable[["ToolContext | None", str], Awaitable[bool]] | None


def _make_list_handler(
    storage_factory: Callable[[], Any], model_cls: type, *, served: _Served = None, scope: _ListScope = None,
) -> ToolHandler:
    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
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
            confined = await scope(ctx) if scope is not None else None
            storage = storage_factory()
            if confined is None:
                listed = await storage.list(page, order_by=order_by)
            else:
                listed = await storage.find(confined, page, order_by=order_by)
            return _ok(await served(listed, ctx) if served is not None else listed)
        except BadRequestError as exc:
            # A bad cursor (forged, or not this request's) is a client error,
            # answered like the secret-field refusal above.
            return _err(exc.message, error_type="validation-error")
        except PrimerError as exc:
            # A genuine storage fault is a tool error, as in the system tools,
            # not an exception out of call().
            return _err_from_primer(exc, error_type="storage-error")

    return _handler


def _make_get_handler(
    storage_factory: Callable[[], Any], cls_name: str, *, served: _Served = None, scope: _GetScope = None,
) -> ToolHandler:
    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _IdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        visible = scope is None or await scope(ctx, args.id)
        row = await storage_factory().get(args.id) if visible else None
        if row is None:
            return _err(
                f"{cls_name} {args.id!r} does not exist", error_type="not-found"
            )
        return _ok(await served(row, ctx) if served is not None else row)

    return _handler


def _make_create_handler(
    args_cls: type[BaseModel],
    storage_factory: Callable[[], Any],
    cls_name: str,
    on_create: _OnMutate = None,
    guards: CrudGuards | None = None,
    privilege_check: _PrivilegeCheck = None,
    stamp_access: _StampAccess = None,
) -> ToolHandler:
    guards = guards or CrudGuards(kind=cls_name)

    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = args_cls.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        entity = args.entity  # type: ignore[attr-defined]
        if stamp_access is not None:
            # The body's ``access`` is never trusted: the row is stored with the
            # caller's ownership stamp instead.
            entity.access = stamp_access(ctx)  # type: ignore[attr-defined]
        refusal = refuse_create(guards, entity)
        if refusal is None and privilege_check is not None:
            refusal = privilege_check(entity, None, ctx)
            if inspect.isawaitable(refusal):
                refusal = await refusal
        if refusal is not None:
            return refusal
        # A create has nothing stored to restore a mask from: the copy-a-row move (get_*, a new id, create_*) would store the served masks as the values.
        try:
            refuse_served_masks(entity)
        except PrimerValidationError as exc:          # the REST twin is a 422
            return _err(exc.message, error_type="validation-error")
        storage = storage_factory()
        if await storage.get(entity.id) is not None:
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

    return _handler


def _make_update_handler(
    args_cls: type[BaseModel],
    storage_factory: Callable[[], Any],
    cls_name: str,
    on_update: _OnMutate = None,
    guards: CrudGuards | None = None,
    privilege_check: _PrivilegeCheck = None,
    restore: _RestoreSecrets = None,
    preserve_access: bool = False,
    post_restore_check: _PrivilegeCheck = None,
) -> ToolHandler:
    guards = guards or CrudGuards(kind=cls_name)

    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = args_cls.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        entity = args.entity  # type: ignore[attr-defined]
        if entity.id != args.id:  # type: ignore[attr-defined]
            return _err(
                f"path id {args.id!r} does not match body id {entity.id!r}",  # type: ignore[attr-defined]
                error_type="conflict",
            )
        storage = storage_factory()
        existing = await storage.get(args.id)  # type: ignore[attr-defined]
        if existing is None:
            return _err(
                f"{cls_name} {args.id!r} does not exist", error_type="not-found"  # type: ignore[attr-defined]
            )
        # The access check runs before the guards' refusals: a row the caller holds no level on answers exactly like a
        # missing one, whatever the guards would say of it (a reserved id, a managed row).
        refusal = privilege_check(entity, existing, ctx) if privilege_check is not None else None
        if inspect.isawaitable(refusal):
            refusal = await refusal
        if refusal is None:
            refusal = refuse_update(guards, entity, existing)
        if refusal is not None:
            return refusal
        if preserve_access:
            # The stored access is kept, whatever the body sent.
            entity.access = existing.access  # type: ignore[attr-defined]
        # get_* serves a masked secret (a url file source's password, an env value) and this is a full replace, so a caller that reads a row and writes it back would store the mask: the REST
        # routers run the same helper as an on_pre_update hook. A secret the caller really changed replaces the stored one; a mask that cannot be restored for this caller is refused.
        try:
            if restore is not None:
                restore(entity, existing, ctx)
            else:
                preserve_masked_secrets(entity, existing)
        except PrimerValidationError as exc:
            return _err(exc.message, error_type="validation-error")
        if post_restore_check is not None:
            # The reference check on the restored value: the masks are put back, so a kept
            # reference is judged like a written one, as the REST on_pre_update doors order it.
            refusal = post_restore_check(entity, existing, ctx)
            if inspect.isawaitable(refusal):
                refusal = await refusal
            if refusal is not None:
                return refusal
        try:
            if preserve_access:
                # Guarded on the stored sharing's rev (a share changed meanwhile is a conflict, never a resurrected grant).
                from primer.access.service import update_keeping_access

                updated = await update_keeping_access(storage, entity, existing, what=f"{cls_name} {args.id!r}")
            else:
                updated = await storage.update(entity)
        except ConflictError as exc:
            return _err(str(exc), error_type="conflict")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        if on_update is not None:
            await on_update(updated.id)
        return _ok(updated)

    return _handler


def _make_delete_handler(
    storage_factory: Callable[[], Any],
    cls_name: str,
    *,
    storage_provider: "StorageProvider",
    on_delete: _OnMutate = None,
    guards: CrudGuards | None = None,
    privilege_check: _PrivilegeCheck = None,
) -> ToolHandler:
    guards = guards or CrudGuards(kind=cls_name)

    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _IdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # A reserved id is protected whether or not a row exists, so this runs before the lookup (REST's on_pre_delete_id).
        refusal = refuse_delete_id(guards, args.id)
        if refusal is not None:
            return refusal
        storage = storage_factory()
        existing = await storage.get(args.id)
        if existing is None:
            return _err(
                f"{cls_name} {args.id!r} does not exist", error_type="not-found"
            )
        # The access check runs before the guards' refusals: an unreadable row answers like a missing one, so neither
        # the managed-by refusal nor a reference blocker names what it holds.
        refusal = privilege_check(None, existing, ctx) if privilege_check is not None else None
        if refusal is None:
            refusal = refuse_delete(guards, existing)
        if refusal is None:
            refusal = await refuse_delete_if_referenced(guards, existing, storage_provider, person_for_tool(ctx))
        if refusal is not None:
            return refusal
        try:
            await storage.delete(args.id)
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        if on_delete is not None:
            await on_delete(args.id)
        return _ok({"deleted": True, "id": args.id})

    return _handler


@cache
def _tool_args_schema(args_cls: type[BaseModel]) -> dict:
    """The args class's JSON schema, cached per class.

    ``model_json_schema()`` is a pure function of the immutable model class, and every toolset build re-derived it for
    all workspaces tools. Every args class is module-level, so the cache is bounded by the class count. Nothing mutates
    the returned dicts (the consumers are read-only), and ``make_tool``'s example validation is the tripwire: a
    corrupted schema fails the next build.
    """
    return args_cls.model_json_schema()


def _tool(
    name: str,
    args_cls: type[BaseModel],
    handler: ToolHandler,
    *,
    yields: bool = False,
    requires_workspace: bool = False,
    required_role: str | None = None,
    interruptible: bool = True,
) -> tuple[str, tuple[Tool, ToolHandler]]:
    return name, (
        make_tool(
            id=name,
            toolset_id=WORKSPACES_TOOLSET_ID,
            args_schema=_tool_args_schema(args_cls),
            yields=yields,
            requires_workspace=requires_workspace,
            required_role=required_role,
            interruptible=interruptible,
        ),
        handler,
    )


# ===========================================================================
# watch_files -- third yielding tool. Pauses the agent's turn until one of the watched paths changes on disk. The
# matching background watcher (primer/bus/watcher.py) polls mtimes and publishes a coalesced change burst on the event
# bus.
# ===========================================================================


class _WatchFilesArgs(BaseModel):
    """Workspace-relative paths to watch + polling/coalescing controls."""

    paths: list[str] = Field(
        ...,
        min_length=1,
        max_length=200,
        description=(
            "Workspace-relative paths to watch. Files and directories "
            "are both accepted; directories are watched recursively "
            "(at one level — child file mtime changes count). Paths "
            "must NOT be absolute and must NOT contain ``..`` segments "
            "(no traversal). Required, at least one path."
        ),
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0.0,
        description=(
            "Optional time limit. Without it the watch lasts until something "
            "changes or it is cancelled. If no change comes before the limit, "
            "the result is "
            "``{timed_out: true, changes: [], elapsed_seconds: ...}``."
        ),
    )
    batch_window_ms: int = Field(
        default=250,
        ge=0,
        le=5000,
        description=(
            "After the first change is detected, the watcher waits "
            "this many milliseconds for more changes before publishing "
            "one coalesced burst. Defaults to 250ms — tune up for "
            "noisy file systems (long compile, large directory tree)."
        ),
    )


def watch_files_resume(
    yield_metadata: dict[str, Any],
    event_payload: Any,
    ctx: "ResumeContext",
) -> ToolCallResult:
    """Resume hook for watch_files — translate payload into tool result.

    Three branches:

    * real changes (``{"changes": [...]}`` from the watcher) →
      ``{"timed_out": false, "changes": [...]}``
    * :class:`YieldTimeout` from the sweeper → ``{"timed_out": true,
      "changes": [], "elapsed_seconds": ...}``
    * :class:`YieldCancelled` from the cancel-yielded-tool API →
      ``{"cancelled": true, "cancel_reason": ..., "changes": []}``
    """
    from primer.model.yield_ import YieldCancelled, YieldTimeout  # avoid cycle

    if isinstance(event_payload, YieldTimeout):
        return _ok(
            {
                "timed_out": True,
                "changes": [],
                "elapsed_seconds": event_payload.elapsed_seconds,
            }
        )
    if isinstance(event_payload, YieldCancelled):
        return _ok(
            {
                "cancelled": True,
                "cancel_reason": event_payload.reason,
                "changes": [],
                "elapsed_seconds": event_payload.elapsed_seconds,
            }
        )
    changes = (
        event_payload.get("changes", [])
        if isinstance(event_payload, dict)
        else []
    )
    return _ok({"timed_out": False, "changes": list(changes)})


async def _watch_files_handler(
    arguments: dict[str, Any],
    *,
    ctx: ToolContext,
) -> ToolCallResult | Yielded:
    try:
        args = _WatchFilesArgs.model_validate(arguments)
    except ValidationError as exc:
        return _err_from_validation(exc)
    if ctx.session_id is None:
        return _err(
            "watch_files requires ctx.session_id; the worker must pass "
            "the live session id when invoking yielding tools",
            error_type="bad-request",
        )
    if ctx.workspace_id is None:
        return _err(
            "watch_files requires ctx.workspace_id; the watcher needs "
            "the workspace's filesystem root to resolve the paths",
            error_type="bad-request",
        )
    # Path hygiene: absolute paths and traversal segments could let
    # the agent escape the workspace sandbox. Reject upfront so the
    # watcher never has to defend against them.
    for p in args.paths:
        if p.startswith("/") or (len(p) >= 2 and p[1] == ":"):
            return _err(
                f"absolute paths not allowed: {p!r}",
                error_type="bad-request",
            )
        # Split on both POSIX and Windows separators so the check
        # works regardless of the host OS the agent runs on.
        segs = p.replace("\\", "/").split("/")
        if ".." in segs:
            return _err(
                f"path traversal not allowed: {p!r}",
                error_type="bad-request",
            )

    # Lazy: primer.graph imports the toolsets at package init. The node is folded into the key as ask_user's and the timer's are.
    from primer.graph._node_identity import current_graph_node_id

    return Yielded(
        tool_name="",  # provider stamps
        event_key=scoped_event_key("watch", ctx, current_graph_node_id()),
        timeout=args.timeout_seconds,
        resume_metadata={
            "paths": list(args.paths),
            "batch_window_ms": args.batch_window_ms,
            "workspace_id": ctx.workspace_id,
            "tool_call_id": ctx.tool_call_id,
            "registered_at_iso": datetime.now(timezone.utc).isoformat(),
        },
    )


# ===========================================================================
# invoke_graph: a yielding tool that runs a target graph inside the current workspace session (a child
# WorkspaceGraphExecutor under the session's state) and returns its output text. A child that parks parks the CALLING
# session: ``run_invoke_graph`` pushes a ``GraphFrame`` onto the YieldToWorker's ``frames`` and the resume walks it back
# into the child (``resume_invoke_graph``). A child that ends failed is an error result (``ChildGraphFailed``).
# ===========================================================================


async def _invoke_graph_handler(
    arguments: dict[str, Any],
    *,
    ctx: ToolContext,
) -> ToolCallResult | Yielded:
    from primer.agent.invoke import count_invocation_depth
    from primer.graph.invoke_graph import ChildGraphFailed, run_invoke_graph

    try:
        args = _InvokeGraphArgs.model_validate(arguments)
    except ValidationError as exc:
        return _err_from_validation(exc)
    if ctx.session_id is None or ctx.workspace_id is None:
        return _err(
            "invoke_graph is only available in workspace sessions",
            error_type="bad-request",
        )
    services = getattr(ctx, "graph_services", None)
    if services is None:
        return _err(
            "invoke_graph services are not available in this context",
            error_type="bad-request",
        )
    try:
        with count_invocation_depth():
            text = await run_invoke_graph(
                graph_id=args.graph_id,
                graph_input=args.input,
                services=services,
                tool_call_id=ctx.tool_call_id,
            )
    except ChildGraphFailed as failed:
        # The child ended failed: an error result the model can act on, the same body a resumed child delivers.
        return ToolCallResult(output=failed.result_json(), is_error=True)
    except (NotFoundError, ValueError) as exc:
        return _err(str(exc), error_type="bad-request")
    return _ok({"output": text})


# ===========================================================================
# Build the toolset
# ===========================================================================


def build_workspaces_toolset(
    *,
    storage_provider: "StorageProvider",
    workspace_registry: "WorkspaceRegistry",
    scheduler: "Any | None" = None,
    claim_engine: "Any | None" = None,
    event_bus: "Any | None" = None,
    tap_router: "WorkspaceTapRouter | None" = None,
    toolset_id: str = WORKSPACES_TOOLSET_ID,
    secret_provider: "SecretProvider | None" = None,
    resolve_provider: "Callable[[str], Awaitable[Any]] | None" = None,
) -> InternalToolsetProvider:
    """Construct the immutable ``_workspaces`` toolset.

    ``tap_router`` is the process-local :class:`~primer.tap.router.WorkspaceTapRouter`; it is consulted ONLY by
    ``workspace_tap`` to implement the bounded long-poll. When ``None`` the drain still works -- it just degrades
    ``wait_seconds`` to a non-blocking single drain.
    """
    registry: dict[str, tuple[Tool, ToolHandler]] = {}

    def _provider_storage():
        return storage_provider.get_storage(WorkspaceProvider)

    def _template_storage():
        return storage_provider.get_storage(WorkspaceTemplate)

    def _template_person(ctx: ToolContext | None):
        """The person behind a template-tool call: the run's initiator, else the MCP request's actor."""
        return person_for_tool(ctx)

    async def _template_list_scope(ctx: ToolContext | None) -> Predicate | None:
        """``list_workspace_templates`` confined to the caller's visibility predicate (``None`` for an admin)."""
        return visible_predicate(_template_person(ctx))

    async def _template_get_scope(ctx: ToolContext | None, template_id: str) -> bool:
        """``get_workspace_template`` answers a row the caller may not read exactly as a missing one."""
        row = await _template_storage().get(template_id)
        if row is None:
            return False
        try:
            require(_template_person(ctx), row.access, AccessLevel.READ, what=f"WorkspaceTemplate {template_id!r}")
            return True
        except (NotFoundError, AccessDeniedError):
            return False

    def _template_access_of(ctx: ToolContext | None) -> Access:
        """The ``access`` a new template is stored with: the caller as sole owner, ``Access()`` for an identity-less run."""
        person = _template_person(ctx)
        return Access.owned_by(person.user_id) if person.user_id is not None else Access()

    def _template_access_refusal(need: AccessLevel):
        """A template write-level check; a row the caller holds no level on answers exactly as a missing one."""

        def _refusal(_entity: Any, existing: WorkspaceTemplate, ctx: ToolContext | None) -> ToolCallResult | None:
            what = f"WorkspaceTemplate {existing.id!r}"
            try:
                require(_template_person(ctx), existing.access, need, what=what)
                return None
            except NotFoundError:
                return _err(f"{what} does not exist", error_type="not-found")
            except AccessDeniedError as exc:
                return _err(exc.message, error_type="forbidden")

        return _refusal

    async def _template_provider_refusal(
        entity: WorkspaceTemplate, existing: WorkspaceTemplate | None, ctx: ToolContext | None,
    ) -> ToolCallResult | None:
        """A template may name only a workspace provider its saver may use: as a missing one, unchanged ones unchecked."""
        from primer.workspace.provider_use import provider_unusable, provider_unusable_message

        if existing is not None and existing.provider_id == entity.provider_id:
            return None
        if await provider_unusable(storage_provider, person_for_tool(ctx), entity.provider_id):
            return _err(provider_unusable_message(entity.provider_id), error_type="not-found")
        return None

    async def _template_mount_refusal(entity: WorkspaceTemplate, ctx: ToolContext | None) -> ToolCallResult | None:
        """The saver must read the collection of every ``document`` file source, as the REST hooks check (final access review F15)."""
        from primer.workspace.resolvers import refuse_unreadable_document_mounts

        try:
            await refuse_unreadable_document_mounts(storage_provider, person_for_tool(ctx), entity.files)
        except NotFoundError as exc:
            return _err(exc.message, error_type="not-found")
        return None

    async def _template_reference_refusal(
        entity: WorkspaceTemplate, existing: WorkspaceTemplate | None, ctx: ToolContext | None,
    ) -> ToolCallResult | None:
        """An env value may only name a secret the saver can use, as the REST doors check. The update tool runs this
        AFTER the masks are restored (the ``post_restore_check`` slot), so it judges the value that will be stored; the
        referrer stamp diffs that same value against the stored row."""
        try:
            await check_secret_references(entity, person=person_for_tool(ctx), provider=secret_provider)
        except EntityCheckError as exc:
            return _err(exc.tool_message(), error_type=exc.tool_error_type)
        entity.secret_referrer = secret_referrer_after_write(entity, existing, person_for_tool(ctx).user_id)
        return None

    async def _workspace_provider_reference_refusal(
        entity: WorkspaceProvider, existing: WorkspaceProvider | None, ctx: ToolContext | None,
    ) -> ToolCallResult | None:
        """A credential field (a Kubernetes token, a container mTLS key) may only name a secret the saver can use.
        The update operation is the generated route tool, which dispatches the REST door that runs the same check; the
        referrer stamp records the saver on this create."""
        try:
            await check_secret_references(entity, person=person_for_tool(ctx), provider=secret_provider)
        except EntityCheckError as exc:
            return _err(exc.tool_message(), error_type=exc.tool_error_type)
        entity.secret_referrer = secret_referrer_after_write(entity, None, person_for_tool(ctx).user_id)
        return None

    async def _template_create_check(
        entity: WorkspaceTemplate, existing: WorkspaceTemplate | None, ctx: ToolContext | None,
    ) -> ToolCallResult | None:
        return (
            _template_refusal(entity, existing, ctx) or await _template_provider_refusal(entity, existing, ctx)
            or await _template_mount_refusal(entity, ctx)
            or await _template_reference_refusal(entity, existing, ctx)
        )

    async def _template_write_access_check(
        entity: WorkspaceTemplate, existing: WorkspaceTemplate | None, ctx: ToolContext | None,
    ) -> ToolCallResult | None:
        """``full`` before the admin-field checks (a row the caller cannot reach answers as a missing one)."""
        if existing is None:
            return _template_refusal(entity, None, ctx) or await _template_mount_refusal(entity, ctx)
        denial = _template_access_refusal(AccessLevel.FULL)(entity, existing, ctx)
        if denial is not None:
            return denial
        return (
            _template_refusal(entity, existing, ctx) or await _template_provider_refusal(entity, existing, ctx)
            or await _template_mount_refusal(entity, ctx)
        )

    def _template_delete_access_check(
        _entity: None, existing: WorkspaceTemplate, ctx: ToolContext | None,
    ) -> ToolCallResult | None:
        """``owner`` before the admin-field check."""
        denial = _template_access_refusal(AccessLevel.OWNER)(_entity, existing, ctx)
        if denial is not None:
            return denial
        return _template_delete_refusal(_entity, existing, ctx)

    def _workspace_storage():
        return storage_provider.get_storage(WorkspaceRow)

    def _session_row_storage():
        from primer.model.workspace_session import WorkspaceSession

        return storage_provider.get_storage(WorkspaceSession)

    def _session_rows_or_none():
        """The session row store, or ``None`` when the storage provider cannot hand it out: the overlay is advisory, so an
        unreachable store serves the slot as it is (and says so) and never turns into a tool error."""
        try:
            return _session_row_storage()
        except Exception:  # noqa: BLE001 -- advisory: the slot is still an answer
            logger.warning("workspace session tools: the session row store is unavailable; serving the slot as it is", exc_info=True)
            return None

    async def _overlay_row(info, workspace_id: str):
        rows = _session_rows_or_none()
        if rows is None:
            return info
        return await overlay_row_on_slot_info(info, rows, workspace_id=workspace_id)

    async def _overlay_rows(infos, workspace_id: str):
        rows = _session_rows_or_none()
        if rows is None:
            return list(infos)
        return await overlay_rows_on_infos(infos, rows, workspace_id=workspace_id)

    async def _inv_provider(eid: str) -> None:
        await workspace_registry.invalidate(eid)

    # What the REST workspace routers guard: the reserved bootstrap rows and a provider a template or a
    # workspace still references. A workspace carries a create-time template snapshot, so its provenance template is not a delete
    # dependency.
    # Imported here: the registry and the bootstrap defaults import toolsets, so module-level imports would be cycles.
    from primer.api.registries.provider_registry import RESERVED_WORKSPACE_PROVIDER_IDS
    from primer.bootstrap.defaults import RESERVED_WORKSPACE_TEMPLATES

    _reserved_templates = frozenset(RESERVED_WORKSPACE_TEMPLATES)
    provider_guards = CrudGuards(
        kind="workspace_provider",
        reserved_create_ids=RESERVED_WORKSPACE_PROVIDER_IDS,
        reserved_update_ids=RESERVED_WORKSPACE_PROVIDER_IDS,
        reserved_delete_ids=RESERVED_WORKSPACE_PROVIDER_IDS,
        references=(
            ToolReference("workspace_template", WorkspaceTemplate, "provider_id"),
            ToolReference("workspace", WorkspaceRow, "provider_id"),
        ),
    )

    template_guards = CrudGuards(
        kind="workspace_template",
        reserved_create_ids=_reserved_templates,
        reserved_update_ids=_reserved_templates,
        reserved_delete_ids=_reserved_templates,
    )

    # ------------------- Provider CRUD (no update) ---------------------
    name, entry = _tool(
        "list_workspace_providers",
        _PaginationArgs,
        _make_list_handler(_provider_storage, WorkspaceProvider),
        required_role="admin",
    )
    registry[name] = entry
    name, entry = _tool(
        "get_workspace_provider",
        _IdArgs,
        _make_get_handler(_provider_storage, "WorkspaceProvider"),
        required_role="admin",
    )
    registry[name] = entry
    name, entry = _tool(
        "create_workspace_provider",
        _CreateProviderArgs,
        _make_create_handler(
            _CreateProviderArgs, _provider_storage, "WorkspaceProvider", guards=provider_guards,
            privilege_check=_workspace_provider_reference_refusal,
            stamp_access=lambda ctx: Access(),  # a new provider is private; its use grant is set through set_entity_access (admins)
        ),
        required_role="admin",
    )
    registry[name] = entry
    name, entry = _tool(
        "delete_workspace_provider",
        _IdArgs,
        _make_delete_handler(
            _provider_storage, "WorkspaceProvider",
            storage_provider=storage_provider, on_delete=_inv_provider, guards=provider_guards,
        ),
        required_role="admin",
    )
    registry[name] = entry

    async def _list_workspace_provider_choices(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            _NoArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        try:
            from primer.model.runner import RunnerMachine

            return _ok(
                await list_provider_choices(
                    _provider_storage(), person_for_tool(ctx),
                    machine_storage=storage_provider.get_storage(RunnerMachine),
                )
            )
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")

    name, entry = _tool(
        "list_workspace_provider_choices",
        _NoArgs,
        _list_workspace_provider_choices,
        required_role="user",
    )
    registry[name] = entry

    async def _get_remote_machine(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _RemoteMachineArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if not _caller_is_admin(ctx):
            return _err("only an admin may read a remote machine's status", error_type="forbidden")
        try:
            from primer.model.runner import RunnerMachine
            from primer.model.workspace import WorkspaceProvider, WorkspaceProviderType
            from primer.workspace.remote.proof import is_post_quantum

            provider_storage = storage_provider.get_storage(WorkspaceProvider)
            provider = await provider_storage.get(args.id)
            if provider is None or provider.provider != WorkspaceProviderType.REMOTE:
                return _err(f"workspace provider {args.id!r} is not a remote machine", error_type="not-found")
            machine = await storage_provider.get_storage(RunnerMachine).get(args.id)
            if machine is None:
                return _ok({"status": "never_joined", "machine_name": provider.config.machine_name})
            from datetime import datetime, timezone

            now = datetime.now(timezone.utc)
            report = machine.report
            return _ok(
                {
                    "status": machine.status(now),
                    "machine_name": provider.config.machine_name,
                    "last_seen_at": machine.last_seen_at.isoformat() if machine.last_seen_at else None,
                    "report": report.model_dump(mode="json") if report is not None else None,
                    "post_quantum_key": None if machine.public_key is None else is_post_quantum(machine.public_key),
                }
            )
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")

    name, entry = _tool(
        "get_remote_machine",
        _RemoteMachineArgs,
        _get_remote_machine,
        required_role="admin",
    )
    registry[name] = entry

    # ------------------- Template CRUD (full) -------------------------
    name, entry = _tool(
        "list_workspace_templates",
        _PaginationArgs,
        _make_list_handler(_template_storage, WorkspaceTemplate, scope=_template_list_scope),
        required_role="user",
    )
    registry[name] = entry
    name, entry = _tool(
        "get_workspace_template",
        _IdArgs,
        _make_get_handler(_template_storage, "WorkspaceTemplate", scope=_template_get_scope),
        required_role="user",
    )
    registry[name] = entry
    name, entry = _tool(
        "create_workspace_template",
        _CreateTemplateArgs,
        _make_create_handler(
            _CreateTemplateArgs, _template_storage, "WorkspaceTemplate", guards=template_guards,
            privilege_check=_template_create_check, stamp_access=_template_access_of,
        ),
        required_role="user",
    )
    registry[name] = entry
    name, entry = _tool(
        "update_workspace_template",
        _UpdateTemplateArgs,
        _make_update_handler(
            _UpdateTemplateArgs, _template_storage, "WorkspaceTemplate", guards=template_guards,
            privilege_check=_template_write_access_check, restore=_restore_template_secrets,
            preserve_access=True, post_restore_check=_template_reference_refusal,
        ),
        required_role="user",
    )
    registry[name] = entry
    name, entry = _tool(
        "delete_workspace_template",
        _IdArgs,
        _make_delete_handler(
            _template_storage, "WorkspaceTemplate", storage_provider=storage_provider, guards=template_guards,
            privilege_check=_template_delete_access_check,
        ),
        required_role="user",
    )
    registry[name] = entry

    # ------------------- Workspace CRUD (no update) -------------------
    async def _default_workspace_id(ctx: ToolContext | None) -> str | None:
        """The caller's own default workspace; an id-less person (auth disabled) gets the install-wide one."""
        from primer.bootstrap.prime import resolve_default_workspace_id

        return await resolve_default_workspace_id(storage_provider, person_for_tool(ctx))

    def _with_is_default(
        row: WorkspaceRow, default_id: str | None, machine: "RunnerMachine | None" = None,
    ) -> dict[str, Any]:
        """A served workspace row: the stored row plus ``is_default``, ``env_uses_secret`` and ``exec_isolation``, the
        response-only flags the REST rows carry: an agent finds the default workspace (prime) by the first, never by its
        name, which is a label anyone may give any workspace; the second says the env names a ``${secret:NAME}``
        placeholder; the third is the same value the REST detail computes (``_workspace_exec_isolation``), so the tool
        answer and the route's body agree. ``machine`` is the row's ``RunnerMachine`` when the workspace lives on a
        remote machine: its exec_isolation is the level that machine reported, never this host's.
        """
        from primer.api.routers.workspaces import _workspace_exec_isolation

        return {
            **row.model_dump(mode="json"),
            "is_default": row.id == default_id,
            "env_uses_secret": env_uses_secret(row),
            "exec_isolation": _workspace_exec_isolation(row, machine),
        }

    async def _machines_for(rows: list[WorkspaceRow]) -> dict[str, "RunnerMachine"]:
        """The ``RunnerMachine`` rows of the remote rows' providers, in ONE query for the whole page (never one per row);
        the same read the routes make (``_machines_for_remote_rows``)."""
        from primer.api.routers.workspaces import _machines_for_remote_rows

        return await _machines_for_remote_rows(rows, storage_provider)

    async def _workspace_page_served(page: Any, ctx: ToolContext | None) -> dict[str, Any]:
        default_id = await _default_workspace_id(ctx)
        machines = await _machines_for(list(page.items))
        return {
            **page.model_dump(mode="json"),
            "items": [_with_is_default(row, default_id, machines.get(row.provider_id)) for row in page.items],
        }

    async def _workspace_row_served(row: WorkspaceRow, ctx: ToolContext | None) -> dict[str, Any]:
        machines = await _machines_for([row])
        return _with_is_default(row, await _default_workspace_id(ctx), machines.get(row.provider_id))

    async def _access_guard(ctx: ToolContext | None, workspace_id: str, need: AccessLevel) -> ToolCallResult | None:
        """What the caller's person holds on ``workspace_id``, asked at the point a tool would look the workspace up.

        The run acts as its turn's person (:func:`primer.access.person.person_for_tool`), never as the calling session's reach: a workspace the
        person holds no level on answers exactly as one that does not exist (the registry's own words, so an id seen in a file or a log is never
        confirmed), and a level below ``need`` answers ``forbidden``. Admins and the auth-disabled system principal hold every level.
        """
        person = person_for_tool(ctx)
        try:
            await require_workspace(storage_provider, person, workspace_id, need)
            return None
        except NotFoundError:
            return _err_from_primer(_unknown_workspace(workspace_id), error_type="not-found")
        except AccessDeniedError as exc:
            return _err(exc.message, error_type="forbidden")

    async def _group_action(args: "_GroupSessionArgs", ctx: ToolContext | None, verb: str) -> ToolCallResult:
        """``with_children``: act on the session and everything below it, and say what happened to each one below."""
        from primer.session import groups

        sessions = _session_row_storage()
        row = await sessions.get(args.session_id)
        if row is None or row.workspace_id != args.workspace_id:
            return _err_from_primer(NotFoundError(_session_not_on_workspace(args)), error_type="not-found")
        deps = groups.SessionActionDeps(
            scheduler=scheduler, claim_engine=claim_engine, event_bus=event_bus, workspace_registry=workspace_registry,
            resolve_provider=resolve_provider,
        )
        act = {
            "stop": groups.stop_group, "pause": groups.pause_group, "resume": groups.resume_group,
            "cancel": groups.cancel_group,
        }[verb]
        try:
            results = await act(storage_provider, row, person=person_for_tool(ctx), deps=deps)
        except AccessDeniedError as exc:
            return _err(exc.message, error_type="forbidden")
        after = await sessions.get(row.id) or row
        return _ok({
            "session": after.model_dump(mode="json"),
            "children": [asdict(result) for result in results if result.session_id != row.id],
        })

    async def _child_target(args: Any, ctx: ToolContext | None) -> tuple[Any, ToolCallResult | None]:
        """``child: true`` names a session below the caller: check that, and take its workspace from its row."""
        if not args.child:
            return args, None
        if ctx is None or not ctx.session_id:
            return args, _err(_CHILD_OUTSIDE_A_SESSION, error_type="bad-request")
        try:
            row = await resolve_child(storage_provider, caller_id=ctx.session_id, session_id=args.session_id)
        except NotAChildError as exc:
            return args, _err(exc.message, error_type="not-a-child")
        if not await _workspace_visible(ctx, row.workspace_id):
            # Without naming the workspace: the caller did not, and may not know it.
            return args, _err(f"Session {args.session_id!r} does not exist", error_type="not-found")
        if "workspace_id" in type(args).model_fields:
            args = args.model_copy(update={"workspace_id": row.workspace_id})
        return args, None

    async def _workspace_visible(ctx: ToolContext | None, workspace_id: str) -> bool:
        """``get_workspace`` answers a row the caller's person holds no level on exactly as a missing one (a read is enough)."""
        return await workspace_level(storage_provider, person_for_tool(ctx), workspace_id) is not None

    async def _workspaces_visible(ctx: ToolContext | None) -> Predicate | None:
        """``list_workspaces`` confined to the workspaces the caller's person can read (``None`` for an admin: they see every one)."""
        return visible_predicate(person_for_tool(ctx))

    async def _list_workspaces(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _ListWorkspacesArgs.model_validate(arguments)
            page = _parse_page(args)
            order_by = _parse_order_by(args.order_by)
        except (ValidationError, ValueError) as exc:
            if isinstance(exc, ValidationError):
                return _err_from_validation(exc)
            return _err(str(exc), error_type="bad-request")
        try:
            refuse_secret_fields(WorkspaceRow, order_by=order_by)
        except PrimerValidationError as exc:
            return _err(exc.message, error_type="validation-error")
        try:
            visible = await _workspaces_visible(ctx)
            search = workspace_search_predicate(args.retention, args.q)
            confined = (
                search if visible is None
                else visible if search is None
                else Predicate(left=visible, op=Op.AND, right=search)
            )
            storage = _workspace_storage()
            listed = await storage.list(page, order_by=order_by) if confined is None else await storage.find(confined, page, order_by=order_by)
            return _ok(await _workspace_page_served(listed, ctx))
        except BadRequestError as exc:
            return _err(exc.message, error_type="validation-error")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")

    name, entry = _tool(
        "list_workspaces",
        _ListWorkspacesArgs,
        _list_workspaces,
        required_role="user",
    )
    registry[name] = entry
    name, entry = _tool(
        "get_workspace",
        _IdArgs,
        _make_get_handler(_workspace_storage, "Workspace", served=_workspace_row_served, scope=_workspace_visible),
        required_role="user",
    )
    registry[name] = entry

    async def _update_workspace(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _UpdateWorkspaceArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        refusal = await _access_guard(ctx, args.id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        row = await _workspace_storage().get(args.id)
        if row is None:
            return _err(f"Workspace {args.id!r} does not exist", error_type="not-found")
        changes: dict[str, Any] = {}
        if "name" in args.model_fields_set:
            changes["name"] = (args.name or "").strip() or None
        if "purpose" in args.model_fields_set:
            changes["purpose"] = (args.purpose or "").strip() or None
        if "retention" in args.model_fields_set and args.retention is not None:
            changes["retention"] = args.retention
        if changes:
            try:
                # Only the named fields: a whole-row write of the row as read put back a phase another writer had moved
                # since, so an update that read the row while a delete had it terminating left it terminating for ever after the delete failed.
                row = await write_workspace_fields(_workspace_storage(), row, changes) or row
            except PrimerError as exc:
                return _err_from_primer(exc, error_type="storage-error")
        return _ok(await _workspace_row_served(row, ctx))

    name, entry = _tool(
        "update_workspace",
        _UpdateWorkspaceArgs,
        _update_workspace,
        required_role="user",
    )
    registry[name] = entry

    async def _create_workspace(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _CreateWorkspaceArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # A secret file source in the overrides reads an operator secret by name: admin only, as on REST.
        refusal = _refuse_non_admin(admin_only_override_fields(args.overrides), ctx)
        if refusal is not None:
            return refusal
        # The overrides are kept on the workspace row and served masked (overrides.env): the copy-a-workspace move would start the workspace with the mask as the variable's value.
        try:
            refuse_served_masks(args.overrides)
        except PrimerValidationError as exc:
            return _err(exc.message, error_type="validation-error")
        template = await _template_storage().get(args.template_id)
        if template is None:
            return _err(
                f"WorkspaceTemplate {args.template_id!r} does not exist",
                error_type="not-found",
            )
        # Materialising a workspace copies the template's config into it: the template is read here, so it needs read
        # level, as on REST. A row the caller holds no level on answers exactly like a missing one.
        denial = _template_access_refusal(AccessLevel.READ)(None, template, ctx)
        if denial is not None:
            return denial
        if args.id is not None:
            existing = await _workspace_storage().get(args.id)
            if existing is not None:
                return _err(
                    f"Workspace with id {args.id!r} already exists",
                    error_type="conflict",
                )
        # An overrides env value may only name a secret the creator can use, on the args so the refusal
        # names overrides.env.<key> exactly as the REST door does (routers/workspaces.py).
        try:
            await check_secret_references(args, person=person_for_tool(ctx), provider=secret_provider)
        except EntityCheckError as exc:
            return _err(exc.tool_message(), error_type=exc.tool_error_type)
        try:
            # The one create path of this tool and POST /v1/workspaces: the live instance, then the row with the first phase
            # every create door writes (pending until the probe's first good ping), and the instance rolled back if the row write fails or
            # is cancelled (a hard Cancel of the turn cancels every call whatever its flag). The caller is the owner, as on REST.
            person = person_for_tool(ctx)
            access = Access.owned_by(person.user_id) if person.user_id else Access()
            row = await workspace_registry.create(
                template=template, overrides=args.overrides, workspace_id=args.id, purpose=args.purpose,
                retention=args.retention, access=access, person=person,
            )
        except PrimerValidationError as exc:
            # A refusal of the request itself (a size the provider cannot honour, master Review Focus 5): the message
            # names overrides.resources.<field>, and nothing was built.
            return _err(exc.message, error_type="validation-error")
        except WorkspaceNotImplementedError as exc:
            # A Kubernetes provider with variant=agent_sandbox: no backend builds it. Refused by materialise, the point REST passes too, in the
            # words REST answers with its 501; nothing was built.
            return _err_from_primer(exc, error_type="not-implemented")
        except WorkspaceRefusedError as exc:
            # A local provider this deployment refuses (a ConflictError): unchanged, so the conflict branch below is the id's alone.
            return _err_from_primer(exc, error_type="backend-error")
        except ConflictError as exc:
            # Another create of this id got there first, past the check above: its workspace is left alone.
            return _err_from_primer(exc, error_type="conflict")
        except NotFoundError as exc:
            # The template's provider is gone: REST's 404, in its words.
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="backend-error")
        # The creator is stamped owner of what they just built: the row every create door writes has
        # no owner, and the creator is the one person who starts with full control of the workspace. A field-scoped guarded
        # write (the probe races the row's phase), and a no-owner create (a run naming no user) keeps the row as written.
        person = person_for_tool(ctx)
        if person.user_id is not None:
            stamped = await _workspace_storage().patch_if(
                row.id,
                patch={"access": Access.owned_by(person.user_id).model_dump(mode="json")},
                where={("access", "rev"): [0], ("access", "public"): [False]},
            )
            if stamped is not None:
                row = stamped
        return _ok(row)

    name, entry = _tool(
        "create_workspace",
        _CreateWorkspaceArgs,
        _create_workspace,
        required_role="user",
        # The live instance, then the row: two steps with no transaction. A Stop does not cancel the call; the handler
        # also rolls the instance back if it is cancelled anyway (the flag governs a Stop only, not a hard Cancel).
        interruptible=False,
    )
    registry[name] = entry


    async def _delete_workspace(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _DeleteWorkspaceArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # The run's person needs owner on the workspace, asked before anything is torn down: a workspace they hold no
        # level on is answered exactly as one that does not exist, and a level below owner answers forbidden (the default-workspace refusal of
        # destroy() still stands for a person who may reach it).
        refusal = await _access_guard(ctx, args.id, AccessLevel.OWNER)
        if refusal is not None:
            return refusal

        try:
            # Carried to its end if this call is cancelled: destroy() is the instance, its sessions, then the row.
            await _carry_on(workspace_registry.destroy(args.id, forget=args.forget), what=f"delete_workspace {args.id}")
        except ReservedWorkspaceError as exc:
            # The default workspace (prime) is never deleted; destroy() refuses it before touching anything. Before the generic
            # PrimerError branch below, which would call a refusal a backend failure.
            return _err_from_primer(exc, error_type="forbidden")
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="backend-error")
        return _ok({"deleted": True, "id": args.id})

    name, entry = _tool(
        "delete_workspace",
        _DeleteWorkspaceArgs,
        _delete_workspace,
        required_role="user",
        # Tear the instance down, reconcile its sessions, delete the row: three steps with no transaction. A Stop does
        # not cancel the call; the handler also carries the teardown to its end if it is cancelled anyway (a hard Cancel).
        interruptible=False,
    )
    registry[name] = entry

    # ------------------- Sessions sub-resource ------------------------
    async def _create_session(
        arguments: dict[str, Any], ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        if scheduler is None or claim_engine is None:
            return _err(
                "session tools unavailable: scheduler/claim_engine not wired",
                error_type="unavailable",
            )
        try:
            args = _CreateSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # The run's person needs full on the workspace: a session it made there would run at its rank, and a workspace
        # the person holds no level on is answered exactly as one that does not exist.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        # The profile the session would run on is checked here too, before
        # anything is written: a session started on a profile the person
        # cannot use would fail at its first turn, long after the agent that
        # asked for it could react. The REST create route runs this same
        # gate, and an unknown and an unusable profile answer the same
        # missing-row not-found, so existence is never leaked.
        profile_id = getattr(args.binding, "profile_id", None)
        if profile_id is not None:
            from primer.model_profile.resolver import require_named_profile

            try:
                await require_named_profile(
                    storage_provider, person_for_tool(ctx), profile_id,
                )
            except NotFoundError as exc:
                return _err_from_primer(exc, error_type="not-found")
        from primer.model.principal import PrincipalRef
        from primer.workspace.session_factory import (
            SessionFactoryDeps,
            start_workspace_session,
        )

        deps = SessionFactoryDeps(
            storage_provider=storage_provider,
            claim_engine=claim_engine,
            scheduler=scheduler,
            workspace_registry=workspace_registry,
        )
        try:
            session = await start_workspace_session(
                workspace_person=person_for_tool(ctx),
                calling_session_id=ctx.session_id if ctx is not None else None,
                calling_turn_no=ctx.turn_no if ctx is not None else None,
                priority=args.requested_priority,
                workspace_id=args.workspace_id,
                binding=args.binding,
                name=args.name,
                initial_instructions=args.initial_instructions,
                base_prompt=args.base_prompt,
                base_runbook=args.base_runbook,
                graph_input=args.graph_input,
                auto_start=args.auto_start,
                metadata=args.metadata,
                parent_session_id=ctx.session_id if args.child and ctx is not None else None,
                autonomous=args.autonomous,
                # No ctx (the MCP endpoint hands handlers none) means no
                # known caller: fail closed to an ordinary user, never the
                # system principal that clears every role floor.
                initiated_by=(
                    getattr(ctx, "initiated_by", None)
                    or _mcp_caller_ref()
                    or PrincipalRef.unattributed()
                ),
                deps=deps,
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerValidationError as exc:
            return _err_from_primer(exc, error_type="validation-error")
        except ConflictError as exc:
            return _err_from_primer(exc, error_type="conflict")
        except AccessDeniedError as exc:
            return _err_from_primer(exc, error_type="forbidden")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="backend-error")
        return _ok(session)

    name, entry = _tool(
        "create_workspace_session",
        _CreateSessionArgs,
        _create_session,
        required_role="user",
        # Several writes with no common transaction (state repo commit, session row, enqueue, claim lease): a cancel
        # between them can leave a RUNNING session with no lease. A Stop waits for the call (same for the cancel,
        # steer and restart tools below).
        interruptible=False,
    )
    registry[name] = entry

    async def _cancel_workspace_session(
        arguments: dict[str, Any], ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        if scheduler is None or claim_engine is None:
            return _err(
                "session tools unavailable: scheduler/claim_engine not wired",
                error_type="unavailable",
            )
        try:
            args = _GroupSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        args, refusal = await _child_target(args, ctx)
        if refusal is not None:
            return refusal
        # The run's person needs full on the workspace: the old reach and rank rules are subsumed by the level held,
        # and a workspace the person holds no level on is answered exactly as an unknown session (cancel_session's own words).
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        if args.with_children:
            return await _group_action(args, ctx, "cancel")
        from primer.workspace.session_factory import (
            SessionCancelDeps,
            cancel_session,
            close_waits_and_calls,
        )

        deps = SessionCancelDeps(
            storage_provider=storage_provider,
            scheduler=scheduler,
            claim_engine=claim_engine,
            event_bus=event_bus,
            workspace_registry=workspace_registry,
        )
        try:
            session = await cancel_session(
                workspace_id=args.workspace_id,
                session_id=args.session_id,
                deps=deps,
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except ConflictError as exc:
            return _err_from_primer(exc, error_type="conflict")
        await close_waits_and_calls(
            storage_provider, args.session_id, reason="session cancelled", resolve_provider=resolve_provider,
        )
        return _ok(session)

    name, entry = _tool(
        "cancel_workspace_session",
        _GroupSessionArgs,
        _cancel_workspace_session,
        required_role="user",
        interruptible=False,
    )
    registry[name] = entry

    async def _interrupt_workspace_session(
        arguments: dict[str, Any], ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        # No scheduler / claim engine check (unlike the tools above): a Stop needs neither; the engine only wakes a round of jobs at once.
        try:
            args = _GroupSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        args, refusal = await _child_target(args, ctx)
        if refusal is not None:
            return refusal
        # The run's person needs full on the workspace; the rank rule the Stop once asked is subsumed by the level.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        if args.with_children:
            return await _group_action(args, ctx, "stop")
        from primer.workspace.session_factory import (
            SessionInterruptDeps,
            interrupt_session,
        )

        deps = SessionInterruptDeps(
            storage_provider=storage_provider, event_bus=event_bus, claim_engine=claim_engine,
        )
        try:
            session = await interrupt_session(
                workspace_id=args.workspace_id,
                session_id=args.session_id,
                deps=deps,
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except ConflictError as exc:
            return _err_from_primer(exc, error_type="conflict")
        return _ok(session)

    name, entry = _tool(
        "interrupt_workspace_session",
        _GroupSessionArgs,
        _interrupt_workspace_session,
        required_role="user",
        # with_children writes row after row, and the group can hold the caller: a Stop must not cut it halfway.
        interruptible=False,
    )
    registry[name] = entry

    async def _list_sessions(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _WorkspaceListSessionsArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # A read is enough to list the workspace's sessions: out of access is answered exactly as a workspace
        # that does not exist (the registry's own words), so a workspace id seen in a file or a log is never confirmed.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.READ)
        if refusal is not None:
            return refusal
        try:
            ws = await workspace_registry.get_workspace(args.workspace_id)
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        sessions = await ws.list_sessions()
        sliced = sessions[args.offset : args.offset + args.limit]
        # The lifecycle fields come from the durable row, the one truth (primer.session.slot_view), not from the slot.
        reconciled = await _overlay_rows(sliced, args.workspace_id)
        return _ok(
            {
                "items": [s.model_dump(mode="json") for s in reconciled],
                "offset": args.offset,
                "length": len(reconciled),
                "total": len(sessions),
            }
        )

    name, entry = _tool(
        "list_workspace_sessions",
        _WorkspaceListSessionsArgs,
        _list_sessions,
        required_role="user",
    )
    registry[name] = entry

    async def _find_sessions(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _FindSessionsArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        filters: list[Predicate] = []
        person = person_for_tool(ctx)
        if args.child:
            if ctx is None or not ctx.session_id:
                return _err(_CHILD_OUTSIDE_A_SESSION, error_type="bad-request")
            filters.append(
                Predicate(left=FieldRef(name="parent_session_id"), op=Op.EQ, right=Value(value=ctx.session_id))
            )
        # The run's person finds the sessions of the workspaces it can read: a named workspace it holds no level on
        # answers exactly as one that does not exist; otherwise the search is confined to the workspaces at read level and above.
        if args.workspace_id is not None:
            refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.READ)
            if refusal is not None:
                return refusal
        else:
            scope = await readable_parent_filter(storage_provider.get_storage(WorkspaceRow), WorkspaceRow, person, "workspace_id")
            if scope is not None:
                filters.append(scope)
        if args.workspace_id is not None:
            filters.append(
                Predicate(
                    left=FieldRef(name="workspace_id"),
                    op=Op.EQ,
                    right=Value(value=args.workspace_id),
                )
            )
        if args.agent_id is not None:
            filters.append(
                Predicate(
                    left=FieldRef(name="binding.agent_id"),
                    op=Op.EQ,
                    right=Value(value=args.agent_id),
                )
            )
        if args.state is not None:
            filters.append(session_state_predicate(args.state))
        if args.initiated_by is not None:
            filters.append(
                Predicate(
                    left=FieldRef(name="initiated_by.id"),
                    op=Op.EQ,
                    right=Value(value=args.initiated_by),
                )
            )
        time_windowed = args.ended_after is not None or args.ended_before is not None
        # ended_at is stored as text (pydantic's JSON form of an aware UTC datetime), so the
        # comparison binds the bound instant in exactly that text; never-ended rows compare as
        # NULL and fall out of every window.
        for bound, op in ((args.ended_after, Op.GE), (args.ended_before, Op.LT)):
            if bound is not None:
                instant = bound if bound.tzinfo is not None else bound.replace(tzinfo=timezone.utc)
                filters.append(
                    Predicate(
                        left=FieldRef(name="ended_at"),
                        op=op,
                        right=Value(value=instant.astimezone(timezone.utc).isoformat()),
                    )
                )
        predicate = None
        for part in filters:
            predicate = part if predicate is None else Predicate(
                left=predicate, op=Op.AND, right=part
            )
        # With either time filter set the rows are ordered by end time, then id (a stable,
        # newest-first order, so a tie across a page boundary is neither skipped nor
        # repeated); without them the created_at order is kept.
        order_by = (
            [OrderBy(field="ended_at", direction="desc"), OrderBy(field="id", direction="desc")]
            if time_windowed
            else [OrderBy(field="created_at", direction="desc")]
        )
        page = await _session_row_storage().find(
            predicate,
            OffsetPage(offset=args.offset, length=args.limit),
            order_by=order_by,
        )
        if not args.child:
            return _ok(page)
        counts = await _session_row_storage().count_by("parent_session_id", [row.id for row in page.items])
        body = page.model_dump(mode="json")
        return _ok({**body, "items": [{**item, "child_count": counts.get(item["id"], 0)} for item in body["items"]]})

    name, entry = _tool(
        "find_sessions",
        _FindSessionsArgs,
        _find_sessions,
        required_role="user",
    )
    registry[name] = entry

    async def _get_session(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _WorkspaceSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        args, refusal = await _child_target(args, ctx)
        if refusal is not None:
            return refusal
        # A read is enough to inspect one session on the workspace: out of access is answered exactly as a workspace
        # that does not exist (the registry's own words).
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.READ)
        if refusal is not None:
            return refusal
        try:
            ws = await workspace_registry.get_workspace(args.workspace_id)
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        session = await ws.get_session(args.session_id)
        if session is None:
            return _err(
                f"Session {args.session_id!r} does not exist on "
                f"workspace {args.workspace_id!r}",
                error_type="not-found",
            )
        info = await _overlay_row(await session.info(), args.workspace_id)
        status = info.status
        return _ok(
            {
                "info": info.model_dump(mode="json"),
                "status": status.value if hasattr(status, "value") else str(status),
            }
        )

    name, entry = _tool(
        "get_workspace_session",
        _WorkspaceSessionArgs,
        _get_session,
        required_role="user",
    )
    registry[name] = entry

    async def _session_messages(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        # The supported transcript reader: the raw .state path is
        # refused to non-admins, so this is the same rule and the same
        # reader as GET /v1/sessions/{sid}/messages.
        from primer.api.routers.sessions import _read_workspace_turn_log
        from primer.workspace.segments import session_log_for

        try:
            args = _SessionMessagesArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        args, refusal = await _child_target(args, ctx)
        if refusal is not None:
            return refusal
        # Out of the caller's person's read answers exactly as a workspace that does not exist, asked before the row
        # lookup (as ``get_workspace_session`` asks it): a no-read caller cannot probe for a session's existence.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.READ)
        if refusal is not None:
            return refusal
        row = await storage_provider.get_storage(WorkspaceSession).get(args.session_id)
        if row is None or row.workspace_id != args.workspace_id:
            return _err(
                f"Session {args.session_id!r} does not exist on "
                f"workspace {args.workspace_id!r}",
                error_type="not-found",
            )
        try:
            ws = await workspace_registry.get_workspace(args.workspace_id)
            if ws is None:
                raise NotFoundError(f"Workspace {args.workspace_id!r} is not available")
            state_path = getattr(ws, "state_path", ".state")
            page = await _read_workspace_turn_log(
                workspace=ws,
                relative_path=f"{state_path}/sessions/{args.session_id}",
                log=session_log_for(ws, args.session_id),
                limit=args.limit,
                offset=args.offset,
                since_seq=args.after_seq,
                tail=args.tail,
                dedupe_legacy_user_input=True,
                fallback_created_at=(
                    row.created_at.isoformat() if row.created_at else None
                ),
                workspace_id=args.workspace_id,
                session_id=args.session_id,
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="unavailable")
        return _ok(page)

    name, entry = _tool(
        "read_workspace_session_messages",
        _SessionMessagesArgs,
        _session_messages,
        required_role="user",
    )
    registry[name] = entry

    async def _pause_workspace_session(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        # The REST route's pause, through its one helper: the pause is written on the session ROW, where the worker that
        # claims the session next reads it, in whatever process; the slot's in-memory flag is never touched.
        try:
            args = _GroupSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        args, refusal = await _child_target(args, ctx)
        if refusal is not None:
            return refusal
        # The run's person needs full on the workspace; the rank rule the pause once asked is subsumed by the level.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        if args.with_children:
            return await _group_action(args, ctx, "pause")
        from primer.workspace.session_factory import pause_session

        try:
            session = await pause_session(
                workspace_id=args.workspace_id, session_id=args.session_id, sessions=_session_row_storage(),
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except ConflictError as exc:
            return _err_from_primer(exc, error_type="conflict")
        return _ok(session)

    async def _resume_workspace_session(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        # The REST route's resume, through its one helper: it starts a session never started (``auto_start: false``),
        # resumes a paused or waiting one, is a no-op on a running one and a conflict on an ended one, and arms the claim the worker takes.
        if scheduler is None or claim_engine is None:
            return _err(
                "session tools unavailable: scheduler/claim_engine not wired",
                error_type="unavailable",
            )
        try:
            args = _GroupSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        args, refusal = await _child_target(args, ctx)
        if refusal is not None:
            return refusal
        # The run's person needs full on the workspace; the rank rule the resume once asked is subsumed by the level.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        if args.with_children:
            return await _group_action(args, ctx, "resume")
        from primer.workspace.session_factory import resume_session

        try:
            session = await resume_session(
                workspace_id=args.workspace_id, session_id=args.session_id, sessions=_session_row_storage(), scheduler=scheduler,
                claim_engine=claim_engine,
                # Starting a never-started session's first turn names its person; a parked turn keeps its own.
                by=person_ref(run_principal(ctx)),
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except ConflictError as exc:
            return _err_from_primer(exc, error_type="conflict")
        return _ok(session)

    name, entry = _tool(
        "pause_workspace_session",
        _GroupSessionArgs,
        _pause_workspace_session,
        required_role="user",
        # with_children writes row after row: a Stop must not leave half a group paused.
        interruptible=False,
    )
    registry[name] = entry
    name, entry = _tool(
        "resume_workspace_session",
        _GroupSessionArgs,
        _resume_workspace_session,
        required_role="user",
        # The row write, then the enqueue and the claim lease, with no transaction: a cancel between leaves a RUNNING session with no lease
        # (the hazard of the cancel, steer and restart tools above). A Stop waits for the call.
        interruptible=False,
    )
    registry[name] = entry

    async def _send_from_session(
        ctx: ToolContext, sender_session_id: str, **options: Any,
    ) -> PeerSendResult:
        """:func:`send_peer_message` from the session that made this tool call (``message_session``, and ``steer_workspace_session`` called by an agent).

        WHO sends is the calling run's and nowhere else: the session is ``sender_session_id`` (the caller's ``ctx.session_id``, checked by the tool)
        and the principal is ``run_principal(ctx)``, so a run whose context names no initiator sends as an ordinary user, not as an unknown sender
        (which the service refuses). Neither is ever an argument a model chose. ``options`` are the service's own (``target_session_id``, ``text``...).
        """
        return await send_peer_message(
            storage_provider=storage_provider,
            scheduler=scheduler,
            claim_engine=claim_engine,
            workspace_registry=workspace_registry,
            event_bus=event_bus,
            sender_session_id=sender_session_id,
            sender_principal=run_principal(ctx),
            **options,
        )

    async def _steer_session(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        if scheduler is None or claim_engine is None:
            return _err(
                "session tools unavailable: scheduler/claim_engine not wired",
                error_type="unavailable",
            )
        try:
            args = _SteerArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        args, refusal = await _child_target(args, ctx)
        if refusal is not None:
            return refusal
        from primer.events.recorder import recorder_for
        from primer.session.steer_delivery import DELIVERED_MISSING, DELIVERED_QUEUED, deliver_steer

        # The run's person needs full on the named workspace, asked BEFORE the row lookup, as every other tool asks it:
        # a no-full caller cannot tell a session that exists there from one that does not (the workspace's own not-found words answer both).
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        sessions = storage_provider.get_storage(WorkspaceSession)
        row = await sessions.get(args.session_id)
        if row is None or row.workspace_id != args.workspace_id:
            return _err(_session_not_on_workspace(args), error_type="not-found")
        if ctx is not None and ctx.session_id:
            # An AGENT steering another session sends it a message, so it goes through the service ``message_session``
            # uses and gets its guards (sender, access level). A call with no calling session
            # (the MCP endpoint, a chat) is a person or an API client and takes the path below. The named workspace is
            # checked first, then the target's: a session whose person holds no access to it answers exactly as one that
            # does not exist.
            try:
                sent = await _send_from_session(
                    ctx,
                    ctx.session_id,
                    target_session_id=args.session_id,
                    text=args.instruction,
                    steered_on_every_delivery=True,
                )
            except PeerMessageRefused as exc:
                if exc.error_type == "not-found":
                    # No access to the target's workspace, or gone since the read above: in the words of a session that does not exist.
                    return _err(_session_not_on_workspace(args), error_type="not-found")
                return _err(exc.message, error_type=exc.error_type)
            after = await sessions.get(args.session_id) or row
            return _ok({**after.model_dump(mode="json"), "delivery": sent.delivery})
        # A person or an API client steering takes the delivery path directly: the full level was asked above, before the row lookup.
        # The same delivery path as the REST steer route and every other machine entrypoint (triggers, channel replies): a session with a
        # turn open (armed, running, or parked on any gate) QUEUES the instruction for its next turn boundary instead of writing a second
        # user message, a parked gate is never answered by it, and an idle or ended session starts its next turn with it.
        trusted_responder_input = _trusted_mcp_steer_input(ctx, args)
        delivery = await deliver_steer(
            session_id=args.session_id,
            text=args.instruction,
            parallelism="queue",
            # This is an agent's tool call steering ANOTHER
            # session -- no human is behind it. Must not silently
            # clear an operator's pause on the target session.
            human_intent=trusted_responder_input is not None,
            storage_provider=storage_provider,
            scheduler=scheduler,
            claim_engine=claim_engine,
            workspace_registry=workspace_registry,
            event_bus=event_bus,
            # The steer's turn runs as the calling run's person; a run with none keeps the target's.
            by=(trusted_responder_input.person if trusted_responder_input is not None else person_ref(run_principal(ctx))),
            trusted_responder_input=trusted_responder_input,
        )
        if delivery.outcome == DELIVERED_MISSING:
            # deliver_steer reports a session that cannot take a message as missing, and says why: an ended session that cannot be reopened (a
            # conflict), or a row that went away or a workspace that was removed between the read above and the delivery (not found, in the words
            # wake_session used, "workspace ... was removed while writing ...", which say what happened better than "does not exist").
            if delivery.conflict:
                current = await sessions.get(args.session_id)
                if current is not None and current.status == SessionStatus.ENDED:
                    message = f"Session {args.session_id!r} has ended ({current.ended_reason}) and cannot take a message"
                else:
                    message = delivery.detail or f"Session {args.session_id!r} cannot take a message"
                return _err(message, error_type="conflict")
            return _err(delivery.detail or _session_not_on_workspace(args), error_type="not-found")
        how = "queued" if delivery.outcome == DELIVERED_QUEUED else "woken"
        await recorder_for(storage_provider, event_bus).emit(
            "session.steered",
            actor=_caller_actor(ctx),
            workspace_id=row.workspace_id,
            session_id=row.id,
            payload={
                "has_instruction": True,
                "has_tool_results": False,
                "has_attachments": False,
                "delivery": how,
            },
        )
        after = await sessions.get(args.session_id) or row
        return _ok({**after.model_dump(mode="json"), "delivery": how})

    name, entry = _tool(
        "steer_workspace_session",
        _SteerArgs,
        _steer_session,
        required_role="user",
        interruptible=False,
    )
    registry[name] = entry

    async def _restart_session(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        if scheduler is None or claim_engine is None:
            return _err(
                "session tools unavailable: scheduler/claim_engine not wired",
                error_type="unavailable",
            )
        try:
            args = _RestartArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        args, refusal = await _child_target(args, ctx)
        if refusal is not None:
            return refusal
        from primer.session.enqueue import SessionWakeDeps
        from primer.session.reset import SessionResetDeps, restart_session

        if ctx is not None and ctx.session_id:
            # An AGENT restarting another session sends it a message, as a steer does, so it goes through the service
            # ``message_session`` uses with all its guards and its attribution. A session an operator cancelled is
            # refused, as for any peer message. A call with no calling session (the MCP endpoint) takes the path below.
            if args.input is None:
                return _err(REFUSE_RESTART_NEEDS_INPUT, error_type="bad-request")
            sessions = storage_provider.get_storage(WorkspaceSession)
            row = await sessions.get(args.session_id)
            if row is None or row.workspace_id != args.workspace_id:
                return _err(_session_not_on_workspace(args), error_type="not-found")
            try:
                await _send_from_session(
                    ctx, ctx.session_id, target_session_id=args.session_id, text=args.input, restart=True,
                )
            except PeerMessageRefused as exc:
                if exc.error_type == "not-found":
                    # No access to the target's workspace, or gone since the read above: answered in the words of a session that does not exist,
                    # so a session id seen in a shared file or a log is never confirmed.
                    return _err(_session_not_on_workspace(args), error_type="not-found")
                return _err(exc.message, error_type=exc.error_type)
            after = await sessions.get(args.session_id) or row
            return _ok(after.model_dump(mode="json"))

        # A person or an API client restarting: their person needs full on the workspace; the rank rule they once had to
        # satisfy is subsumed by the level held. A missing session is the not-found restart_session raises, in its own words.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        try:
            row = await restart_session(
                workspace_id=args.workspace_id,
                session_id=args.session_id,
                instruction=args.input,
                # No person stands behind a tool call (an MCP client, or a context with no session), so it does not clear a pause
                # and does not reopen a session an operator cancelled (only the REST Restart does).
                human_intent=False,
                # The reopened turn runs as the calling run's person; a run with none keeps the session's own.
                by=person_ref(run_principal(ctx)),
                reset_deps=SessionResetDeps(
                    storage_provider=storage_provider,
                    workspace_registry=workspace_registry,
                    event_bus=event_bus,
                    claim_engine=claim_engine,
                ),
                wake_deps=SessionWakeDeps(
                    storage_provider=storage_provider,
                    scheduler=scheduler,
                    claim_engine=claim_engine,
                    workspace_registry=workspace_registry,
                    event_bus=event_bus,
                ),
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except ConflictError as exc:
            return _err_from_primer(exc, error_type="conflict")
        return _ok(row.model_dump(mode="json"))

    name, entry = _tool(
        "restart_workspace_session",
        _RestartArgs,
        _restart_session,
        required_role="user",
        interruptible=False,
    )
    registry[name] = entry

    # ------------------- Messaging between sessions ---------
    async def _list_my_sessions(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        # WHICH workspace is the caller's, from its tool context and nowhere else: the tool has no workspace argument.
        if ctx is None or not ctx.session_id or not ctx.workspace_id:
            return _outside_a_workspace_session("list_my_sessions")
        try:
            args = _ListMySessionsArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if args.child:
            return _ok(
                await list_child_session_summaries(
                    storage_provider, caller_session_id=ctx.session_id, person=person_for_tool(ctx), state=args.state,
                    limit=args.limit,
                )
            )
        # The person may have lost read on its own workspace since the session started; a lost level answers as a missing workspace.
        refusal = await _access_guard(ctx, ctx.workspace_id, AccessLevel.READ)
        if refusal is not None:
            return refusal
        return _ok(
            await list_workspace_session_summaries(
                storage_provider,
                workspace_id=ctx.workspace_id,
                caller_session_id=ctx.session_id,
                state=args.state,
                limit=args.limit,
            )
        )

    name, entry = _tool(
        "list_my_sessions",
        _ListMySessionsArgs,
        _list_my_sessions,
        requires_workspace=True,
        required_role="user",
    )
    registry[name] = entry

    async def _message_session(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        if ctx is None or not ctx.session_id or not ctx.workspace_id:
            return _outside_a_workspace_session("message_session")
        if scheduler is None or claim_engine is None:
            return _err(
                "session tools unavailable: scheduler/claim_engine not wired",
                error_type="unavailable",
            )
        try:
            args = _MessageSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        args, refusal = await _child_target(args, ctx)
        if refusal is not None:
            return refusal
        try:
            result = await _send_from_session(
                ctx, ctx.session_id, target_session_id=args.session_id, text=args.text, mode=args.mode,
            )
        except PeerMessageRefused as exc:
            return _err(exc.message, error_type=exc.error_type)
        return _ok(result.model_dump(mode="json"))

    name, entry = _tool(
        "message_session",
        _MessageSessionArgs,
        _message_session,
        requires_workspace=True,
        required_role="user",
        # The delivery (several writes), then the ledger row, then two events, with no transaction: see tests/toolset/test_interruptible_declarations.py.
        interruptible=False,
    )
    registry[name] = entry

    # ------------------- Files sub-resource ---------------------------
    async def _list_files(
        arguments: dict[str, Any], ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _ListFilesArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.READ)
        if refusal is not None:
            return refusal
        try:
            ws = await workspace_registry.get_workspace(args.workspace_id)
            refused = await _refuse_reserved_read(ws, args.path, ctx)
            if refused is not None:
                return refused
            # The walk is capped, and says so: ``total`` is read by the model, and a capped count that looked complete
            # would tell it a huge workspace is small. One entry more than the cap is asked for, so a cut walk is
            # detected and not guessed from ``len(entries) == cap``.
            walk_cap = (
                min(args.offset + args.limit, _MAX_RECURSIVE_WALK_ENTRIES)
                if args.recursive else None
            )
            entries = await ws.list_files(
                args.path, recursive=args.recursive,
                max_entries=(walk_cap + 1) if walk_cap is not None else None,
                # A non-admin's walk never enters the reserved trees: they would fill the capped walk.
                **({} if _caller_is_admin(ctx) else {"skip_reserved": True}),
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except (BadRequestError, PrimerError) as exc:
            return _err_from_primer(exc, error_type="bad-request")
        truncated = walk_cap is not None and len(entries) > walk_cap
        if truncated:
            entries = entries[:walk_cap]
        if not _caller_is_admin(ctx):
            # A recursive walk from the root descends into .state / .tmp.
            trees = reserved_trees(ws)
            entries = [e for e in entries if reserved_tree(e.path, trees) is None]
        sliced = entries[args.offset : args.offset + args.limit]
        result: dict[str, Any] = {
            "items": [e.model_dump(mode="json") for e in sliced],
            "offset": args.offset,
            "length": len(sliced),
            "total": len(entries),
            "path": args.path,
        }
        if truncated:
            result["truncated"] = True
            result["note"] = (
                f"the recursive walk was capped at {walk_cap} entries; "
                "the workspace tree may be larger than `total` reflects "
                "- narrow `path` or page further with `offset` to see more"
            )
        return _ok(result)

    name, entry = _tool(
        "list_workspace_files",
        _ListFilesArgs,
        _list_files,
        required_role="user",
    )
    registry[name] = entry

    async def _file_info(
        arguments: dict[str, Any], ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _WorkspacePathArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.READ)
        if refusal is not None:
            return refusal
        try:
            ws = await workspace_registry.get_workspace(args.workspace_id)
            refused = await _refuse_reserved_read(ws, args.path, ctx)
            if refused is not None:
                return refused
            info = await ws.file_info(args.path)
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except (BadRequestError, PrimerError) as exc:
            return _err_from_primer(exc, error_type="bad-request")
        return _ok(info)

    name, entry = _tool(
        "get_workspace_file_info",
        _WorkspacePathArgs,
        _file_info,
        required_role="user",
    )
    registry[name] = entry

    async def _read_file(
        arguments: dict[str, Any], ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _ReadFileArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if args.encoding not in ("text", "base64"):
            return _err(
                f"unknown encoding {args.encoding!r}; use 'text' or 'base64'",
                error_type="bad-request",
            )
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.READ)
        if refusal is not None:
            return refusal
        try:
            ws = await workspace_registry.get_workspace(args.workspace_id)
            refused = await _refuse_reserved_read(ws, args.path, ctx)
            if refused is not None:
                return refused
            raw = await ws.read_file(args.path)
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except (BadRequestError, PrimerError) as exc:
            return _err_from_primer(exc, error_type="bad-request")
        if args.encoding == "text":
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                return _err(
                    f"file at {args.path!r} is not valid UTF-8; request "
                    "encoding=base64 instead",
                    error_type="bad-request",
                )
        else:
            content = base64.b64encode(raw).decode("ascii")
        return _ok(
            {
                "path": args.path,
                "encoding": args.encoding,
                "content": content,
                "size_bytes": len(raw),
            }
        )

    name, entry = _tool(
        "read_workspace_file",
        _ReadFileArgs,
        _read_file,
        required_role="user",
    )
    registry[name] = entry

    async def _delete_file(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _WorkspacePathArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        try:
            ws = await workspace_registry.get_workspace(args.workspace_id)
            await ws.delete_file(args.path)
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except (BadRequestError, PrimerError) as exc:
            return _err_from_primer(exc, error_type="bad-request")
        # Every door that changes a workspace file wakes a watch_files park on it (as the REST routes do; review of workspaces, W55h).
        await wake_watchers_best_effort(
            workspace_id=args.workspace_id, path=args.path, scheduler=scheduler, event_bus=event_bus, event_type="deleted",
        )
        return _ok({"deleted": True, "path": args.path})

    name, entry = _tool(
        "delete_workspace_file",
        _WorkspacePathArgs,
        _delete_file,
        required_role="user",
        # LocalWorkspace deletes in a thread under the scope lock: cancelling the await would release the lock while the
        # thread still deletes (the hazard of the write and edit tools). A Stop waits for the call.
        interruptible=False,
    )
    registry[name] = entry

    async def _write_file(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _WriteFileArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if args.encoding not in ("text", "base64"):
            return _err(
                f"unknown encoding {args.encoding!r}; use 'text' or 'base64'",
                error_type="bad-request",
            )
        if args.encoding == "text":
            raw = args.content.encode("utf-8")
        else:
            try:
                raw = base64.b64decode(args.content, validate=True)
            except Exception as exc:  # noqa: BLE001
                return _err(
                    f"invalid base64 content: {exc}", error_type="bad-request"
                )
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        try:
            ws = await workspace_registry.get_workspace(args.workspace_id)
            await ws.write_file(args.path, raw)
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except (BadRequestError, PrimerError) as exc:
            return _err_from_primer(exc, error_type="bad-request")
        await wake_watchers_best_effort(
            workspace_id=args.workspace_id, path=args.path, scheduler=scheduler, event_bus=event_bus, event_type="modified",
        )
        return _ok({"path": args.path, "size_bytes": len(raw)})

    name, entry = _tool(
        "write_workspace_file",
        _WriteFileArgs,
        _write_file,
        required_role="user",
        interruptible=False,   # a thread write under the scope lock, as for delete_workspace_file above
    )
    registry[name] = entry

    # ------------------- Log sub-resource ----------------------------
    async def _get_log(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _LogArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.READ)
        if refusal is not None:
            return refusal
        try:
            ws = await workspace_registry.get_workspace(args.workspace_id)
            commits = await ws.log(limit=args.limit)
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="backend-error")
        return _ok({"commits": [c.model_dump(mode="json") for c in commits]})

    # NOTE: ``watch_files`` and ``invoke_graph`` moved to the
    # ``workspace_ext`` reserved toolset (context optimization: keep
    # workspace-only yielding tools out of chat context). Their handlers,
    # arg models, and the watch_files resume hook still live in this
    # module and are imported by ``primer.toolset.workspace_ext``; only
    # the tool descriptors were re-homed under the new toolset id.

    name, entry = _tool(
        "get_workspace_log",
        _LogArgs,
        _get_log,
        required_role="user",
    )
    registry[name] = entry

    # ------------------- Tap drain (read-only) -----------------------
    async def _workspace_tap(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        """Drain tap events for a workspace; advance the batch cursor.

        Request/response cursor-drain over the shared
        :func:`primer.tap.reader.read_batch` engine — the MCP analogue
        of the SSE tap (MCP cannot stream). Resolves the session store +
        live workspace IO exactly as the SSE endpoint does, decodes the
        selector / cursor, drains once, and (when the drain is empty and
        ``wait_seconds > 0``) does a single bounded long-poll on the tap
        router before draining once more.
        """
        try:
            args = _WorkspaceTapArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)

        # Decode the selector (empty when absent; malformed → tool error).
        try:
            selector = (
                TapSelector.model_validate(args.selector)
                if args.selector is not None
                else TapSelector()
            )
        except ValidationError as exc:
            return _err(
                "invalid selector: " + json.dumps(without_input(exc.errors()), default=str),
                error_type="bad-request",
            )
        # A LIKE pattern over the cap is refused before anything is read.
        try:
            check_selector(selector)
        except TapSelectorError as exc:
            return _err(f"invalid selector: {exc}", error_type="bad-request")

        # Tolerant decode: absent / empty / garbage → fresh drain.
        cursor = TapCursor.decode(args.cursor)

        # A workspace the caller's person holds no read on answers as one that does not exist: the tap reads every session's stream in it.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.READ)
        if refusal is not None:
            return refusal

        # Resolve the live workspace IO the same way the SSE endpoint does.
        try:
            workspace_io = await workspace_registry.get_workspace(
                args.workspace_id
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")

        sessions_storage = storage_provider.get_storage(WorkspaceSession)

        async def _drain() -> list:
            # Rebind the enclosing ``cursor`` to the one ``read_batch``
            # RETURNS (not the input we passed in). ``read_batch`` happens to
            # advance the cursor in place today, but binding the return value
            # keeps ``next_cursor`` correct if a future ``read_batch`` ever
            # hands back a fresh cursor instead of mutating the argument.
            nonlocal cursor
            # The drain's watermark moves on the caller's clock (read_batch never calls datetime.now): a complete
            # drain drops the ENDED sessions it drained and bounds the token (I2-3).
            events, cursor = await read_batch(
                sessions_storage,
                workspace_io,
                workspace_id=args.workspace_id,
                selector=selector,
                cursor=cursor,
                limit=args.limit,
                drained_at=datetime.now(timezone.utc),
            )
            return events

        # Bounded long-poll: only when the caller asked to wait and a router is wired. The subscription is opened BEFORE the first drain, so a tick
        # that lands between that drain and the wait is already queued and ends the wait at once (it used to be missed, and cost the whole
        # ``wait_seconds``). This never parks the agent turn: one timed wait, then one more drain.
        sub = tap_router.subscribe(args.workspace_id) if args.wait_seconds > 0 and tap_router is not None else None
        try:
            try:
                events = await _drain()
            except TapSelectorTimeout as exc:
                # The selector's LIKE patterns ran out of the read's time budget
                # : a clear error result; the cursor is not advanced.
                return _err(str(exc), error_type="bad-request")
            if not events and sub is not None:
                try:
                    await asyncio.wait_for(sub.__anext__(), timeout=args.wait_seconds)
                except (TimeoutError, StopAsyncIteration):
                    # Timed out (or the subscription ended) — fall through
                    # to one more drain, which may still be empty.
                    pass
                try:
                    events = await _drain()
                except TapSelectorTimeout as exc:
                    return _err(str(exc), error_type="bad-request")
        finally:
            if sub is not None:
                await sub.aclose()

        return _ok(
            {
                "events": [e.model_dump(mode="json", by_alias=True) for e in events],
                "next_cursor": cursor.encode(),
            }
        )

    name, entry = _tool(
        "workspace_tap",
        _WorkspaceTapArgs,
        _workspace_tap,
        required_role="user",
    )
    registry[name] = entry

    logger.info(
        "workspaces toolset assembled with %d tools (id=%s)",
        len(registry),
        toolset_id,
    )
    return InternalToolsetProvider(toolset_id=toolset_id, registry=registry)


__all__ = ["WORKSPACES_TOOLSET_ID", "build_workspaces_toolset"]


# Register yielding-tool resume hooks at import time. The worker's
# resume path looks up hooks by tool name from this central registry.
from primer.worker.yield_resume_registry import register_resume_hook  # noqa: E402

register_resume_hook("watch_files", watch_files_resume)
