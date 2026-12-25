"""``workspaces`` reserved internal toolset — dogfoods the workspace API.

Always available (built once at app startup, like ``system``). The
internal collections subsystem ingests its tools into the
``_internal_tools`` collection during bootstrap so agents can search
for them.

Tool catalog
------------

Provider (CRUD minus update):
    list_workspace_providers, get_workspace_provider,
    create_workspace_provider, delete_workspace_provider,
    list_workspace_provider_choices (user tier: id, kind and label only)

Template (full CRUD):
    list_workspace_templates, get_workspace_template,
    create_workspace_template, update_workspace_template,
    delete_workspace_template

Workspace (CRUD minus update):
    list_workspaces, get_workspace, create_workspace, delete_workspace

Sessions:
    create_workspace_session, cancel_workspace_session,
    interrupt_workspace_session,
    list_workspace_sessions, get_workspace_session,
    pause_workspace_session, resume_workspace_session,
    steer_workspace_session, restart_workspace_session,
    find_sessions,
    list_my_sessions, message_session

Files:
    list_workspace_files, get_workspace_file_info,
    read_workspace_file, delete_workspace_file, write_workspace_file

Log:
    get_workspace_log

(The ``watch_files`` and ``invoke_graph`` yielding tools moved to the
``workspace_ext`` reserved toolset; their handlers + resume hooks remain
defined here and are imported by that module.)
"""

from __future__ import annotations

import asyncio
import base64
from functools import cache
import json
import inspect
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from primer.access.person import person_for_tool
from primer.access.policy import readable_parent_filter, require, visible_predicate
from primer.access.workspaces import require_workspace, workspace_level
from primer.bus.watch_notify import wake_watchers_best_effort
from primer.agent.inner_dispatch import run_principal
from primer.authz import _role_allows
from primer.common.entity_checks import EntityCheckError
from primer.common.validation_errors import without_input
from primer.model.access import Access, AccessLevel
from primer.model.chat import Tool, ToolCallResult, ToolExample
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
    DEFAULT_GPU_RESOURCE_NAME,
    DOCKER_RUNTIME_IMAGE,
    MAX_GPU_COUNT,
    MAX_WORKSPACE_CPU_CORES,
    MAX_WORKSPACE_DISK_BYTES,
    MAX_WORKSPACE_MEMORY_BYTES,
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
    PEER_MESSAGE_MAX_CHARS,
    ACCESS_NOTE,
    REFUSE_RESTART_NEEDS_INPUT,
    PeerMessageRefused,
    PeerSendResult,
    list_workspace_session_summaries,
    send_peer_message,
)
from primer.session.title import TITLE_MAX_CHARS
from primer.tap.cursor import TapCursor
from primer.tap.reader import read_batch
from primer.tap.selector import TapSelector, TapSelectorError, TapSelectorTimeout, check_selector
from primer.session.slot_view import overlay_row_on_slot_info, overlay_rows_on_infos
from primer.toolset._describe import make_tool
from primer.toolset.tool_docs import inline_unless_documented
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
from primer.workspace.env_names import (
    ENV_NAME_PATTERN,
    MAX_ENV_NAME_LENGTH,
    RUNTIME_TOKEN_ENV_NAMES,
    WORKSPACE_ROOT_ENV_NAME,
)
from primer.workspace.provider_choices import list_provider_choices
from primer.workspace.reserved import reserved_tree, reserved_tree_for, reserved_tree_for_resolved, reserved_trees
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
    from primer.tap.router import WorkspaceTapRouter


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
    """Whether the caller of this tool call is an admin: the ONE rule for every admin check in this toolset (the reserved ``.state`` /
    ``.tmp`` reads of A-22 and the admin-only template fields).

    The caller is :func:`~primer.access.person.person_for_tool`'s person, the one every access check of this toolset asks (final access
    review F14): a ToolContext's ``initiated_by`` (a context with no initiator is an unknown caller, NOT the request's); with no context a
    delegated (sub)agent run, which is unattributed even when an admin started it over MCP; then the acting person; then the MCP request's
    actor. An unknown caller is no admin (fail closed); the internal ``system`` actor is.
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
    answers exactly this, so its id is never confirmed (lead ruling 3 of the G7 fixes)."""
    return NotFoundError(f"Workspace {workspace_id!r} does not exist")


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
    ``.state`` / ``.tmp`` trees (A-22), else ``None``."""
    if _caller_is_admin(ctx):
        return None
    tree = await reserved_tree_for_resolved(ws, path)  # resolved as the backend does, links included (W55d)
    if tree is None:
        return None
    return _err(
        f"{path!r} is inside the workspace runtime's reserved {tree!r} tree; "
        "only an admin may read it",
        error_type="forbidden",
    )


def _refuse_non_admin(fields: list[str], ctx: ToolContext | None) -> ToolCallResult | None:
    """The REST rule on admin-only template fields (security review 2026-10-08): refuse a non-admin that writes them."""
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
    """The REST rule on the masks of a served template body (01a11d32): an admin's password comes back for the same origin and user, a non-admin's only for the whole unchanged URL."""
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
    parent_session_id: str | None = None
    report_back: bool = Field(
        default=False,
        description=(
            "When true, the new session reports its end to the report target "
            "with a message naming the end reason and its final answer: the "
            "parent_session_id when given, else this session (bad-request "
            "when there is neither). The new session's row records that "
            "target as its parent."
        ),
    )
    metadata: dict[str, Any] = Field(default_factory=dict)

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


class _WorkspaceSessionArgs(BaseModel):
    workspace_id: str = Field(..., min_length=1)
    session_id: str = Field(..., min_length=1)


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


class _ListMySessionsArgs(BaseModel):
    state: SessionState | None = Field(
        default=None,
        description="Only the sessions in this state (waiting, running, parked or ended); omit it for all of them.",
    )
    limit: int = Field(default=50, ge=1, le=200, description="How many sessions to return, newest first.")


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
        max_length=PEER_MESSAGE_MAX_CHARS,
        description="The message, 1 to 32,000 characters. Write larger outputs to a file and send its path.",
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


# 01a0645c: bounds a recursive=True walk's own cost, same magnitude and
# reasoning as the HTTP files route's _MAX_RECURSIVE_WALK_ENTRIES
# (primer/api/routers/workspaces.py, 01a0644b) - a private module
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
# What the workspace and template tools say about providers
# (platform revamp 2026-10, plan 08 task 8, design 14.4)
# ===========================================================================
#
# An agent that writes a template or creates a workspace reads the description and nothing else, so each description says what the server
# does with a field per provider. The numbers and names are built from the constants the server enforces, so a limit that moves moves the
# description with it (tests/toolset/test_workspace_tool_provider_notes.py derives its expectations from the same constants).

_TIB = 2**40
_RUNTIME_TOKEN_NAMES = " and ".join(f"``{name}``" for name in sorted(RUNTIME_TOKEN_ENV_NAMES))

# Lead ruling 17 of plan 08 (final): an environment variable name is what Kubernetes accepts, at most 256 characters; the runtime token's two names are
# the platform's own.
_ENV_NAME_RULE = (
    f"An environment variable name follows Kubernetes' own rule: ``{ENV_NAME_PATTERN}``, at most {MAX_ENV_NAME_LENGTH} characters, and never "
    f"``.``, ``..`` or a name that starts with ``..``; {_RUNTIME_TOKEN_NAMES} are reserved for the runtime's own token, and "
    f"``{WORKSPACE_ROOT_ENV_NAME}`` is reserved for its canonical root (use ``backend.workdir`` instead). "
    "A bad name is ``type=validation-error`` and the message names it (never its value)."
)

_CREATE_WORKSPACE_PURPOSE = (
    "Materialise a new Workspace from a template. Looks up the template, asks the matching backend to create the live "
    "instance, then persists a Workspace row with the assigned id and a full create-time template snapshot used for re-attachment. "
    "The row starts ``phase=pending`` and the workspace is usable at once (start sessions in it); the health probe turns it "
    "``running`` at its first good probe, about 30 seconds later, and ``failed`` after three missed probes. "
    "Optional ``overrides`` layer per-instantiation env "
    "vars / files / init commands on top of the template. "
    "``overrides.resources`` sizes THIS workspace instead of the template: ``cpu_cores`` and ``memory_bytes`` on Kubernetes "
    "and Docker, ``disk_bytes`` on Kubernetes only (it is the PVC size). A Local workspace takes none of the three and "
    "Docker refuses ``disk_bytes`` (it has no disk quota): the answer is ``type=validation-error``, the message names "
    "``overrides.resources.<field>``, and nothing is created. "
    f"A size is a positive number: at most {MAX_WORKSPACE_CPU_CORES} CPU cores, {MAX_WORKSPACE_MEMORY_BYTES // _TIB} TiB of memory "
    f"and {MAX_WORKSPACE_DISK_BYTES // _TIB} TiB of disk. "
    "On Kubernetes ``overrides.env`` reaches the pod itself, not only the start-up commands. " + _ENV_NAME_RULE
)

_CREATE_WORKSPACE_WHEN = (
    "Use when you need a live sandbox from an existing template; not for defining the recipe (use "
    "``create_workspace_template``). "
    f"A Docker workspace runs the template's ``backend.image`` (``{DOCKER_RUNTIME_IMAGE}`` when the template names none); if the "
    "runtime in the container does not answer within 30 seconds the create fails (``type=backend-error``, REST 503) with a "
    "message that names the image, and nothing is left behind. "
    f"A custom image must contain the primer workspace runtime: build it FROM ``{DOCKER_RUNTIME_IMAGE}``. "
    "Needs read access on the template; you become the new workspace's owner, and it is private until you share it "
    "(``system__set_entity_access`` with ``kind`` ``workspace``). "
    "A template on a Kubernetes provider with ``variant: agent_sandbox`` is refused (``type=not-implemented``, REST 501): no backend "
    "builds that variant yet, and nothing is created."
)

# Appended to the `when` of create_workspace_template and update_workspace_template: which backend field a provider reads, who may set it, and the limits.
_TEMPLATE_FIELDS_BY_PROVIDER = (
    "Which fields a template carries depends on its provider: ``backend.kind`` must match the provider's kind "
    "(``list_workspace_provider_choices`` lists the ids and kinds you may use). "
    "Local (``backend`` ``{\"kind\": \"local\"}``) runs on the server itself in the provider's root folder: it has no image and no size. "
    f"Docker (``backend.kind=container``): ``backend.image`` is the image that runs (``{DOCKER_RUNTIME_IMAGE}`` when omitted), "
    "``backend.cpu_cores`` and ``backend.memory_bytes`` size it, and there is no disk setting. "
    f"A custom image must contain the primer workspace runtime (build it FROM ``{DOCKER_RUNTIME_IMAGE}``); if the runtime does not "
    "answer within 30 seconds ``create_workspace`` fails (REST 503, ``type=backend-error``) with a message that names the image. "
    "Kubernetes (``backend.kind=kubernetes``): ``backend.image`` is required, and ``backend.entrypoint`` is optional: "
    'with none the pod starts ``["python", "-m", "primer_runtime.server"]``; an explicit entrypoint wins and ``backend.args`` '
    "is appended. "
    "``resources.cpu_cores`` and ``resources.memory_bytes`` are the pod's requests and limits (the old ``backend.cpu_request``, "
    "``cpu_limit``, ``memory_request`` and ``memory_limit`` are ignored), ``backend.pvc_size`` is the disk, a Kubernetes quantity "
    f"with no space (for example ``10Gi``), more than zero and at most {MAX_WORKSPACE_DISK_BYTES // _TIB} TiB, "
    "and the placement fields are ``node_selector`` (label key to value), ``tolerations`` (``key``, ``operator``, ``value``, "
    "``effect``), ``gpu`` (``{count, resource_name}``), ``service_account_name`` and ``image_pull_policy`` (``Always``, "
    "``IfNotPresent`` or ``Never``). "
    f"The ``gpu`` resource name is ``{DEFAULT_GPU_RESOURCE_NAME}`` unless you name another, and ``count`` is 1 to {MAX_GPU_COUNT}. "
    "The admin-only fields (a non-admin who sets or changes one gets ``type=forbidden``, and cannot update or delete a template that "
    "holds one) are ``tolerations``, ``service_account_name``, "
    f"a ``gpu.resource_name`` other than ``{DEFAULT_GPU_RESOURCE_NAME}``, container ``backend.extra_mounts``, Kubernetes "
    "``extra_volumes``, ``extra_volume_mounts``, ``pod_overrides`` and ``container_security_context_overrides``, and a file whose "
    "source ``kind`` is ``secret``. "
    "Kubernetes volume name ``ws`` is platform-owned for the workspace PVC and cannot appear in ``backend.extra_volumes`` or "
    "``backend.extra_volume_mounts``. "
    "``node_selector``, a ``gpu`` count with the default resource name and ``image_pull_policy`` are open to every user. "
    "A GPU resource name under ``kubernetes.io/`` or starting with ``requests.`` is refused for everyone "
    "(``type=validation-error``). "
    "A template CPU or memory of zero or less, and a ``pvc_size`` that is not such a quantity, are refused when the template is "
    "written (``type=validation-error``). "
    f"A template whose CPU or memory is above {MAX_WORKSPACE_CPU_CORES} cores or {MAX_WORKSPACE_MEMORY_BYTES // _TIB} TiB is refused "
    "(``type=validation-error``) when a workspace is created from it. A template ``env`` name follows the same rule as "
    "``overrides.env``. " + _ENV_NAME_RULE
)

def _k8s_template_example(*, description: str, image_pull_policy: str) -> dict[str, Any]:
    """The Kubernetes example of both template tools: a working one (it sets the entrypoint that starts the runtime) that a role=user caller
    may write (nothing in it is admin-only)."""
    return {
        "id": "k8s-gpu",
        "description": description,
        "provider_id": "k3s",
        "backend": {
            "kind": "kubernetes",
            "image": DOCKER_RUNTIME_IMAGE,
            "entrypoint": ["python", "-m", "primer_runtime.server"],
            "node_selector": {"accelerator": "nvidia"},
            "gpu": {"count": 1},
            "image_pull_policy": image_pull_policy,
            "pvc_size": "20Gi",
        },
        "resources": {"cpu_cores": 4, "memory_bytes": 17179869184},
    }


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
#: ``(ctx) -> Access``: the ``access`` a create stores on the row, whatever the body sent (ownership stamping, access-control Phase 1).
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
            # answered like the secret-field refusal above (ticket 01a1212a).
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
            # caller's ownership stamp instead (access-control Phase 1).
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
        # missing one, whatever the guards would say of it (a reserved id, a managed row) (spec 9).
        refusal = privilege_check(entity, existing, ctx) if privilege_check is not None else None
        if inspect.isawaitable(refusal):
            refusal = await refusal
        if refusal is None:
            refusal = refuse_update(guards, entity, existing)
        if refusal is not None:
            return refusal
        if preserve_access:
            # The stored access is kept, whatever the body sent (access-control Phase 1).
            entity.access = existing.access  # type: ignore[attr-defined]
        # get_* serves a masked secret (a url file source's password, an env value) and this is a full replace, so a caller that reads a row and writes it back would store the mask: the REST
        # routers run the same helper as an on_pre_update hook. A secret the caller really changed replaces the stored one; a mask that cannot be restored for this caller is refused (01a11d32).
        try:
            if restore is not None:
                restore(entity, existing, ctx)
            else:
                preserve_masked_secrets(entity, existing)
        except PrimerValidationError as exc:
            return _err(exc.message, error_type="validation-error")
        if post_restore_check is not None:
            # The reference check on the restored value (spec 5.2): the masks are put back, so a kept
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
        # the managed-by refusal nor a reference blocker names what it holds (spec 9).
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

    ``model_json_schema()`` is a pure function of the immutable model class,
    and every toolset build re-derived it for all 34 workspaces tools. Every
    args class is module-level (no ``create_model`` in this module), so the
    cache is bounded by the class count. Nothing mutates the returned dicts
    (the consumers are read-only: ``make_tool`` compiles a validator over the
    schema, walks it for ``missing_paths``, stores it on the Tool; tools are
    ``model_copy``d, which shares the dict), and ``make_tool``'s example
    validation is the tripwire: a corrupted schema fails the next build.
    """
    return args_cls.model_json_schema()


def _tool(
    name: str,
    purpose: str,
    when: str,
    args_cls: type[BaseModel],
    handler: ToolHandler,
    examples: list[ToolExample],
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
            # The registry doc is the one source once a batch lands it:
            # **inline_unless_documented(...) yields {} then, else the
            # inline template below.
            **inline_unless_documented(
                WORKSPACES_TOOLSET_ID, name,
                purpose=purpose, when=when, examples=examples,
            ),
            yields=yields,
            requires_workspace=requires_workspace,
            required_role=required_role,
            interruptible=interruptible,
        ),
        handler,
    )


# ===========================================================================
# watch_files — third yielding tool (M4 of the yielding-tools feature).
# See docs/superpowers/specs/2026-05-22-yielding-tools-design.md §8.3.
#
# Pauses the agent's turn until one of the watched paths changes on
# disk. The matching background watcher (primer/bus/watcher.py) polls
# mtimes and publishes a coalesced change burst on the event bus.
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
            "Optional per-call timeout. When omitted, falls back to "
            "the global yield cap. If no change fires before the "
            "deadline, the resume hook returns "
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

    # Lazy: primer.graph imports the toolsets at package init. The node is folded into the key as ask_user's and the timer's are (GS-33).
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
# invoke_graph - yielding tool (dynamic invocation). Runs a target graph
# inside the current workspace session, namespaced under the session's
# state (a child WorkspaceGraphExecutor), and returns its output text.
# Declared yielding (``-> ToolCallResult | Yielded``) so the provider
# classifies it as a session-only tool and excludes it from MCP; the
# happy (non-parking) path returns a ToolCallResult. A child that parks
# (an ask_user, an approval gate) parks the CALLING session: the child's
# YieldToWorker passes through this handler, after ``run_invoke_graph``
# pushed a ``GraphFrame`` (the child's identity and checkpoint) onto its
# ``frames``, and the session's resume walks that frame back into the
# child (``resume_invoke_graph``). A child that ends failed is an error
# result (``ChildGraphFailed``).
# ===========================================================================


async def _invoke_graph_handler(
    arguments: dict[str, Any],
    *,
    ctx: ToolContext,
) -> ToolCallResult | Yielded:
    from primer.agent.invoke import (
        InvocationDepthExceeded,
        invocation_depth_guard,
    )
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
        with invocation_depth_guard():
            text = await run_invoke_graph(
                graph_id=args.graph_id,
                graph_input=args.input,
                services=services,
                tool_call_id=ctx.tool_call_id,
            )
    except InvocationDepthExceeded as exc:
        return _err(
            f"invocation depth exceeded: {exc}", error_type="bad-request"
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
) -> InternalToolsetProvider:
    """Construct the immutable ``_workspaces`` toolset.

    ``tap_router`` is the process-local
    :class:`~primer.tap.router.WorkspaceTapRouter` (lives on
    ``app.state.workspace_tap_router``); it is consulted ONLY by
    ``workspace_tap`` to implement the bounded long-poll. When ``None``
    the drain still works — it just degrades ``wait_seconds`` to a
    non-blocking single drain.
    """
    registry: dict[str, tuple[Tool, ToolHandler]] = {}

    def _provider_storage():
        return storage_provider.get_storage(WorkspaceProvider)

    def _template_storage():
        return storage_provider.get_storage(WorkspaceTemplate)

    def _template_person(ctx: ToolContext | None):
        """The person behind a template-tool call (access-control Phase 1): the run's initiator, else the MCP request's actor."""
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
        """A template may name only a workspace provider its saver may use (access-control P4 Task 5): as a missing one, unchanged ones unchecked."""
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
        """An env value may only name a secret the saver can use (spec 5.2), as the REST doors check. The update tool runs this
        AFTER the masks are restored (the ``post_restore_check`` slot), so it judges the value that will be stored; the
        referrer stamp (spec 5.4) diffs that same value against the stored row."""
        try:
            await check_secret_references(entity, person=person_for_tool(ctx), provider=secret_provider)
        except EntityCheckError as exc:
            return _err(exc.tool_message(), error_type=exc.tool_error_type)
        entity.secret_referrer = secret_referrer_after_write(entity, existing, person_for_tool(ctx).user_id)
        return None

    async def _workspace_provider_reference_refusal(
        entity: WorkspaceProvider, existing: WorkspaceProvider | None, ctx: ToolContext | None,
    ) -> ToolCallResult | None:
        """A credential field (a Kubernetes token, a container mTLS key) may only name a secret the saver can use (spec 5.2).
        The update operation is the generated route tool, which dispatches the REST door that runs the same check; the
        referrer stamp (spec 5.4) records the saver on this create."""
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
        """``full`` before the admin-field checks (spec 9: a row the caller cannot reach answers as a missing one)."""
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

    # What the REST workspace routers guard (task 01a111d1, D5 phase 1): the reserved bootstrap rows and a provider a template or a
    # workspace still references. A workspace carries a create-time template snapshot, so its provenance template is not a delete
    # dependency.
    # Imported here: the registry and the bootstrap defaults import toolsets, so module-level imports would be cycles.
    from primer.api.registries.provider_registry import RESERVED_WORKSPACE_PROVIDER_IDS
    from primer.bootstrap.defaults import RESERVED_WORKSPACE_TEMPLATES

    _reserved_templates = frozenset(RESERVED_WORKSPACE_TEMPLATES)
    _reserved_template_names = ", ".join(f"``{template_id}``" for template_id in sorted(_reserved_templates))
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
        (
            "List configured WorkspaceProviders with pagination. Returns "
            "``items``, ``length``, ``total`` (offset mode), "
            "``next_cursor`` (cursor mode)."
        ),
        (
            "Use when you need to enumerate the configured workspace "
            "backends; not for fetching one by id (use "
            "``get_workspace_provider``)."
        ),
        _PaginationArgs,
        _make_list_handler(_provider_storage, WorkspaceProvider),
        examples=[
            ToolExample(args={}, returns="page of WorkspaceProvider rows"),
            ToolExample(args={"limit": 50, "order_by": ["id:asc"]}),
        ],
        required_role="admin",
    )
    registry[name] = entry
    name, entry = _tool(
        "get_workspace_provider",
        (
            "Fetch one WorkspaceProvider by id. Returns the provider "
            "row with its discriminated config."
        ),
        (
            "Use when you have a provider id and want its full config; "
            "not for listing all of them (use "
            "``list_workspace_providers``). ``type=not-found`` when "
            "missing."
        ),
        _IdArgs,
        _make_get_handler(_provider_storage, "WorkspaceProvider"),
        examples=[
            ToolExample(args={"id": "local-1"}, returns="the WorkspaceProvider row"),
        ],
        required_role="admin",
    )
    registry[name] = entry
    name, entry = _tool(
        "create_workspace_provider",
        (
            "Create a new WorkspaceProvider. Body shape is the full "
            "WorkspaceProvider schema with ``provider`` discriminator "
            "and matching ``config``."
        ),
        (
            "Use when registering a new workspace backend. The Update "
            "operation is intentionally absent; to change a provider's "
            "config, delete and recreate."
        ),
        _CreateProviderArgs,
        _make_create_handler(
            _CreateProviderArgs, _provider_storage, "WorkspaceProvider", guards=provider_guards,
            privilege_check=_workspace_provider_reference_refusal,
            stamp_access=lambda ctx: Access(),  # a new provider is private; its use grant is set through set_entity_access (admins)
        ),
        examples=[
            ToolExample(
                args={
                    "entity": {
                        "id": "local-1",
                        "provider": "local",
                        "config": {"kind": "local"},
                    }
                },
                returns="201 plus the stored provider row",
            ),
        ],
        required_role="admin",
    )
    registry[name] = entry
    name, entry = _tool(
        "delete_workspace_provider",
        (
            "Delete a WorkspaceProvider by id. Cascades to drop the "
            "cached backend instance from the WorkspaceRegistry."
        ),
        (
            "Use when retiring a configured backend; not for tearing "
            "down a materialised workspace (use ``delete_workspace``)."
        ),
        _IdArgs,
        _make_delete_handler(
            _provider_storage, "WorkspaceProvider",
            storage_provider=storage_provider, on_delete=_inv_provider, guards=provider_guards,
        ),
        examples=[
            ToolExample(args={"id": "local-1"}, returns="{deleted: true, id: ...}"),
        ],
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
        (
            "List the workspace providers you may use (a use grant, or public; an admin all of them) by id, kind and label, sorted by id: ``items`` of ``{id, kind, label, default_image}``. "
            "``kind`` is ``local``, ``container``, ``kubernetes`` or ``remote``; ``label`` is Local, Docker, Podman, containerd, Kubernetes or Remote machine; "
            f"``default_image`` is the image a container provider runs when a template names none (``{DOCKER_RUNTIME_IMAGE}``), "
            "null for the other kinds. A ``remote`` choice also carries ``online`` and ``machine_kinds`` "
            "(its runner's report: which kinds the machine offers right now, and why it would not offer one that is off); "
            "a machine that never joined reads ``machine_kinds=null, online=false``. Never returns a provider's configuration. Takes no arguments."
        ),
        (
            "Use when you are not an admin and need the id to put in a template's ``provider_id`` "
            "(``create_workspace_template``), or to see which kinds of workspace this deployment offers: "
            "``list_workspace_providers`` is admin-only because a provider row holds its connection. Not for reading a "
            "provider's configuration (an admin uses ``get_workspace_provider``)."
        ),
        _NoArgs,
        _list_workspace_provider_choices,
        examples=[
            ToolExample(
                args={},
                returns=(
                    '{"items": [{"id": "docker-1", "kind": "container", "label": "Docker", '
                    f'"default_image": "{DOCKER_RUNTIME_IMAGE}"}}]}}'
                ),
            ),
        ],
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
                }
            )
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")

    name, entry = _tool(
        "get_remote_machine",
        "Read a remote machine's status: ``{status, machine_name, last_seen_at, report}``.",
        (
            "Use when you are an admin and need to know whether a remote workspace machine is online and what it "
            "reports (its runner version, OS, kinds). ``status`` is ``never_joined``, ``online`` or ``offline``. "
            "Not for creating a join token (a token must not enter a conversation) and not for a non-remote "
            "provider (that is a 404). Takes ``{id}``: the remote provider's id."
        ),
        _RemoteMachineArgs,
        _get_remote_machine,
        examples=[
            ToolExample(
                args={"id": "remote-1"},
                returns='{"status": "online", "machine_name": "office-pc", "last_seen_at": "2026-12-23T09:00:00+00:00", "report": {...}}',
            ),
        ],
        required_role="admin",
    )
    registry[name] = entry

    # ------------------- Template CRUD (full) -------------------------
    name, entry = _tool(
        "list_workspace_templates",
        "List WorkspaceTemplates with pagination.",
        (
            "Use when enumerating available materialisation recipes; "
            "not for fetching one by id (use "
            "``get_workspace_template``)."
        ),
        _PaginationArgs,
        _make_list_handler(_template_storage, WorkspaceTemplate, scope=_template_list_scope),
        examples=[
            ToolExample(args={}, returns="page of WorkspaceTemplate rows"),
            ToolExample(args={"limit": 10}),
        ],
        required_role="user",
    )
    registry[name] = entry
    name, entry = _tool(
        "get_workspace_template",
        "Fetch one WorkspaceTemplate by id.",
        (
            "Use when you have a template id and want its recipe; not "
            "for listing all of them (use "
            "``list_workspace_templates``). ``type=not-found`` if "
            "missing."
        ),
        _IdArgs,
        _make_get_handler(_template_storage, "WorkspaceTemplate", scope=_template_get_scope),
        examples=[
            ToolExample(args={"id": "py-base"}, returns="the WorkspaceTemplate row"),
        ],
        required_role="user",
    )
    registry[name] = entry
    name, entry = _tool(
        "create_workspace_template",
        (
            "Create a new WorkspaceTemplate. Body must reference an "
            "existing ``provider_id`` and include the materialisation "
            "recipe (backend, files, env, init_commands, resources)."
        ),
        (
            "Use when defining a new recipe to materialise workspaces "
            "from; not for materialising one (use ``create_workspace``). "
            + _TEMPLATE_FIELDS_BY_PROVIDER
        ),
        _CreateTemplateArgs,
        _make_create_handler(
            _CreateTemplateArgs, _template_storage, "WorkspaceTemplate", guards=template_guards,
            privilege_check=_template_create_check, stamp_access=_template_access_of,
        ),
        examples=[
            ToolExample(
                args={
                    "entity": {
                        "id": "py-base",
                        "description": "Python base image",
                        "provider_id": "local-1",
                        "backend": {"kind": "local"},
                    }
                },
                returns="201 plus the stored template row",
            ),
            ToolExample(
                args={"entity": _k8s_template_example(description="GPU workspace on the gpu nodes", image_pull_policy="IfNotPresent")},
                returns="the stored template row",
                note="Kubernetes: node_selector, a gpu count and image_pull_policy are open to every user",
            ),
        ],
        required_role="user",
    )
    registry[name] = entry
    name, entry = _tool(
        "update_workspace_template",
        (
            "Replace an existing WorkspaceTemplate. The body's ``id`` "
            "must equal the path ``id``."
        ),
        (
            "Use when editing a recipe in place. Existing materialised "
            "Workspaces are NOT re-materialised; only future creates "
            "see the new recipe. A ``kind=url`` file source's password is "
            "returned masked (``https://user:**********@host/x``), and so is an "
            "``env`` value: send the body you read back and the stored secrets "
            "are kept (the files are matched by their path). An admin keeps a "
            "password for the same scheme, host, port and user; any other caller "
            "keeps it only when the whole URL is unchanged. A masked URL that "
            "cannot be restored answers ``type=validation-error`` (re-enter "
            "the password). "
            + _TEMPLATE_FIELDS_BY_PROVIDER
        ),
        _UpdateTemplateArgs,
        _make_update_handler(
            _UpdateTemplateArgs, _template_storage, "WorkspaceTemplate", guards=template_guards,
            privilege_check=_template_write_access_check, restore=_restore_template_secrets,
            preserve_access=True, post_restore_check=_template_reference_refusal,
        ),
        examples=[
            ToolExample(
                args={
                    "id": "py-base",
                    "entity": {
                        "id": "py-base",
                        "description": "Python base image (v2)",
                        "provider_id": "local-1",
                        "backend": {"kind": "local"},
                    },
                },
                returns="the updated template row",
            ),
            ToolExample(
                args={
                    "id": "k8s-gpu",
                    "entity": _k8s_template_example(description="GPU workspace, always pull", image_pull_policy="Always"),
                },
                returns="the updated template row",
                note="Kubernetes: the body replaces the whole row, so send every field you keep",
            ),
        ],
        required_role="user",
    )
    registry[name] = entry
    name, entry = _tool(
        "delete_workspace_template",
        (
            "Delete a WorkspaceTemplate. Existing workspaces keep their create-time template snapshot and are unaffected."
        ),
        (
            "Use when retiring a recipe; not for destroying a "
            "materialised workspace (use ``delete_workspace``). "
            "A template that holds admin-only settings is refused to a non-admin (``type=forbidden``) before this "
            f"delete, and a built-in template ({_reserved_template_names}) is never deletable (``type=forbidden``)."
        ),
        _IdArgs,
        _make_delete_handler(
            _template_storage, "WorkspaceTemplate", storage_provider=storage_provider, guards=template_guards,
            privilege_check=_template_delete_access_check,
        ),
        examples=[
            ToolExample(args={"id": "py-base"}, returns="{deleted: true, id: ...}"),
        ],
        required_role="user",
    )
    registry[name] = entry

    # ------------------- Workspace CRUD (no update) -------------------
    async def _default_workspace_id(ctx: ToolContext | None) -> str | None:
        """The caller's own default workspace (access-control spec 6.7); an id-less person (auth disabled) gets the install-wide one."""
        from primer.bootstrap.prime import resolve_default_workspace_id

        return await resolve_default_workspace_id(storage_provider, person_for_tool(ctx))

    def _with_is_default(
        row: WorkspaceRow, default_id: str | None, machine: "RunnerMachine | None" = None,
    ) -> dict[str, Any]:
        """A served workspace row: the stored row plus ``is_default``, ``env_uses_secret`` and ``exec_isolation``, the
        response-only flags the REST rows carry (G7-09, lead ruling 5; fix round 1, item 2): an agent finds the default
        workspace (prime) by the first, never by its name, which is a label anyone may give any workspace; the second says
        the env names a ``${secret:NAME}`` placeholder, the boundary note the console's share dialog reads; the third is the
        same value the REST detail computes (``_workspace_exec_isolation``), so the tool answer and the route's body agree
        (M5 parity). ``machine`` is the row's ``RunnerMachine`` when the workspace lives on a remote machine: its
        exec_isolation is the level that machine reported, never this host's (the routes read the machine rows the same
        way, in one query for the whole page)."""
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
        """What the caller's person holds on ``workspace_id`` (access-control P2 T6), asked at the point a tool would look the workspace up.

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
        (
            "List persisted Workspace rows with pagination. Each row carries "
            "``is_default``: true for the default workspace (prime)."
        ),
        (
            "Use when enumerating materialised workspaces, or to find the "
            "default workspace (the row with ``is_default: true``; never by "
            "its name, which any workspace may carry); not for fetching one "
            "by id (use ``get_workspace``). It lists the workspaces your "
            "person may read; ``retention`` and ``q`` narrow it further."
        ),
        _ListWorkspacesArgs,
        _list_workspaces,
        examples=[
            ToolExample(args={}, returns="page of Workspace rows"),
            ToolExample(args={"limit": 20}),
            ToolExample(args={"retention": "kept", "q": "research"}),
        ],
        required_role="user",
    )
    registry[name] = entry
    name, entry = _tool(
        "get_workspace",
        (
            "Fetch one Workspace row by id, with ``is_default``: true for "
            "the default workspace (prime)."
        ),
        (
            "Use when you have a workspace id and want its persisted "
            "record; not for listing all of them (use "
            "``list_workspaces``). ``type=not-found`` if missing. " + ACCESS_NOTE
        ),
        _IdArgs,
        _make_get_handler(_workspace_storage, "Workspace", served=_workspace_row_served, scope=_workspace_visible),
        examples=[
            ToolExample(args={"id": "ws-1"}, returns="the Workspace row"),
        ],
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
                # Only the named fields (round 2 of #917): a whole-row write of the row as read put back a phase another writer had moved
                # since, so an update that read the row while a delete had it terminating left it terminating for ever after the delete failed.
                row = await write_workspace_fields(_workspace_storage(), row, changes) or row
            except PrimerError as exc:
                return _err_from_primer(exc, error_type="storage-error")
        return _ok(await _workspace_row_served(row, ctx))

    name, entry = _tool(
        "update_workspace",
        "Set a Workspace's name, purpose and/or retention (kept or throwaway).",
        (
            "Use to label a workspace for later reuse: a short name, a one- or two-sentence purpose, and "
            "retention 'kept' (a reusable component you curate) or 'throwaway' (one-off work; the default). "
            "Only the fields you send change; omit a field to leave it as it is, send ``name`` or ``purpose`` "
            "null or empty to clear it. Needs full access on the workspace. " + ACCESS_NOTE
        ),
        _UpdateWorkspaceArgs,
        _update_workspace,
        examples=[
            ToolExample(
                args={"id": "ws-1", "purpose": "Investing research", "retention": "kept"},
                returns="the updated Workspace row",
            ),
            ToolExample(args={"id": "ws-1", "name": None}, returns="the updated Workspace row", note="clears the name"),
        ],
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
        # The overrides are kept on the workspace row and served masked (overrides.env): the copy-a-workspace move would start the workspace with the mask as the variable's value (01a1212a, round 3 of #711).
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
        # level, as on REST. A row the caller holds no level on answers exactly like a missing one (spec 9).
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
        # An overrides env value may only name a secret the creator can use (spec 5.2), on the args so the refusal
        # names overrides.env.<key> exactly as the REST door does (routers/workspaces.py).
        try:
            await check_secret_references(args, person=person_for_tool(ctx), provider=secret_provider)
        except EntityCheckError as exc:
            return _err(exc.tool_message(), error_type=exc.tool_error_type)
        try:
            # The one create path of this tool and POST /v1/workspaces (ticket 01a16d72): the live instance, then the row with the first phase
            # every create door writes (pending until the probe's first good ping), and the instance rolled back if the row write fails or
            # is cancelled (a hard Cancel of the turn cancels every call whatever its flag). The caller is the owner (spec 6.1), as on REST.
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
            # words REST answers with its 501 (ticket 01a16d72 ruling 1); nothing was built.
            return _err_from_primer(exc, error_type="not-implemented")
        except WorkspaceRefusedError as exc:
            # A local provider this deployment refuses (a ConflictError): unchanged, so the conflict branch below is the id's alone.
            return _err_from_primer(exc, error_type="backend-error")
        except ConflictError as exc:
            # Another create of this id got there first, past the check above (round 2 of #917): its workspace is left alone.
            return _err_from_primer(exc, error_type="conflict")
        except NotFoundError as exc:
            # The template's provider is gone: REST's 404, in its words (round 2 of #917).
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="backend-error")
        # The creator is stamped owner of what they just built (access-control P2 T6): the row every create door writes has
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
        _CREATE_WORKSPACE_PURPOSE,
        _CREATE_WORKSPACE_WHEN,
        _CreateWorkspaceArgs,
        _create_workspace,
        examples=[
            ToolExample(
                args={"template_id": "py-base"},
                returns="the stored Workspace row",
            ),
            ToolExample(
                args={
                    "id": "ws-1",
                    "template_id": "py-base",
                    "overrides": {"env": {"FOO": "bar"}},
                },
                note="overrides layer on top of the template",
            ),
            ToolExample(
                args={
                    "template_id": "k8s-python",
                    "overrides": {"resources": {"cpu_cores": 4, "memory_bytes": 8589934592, "disk_bytes": 21474836480}},
                },
                returns="the stored Workspace row",
                note="a Kubernetes workspace sized for this one workspace; on Docker leave out disk_bytes",
            ),
        ],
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
        # The run's person needs owner on the workspace (access-control P2 T6), asked before anything is torn down: a workspace they hold no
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
        (
            "Destroy a Workspace, freeing both backend resources AND "
            "the persisted row."
        ),
        (
            "Use when tearing down a live workspace; not for retiring "
            "its template (use ``delete_workspace_template``). "
            "``type=not-found`` when the id is unknown; "
            "``type=forbidden`` for the default workspace (prime), "
            "which cannot be deleted. " + ACCESS_NOTE + " Prime too is another "
            "workspace there, so it answers type=not-found from outside it. "
            "While the delete "
            "runs the workspace reads ``phase=terminating``. "
            "``type=backend-error`` when the teardown fails part way (a "
            "backend that is down during it included): the workspace then "
            "reads ``phase=failed`` with a ``failure_reason`` that says the "
            "delete did not finish, its open sessions are ended "
            "``workspace_lost``, and you delete it again to finish. Only when "
            "its backend cannot be resolved at all, or its machine is offline, "
            "is nothing torn down; the phase it had is then put back. An "
            "offline machine answers ``type=backend-error`` naming it, and "
            "``forget: true`` then drops the workspace and leaves the files "
            "on the machine."
        ),
        _DeleteWorkspaceArgs,
        _delete_workspace,
        examples=[
            ToolExample(args={"id": "ws-1"}, returns="{deleted: true, id: ...}"),
        ],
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
        # The run's person needs full on the workspace (access-control P2 T6): a session it made there would run at its rank, and a workspace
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

        # report-back (design 3.1): the report target is the explicit parent, else the calling session. The factory answers
        # the same miss as a validation-error; the tool's surface for a miss on ITS OWN arguments is a bad-request naming
        # the field, decided here, before anything is written.
        if args.report_back and not (args.parent_session_id or (ctx.session_id if ctx is not None else None)):
            return _err(
                "report_back needs a target: the new session would report its end to no one. Pass parent_session_id, or "
                "call this from a session (the report goes to the calling session by default).",
                error_type="bad-request",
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
                parent_session_id=args.parent_session_id,
                autonomous=args.autonomous,
                report_back=args.report_back,
                # No ctx (the MCP endpoint hands handlers none) means no
                # known caller: fail closed to an ordinary user, never the
                # system principal that clears every role floor (A-20).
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
        "Start a session that runs an agent or graph inside a workspace.",
        (
            "Use when you need to execute an agent or graph headlessly; "
            "poll it with ``get_workspace_session`` and read outputs with "
            "``read_workspace_file``; stop it with "
            "``cancel_workspace_session``. Give the session a short "
            "``name`` that says its task, a few words, never an id. "
            "``report_back`` true messages this session when the new one "
            "ends, with its end reason and final answer (to "
            "``parent_session_id`` when given, else to this session). " + ACCESS_NOTE
        ),
        _CreateSessionArgs,
        _create_session,
        examples=[
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "binding": {"kind": "agent", "agent_id": "code-reviewer"},
                    "name": "Summarise the README",
                    "initial_instructions": "Summarise README.md",
                    "auto_start": True,
                },
                returns="the created session, e.g. {id, status:\"running\"}",
            ),
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "binding": {"kind": "graph", "graph_id": "incident-pipeline"},
                    "name": "Work incident INC-1",
                    "graph_input": {"ticket": "INC-1"},
                },
                returns="a graph session bound to incident-pipeline",
            ),
        ],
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
            args = _WorkspaceSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # The run's person needs full on the workspace (access-control P2 T6): the old reach and rank rules are subsumed by the level held,
        # and a workspace the person holds no level on is answered exactly as an unknown session (cancel_session's own words).
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        from primer.workspace.session_factory import (
            SessionCancelDeps,
            cancel_session,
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
        return _ok(session)

    name, entry = _tool(
        "cancel_workspace_session",
        "Hard-cancel a session; it transitions to ended with reason cancelled.",
        (
            "Use when you need to stop a run; a created or paused session "
            "ends immediately, a running one is preempted at the next safe "
            "point. Not for a temporary halt (use "
            "``pause_workspace_session``). " + ACCESS_NOTE
        ),
        _WorkspaceSessionArgs,
        _cancel_workspace_session,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "ses-1"},
                returns=(
                    "the session, now "
                    "{status:\"ended\", ended_reason:\"cancelled\"}"
                ),
            ),
        ],
        required_role="user",
        interruptible=False,
    )
    registry[name] = entry

    async def _interrupt_workspace_session(
        arguments: dict[str, Any], ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        # No scheduler / claim engine check (unlike the tools above): a Stop needs neither; the engine only wakes a round of jobs at once.
        try:
            args = _WorkspaceSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # The run's person needs full on the workspace (access-control P2 T6); the rank rule the Stop once asked is subsumed by the level.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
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
        (
            "Stop (interrupt) the turn a session is running without ending "
            "the session: it lands in waiting with its history intact, and "
            "the next message continues it."
        ),
        (
            "Use when a running turn should stop but the session should stay "
            "alive; not for ending a session (use "
            "``cancel_workspace_session``: a parent waiting for a stopped "
            "child to END waits on, because the child is still alive). The "
            "answer is the session row, and a success answer alone is NOT a "
            "Stop: ``interrupt_requested: true`` means a Stop was recorded, "
            "``interrupt_requested: false`` means nothing was running and "
            "nothing was recorded (the session was idle, paused or not "
            "started). ``type=conflict`` when the session has ended or is "
            "parked waiting on an approval, an answer or a timer (cancel it "
            "instead); a session waiting on tool calls that run as jobs takes "
            "the Stop, also when paused, and its jobs are ended. A session may "
            "stop itself; an autonomous session that "
            "does waits until something wakes it, and a graph session stops "
            "between graph events, not at the next model call. " + ACCESS_NOTE
        ),
        _WorkspaceSessionArgs,
        _interrupt_workspace_session,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "ses-1"},
                returns=(
                    "the session, with {interrupt_requested: true} when a "
                    "turn was running and the Stop is recorded"
                ),
            ),
        ],
        required_role="user",
        # interruptible stays True on purpose (see tests/toolset/test_interruptible_declarations.py): one guarded row write
        # (the flag) then a best-effort publish. The flag is durable and the worker polls it, so a cancel between the two
        # loses only the fast path, never the Stop.
    )
    registry[name] = entry

    async def _list_sessions(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _WorkspaceListSessionsArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # A read is enough to list the workspace's sessions (access-control P2 T6): out of access is answered exactly as a workspace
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
        (
            "List sessions on a workspace, paginated. ``items`` is a "
            "list of SessionInfo objects (their lifecycle fields come from "
            "the durable session row); ``total`` is the full count."
        ),
        (
            "Use when enumerating the agent sessions on a workspace; "
            "not for one session's state (use "
            "``get_workspace_session``). " + ACCESS_NOTE
        ),
        _WorkspaceListSessionsArgs,
        _list_sessions,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1"},
                returns="page of SessionInfo objects",
            ),
            ToolExample(args={"workspace_id": "ws-1", "limit": 10, "offset": 0}),
        ],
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
        # The run's person finds the sessions of the workspaces it can read (access-control P2 T6): a named workspace it holds no level on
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
        return _ok(page)

    name, entry = _tool(
        "find_sessions",
        (
            "Find sessions across the workspaces you can read by workspace, "
            "agent, state, initiator or the window they ended in; newest "
            "first (by end time when a window is given), pageable with "
            "offset."
        ),
        (
            "Use when you manage sessions in OTHER workspaces, as the "
            "operator does; not for listing one workspace's sessions (use "
            "``list_workspace_sessions``). It finds sessions only in the "
            "workspaces your person can read, wherever your session runs; "
            "a ``workspace_id`` you cannot read answers type=not-found."
        ),
        _FindSessionsArgs,
        _find_sessions,
        examples=[
            ToolExample(args={"workspace_id": "ws-1", "state": "running"}),
            ToolExample(args={"agent_id": "code-reviewer", "limit": 5}),
            ToolExample(args={
                "ended_after": "2026-12-01T00:00:00Z",
                "ended_before": "2026-12-07T00:00:00Z",
                "limit": 100,
            }),
            ToolExample(args={
                "ended_after": "2026-12-01T00:00:00Z",
                "limit": 200, "offset": 200,
            }),
        ],
        required_role="user",
    )
    registry[name] = entry

    async def _get_session(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _WorkspaceSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # A read is enough to inspect one session on the workspace (access-control P2 T6): out of access is answered exactly as a workspace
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
        (
            "Get session state, returning ``{info, status}`` where "
            "``info`` is the SessionInfo and ``status`` is the current "
            "lifecycle state (running / waiting / paused / ended). The "
            "lifecycle fields (``status``, ``ended_reason``, "
            "``ended_detail``, ``ended_at``) are the durable session row's, "
            "the same answer as ``GET /v1/sessions/{id}``."
        ),
        (
            "Use when inspecting one session on a workspace; not for "
            "listing all of them (use ``list_workspace_sessions``). The "
            "answer has no ``session_state`` and no ``parked_event_key``: read "
            "them from ``find_sessions`` (the full session row, any workspace "
            "you may read) or, for your own workspace, ``list_my_sessions`` "
            "(``state`` and ``parked_on``). " + ACCESS_NOTE
        ),
        _WorkspaceSessionArgs,
        _get_session,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-1"},
                returns="{info, status}",
            ),
        ],
        required_role="user",
    )
    registry[name] = entry

    async def _session_messages(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        # The supported transcript reader (A-22): the raw .state path is
        # refused to non-admins, so this is the same rule and the same
        # reader as GET /v1/sessions/{sid}/messages.
        from primer.api.routers.sessions import _read_workspace_turn_log
        from primer.workspace.segments import session_log_for

        try:
            args = _SessionMessagesArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # Out of the caller's person's read (access-control P2 T6) answers exactly as a workspace that does not exist, asked before the row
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
        (
            "Read a session's recorded transcript (the messages log): "
            "``{items, total, offset, limit}``, each item a record "
            "``{seq, kind, payload, created_at}`` (user_input, "
            "assistant_token, tool_call, tool_result, done, error, ...). "
            "Same reader and access rule as ``GET /v1/sessions/{id}/messages`` "
            "(no ``visible`` fold; a workspace that is not available is "
            "``not-found`` where REST returns an empty page)."
        ),
        (
            "Use when you need what a session said or did, e.g. to poll "
            "for its reply with ``after_seq``; not for its lifecycle state "
            "(use ``get_workspace_session``). Never read "
            "``.state/sessions/<id>/messages.jsonl`` with "
            "``read_workspace_file``: raw ``.state`` reads are refused "
            "unless the caller is an admin. " + ACCESS_NOTE
        ),
        _SessionMessagesArgs,
        _session_messages,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-1", "after_seq": 4},
                returns="{items: [records with seq > 4], total, offset, limit}",
            ),
        ],
        required_role="user",
    )
    registry[name] = entry

    async def _pause_workspace_session(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        # The REST route's pause, through its one helper (ticket 01a16d3c-9984): the pause is written on the session ROW, where the worker that
        # claims the session next reads it, in whatever process; the slot's in-memory flag is never touched.
        try:
            args = _WorkspaceSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # The run's person needs full on the workspace (access-control P2 T6); the rank rule the pause once asked is subsumed by the level.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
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
        # The REST route's resume, through its one helper (ticket 01a16d3c-9984): it starts a session never started (``auto_start: false``),
        # resumes a paused or waiting one, is a no-op on a running one and a conflict on an ended one, and arms the claim the worker takes.
        if scheduler is None or claim_engine is None:
            return _err(
                "session tools unavailable: scheduler/claim_engine not wired",
                error_type="unavailable",
            )
        try:
            args = _WorkspaceSessionArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # The run's person needs full on the workspace (access-control P2 T6); the rank rule the resume once asked is subsumed by the level.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        from primer.workspace.session_factory import resume_session

        try:
            session = await resume_session(
                workspace_id=args.workspace_id, session_id=args.session_id, sessions=_session_row_storage(), scheduler=scheduler,
                claim_engine=claim_engine,
                # Starting a never-started session's first turn names its person (spec §13 Q1); a parked turn keeps its own.
                by=person_ref(run_principal(ctx)),
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except ConflictError as exc:
            return _err_from_primer(exc, error_type="conflict")
        return _ok(session)

    name, entry = _tool(
        "pause_workspace_session",
        "Pause a session: a running one finishes the turn it is in and starts no other until it is resumed; an idle or not yet started one is "
        "paused at once.",
        (
            "Use when you want to halt a session without ending it; not to "
            "resume it (use ``resume_workspace_session``) and not to stop "
            "the turn it is running (use ``interrupt_workspace_session``). "
            "The pause is recorded on the session row (the same path as "
            "``POST /v1/workspaces/{workspace_id}/sessions/{session_id}/pause``), "
            "so the worker running the session sees it whichever process it "
            "is in. The answer is the session row: ``status: \"paused\"`` "
            "when it paused at once (an idle or not yet started session); "
            "``pause_requested: true`` on a running one, which then never "
            "runs a turn that has not started (it goes ``paused``) and lets "
            "a turn in flight finish (or a Stop cut it short), after which it "
            "rests ``paused`` with ``pause_requested: true`` (an autonomous "
            "session whose turn ends it still ends), its messages from "
            "triggers, agents and other sessions held until it is resumed or "
            "a person messages it. ``type=conflict`` when the session has "
            "ended, or when its status changed under the call twice (try "
            "again). " + ACCESS_NOTE
        ),
        _WorkspaceSessionArgs,
        _pause_workspace_session,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-1"},
                returns="the session, {status:\"paused\"} or {status:\"running\", pause_requested:true}",
            ),
        ],
        required_role="user",
        # interruptible stays True (tests/toolset/test_interruptible_declarations.py): one fenced row write.
    )
    registry[name] = entry
    name, entry = _tool(
        "resume_workspace_session",
        "Start or resume a session: a paused, waiting or never started one goes running and is queued for its next turn.",
        (
            "Use when a paused session should go on, or to start one created "
            "with ``auto_start: false``; not to pause it (use "
            "``pause_workspace_session``) and not to send it a message "
            "(use ``steer_workspace_session``). The same path as ``POST "
            "/v1/workspaces/{workspace_id}/sessions/{session_id}/resume``. "
            "The answer is the session row; a session already running is "
            "answered as it is, with nothing changed. ``type=conflict`` "
            "when the session has ended, or when its status changed under "
            "the call twice (try again). " + ACCESS_NOTE
        ),
        _WorkspaceSessionArgs,
        _resume_workspace_session,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-1"},
                returns="the session, now {status:\"running\"}",
            ),
        ],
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
        from primer.events.recorder import recorder_for
        from primer.session.steer_delivery import DELIVERED_MISSING, DELIVERED_QUEUED, deliver_steer

        # The run's person needs full on the named workspace (access-control P2 T6), asked BEFORE the row lookup, as every other tool asks it:
        # a no-full caller cannot tell a session that exists there from one that does not (the workspace's own not-found words answer both).
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        sessions = storage_provider.get_storage(WorkspaceSession)
        row = await sessions.get(args.session_id)
        if row is None or row.workspace_id != args.workspace_id:
            return _err(_session_not_on_workspace(args), error_type="not-found")
        if ctx is not None and ctx.session_id:
            # An AGENT in a workspace session is steering another session (pivot P3, lead ruling 3): that is a message from the calling session, so it
            # goes through the service ``message_session`` uses and gets its guards (who sent it, the hop count, the per-sender rate limit, the
            # access level) and the rulings keyed on a peer message (it never evicts a person's queued steer; it never reopens a session an
            # operator cancelled). A call with no calling session (the MCP endpoint, a chat) is a person or an API client steering, and takes the
            # path below. The named workspace is checked first (above), and then the target's: a session whose person holds no access to it
            # answers exactly as one that does not exist (access-control P2 T6). It announces
            # ``session.steered`` for every delivery, as it always did.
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
            # 01a08c08: this is an agent's tool call steering ANOTHER
            # session -- no human is behind it. Must not silently
            # clear an operator's pause on the target session.
            human_intent=trusted_responder_input is not None,
            storage_provider=storage_provider,
            scheduler=scheduler,
            claim_engine=claim_engine,
            workspace_registry=workspace_registry,
            event_bus=event_bus,
            # The steer's turn runs as the calling run's person (spec §13 Q1); a run with none keeps the target's.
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
        (
            "Send a user instruction to a session: an idle or "
            "ended session starts its next turn with it, a busy, parked or "
            "paused one reads it at its next turn boundary."
        ),
        (
            "Use when you want to redirect a session; not to pause or resume "
            "it (use pause_workspace_session / resume_workspace_session) and "
            "not to answer its ask_user unless you are its owner "
            "(your steer to a non-graph session parked on ask_user answers it; "
            "any other steer queues and never answers). Returns the session row plus delivery: woken or queued. "
            "From inside a workspace session it is a message from that "
            "session: the target sees a user message that starts with "
            "[from session <your session id> (agent <your agent id>)], and "
            "the limits of message_session apply (not-found: a session in "
            "a workspace you hold no access to answers as an unknown id; "
            "forbidden (you hold less than full access to the target's "
            "workspace), hop-limit, rate-limited, "
            "conflict). With no "
            "calling session (MCP) the caller must hold full access to the "
            "workspace (type=forbidden), and a session an operator "
            "cancelled is refused (type=conflict)."
        ),
        _SteerArgs,
        _steer_session,
        examples=[
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-1",
                    "instruction": "Focus on the failing test first.",
                },
                returns='the session row plus {delivery: "woken"}',
            ),
        ],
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
        from primer.session.enqueue import SessionWakeDeps
        from primer.session.reset import SessionResetDeps, restart_session

        if ctx is not None and ctx.session_id:
            # An AGENT in a workspace session is restarting another session (lead ruling 1 of the G7 fixes): that is a message from the calling
            # session, exactly as a steer from it is, so it goes through the service ``message_session`` uses and gets every one of its guards (the
            # the access level, the hop count, the per-sender rate limit) and its attribution (the prefix, ``payload.peer``,
            # the hop count of the reopened turn, the ledger row, ``session.messaged``). A session an operator cancelled is refused, as for any peer
            # message. A call with no calling session (the MCP endpoint) takes the path below.
            if args.input is None:
                return _err(REFUSE_RESTART_NEEDS_INPUT.format(limit=f"{PEER_MESSAGE_MAX_CHARS:,}"), error_type="bad-request")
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

        # A person or an API client restarting: their person needs full on the workspace (access-control P2 T6); the rank rule they once had to
        # satisfy is subsumed by the level held. A missing session is the not-found restart_session raises, in its own words.
        refusal = await _access_guard(ctx, args.workspace_id, AccessLevel.FULL)
        if refusal is not None:
            return refusal
        try:
            row = await restart_session(
                workspace_id=args.workspace_id,
                session_id=args.session_id,
                instruction=args.input,
                # 01a08c08: no person stands behind a tool call (an MCP client, or a context with no session), so it does not clear a pause
                # and does not reopen a session an operator cancelled (lead ruling 1 of the G7 fixes; only the REST Restart does).
                human_intent=False,
                # The reopened turn runs as the calling run's person (spec §13 Q1); a run with none keeps the session's own.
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
        (
            "Re-open an ended session and re-invoke it on the same "
            "workspace. Works for completed and failed sessions "
            "(ended_reason set); a cancelled one is refused by the tools "
            "(type=conflict), from a session and with no calling session "
            "alike: only a person's Restart over REST (POST "
            "/v1/workspaces/{workspace_id}/sessions/{session_id}/restart) or "
            "a person's message reopens it. Appends an 'invocation N' divider "
            "to the same stream and returns the re-armed session. A session whose "
            "last model call failed on a transport error is NOT ended: it "
            "rests (status waiting, last_turn_error set) and is continued "
            "with a new instruction, not restarted."
        ),
        (
            "Use when you want to run an ended session again (optionally "
            "with new input) without creating a new one; not to steer a "
            "live session or to continue one that rested after a failed "
            "model call (use ``steer_workspace_session``). From inside a workspace session the restart is a "
            "message from that session: input is required, the target sees "
            "a user message that starts with [from session <your session "
            "id> (agent <your agent id>)], and the limits of message_session "
            "apply (not-found: a session in a workspace you hold no access "
            "to answers as an unknown id; forbidden (you hold less than full "
            "access to the target's workspace), hop-limit, rate-limited, "
            "conflict). With no calling session (MCP) the caller must hold "
            "full access to the workspace (type=forbidden)."
        ),
        _RestartArgs,
        _restart_session,
        examples=[
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-1",
                    "input": "run again with the new config",
                },
                returns="the re-armed session {status:\"running\"}",
            ),
        ],
        required_role="user",
        interruptible=False,
    )
    registry[name] = entry

    # ------------------- Messaging between sessions (pivot P3) ---------
    async def _list_my_sessions(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        # WHICH workspace is the caller's, from its tool context and nowhere else: the tool has no workspace argument.
        if ctx is None or not ctx.session_id or not ctx.workspace_id:
            return _outside_a_workspace_session("list_my_sessions")
        try:
            args = _ListMySessionsArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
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
        "List the sessions in your own workspace with their state, so you can pick one to message.",
        (
            "Use when you need the ids, agents and states of the other sessions in your workspace, for example before message_session; "
            "not for another workspace (use list_workspace_sessions) and not for one session's transcript "
            "(use read_workspace_session_messages). Each item says what a parked session waits on (parked_on) and marks your own "
            "session with self: true."
        ),
        _ListMySessionsArgs,
        _list_my_sessions,
        examples=[
            ToolExample(
                args={},
                returns=(
                    "{workspace_id, items: [{id, title, agent_id, graph_id, status, state, turn_status, parked_on, created_by, "
                    "parent_session_id, last_activity_at, self}], total}"
                ),
            ),
            ToolExample(args={"state": "running", "limit": 10}),
        ],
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
        try:
            result = await _send_from_session(
                ctx, ctx.session_id, target_session_id=args.session_id, text=args.text, mode=args.mode,
            )
        except PeerMessageRefused as exc:
            return _err(exc.message, error_type=exc.error_type)
        return _ok(result.model_dump(mode="json"))

    name, entry = _tool(
        "message_session",
        "Send a message to another session: an idle session starts its next turn with it, a busy one reads it at its next turn boundary.",
        (
            "Use when another session's agent should act on something or learn a result; not for large outputs "
            "(write a file and send its path) and not to answer a session's ask_user (a message is never an answer). "
            "The target sees a user message that starts with [from session <your session id> (agent <your agent id>)]. "
            "A graph session gets the raw text and restarts its graph: the message is recorded in its transcript, but the graph never reads it "
            "(a run takes its input only from the session's stored graph_input). "
            "Refusals: bad-request (yourself), not-found (a session in a workspace you hold no access to answers exactly as an unknown id), "
            "forbidden (you hold less than full access to the session's workspace), hop-limit (a chain of 8 messages), "
            "rate-limited (20 messages per 10 minutes), "
            "conflict (mode if_idle and the session is busy, or an ended session that cannot reopen)."
        ),
        _MessageSessionArgs,
        _message_session,
        examples=[
            ToolExample(
                args={"session_id": "ses-2", "text": "The API spec is in docs/api.md; build the client against it."},
                returns=(
                    '{message_id, session_id, workspace_id, delivery: "woken", hops: 1, target_state, target_parked_on, restarts_graph, note}'
                ),
            ),
            ToolExample(args={"session_id": "ses-3", "text": "Pick up the next ticket when you are free.", "mode": "if_idle"}),
        ],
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
            # 01a0645c: recursive=True used to walk the ENTIRE subtree
            # before this call got a chance to slice it - same cost risk
            # the files route (01a0644b, above in this same PR) already
            # fixed, but a naive copy of that fix would silently mislead
            # here: this tool's "total" field is agent-facing, persisted
            # into the session transcript, and read back on resume/
            # replanning - a `"total": 200` that's actually a capped
            # partial count (because the walk stopped early) could lead
            # the model to reason "small tree, safe to read everything"
            # about a workspace that's actually huge. Ruling: cap the
            # walk (bounded cost, same max_entries mechanism) AND be
            # honest about it - request one MORE entry than the cap so a
            # truncated walk is detected precisely (not guessed from
            # `len(entries) == cap`, which would also misfire when the
            # tree's true size happens to equal the cap exactly), then
            # only add the truncated/note fields when it actually fires
            # - every workspace under the cap gets byte-identical output
            # to before this fix.
            walk_cap = (
                min(args.offset + args.limit, _MAX_RECURSIVE_WALK_ENTRIES)
                if args.recursive else None
            )
            entries = await ws.list_files(
                args.path, recursive=args.recursive,
                max_entries=(walk_cap + 1) if walk_cap is not None else None,
                # A non-admin's walk never enters the reserved trees (W55c): they would fill the capped walk.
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
        (
            "List files in a workspace at ``path`` (default: root) "
            "with pagination. ``recursive=true`` walks the whole tree. "
            "Each item is a FileEntry (path, kind, size_bytes, "
            "modified_at). On a very large tree, the walk itself is "
            "capped for cost - the response then carries "
            "``truncated: true`` and a ``note``, and ``total`` is a "
            "lower bound, not necessarily the tree's true size."
        ),
        (
            "Use when browsing a workspace's filesystem; not for one "
            "entry's metadata (use ``get_workspace_file_info``) or its "
            "bytes (use ``read_workspace_file``). " + ACCESS_NOTE
        ),
        _ListFilesArgs,
        _list_files,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1"},
                returns="page of FileEntry objects at the root",
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "path": "src", "recursive": True},
            ),
        ],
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
        "Fetch the FileEntry for a single path (file / dir / symlink).",
        (
            "Use when you need one path's metadata (kind, size, mtime); "
            "not for listing a directory (use ``list_workspace_files``) "
            "or reading bytes (use ``read_workspace_file``). "
            "``type=not-found`` when missing; ``type=bad-request`` on "
            "path-escape attempts. " + ACCESS_NOTE
        ),
        _WorkspacePathArgs,
        _file_info,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1", "path": "src/main.py"},
                returns="the FileEntry",
            ),
        ],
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
        (
            "Read a workspace file. ``encoding=text`` returns UTF-8 "
            "decoded content; ``encoding=base64`` returns the raw "
            "bytes as base64 (use this for binaries). Returns "
            "``{path, encoding, content, size_bytes}``."
        ),
        (
            "Use when you need a file's bytes; not for its metadata "
            "(use ``get_workspace_file_info``) or to write it (use "
            "``write_workspace_file``). " + ACCESS_NOTE
        ),
        _ReadFileArgs,
        _read_file,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1", "path": "README.md"},
                returns="{path, encoding, content, size_bytes}",
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "path": "logo.png", "encoding": "base64"},
                note="use base64 for binary files",
            ),
        ],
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
        "Delete a file or empty directory in a workspace.",
        (
            "Use when removing one path from a workspace; not for "
            "destroying the whole workspace (use ``delete_workspace``). "
            "Refuses to delete the workspace root or paths inside "
            "``.state`` / ``.tmp`` with ``type=bad-request``. " + ACCESS_NOTE
        ),
        _WorkspacePathArgs,
        _delete_file,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1", "path": "tmp/scratch.txt"},
                returns="{deleted: true, path: ...}",
            ),
        ],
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
        (
            "Replace (or create) a workspace file. ``encoding=text`` "
            "UTF-8 encodes the content; ``encoding=base64`` decodes the "
            "content first. Creates parent directories as needed."
        ),
        (
            "Use when creating or overwriting file content; not for "
            "reading it (use ``read_workspace_file``). Refuses to "
            "overwrite a directory or write inside reserved ``.state`` "
            "/ ``.tmp`` trees. " + ACCESS_NOTE
        ),
        _WriteFileArgs,
        _write_file,
        examples=[
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "path": "notes.txt",
                    "content": "hello world",
                },
                returns="{path, size_bytes}",
            ),
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "path": "logo.png",
                    "content": "iVBORw0KGgo=",
                    "encoding": "base64",
                },
                note="base64 content is decoded to raw bytes",
            ),
        ],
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
        (
            "Fetch up to ``limit`` recent commits from the workspace's "
            "``.state`` git repo, newest first. Each commit carries the "
            "parsed ``X-Primer-*`` trailers (workspace, session, agent, "
            "op, tool, call) for structured rendering."
        ),
        (
            "Use when you need the workspace's state-repo history; not "
            "for a session's lifecycle state (use "
            "``get_workspace_session``). " + ACCESS_NOTE
        ),
        _LogArgs,
        _get_log,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1"},
                returns="{commits: [CommitInfo, ...]}",
            ),
            ToolExample(args={"workspace_id": "ws-1", "limit": 10}),
        ],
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
        # A LIKE pattern over the cap (G6-4) is refused before anything is read.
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
                # (G6-4): a clear error result; the cursor is not advanced.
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
        (
            "Drain tap events (user input, assistant tokens, tool calls / "
            "results, lifecycle) for every in-scope session in a "
            "workspace since the last cursor, then advance it. Returns "
            "``{events: [TapEvent...], next_cursor}``. Resume the next "
            "drain by passing ``next_cursor`` back as ``cursor`` — the "
            "per-event ``cursor`` field is a placeholder, NOT the resume "
            "token. ``wait_seconds`` enables a bounded long-poll when the "
            "drain would otherwise be empty. A workspace-wide drain that "
            "``limit`` does not cut stamps a watermark into ``next_cursor``; "
            "a later drain skips ENDED sessions that ended at or before it, "
            "because the drain that set the watermark read their logs to the "
            "end. Scoped drains (a ``sessions`` filter) never set or rely on "
            "it."
        ),
        (
            "Use when polling a workspace's activity from outside an agent "
            "loop (the request/response analogue of the SSE tap stream). "
            "Page with ``next_cursor``; an empty ``events`` with the same "
            "``next_cursor`` means nothing new. Not for one session's "
            "lifecycle state (use ``get_workspace_session``). " + ACCESS_NOTE
        ),
        _WorkspaceTapArgs,
        _workspace_tap,
        examples=[
            ToolExample(
                args={"workspace_id": "ws-1"},
                returns="{events: [...], next_cursor: \"<token>\"}",
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "cursor": "<prev next_cursor>"},
                note="resume from a prior drain — only newer events return",
            ),
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "selector": {
                        "events": {
                            "left": {"kind": "field", "name": "class"},
                            "op": "=",
                            "right": {"kind": "value", "value": "tool_call"},
                        }
                    },
                    "limit": 50,
                    "wait_seconds": 5,
                },
                note="filter to tool_call events; long-poll up to 5s",
            ),
        ],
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
