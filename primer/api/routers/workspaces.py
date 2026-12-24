"""Workspace REST surface - providers, templates, workspaces + sub-resources.

Three entity routers and three sub-resources on Workspace:

* ``WorkspaceProvider`` - list / get / create / update / delete. Reserved
  bootstrap-managed providers (see
  :data:`~primer.api.registries.provider_registry.RESERVED_WORKSPACE_PROVIDER_IDS`)
  are read-only: PUT and DELETE against a reserved id return 403.
* ``WorkspaceTemplate`` - full CRUD (list / get / create / update /
  delete).
* ``Workspace`` - list / get / create / delete (no update). Body of
  ``POST`` is :class:`WorkspaceCreateBody` (template id + optional
  overrides).

Sub-resources on ``/v1/workspaces/{id}``:

* Sessions - list, get, pause, resume, steer.
* Files - list (paginated ls), info, read, download, delete, write.
* Log - git log over the ``.state`` repo.
* Yields - aggregated pending yields across all sessions (Studio A3).
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

import base64
import email.utils
import hashlib
import itertools
import json
import logging
import posixpath
import re
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic import ValidationError as PydanticValidationError
from pydantic_core import to_jsonable_python

from primer.model.storage import MAX_OFFSET
from primer.access.person import person_from_request
from primer.access.policy import level_of, require
from primer.access.workspaces import require_session, require_workspace, scope_to_readable_workspaces
from primer.api.routers.access import make_access_router
from primer.channel.checks import channel_for_binding
from primer.api.deps import (
    check_secret_references_on_write,
    get_claim_engine,
    get_collection_storage,
    get_event_bus,
    get_optional_artifact_storage_registry,
    get_provider_registry,
    get_scheduler,
    get_session_storage,
    get_storage_provider,
    get_workspace_provider_storage,
    get_workspace_registry,
    get_workspace_storage,
    get_workspace_template_storage,
    require_user,
    stamp_secret_referrer_on_write,
)
from primer.api.route_tools import CrudToolDeclaration
import primer.observability.metrics as _metrics
from primer.api.errors import PROBLEM_JSON_MEDIA_TYPE, common_responses
from primer.model.problem_details import ProblemDetails
from primer.api.pagination import FindRequest, parse_order_by, parse_page
from primer.api.registries import WorkspaceRegistry
from primer.api.registries.provider_registry import RESERVED_WORKSPACE_PROVIDER_IDS
from primer.api.routers._crud import make_crud_router
from primer.api.routers.access import make_access_router
from primer.common.preview_allowlist import (
    _HIDDEN,
    _BIG_DOCUMENT_CHARS,
    _REDACT_BUDGET,
    _REDACT_MEMBER_COST,
    _REDACT_MAX_ITEMS,
    _REDACT_MAX_DEPTH,
    _NAME_SCAN_CHARS,
    _PAIR_NAME_KEYS,
    _PAIR_VALUE_KEYS,
    _parse_container,
    _preview_stamp,
    _allow_only,
    _value_rule,
    scrub_args_for_display,
    value_at,
)
from primer.model.access import AccessLevel
from primer.model.common import preserve_masked_secrets, refuse_served_masks
from primer.api.routers._references import ReferenceCheck
from primer.bootstrap.defaults import RESERVED_WORKSPACE_TEMPLATES
from primer.bootstrap.prime import resolve_default_workspace_id
from primer.model.except_ import (
    AccessDeniedError,
    ConfigError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    ValidationError as SemanticValidationError,
)
from primer.model.external_tool import (
    ExternalToolDef,
    ExternalToolResultIn,
    validate_external_tool_defs,
)
from primer.model.access import Access, AccessLevel
from primer.model.storage import (
    CursorPageResponse,
    OffsetPage,
    OffsetPageResponse,
    OrderBy,
    PageRequest,
)
from primer.model.runner import CLOSE_KEY_REMOVED, RunnerMachine
from primer.model.workspace import (
    WORKSPACE_ID_PATTERN,
    WorkspaceEventsConfig,
    FileEntry,
    LocalTemplateConfig,
    Workspace as WorkspaceRow,
    WorkspaceChannelLink,
    WorkspaceDiagnosticResult,
    WorkspaceProvider,
    WorkspaceProviderChoices,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
    env_uses_secret,
)
from primer.workspace.local.confine import ExecIsolation, current_policy
from primer.workspace.search import workspace_search_predicate
from primer.workspace.provider_choices import list_provider_choices, machines_by_provider
from primer.workspace.state_helpers import has_unsafe_commit_chars
from primer.workspace.reserved import reserved_tree, reserved_tree_for, reserved_tree_for_resolved, reserved_trees
from primer.workspace.row_writes import WORKSPACE_PHASES, write_workspace_fields
from primer.workspace.diagnostic import (
    DIAGNOSTIC_COMMANDS,
    DiagnosticCommandError,
    parse_diagnostic_command,
)
from primer.model.user import User
from primer.model.workspace_refusal import ReservedWorkspaceError, WorkspaceNotImplementedError
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.workspace.template_privilege import (
    admin_only_override_fields,
    admin_only_settings_held,
    admin_only_template_changes,
    held_refusal_message,
    refusal_message,
)
from primer.workspace.template_secrets import restore_template_secrets
from primer.bus.watch_notify import wake_watchers_best_effort
from primer.session.mutation_lock import KeyedLock, session_lifecycle_lock
from primer.model.yield_ import gate_id_of, with_wake_park
from primer.session.pending_gates import undecided_pending_gates
from primer.session.slot_view import overlay_row_on_slot_info, overlay_rows_on_infos
from primer.storage import raw_generation
from primer.storage.secret_fields import refuse_secret_fields


logger = logging.getLogger(__name__)


# ===========================================================================
# Request / response bodies
# ===========================================================================


class WorkspaceCreateBody(BaseModel):
    """Body of ``POST /v1/workspaces``."""

    id: str | None = Field(
        default=None,
        pattern=WORKSPACE_ID_PATTERN,
        description=(
            "Optional caller-supplied workspace id. If omitted, the "
            "backend allocates one. Must be one DNS-1123 label "
            "(WORKSPACE_ID_PATTERN: lowercase letters, digits and '-', "
            "starting and ending with a letter or digit, at most 63 "
            "characters): it names the directory the local backend "
            "materialises the workspace in, so a slash, dot or control "
            "character would move it outside (or onto) the root."
        ),
    )
    name: str | None = Field(
        default=None,
        description=(
            "Optional human-readable label shown in the console in place "
            "of the id. Does not affect the workspace id or any handle."
        ),
    )
    template_id: str = Field(
        ...,
        min_length=1,
        description="Id of the WorkspaceTemplate to materialise.",
    )
    overrides: WorkspaceTemplateOverrides | None = Field(
        default=None,
        description=(
            "Optional per-instantiation overrides (environment variables, extra files, and additional init commands). "
            "Environment overrides cannot set PRIMER_RUNTIME_TOKEN, RUNTIME_TOKEN, or WORKSPACE_ROOT; set the template's "
            "backend.workdir to control the runtime root."
        ),
    )
    purpose: str | None = Field(
        default=None,
        max_length=500,
        description="What the workspace is for, in one or two sentences, so a later task can recognise it.",
    )
    retention: Literal["kept", "throwaway"] = Field(
        default="throwaway",
        description=(
            "'kept': a reusable component Primer curates and reuses across tasks. 'throwaway': one-off work "
            "(the default). A label for search and judgement only: no cleanup acts on it."
        ),
    )
    reply_binding: WorkspaceChannelLink | None = Field(
        default=None,
        description=(
            "Optional reply binding to set at create time. "
            "When set, the workspace row is created with this "
            "reply_binding already populated."
        ),
    )


class FileWriteBody(BaseModel):
    """Body of ``PUT /v1/workspaces/{id}/files``."""

    content: str = Field(
        ...,
        description=(
            "File content. Decoded according to ``encoding``. Empty "
            "string is permitted - it produces an empty file."
        ),
    )
    encoding: Literal["text", "base64"] = Field(
        default="text",
        description=(
            "How to interpret ``content``. ``text`` is UTF-8 encoded "
            "as-is; ``base64`` is decoded to raw bytes."
        ),
    )


class FileReadResponse(BaseModel):
    """Body returned by ``GET /v1/workspaces/{id}/files/read``."""

    path: str
    encoding: Literal["text", "base64"]
    content: str
    size_bytes: int
    mtime: float | None = None
    mtime_iso: str | None = None
    etag: str | None = None


class DiagnosticExecBody(BaseModel):
    """Body of ``POST /v1/workspaces/{id}/diagnostic``."""

    command: str = Field(
        ...,
        min_length=1,
        description=(
            "Shell command to run. Must start with one of the "
            "whitelisted command names (``echo``, ``pwd``, ``whoami``, "
            "``uname``, ``ls``) - anything else is rejected with 400. "
            "This is a read-only diagnostic surface, not arbitrary RCE."
        ),
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0.0,
        le=30.0,
        description=(
            "Per-call timeout ceiling. Defaults to 5.0 if omitted. "
            "Hard-capped at 30s - the route is for liveness smokes, "
            "not long-running jobs."
        ),
    )


_DIAGNOSTIC_COMMAND_WHITELIST: frozenset[str] = DIAGNOSTIC_COMMANDS


def _reject_path_escape(value: str) -> str:
    """Reject an absolute path or any ``..`` segment.

    Same check as :meth:`WorkspaceTemplate._validate_workspace_relative_path`
    (``primer/model/workspace.py``) -- kept as a standalone function here
    rather than importing that bound classmethod, since it validates an
    unrelated model. This is the WIRE-LAYER half of the traversal defence:
    it turns an escape attempt into a clean 422 before the request reaches
    ``media_from_workspace_files``, which independently re-derives the same
    guarantee at the filesystem layer via ``Workspace._resolve_path``
    (``candidate.relative_to(root)``) -- belt and suspenders, not a
    substitute for each other.
    """
    from pathlib import PurePosixPath, PureWindowsPath

    if PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute():
        raise ValueError(
            f"attachment path {value!r} must be relative to the workspace "
            f"root, not absolute"
        )
    parts = value.replace("\\", "/").split("/")
    if any(p == ".." for p in parts):
        raise ValueError(
            f"attachment path {value!r} must not contain '..' segments "
            f"(would escape the workspace root)"
        )
    return value


class AttachmentIn(BaseModel):
    """One workspace file to fold into a steer as vision/document input.

    The file must already exist in the workspace -- upload it first via
    the existing ``PUT /v1/workspaces/{id}/files`` (unchanged). Resolved
    server-side through :func:`primer.channel.media.media_from_workspace_files`,
    the same artifact-backed-Part pipeline ``ask_user``/``inform_user``
    already use for outbound files.
    """

    path: str = Field(
        ...,
        min_length=1,
        description="Workspace-relative path to an already-uploaded file.",
    )

    @model_validator(mode="after")
    def _safe_path(self) -> "AttachmentIn":
        _reject_path_escape(self.path)
        return self


class SteerBody(BaseModel):
    """Body of ``POST /v1/workspaces/{id}/sessions/{sid}/steer``.

    One endpoint, all invocation behaviours: ``instruction`` invokes /
    steers / resumes; ``tool_results`` resolves pending external tool
    calls; both together mean results first, cancel any remaining
    pending calls, then the instruction steers the resumed turn.
    ``external_tools`` registers invoker-supplied tool defs for the
    turn this message triggers (gated by the agent's
    ``allow_external_tools``). ``attachments`` folds already-uploaded
    workspace files into the turn as true vision/document input,
    alongside the existing plain-text ``"Attached file: {path}"``
    convention the composer also supports.
    """

    response_format: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Structured-output JSON Schema for THIS turn only. Beats the "
            "session's persistent response_format, which beats the "
            "agent default. Consumed once: a retry of the same turn "
            "falls back rather than silently re-applying it."
        ),
    )
    instruction: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "User-role text appended as a fresh ``user_instruction`` "
            "message in the session's transcript."
        ),
    )
    external_tools: list[ExternalToolDef] | None = Field(
        default=None,
        description=(
            "Invoker-supplied tool defs for the turn this message "
            "triggers; replaces the session's active set. Omit to leave "
            "the set unchanged on a pure-results body; [] clears it."
        ),
    )
    tool_results: list[ExternalToolResultIn] | None = Field(
        default=None,
        description=(
            "Results for pending external tool calls. Unknown or "
            "already-resolved ids reject the whole request (409) before "
            "any state changes."
        ),
    )
    attachments: list[AttachmentIn] | None = Field(
        default=None,
        description=(
            "Workspace files to fold into this turn's user message as "
            "true vision/document input. Requires 'instruction' -- an "
            "attachment needs a user turn to ride in on. A missing/"
            "oversized/disallowed-type file is dropped with a log rather "
            "than failing the whole steer (matches the ask_user/"
            "inform_user files= convention)."
        ),
    )

    @model_validator(mode="after")
    def _at_least_one(self) -> "SteerBody":
        if not self.instruction and not self.tool_results:
            raise ValueError(
                "steer body needs 'instruction' and/or 'tool_results'"
            )
        if self.tool_results is not None and len(self.tool_results) == 0:
            raise ValueError("'tool_results' must be non-empty when present")
        if self.attachments and not self.instruction:
            raise ValueError(
                "'attachments' requires 'instruction' -- an attachment "
                "needs a user turn to ride in on"
            )
        if self.external_tools:
            validate_external_tool_defs(self.external_tools)
        return self


def _trusted_rest_responder_input(
    body: SteerBody,
    by: "PrincipalRef | None",
):
    """Return server-owned responder authority for the one eligible REST shape."""
    from primer.model.principal import person_ref
    from primer.session.responder_wake_intent import TrustedResponderInput

    person = person_ref(by)
    if (
        person is None
        or body.instruction is None
        or body.tool_results
        or body.external_tools is not None
        or body.attachments
    ):
        return None
    return TrustedResponderInput(
        person=person,
        domain="user_input",
        occurrence=uuid.uuid4().hex,
        accepted_at=datetime.now(timezone.utc),
    )


async def _binding_allows_external(row, storage_provider) -> bool:
    """Does this session's agent allow invoker-supplied tools?

    Prefers the binding's frozen ``agent_snapshot`` when one was taken
    (immutability against later Agent edits, matching every other
    snapshot-covered field); otherwise reads the live Agent row, the
    same live-definition semantics all non-snapshot sessions get. Graph
    bindings answer False here; the graph surface gates per node at
    injection time.
    """
    binding = getattr(row, "binding", None)
    if getattr(binding, "kind", None) != "agent":
        return False
    snap = getattr(binding, "agent_snapshot", None)
    if snap is not None:
        return bool(getattr(snap, "allow_external_tools", False))
    from primer.model.agent import Agent

    agent = await storage_provider.get_storage(Agent).get(binding.agent_id)
    return bool(agent is not None and agent.allow_external_tools)


class SessionRenameBody(BaseModel):
    """Body of ``PATCH /v1/workspaces/{id}/sessions/{sid}``."""

    name: str | None = Field(
        default=None,
        description=(
            "New friendly name for the session. Pass null or an empty / "
            "whitespace-only string to clear it and fall back to the id in "
            "the console. Leading and trailing whitespace is stripped, as "
            "before. A name holding a control character INSIDE it (a "
            "newline, a tab, NUL, DEL, a Unicode line separator) is refused "
            "with 422: the name is written into the subject of the "
            "session's rename commit, which the history parsers split on "
            "those characters."
        ),
    )

    @field_validator("name")
    @classmethod
    def _name_has_no_control_characters(cls, value: str | None) -> str | None:
        # The ends are judged after the strip the handler applies (``set_name`` strips), so a pasted trailing newline or a whitespace-only name keeps the
        # behaviour it had; only a control character INSIDE the name is refused.
        if value is not None and has_unsafe_commit_chars(value.strip()):
            raise ValueError("name must not contain control characters")
        return value


# ===========================================================================
# Provider router (CRUD minus update)
# ===========================================================================


async def _invalidate_workspace_backend(
    entity_id: str, request: Request
) -> None:
    registry: WorkspaceRegistry = request.app.state.workspace_registry
    await registry.invalidate(entity_id)
    # A remote provider's machine row (key, token, live connection) is separate from the provider row, so the
    # provider form can never wipe it -- and deleting the provider must remove it too, with the connection dropped
    # (4410), or the machine stays joined to a provider that no longer exists (spec 5.1).
    # This hook runs AFTER the provider row is gone, so remoteness is read from the machine row's existence: only a
    # remote provider ever has one.
    machine_storage = get_storage_provider(request).get_storage(RunnerMachine)
    if await machine_storage.get(entity_id) is None:
        return
    await machine_storage.delete(entity_id)
    hub = getattr(request.app.state, "machine_hub", None)
    if hub is not None:
        await hub.drop(entity_id, CLOSE_KEY_REMOVED)


async def _reject_reserved_workspace_provider_create(
    entity, request: Request
) -> None:
    """Reject POST /v1/workspace_providers with a reserved id (409)."""
    if entity.id in RESERVED_WORKSPACE_PROVIDER_IDS:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "reserved_id",
                "kind": "workspace_provider",
                "reserved": sorted(RESERVED_WORKSPACE_PROVIDER_IDS),
                "message": (
                    f"id {entity.id!r} is reserved and cannot be "
                    "created via the API"
                ),
            },
        )
    # A credential field (a Kubernetes service-account token, a container mTLS client key) may only
    # name a secret the writer can use (spec 5.2), on the same door the curated create tool hits,
    # and the referrer stamp (spec 5.4) records the writer when a reference enters the row.
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, None, request)


async def _reject_reserved_workspace_provider_delete(
    entity_id: str, request: Request
) -> None:
    """Reject DELETE /v1/workspace_providers/<reserved-id> (403)."""
    if entity_id in RESERVED_WORKSPACE_PROVIDER_IDS:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "reserved_id_protected",
                "kind": "workspace_provider",
                "message": (
                    f"id {entity_id!r} is a reserved workspace provider "
                    "and cannot be deleted"
                ),
            },
        )


async def _reject_reserved_workspace_provider_update(
    entity, existing, request: Request
) -> None:
    """Reject PUT /v1/workspace_providers/<reserved-id> (403); otherwise
    preserve any secret field (e.g. a Postgres-backed config's password)
    the PUT never actually touched.

    Reserved providers (see ``RESERVED_WORKSPACE_PROVIDER_IDS``) are
    auto-recreated from config on boot; mutating them via the API would
    desync the runtime state from the bootstrap defaults.
    """
    if existing is not None and existing.id in RESERVED_WORKSPACE_PROVIDER_IDS:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "reserved_id_protected",
                "kind": "workspace_provider",
                "message": (
                    f"id {existing.id!r} is a reserved workspace provider "
                    "and cannot be updated"
                ),
            },
        )
    # 01a05198: see primer.model.common.preserve_masked_secrets.
    preserve_masked_secrets(entity, existing)
    # On the restored value (spec 5.2): a credential field may only name a secret the writer can
    # use, and the check judges the value that will actually be stored, a carried-back mask included;
    # the referrer stamp (spec 5.4) diffs that restored value against the stored row.
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, existing, request)


# ReferenceCheck.child_storage takes the raw Request (the FastAPI deps
# above are Depends-shaped and receive a StorageProvider instead).
def _ref_template_storage(request: Request):
    return get_storage_provider(request).get_storage(WorkspaceTemplate)


def _ref_workspace_storage(request: Request):
    return get_storage_provider(request).get_storage(WorkspaceRow)


provider_router = make_crud_router(
    model_cls=WorkspaceProvider,
    grantable=True,
    storage_dep=get_workspace_provider_storage,
    plural="workspace_providers",
    tool_declaration=CrudToolDeclaration(
        resource_id="workspace_providers",
        generated_operations=frozenset({"update", "find"}),
        curated_tool_ids={
            "create": ("workspaces__create_workspace_provider",),
            "get": ("workspaces__get_workspace_provider",),
            "list": ("workspaces__list_workspace_providers",),
            "delete": ("workspaces__delete_workspace_provider",),
        },
    ),
    tag="workspace-providers",
    on_delete=_invalidate_workspace_backend,
    on_pre_create=_reject_reserved_workspace_provider_create,
    on_pre_update=_reject_reserved_workspace_provider_update,
    on_pre_delete_id=_reject_reserved_workspace_provider_delete,
    # Found by the 2026-08-24 BDD pass: deleting a provider that a
    # template (or a materialized workspace) still referenced answered
    # 204 and left every dependent workspace unable to even create a
    # session (the resolve 404s). Referenced entities refuse deletion.
    references=[
        ReferenceCheck(
            child_kind="workspace_template",
            child_storage=_ref_template_storage,
            child_field="provider_id",
        ),
        ReferenceCheck(
            child_kind="workspace",
            child_storage=_ref_workspace_storage,
            child_field="provider_id",
        ),
    ],
)


# The provider list a non-admin may see (platform revamp 2026-10, plan 08 task 7). ``provider_router`` is admin-only because a provider row
# carries its connection, but a template names its provider and the template form lists them, so every signed-in user gets the id, kind and
# label of each provider and nothing else. This router is included BEFORE ``provider_router`` (``_app_routes.py``): its literal
# ``/workspace_providers/_choices`` would otherwise be read by ``GET /workspace_providers/{id}`` as a provider id.
provider_choices_router = APIRouter(tags=["workspace-providers"])


@provider_choices_router.get(
    "/workspace_providers/_choices",
    response_model=WorkspaceProviderChoices,
    summary="List workspace providers by id, kind and label (any signed-in user)",
    responses=common_responses(500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__list_workspace_provider_choices",))
async def list_workspace_provider_choices(
    request: Request,
    storage=Depends(get_workspace_provider_storage),
    storage_provider=Depends(get_storage_provider),
) -> WorkspaceProviderChoices:
    """The workspace providers the caller may use (a use grant, or public; an admin all of them) as ``{id, kind, label, default_image}``, sorted by id.

    ``kind`` is ``local``, ``container``, ``kubernetes`` or ``remote``. ``label`` is what a person calls it (``Local``, ``Docker``, ``Podman``,
    ``containerd``, ``Kubernetes`` or ``Remote machine``). ``default_image`` is the image a container provider runs when a template names none, and ``null``
    for the other kinds. A remote provider's choice also carries the machine's ``online`` state and ``machine_kinds`` (read from its
    ``RunnerMachine`` row), so a non-admin can tell whether the machine they were granted is up before picking it. The provider's
    configuration is never part of the answer.
    """
    return await list_provider_choices(
        storage, person_from_request(request),
        machine_storage=storage_provider.get_storage(RunnerMachine),
    )


# ===========================================================================
# Template router (full CRUD)
# ===========================================================================

# Reserved template ids - bootstrapped by BootstrapRunner on first boot
# and protected against API mutation/deletion to keep runtime state in
# sync with the bootstrap defaults.
RESERVED_WORKSPACE_TEMPLATE_IDS: frozenset[str] = frozenset(
    RESERVED_WORKSPACE_TEMPLATES.keys()
)


async def _reject_reserved_workspace_template_create(
    entity, request: Request
) -> None:
    """Reject POST /v1/workspace_templates with a reserved id (409)."""
    if entity.id in RESERVED_WORKSPACE_TEMPLATE_IDS:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "reserved_id",
                "kind": "workspace_template",
                "reserved": sorted(RESERVED_WORKSPACE_TEMPLATE_IDS),
                "message": (
                    f"id {entity.id!r} is reserved and cannot be "
                    "created via the API"
                ),
            },
        )


async def _reject_reserved_workspace_template_delete(
    entity_id: str, request: Request
) -> None:
    """Reject DELETE /v1/workspace_templates/<reserved-id> (403)."""
    if entity_id in RESERVED_WORKSPACE_TEMPLATE_IDS:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "reserved_id_protected",
                "kind": "workspace_template",
                "message": (
                    f"id {entity_id!r} is a reserved workspace template "
                    "and cannot be deleted"
                ),
            },
        )


async def _reject_reserved_workspace_template_update(
    entity, existing, request: Request
) -> None:
    """Reject PUT /v1/workspace_templates/<reserved-id> (403).

    Reserved templates (see ``RESERVED_WORKSPACE_TEMPLATE_IDS``) are
    auto-recreated from config on boot; mutating them via the API would
    desync the runtime state from the bootstrap defaults.
    """
    if existing is not None and existing.id in RESERVED_WORKSPACE_TEMPLATE_IDS:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "reserved_id_protected",
                "kind": "workspace_template",
                "message": (
                    f"id {existing.id!r} is a reserved workspace template "
                    "and cannot be updated"
                ),
            },
        )


def _caller_is_admin(request: Request) -> bool:
    """True when the request runs as an admin (auth disabled runs as the synthetic admin; see AuthMiddleware)."""
    user = getattr(request.state, "user", None)
    return isinstance(user, User) and user.role == "admin"


def _refuse_non_admin(request: Request, fields: list[str]) -> None:
    """403 ``forbidden_role`` naming ``fields`` when a non-admin tries to write them (security review 2026-10-08)."""
    if fields and not _caller_is_admin(request):
        raise HTTPException(
            status_code=403,
            detail={"error": "forbidden_role", "fields": fields, "message": refusal_message(fields)},
        )


def _check_template_privilege(entity: WorkspaceTemplate, existing: WorkspaceTemplate | None, request: Request) -> None:
    """Admin-only fields first (403), then the Kubernetes overlay allowlist, which binds admins too (422).

    A stored template that HOLDS an admin-only value is not user-editable at all (lead review of #473): keeping the
    admin's mount or secret while swapping the image, entrypoint, user or init_commands runs the user's code with it.
    """
    held = admin_only_settings_held(existing)
    if held and not _caller_is_admin(request):
        raise HTTPException(
            status_code=403,
            detail={"error": "forbidden_role", "fields": held, "message": held_refusal_message(held)},
        )
    _refuse_non_admin(request, admin_only_template_changes(entity, existing))
    from primer.workspace.k8s.backend import _validate_template_overrides
    try:
        _validate_template_overrides(entity)
    except ConfigError as exc:
        raise SemanticValidationError(str(exc)) from exc


async def _workspace_template_pre_delete(existing, request: Request) -> None:
    """Deleting a template that holds admin-only settings is admin-only too (lead re-review of #473)."""
    held = admin_only_settings_held(existing)
    if held and not _caller_is_admin(request):
        raise HTTPException(
            status_code=403,
            detail={"error": "forbidden_role", "fields": held, "message": held_refusal_message(held, "delete")},
        )


async def _check_template_provider_use(entity, existing, request: Request) -> None:
    """The saver may name only a workspace provider they may use; an unchanged provider is not re-checked (access-control P4 Task 5)."""
    from primer.workspace.provider_use import provider_unusable, provider_unusable_message

    if existing is not None and existing.provider_id == entity.provider_id:
        return
    if await provider_unusable(get_storage_provider(request), person_from_request(request), entity.provider_id):
        raise HTTPException(
            status_code=422,
            detail={"error": "workspace_provider_not_found", "field": "provider_id", "message": provider_unusable_message(entity.provider_id)},
        )


async def _refuse_unreadable_document_mounts(entity, request: Request) -> None:
    """The saver must read the collection of every ``document`` file source of a template (access-control P3 SEC, finding 4); refused like a missing document."""
    from primer.workspace.resolvers import refuse_unreadable_document_mounts

    await refuse_unreadable_document_mounts(get_storage_provider(request), person_from_request(request), entity.files)


async def _workspace_template_pre_create(entity, request: Request) -> None:
    await _reject_reserved_workspace_template_create(entity, request)
    _check_template_privilege(entity, None, request)
    await _check_template_provider_use(entity, None, request)
    await _refuse_unreadable_document_mounts(entity, request)


async def _workspace_template_pre_update(entity, existing, request: Request) -> None:
    await _reject_reserved_workspace_template_update(entity, existing, request)
    _check_template_privilege(entity, existing, request)
    await _check_template_provider_use(entity, existing, request)
    await _refuse_unreadable_document_mounts(entity, request)
    # 01a11d32: the password of a url file source and the env values are served masked, and PUT is a full replace, so a client that sends the served body back keeps the stored ones: an
    # admin's password for the same scheme, host, port and user, a user's only for the whole unchanged URL (any other change that carries the mask is a 422 and nothing is stored). After the
    # 403s: a caller who may not write the template never learns what a mask could be restored to.
    restore_template_secrets(entity, existing, admin=_caller_is_admin(request))


async def _workspace_template_on_pre_create(entity, request: Request) -> None:
    """The template's create door, then the spec 5.2 door on the same row: an env value may only
    name a secret the writer can use, and the referrer stamp (spec 5.4) records the writer when a
    reference enters the row."""
    await _workspace_template_pre_create(entity, request)
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, None, request)


async def _workspace_template_on_pre_update(entity, existing, request: Request) -> None:
    """The template's update door (restore last), then the spec 5.2 door on the restored value, and
    the referrer stamp (spec 5.4) diffing that restored value against the stored row."""
    await _workspace_template_pre_update(entity, existing, request)
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, existing, request)


# The access sub-resource (GET/PUT /workspace_templates/{id}/access) is
# mounted BEFORE the CRUD router (route-order rule in _crud.py).
workspace_template_access_router = make_access_router(
    model_cls=WorkspaceTemplate,
    plural="workspace_templates",
    storage_dep=get_workspace_template_storage,
    tag="workspace-templates",
    tool_resource_id="workspace_templates",
)


template_router = make_crud_router(
    model_cls=WorkspaceTemplate,
    storage_dep=get_workspace_template_storage,
    plural="workspace_templates",
    tool_declaration=CrudToolDeclaration(
        resource_id="workspace_templates",
        generated_operations=frozenset({"find"}),
        curated_tool_ids={
            "create": ("workspaces__create_workspace_template",),
            "get": ("workspaces__get_workspace_template",),
            "list": ("workspaces__list_workspace_templates",),
            "update": ("workspaces__update_workspace_template",),
            "delete": ("workspaces__delete_workspace_template",),
        },
    ),
    tag="workspace-templates",
    on_pre_create=_workspace_template_on_pre_create,
    on_pre_update=_workspace_template_on_pre_update,
    # 403: a non-admin writing admin-only fields, or updating or deleting a template that holds them.
    extra_create_responses=common_responses(403),
    extra_update_responses=common_responses(403),
    extra_delete_responses=common_responses(403),
    on_pre_delete_id=_reject_reserved_workspace_template_delete,
    on_pre_delete=_workspace_template_pre_delete,
    owned=True,
)


# ===========================================================================
# Workspace router (CRUD minus update; create + delete are bespoke)
# ===========================================================================

workspace_router = APIRouter(tags=["workspaces"])

# The sharing sub-resource (spec 6.2): mounted BEFORE the workspace routes,
# the same prefix and tier (the include in primer/api/_app_routes.py keeps
# the order; the router needs no gate of its own, the service decides).
workspace_access_router = make_access_router(
    model_cls=WorkspaceRow,
    plural="workspaces",
    storage_dep=get_workspace_storage,
    tag="workspace-access",
    tool_resource_id="workspace_access",
)

_PageResp = OffsetPageResponse[Any] | CursorPageResponse[Any]



class WorkspaceRowOut(WorkspaceRow):
    """Response-only shape: a Workspace plus whether it is the default workspace (prime).

    Never persisted: ``is_default`` is computed on every response from the system state (see
    :func:`~primer.bootstrap.prime.resolve_default_workspace_id`), so it is not a field of the stored row and cannot disagree with
    it. The console reads it to hide the delete actions, and ``DELETE`` refuses the default workspace whatever a client believes.
    """

    is_default: bool = Field(
        default=False,
        description=(
            "True for the default workspace (prime), which cannot be deleted. "
            "Response-only; never stored."
        ),
    )

    env_uses_secret: bool = Field(
        default=False,
        description=(
            "True when the workspace's own env (the template snapshot plus "
            "its overrides) names a secret with a ${secret:NAME} placeholder. "
            "Response-only; never stored. The env values themselves are "
            "served masked, so this is the one signal the console's share "
            "dialog uses for its boundary note: anyone who can run commands "
            "in this workspace can use the secrets in its environment."
        ),
    )

    exec_isolation: ExecIsolation | None = Field(
        default=None,
        description=(
            "The isolation level a command in this workspace achieves: "
            "'privileged' (the template runs unwrapped on the host), "
            "'sandbox-exec' or 'bwrap' (the platform sandbox), or "
            "'unavailable' (the host cannot sandbox; commands are refused "
            "with the named fix). None when the platform sandbox does not "
            "apply to this workspace (a container or k8s workspace, or a "
            "legacy row with no template snapshot). Response-only; never "
            "stored -- computed from the stored template and the "
            "boot-time policy on every response."
        ),
    )


class WorkspaceRowWithUsage(WorkspaceRowOut):
    """Response-only shape: a Workspace plus its live session count (and ``is_default``, from :class:`WorkspaceRowOut`).

    Never persisted -- session_count is computed fresh on every
    GET /v1/workspaces (bounded scan over Session storage, tallied by
    workspace_id in memory), not a stored field, so it carries no
    MIGRATIONS implication. Mirrors ModelProfileWithUsage's agent_count/
    graph_node_count pattern (model_profiles.py) -- same "always bounded
    scans, never N+1" trade-off.
    """

    session_count: int = Field(
        default=0,
        description=(
            "Number of WorkspaceSession rows whose workspace_id names "
            "this workspace -- every status, including ended/tombstoned "
            "sessions from workspaces that were later destroyed do NOT "
            "count here since their workspace_id no longer matches any "
            "row in this listing."
        ),
    )


async def _enrich_with_session_counts(
    resp: OffsetPageResponse | CursorPageResponse, request: Request,
) -> OffsetPageResponse | CursorPageResponse:
    """Attach a live session count, and the ``is_default`` flag, to one page of workspaces."""
    storage_provider = get_storage_provider(request)
    session_storage = storage_provider.get_storage(WorkspaceSession)

    # Only the page's workspaces, in ONE grouped count (P2 Task 2 scoped it by where_in; M1 drops the walk over every session row).
    counts = await session_storage.count_by("workspace_id", [item.id for item in resp.items])

    default_id = await resolve_default_workspace_id(storage_provider, person_from_request(request))
    # The remote rows' machine rows, read in ONE query for the page (never one per row): a remote
    # workspace's exec_isolation is the level its machine reported, not this host's.
    machines = await _machines_for_remote_rows(list(resp.items), storage_provider)
    # ``dict(item)``, not ``item.model_dump()``: the field values as the storage read them, so nothing is validated again. A dump
    # re-validates the stored template snapshot with no stored-row context, and a snapshot written before a newer rule (a pvc_size
    # that is not a quantity, a CPU of zero) would answer 500 for the whole list (the review of #869, F1).
    enriched = [
        WorkspaceRowWithUsage(
            **dict(item),
            session_count=counts.get(item.id, 0),
            is_default=item.id == default_id,
            env_uses_secret=env_uses_secret(item),
            # The list rows carry the field like the detail (WorkspaceRowWithUsage
            # inherits it): compute it with the same helper, or every list item
            # answers the inherited default (None) instead of the level its
            # commands achieve.
            exec_isolation=_workspace_exec_isolation(item, machines.get(item.provider_id)),
        )
        for item in resp.items
    ]
    return resp.model_copy(update={"items": enriched})


async def _require_workspace(
    request: Request, workspace_id: str, need: AccessLevel,
) -> WorkspaceRow:
    """The access gate of every workspace route (P2 Task 2), returning the row.

    A stranger to the workspace answers its missing-row text (spec 9), a
    person who holds a lower level than ``need`` answers the Phase 1
    ``AccessDeniedError`` (403); admins and the system principal clear
    every gate. The returned row is the one the gate read, so a route
    needs no second fetch to find the same row again.
    """
    return await require_workspace(
        get_storage_provider(request),
        person_from_request(request),
        workspace_id,
        need,
    )


async def _require_session(request: Request, session_id: str, need: AccessLevel) -> WorkspaceSession:
    """The access gate of every route that acts on a session (P2 Task 3).

    A session inherits the access of the workspace it lives in: a stranger
    answers the session's missing-row text (spec 9), a person who holds a
    lower level than ``need`` answers the Phase 1 ``AccessDeniedError``
    (403); admins and the system principal clear every gate. There is no
    own-session admission any more: a creator whose grant is revoked loses
    access. Returns the session row.
    """
    return await require_session(
        get_storage_provider(request),
        person_from_request(request),
        session_id,
        need,
    )


def _empty_page(page: PageRequest) -> _PageResp:
    """The page a person who reads no row at all gets from list/find.

    Built by hand because an ``IN ()`` predicate is not a SQL sentence.
    """
    if isinstance(page, OffsetPage):
        return OffsetPageResponse(offset=page.offset, length=0, total=0, items=[])
    return CursorPageResponse(next_cursor=None, items=[])


@workspace_router.get(
    "/workspaces",
    summary="List Workspaces",
    responses=common_responses(400, 422, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__list_workspaces",))
async def list_workspaces(
    request: Request,
    page: PageRequest = Depends(parse_page),
    order_by: list[OrderBy] | None = Depends(parse_order_by),
    retention: Literal["kept", "throwaway"] | None = Query(
        default=None, description="Only rows with this retention marker.",
    ),
    q: str | None = Query(
        default=None, max_length=500, description="Case-insensitive substring match over name and purpose.",
    ),
    storage=Depends(get_workspace_storage),
) -> _PageResp:
    refuse_secret_fields(WorkspaceRow, order_by=order_by)
    search = workspace_search_predicate(retention, q)
    # The readable set (P2 Task 2): admins get no filter (``None``); everyone else only the workspaces they read, in the query.
    nothing, scoped = await scope_to_readable_workspaces(
        get_storage_provider(request), person_from_request(request), search, field="id",
    )
    if nothing:
        resp: _PageResp = _empty_page(page)
    elif scoped is None:
        resp = await storage.list(page, order_by=order_by)
    else:
        resp = await storage.find(scoped, page, order_by=order_by)
    return await _enrich_with_session_counts(resp, request)


@workspace_router.post(
    "/workspaces/find",
    summary="Find Workspaces with predicate",
    responses=common_responses(400, 422, 500),
)
@route_tool(scoped_id="workspaces_api__find_workspaces")
async def find_workspaces(
    body: FindRequest,
    request: Request,
    storage=Depends(get_workspace_storage),
) -> _PageResp:
    refuse_secret_fields(WorkspaceRow, predicate=body.predicate, order_by=body.order_by)
    nothing, predicate = await scope_to_readable_workspaces(
        get_storage_provider(request), person_from_request(request), body.predicate, field="id",
    )
    if nothing:
        return _empty_page(body.page)
    return await storage.find(predicate, body.page, order_by=body.order_by)


#: The sandbox levels a machine's report may name (the machine runs the same
#: confine the local backend does: spec 2026-12-22-remote-workspace-provider-design,
#: 5.3). A report naming anything else is unknown, and the row answers ``None``.
_MACHINE_LEVELS = frozenset({"sandbox-exec", "bwrap", "unavailable"})


def _workspace_exec_isolation(
    row: WorkspaceRow, machine: RunnerMachine | None = None,
) -> ExecIsolation | None:
    """The sandbox level a command in this workspace achieves (spec 5.4).

    Read from the workspace's stored template snapshot: a privileged
    template runs unwrapped; any other local template reports the level
    the host achieves. ``None`` when the platform sandbox does not apply
    (a container or k8s workspace -- the container is the boundary -- or
    a legacy row with no snapshot), and when this process has no policy
    installed.

    ``machine`` is the workspace's ``RunnerMachine`` row when the workspace
    lives on a remote machine (a ``remote://`` runtime URL): the level its
    commands achieve is the level that MACHINE's runner reported
    (``report.sandbox``), never this host's. Unknown or absent (a machine
    that never reported, a report with no sandbox field, a row that is
    gone) answers ``None``.
    """
    template = row.template_snapshot
    if template is None or not isinstance(template.backend, LocalTemplateConfig):
        return None
    if template.backend.privileged:
        return ExecIsolation.PRIVILEGED
    if row.runtime_meta is not None and str(row.runtime_meta.url).startswith("remote://"):
        # A ``remote://`` URL is this process's remote backend's signature (the sole writer is
        # ``RemoteWorkspaceBackend._url``). The machine's report is the only answer for such a row: this
        # host's policy says nothing about a workspace that runs on someone else's machine.
        level = machine.report.sandbox if machine is not None and machine.report is not None else None
        # ``_MACHINE_LEVELS`` holds exactly the ``ExecIsolation`` words, so membership is the whole check.
        return ExecIsolation(level) if level in _MACHINE_LEVELS else None
    # Every other row is this host's: the snapshot gate above already answered ``None`` for a row with no
    # template snapshot or a non-local one, so a row that reaches here has a local snapshot and a
    # host-shaped runtime URL (or none, which a stored row cannot have: ``runtime_meta`` is required).
    try:
        return current_policy().level
    except RuntimeError:
        return None


async def _machines_for_remote_rows(
    rows: list[WorkspaceRow], storage_provider: Any,
) -> dict[str, RunnerMachine]:
    """The ``RunnerMachine`` rows of the remote rows' providers, in ONE query for all of them.

    A row is remote when its runtime URL carries the ``remote://`` scheme the
    remote backend is the sole writer of. ``{provider_id: row}``; a provider
    with no machine row (never joined, key removed) is simply absent, and
    :func:`_workspace_exec_isolation` answers ``None`` for it.
    """
    provider_ids = [
        row.provider_id for row in rows
        if row.runtime_meta is not None and str(row.runtime_meta.url).startswith("remote://")
    ]
    if not provider_ids:
        return {}
    return await machines_by_provider(storage_provider.get_storage(RunnerMachine), provider_ids)


@workspace_router.get(
    "/workspaces/{workspace_id}",
    response_model=WorkspaceRowOut,
    summary="Get Workspace by id",
    responses=common_responses(404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__get_workspace",))
async def get_workspace(
    request: Request,
    workspace_id: str = Path(..., description="Workspace id"),
    storage_provider=Depends(get_storage_provider),
) -> WorkspaceRowOut:
    row = await _require_workspace(request, workspace_id, AccessLevel.READ)
    default_id = await resolve_default_workspace_id(storage_provider, person_from_request(request))
    machines = await _machines_for_remote_rows([row], storage_provider)
    # The stored field values, not a dump: a dump would re-validate the stored snapshot (see _enrich_with_session_counts).
    return WorkspaceRowOut(
        **dict(row),
        is_default=row.id == default_id,
        env_uses_secret=env_uses_secret(row),
        exec_isolation=_workspace_exec_isolation(row, machines.get(row.provider_id)),
    )


@workspace_router.put(
    "/workspaces/{workspace_id}/events",
    response_model=WorkspaceRow,
    summary="Set the workspace's lifecycle-event streaming config",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="workspaces_api__set_workspace_events")
async def set_workspace_events(
    request: Request,
    body: "WorkspaceEventsBody",
    workspace_id: str = Path(..., description="Workspace id"),
    storage=Depends(get_workspace_storage),
) -> WorkspaceRow:
    """Opt a workspace in or out of platform event streaming.

    When enabled, the WorkspaceEventBridge holds one runtime stream
    for this workspace and emits workspace.file_changed /
    exec_started / exec_exited onto the event log. ``config: null``
    switches it off.
    """
    row = await _require_workspace(request, workspace_id, AccessLevel.FULL)
    # The field only (round 2 of #917): a whole-row write of the row as read put back a phase another writer had moved since.
    return await write_workspace_fields(storage, row, {"events": body.config})


class WorkspaceEventsBody(BaseModel):
    """Wrapper so ``config: null`` is expressible (clears the opt-in)."""

    config: WorkspaceEventsConfig | None = None


@workspace_router.put(
    "/workspaces/{workspace_id}/terminal_access",
    response_model=WorkspaceRow,
    summary="Grant or revoke non-admin access to the workspace's integrated terminal",
    responses=common_responses(403, 404, 500),
    # Owner or admin (P2 Task 2; used to be admin-only): the terminal is
    # admin-only unless this flag is on, so only someone who may act on the
    # workspace may flip it (INJ-01): the router is on the user tier, and
    # without a gate a role=user caller granted themselves a shell.
)
@route_tool(scoped_id="workspaces_api__set_workspace_terminal_access")
async def set_workspace_terminal_access(
    request: Request,
    body: "WorkspaceTerminalAccessBody",
    workspace_id: str = Path(..., description="Workspace id"),
    storage=Depends(get_workspace_storage),
) -> WorkspaceRow:
    """Toggle the per-workspace ``terminal_user_access`` flag. Owner or admin (403 ``forbidden`` otherwise).

    The integrated terminal (``WS /workspaces/{id}/terminal``) is
    admin-only by default; setting ``enabled: true`` here admits callers
    holding at least the ``user`` role too (``restricted`` accounts never
    get a shell regardless of this toggle).
    """
    row = await _require_workspace(request, workspace_id, AccessLevel.OWNER)
    # The field only (round 2 of #917): a whole-row write of the row as read put back a phase another writer had moved since.
    return await write_workspace_fields(storage, row, {"terminal_user_access": body.enabled})


class WorkspaceTerminalAccessBody(BaseModel):
    """Body of ``PUT /workspaces/{id}/terminal_access``."""

    enabled: bool


@workspace_router.post(
    "/workspaces",
    response_model=WorkspaceRow,
    status_code=201,
    summary="Create Workspace from template",
    responses=common_responses(403, 404, 409, 422, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__create_workspace",))
async def create_workspace(
    body: WorkspaceCreateBody,
    request: Request,
    storage_provider=Depends(get_storage_provider),
    scheduler=Depends(get_scheduler),
    engine=Depends(get_claim_engine),
    workspace_storage=Depends(get_workspace_storage),
    template_storage=Depends(get_workspace_template_storage),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
) -> WorkspaceRow:
    # A secret file source in the overrides reads an operator secret by name: admin only (AUTHZ-05 / SSRF-06).
    _refuse_non_admin(request, admin_only_override_fields(body.overrides))
    template = await template_storage.get(body.template_id)
    if template is None:
        raise NotFoundError(
            f"WorkspaceTemplate {body.template_id!r} does not exist"
        )
    # Materialising a workspace copies the template's config into it: the
    # template is read here, so it needs read level (the missing-row 404
    # above is the out-of-access answer).
    require(person_from_request(request), template.access, AccessLevel.READ, what=f"WorkspaceTemplate {body.template_id!r}")
    if body.id is not None:
        existing = await workspace_storage.get(body.id)
        if existing is not None:
            raise ConflictError(
                f"Workspace with id {body.id!r} already exists"
            )

    # The overrides are kept on the workspace row and served masked (overrides.env): a body that sends a served mask back (the copy-a-workspace move) is a 422 before anything is materialised,
    # because the workspace would start with the mask as the variable's value (01a1212a, round 3 of #711).
    refuse_served_masks(body.overrides or WorkspaceTemplateOverrides())
    # An overrides env value may only name a secret the writer can use (spec 5.2), walked on the whole
    # body so the refusal names the path as written (overrides.env.<key>): before anything is
    # materialised. The create_workspace tool runs the same check on its own args (primer/toolset/workspaces.py);
    # this route does not dispatch it.
    await check_secret_references_on_write(body, request)
    # The one create path of this route and the create_workspace tool (ticket 01a16d72): the live instance, pinned to the caller-supplied id
    # (the id the row is keyed by, so re-attach after cache eviction resolves the SAME backend object), then the row, written last with the
    # first phase every create door writes (pending until the probe's first good ping), and the live instance torn back down if the row
    # write fails or is cancelled. A provider that does not exist is materialise's 404; a Kubernetes provider with variant=agent_sandbox is
    # its refusal, answered 501 here in the words the tool answers too (ruling 1: the check used to live in this route alone).
    # The caller is the owner (spec 6.1): an id-less principal (the
    # auth-disabled system) creates an unowned row, and an ``access`` block
    # in the body is ignored (sharing happens on PUT /{id}/access).
    person = person_from_request(request)
    access = Access.owned_by(person.user_id) if person.user_id else Access()
    if body.reply_binding is not None and await channel_for_binding(storage_provider, person, body.reply_binding.channel_id) is None:
        # The creator binds a channel they may use (and on a provider they may use): anything else reads as a missing channel, as the bind route.
        raise HTTPException(
            status_code=422,
            detail={
                "error": "channel_not_found",
                "channel_id": body.reply_binding.channel_id,
                "message": f"Channel {body.reply_binding.channel_id!r} does not exist.",
            },
        )
    try:
        row = await registry.create(
            template=template,
            overrides=body.overrides,
            workspace_id=body.id,
            name=body.name,
            purpose=body.purpose,
            retention=body.retention,
            reply_binding=body.reply_binding,
            access=access,
            person=person,
        )
    except WorkspaceNotImplementedError as exc:
        raise HTTPException(
            status_code=501,
            detail={"error": "not_implemented", "message": exc.message},
        ) from exc

    from primer.model.principal import PrincipalRef
    from primer.session.default_binding import resolve_initial_binding
    from primer.workspace.session_factory import (
        SessionFactoryDeps,
        create_session,
    )

    # A new workspace arrives with somewhere to talk. "main" is an
    # ordinary session: deletable, no reserved id, no flag, and nothing
    # downstream special-cases it. Its only distinction is existing.
    #
    # Best effort on purpose. Before a default agent is configured there
    # is nothing to bind to, and failing workspace creation over a
    # convenience would make the product unusable in exactly the window
    # where someone is setting it up.
    try:
        binding = await resolve_initial_binding(
            requested=None, storage_provider=storage_provider,
        )
    except ConfigError:
        logger.info(
            "create_workspace: no default agent configured, so workspace "
            "%s starts with no session", row.id,
        )
        return row
    except Exception:  # noqa: BLE001 - the workspace is the deliverable
        # A provider that cannot report system state is indistinguishable
        # from one with no default configured. Either way the workspace
        # is created and usable; only the convenience is skipped.
        logger.exception(
            "create_workspace: could not resolve a default binding for %s; "
            "starting with no session", row.id,
        )
        return row

    try:
        await create_session(
            workspace_id=row.id,
            binding=binding,
            initial_instructions=None,
            graph_input=None,
            auto_start=False,
            metadata=None,
            name="main",
            # The seeded session runs as whoever created the workspace.
            # Unattributed it used to run as the system principal, which
            # clears every role floor (security review A-20).
            initiated_by=(
                PrincipalRef.from_principal(request.state.actor)
                if getattr(request.state, "actor", None) is not None
                else None
            ),
            deps=SessionFactoryDeps(
                storage_provider=storage_provider,
                claim_engine=engine,
                scheduler=scheduler,
                workspace_registry=registry,
            ),
        )
    except Exception:  # noqa: BLE001 - the workspace exists and is usable
        logger.exception(
            "create_workspace: seeding the main session failed for %s",
            row.id,
        )
    return row


class WorkspaceUpdateBody(BaseModel):
    """Body of ``PATCH /v1/workspaces/{id}``. Only the fields present in the body change; the rest are left as they are."""

    name: str | None = Field(
        default=None,
        description=(
            "New human-readable label. Pass null or an empty string to "
            "clear the name and fall back to the id in the console."
        ),
    )
    purpose: str | None = Field(
        default=None,
        max_length=500,
        description=(
            "What the workspace is for, in one or two sentences. Pass null or an empty string to clear it."
        ),
    )
    retention: Literal["kept", "throwaway"] | None = Field(
        default=None,
        description="'kept': a reusable component Primer curates. 'throwaway': one-off work.",
    )


@workspace_router.patch(
    "/workspaces/{workspace_id}",
    response_model=WorkspaceRow,
    summary="Update a Workspace (its human-readable label, purpose and retention)",
    responses=common_responses(404, 422, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__update_workspace",))
async def update_workspace(
    request: Request,
    workspace_id: str = Path(..., description="Workspace id"),
    body: WorkspaceUpdateBody = Body(...),
    storage=Depends(get_workspace_storage),
) -> WorkspaceRow:
    """Update the workspace's name, purpose and/or retention marker.

    Workspaces have no general update route (their contents are mutated
    through the files / sessions sub-APIs, not by re-PUTing the row).
    This focused PATCH lets operators label an existing workspace and
    mark it kept or throwaway. Only the fields sent in the body change;
    omit a field to leave it as it is. An empty or null ``name`` or
    ``purpose`` clears it.
    """
    row = await _require_workspace(request, workspace_id, AccessLevel.FULL)
    changes: dict[str, Any] = {}
    if "name" in body.model_fields_set:
        changes["name"] = (body.name or "").strip() or None
    if "purpose" in body.model_fields_set:
        changes["purpose"] = (body.purpose or "").strip() or None
    if "retention" in body.model_fields_set and body.retention is not None:
        changes["retention"] = body.retention
    if not changes:
        return row
    # Only the named fields (round 2 of #917): a whole-row write of the row as read put back a phase another writer had moved since, so an
    # update that read the row while a delete had it terminating left it terminating for ever after the delete failed.
    return await write_workspace_fields(storage, row, changes)


class _ReplyBindingBody(BaseModel):
    """Body of ``PUT /v1/workspaces/{id}/reply_binding``."""

    channel_id: str = Field(..., min_length=1, description="Channel id to bind.")
    anchor: str | None = Field(
        default=None,
        description=(
            "Optional thread in that channel every post of the workspace's sessions goes into. Omit it to keep the stored anchor "
            "(a re-save of the same binding), or send null to clear it (round 2 of #932, item 8)."
        ),
    )


@workspace_router.put(
    "/workspaces/{workspace_id}/reply_binding",
    response_model=WorkspaceRow,
    summary="Set the reply binding for a Workspace",
    responses=common_responses(404, 409, 422, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__set_reply_binding",))
async def set_workspace_reply_binding(
    request: Request,
    workspace_id: str = Path(..., description="Workspace id"),
    body: _ReplyBindingBody = Body(...),
    workspace_storage=Depends(get_workspace_storage),
    sp=Depends(get_storage_provider),
) -> WorkspaceRow:
    """Attach a Channel reply binding to this workspace.

    After this call, session gates (ask_user / tool_approval) on this
    workspace forward to the bound channel. Validates that the channel
    exists and that the workspace is not in a terminating phase.
    """
    row = await _require_workspace(request, workspace_id, AccessLevel.FULL)
    from primer.model.channel import Channel

    if row.phase == "terminating":
        raise HTTPException(
            status_code=409,
            detail={
                "error": "workspace_terminating",
                "message": (
                    f"Workspace {workspace_id!r} is terminating and "
                    "cannot have its reply binding changed."
                ),
            },
        )
    # The binding reads the channel it names and uses its provider: a channel the caller holds no level on, or on a provider they may not
    # use, answers exactly like a missing one, in this route's own channel_not_found words (access spec 9; P4 Task 6).
    if await channel_for_binding(sp, person_from_request(request), body.channel_id) is None:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "channel_not_found",
                "channel_id": body.channel_id,
                "message": f"Channel {body.channel_id!r} does not exist.",
            },
        )
    # An anchor a tool set is kept when the body omits it: the console's re-save sends the channel only (round 2 of #932, item 8, it used
    # to drop the stored anchor here and the workspace answered in the room again). An explicit null clears it.
    if "anchor" in body.model_fields_set:
        anchor = body.anchor
    else:
        anchor = row.reply_binding.anchor if row.reply_binding is not None else None
    # The binding only, and only while the workspace is not terminating (round 2 of #917): the check above read the row, and a delete
    # may have marked it since, so the write itself is fenced on the phase.
    updated = await write_workspace_fields(
        workspace_storage, row, {"reply_binding": WorkspaceChannelLink(channel_id=body.channel_id, anchor=anchor)},
        phases=[phase for phase in WORKSPACE_PHASES if phase != "terminating"],
    )
    if updated is None:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "workspace_terminating",
                "message": (
                    f"Workspace {workspace_id!r} is terminating and "
                    "cannot have its reply binding changed."
                ),
            },
        )
    return updated


@workspace_router.delete(
    "/workspaces/{workspace_id}/reply_binding",
    status_code=204,
    summary="Clear the reply binding for a Workspace",
    responses=common_responses(404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__clear_reply_binding",))
async def clear_workspace_reply_binding(
    request: Request,
    workspace_id: str = Path(..., description="Workspace id"),
    workspace_storage=Depends(get_workspace_storage),
) -> None:
    """Detach the reply binding from this workspace.

    After this call, session gates on this workspace are no longer
    forwarded to any channel. No-ops silently if the binding was
    already cleared.
    """
    row = await _require_workspace(request, workspace_id, AccessLevel.FULL)
    # The binding only (round 2 of #917): a whole-row write of the row as read put back a phase another writer had moved since.
    await write_workspace_fields(workspace_storage, row, {"reply_binding": None})


@workspace_router.delete(
    "/workspaces/{workspace_id}",
    status_code=204,
    summary="Destroy Workspace",
    responses=common_responses(403, 404, 500, 503),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__delete_workspace",))
async def delete_workspace(
    request: Request,
    workspace_id: str = Path(..., description="Workspace id"),
    forget: bool = Query(
        False, description="Drop the workspace of an offline machine and leave its files on that machine.",
    ),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
) -> None:
    """Destroy the workspace and everything in it. The default workspace (prime) is refused: 403 ``reserved_workspace``.

    A workspace on an offline machine answers 503 ``machine-offline`` and nothing changes; ``forget`` drops it anyway.

    The caller must own the workspace (P2 Task 2, replacing the old session-rank scan): a stranger answers the missing-row text, a
    non-owner a 403, and nothing is torn down while the gate refuses.
    """

    await _require_workspace(request, workspace_id, AccessLevel.OWNER)
    try:
        await registry.destroy(workspace_id, forget=forget)
    except ReservedWorkspaceError as exc:
        # The convention of the reserved-id guards above: a bare HTTPException whose detail mapping becomes the envelope's
        # extensions, so a client reads ``extensions.error`` the same way for every "this is protected" refusal.
        raise HTTPException(
            status_code=403,
            detail={
                "error": "reserved_workspace",
                "kind": "workspace",
                "workspace_id": workspace_id,
                "message": exc.message,
            },
        ) from exc


@workspace_router.post(
    "/workspaces/{workspace_id}/pause",
    status_code=501,
    summary="Deprecated workspace pause compatibility response",
    deprecated=True,
    include_in_schema=False,
)
async def pause_workspace(workspace_id: str) -> dict:
    raise HTTPException(
        status_code=501,
        detail={
            "error": "not_implemented",
            "message": (
                "Workspace pause is reserved in v1 (see redesign spec §8.4). "
                "Backend implementations: container=docker stop, "
                "k8s=STS scale-to-0, local=no-op."
            ),
        },
    )


@workspace_router.post(
    "/workspaces/{workspace_id}/resume",
    status_code=501,
    summary="Deprecated workspace resume compatibility response",
    deprecated=True,
    include_in_schema=False,
)
async def resume_workspace(workspace_id: str) -> dict:
    raise HTTPException(
        status_code=501,
        detail={
            "error": "not_implemented",
            "message": (
                "Workspace resume is reserved in v1 (see redesign spec §8.4)."
            ),
        },
    )


@workspace_router.post(
    "/workspaces/{workspace_id}/diagnostic",
    response_model=WorkspaceDiagnosticResult,
    summary="Run a short read-only diagnostic command on a workspace",
    responses=common_responses(400, 404, 422, 500),
)
@route_tool(scoped_id="workspaces_api__diagnostic_workspace")
async def diagnostic_workspace(
    request: Request,
    body: DiagnosticExecBody,
    workspace_id: str = Path(..., description="Workspace id"),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
) -> WorkspaceDiagnosticResult:
    """Run a whitelisted program against the workspace and return
    stdout/stderr/exit_code. Used by the UI for a hello-world reachability
    smoke. The command is parsed into an argv list and run WITHOUT a shell:
    the program must be on the allowlist and no argument may carry shell
    syntax (400 otherwise). Before 01a117fd (A-06) only the first token was
    checked and the whole string then ran through a shell.
    """
    await _require_workspace(request, workspace_id, AccessLevel.FULL)
    # The policy (which program) lives in the route; the mechanism (no shell,
    # minimal env, refusing shell syntax) is repeated in every backend through
    # the same parser, so a backend reached by another caller is safe too.
    try:
        argv = parse_diagnostic_command(body.command, allowed=_DIAGNOSTIC_COMMAND_WHITELIST)
    except DiagnosticCommandError as exc:
        detail: dict = {"error": exc.code, "message": str(exc)}
        if exc.code == "command_not_whitelisted":
            detail["head"] = exc.head
            detail["allowed"] = sorted(_DIAGNOSTIC_COMMAND_WHITELIST)
        raise HTTPException(status_code=400, detail=detail) from exc
    ws = await registry.get_workspace(workspace_id)
    timeout = body.timeout_seconds if body.timeout_seconds is not None else 5.0
    try:
        return await ws.diagnostic_exec(argv, timeout_seconds=timeout)
    except NotImplementedError as exc:
        # Sandbox/K8s backends that don't yet wire diagnostic_exec
        # through their runtime surface this as 501 so the UI can show
        # a clear "not supported" message instead of a 500.
        raise HTTPException(
            status_code=501,
            detail={
                "error": "not_implemented",
                "message": str(exc) or (
                    "diagnostic_exec is not implemented for this workspace "
                    "backend"
                ),
            },
        ) from exc


# ===========================================================================
# Sessions sub-resource
# ===========================================================================

sessions_router = APIRouter(tags=["workspace-sessions"])


@sessions_router.get(
    "/workspaces/{workspace_id}/sessions",
    summary="List sessions on a workspace",
    responses=common_responses(404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__list_workspace_sessions",))
async def list_sessions(
    request: Request,
    workspace_id: str = Path(..., description="Workspace id"),
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    session_storage=Depends(get_session_storage),
) -> dict:
    """List the sessions of a workspace. Each item is the runtime slot with its lifecycle fields (status, ended_reason,
    ended_detail, ended_at) taken from the durable row, the one truth about how a session ended (``primer.session.slot_view``)."""
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    ws = await registry.get_workspace(workspace_id)
    sessions = await ws.list_sessions()
    sliced = await overlay_rows_on_infos(
        sessions[offset : offset + limit], session_storage, workspace_id=workspace_id,
    )
    return {
        "items": [s.model_dump(mode="json") for s in sliced],
        "offset": offset,
        "length": len(sliced),
        "total": len(sessions),
    }


class MainSessionOut(WorkspaceSession):
    """Response-only shape of ``POST /v1/workspaces/{id}/main_session``: the session row plus whether this call created it.

    Never persisted. The status says the same (201 created, 200 found), but a client that reads only the body (the console's
    ``apiFetch``) needs it in the body: the console opens the main session on a user's first login only, when ``created`` is
    true (pivot plan P2 task 14, lead ruling), never on a later load.
    """

    created: bool = Field(
        ...,
        description=(
            "True when this call created the caller's main session (their first), false when it returned the one they already "
            "had. Response-only; never stored."
        ),
    )


@sessions_router.post(
    "/workspaces/{workspace_id}/main_session",
    status_code=200,
    response_model=MainSessionOut,
    summary="Ensure the caller's main operator session on a workspace",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="workspace_sessions__ensure_main_session")
async def ensure_main_session(
    request: Request,
    response: Response,
    workspace_id: str = Path(..., description="Workspace id"),
    scheduler=Depends(get_scheduler),
    workspace_registry=Depends(get_workspace_registry),
    engine=Depends(get_claim_engine),
    storage_provider=Depends(get_storage_provider),
) -> MainSessionOut:
    """Get or create the caller's own main operator session on the workspace.

    The console asks for it when it opens the default workspace (prime) with no address, and opens the result as a tab only
    when ``created`` is true, so only on the user's first login (pivot plan P2 task 14). The session runs as the caller:
    ``initiated_by`` carries the caller's role, so an admin's main session clears the admin role floor and a user's does not
    (A-20). 201 when this call created the row, 200 when it returned the caller's existing one; ``created`` says the same.
    """
    await _require_workspace(request, workspace_id, AccessLevel.FULL)
    await workspace_registry.get_workspace(workspace_id)

    from primer.bootstrap.prime import ensure_main_primer_session
    from primer.model.principal import PrincipalRef
    from primer.workspace.session_factory import SessionFactoryDeps

    actor = getattr(request.state, "actor", None)
    initiated_by = (
        PrincipalRef.from_principal(actor) if actor is not None else PrincipalRef.system()
    )
    row, created = await ensure_main_primer_session(
        storage_provider,
        workspace_id=workspace_id,
        initiated_by=initiated_by,
        session_deps=SessionFactoryDeps(
            storage_provider=storage_provider, claim_engine=engine, scheduler=scheduler,
            workspace_registry=workspace_registry,
        ),
    )
    if created:
        response.status_code = 201
    return MainSessionOut.model_validate({**row.model_dump(), "created": created})


@sessions_router.get(
    "/workspaces/{workspace_id}/sessions/{session_id}",
    summary="Get session state",
    responses=common_responses(404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__get_workspace_session",))
async def get_session(
    request: Request,
    workspace_id: str = Path(..., description="Workspace id"),
    session_id: str = Path(..., description="Session id"),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    session_storage=Depends(get_session_storage),
) -> dict:
    """Get the runtime view of a session: ``{info, status}``.

    ``info`` is the on-disk slot (``session.json``) with its lifecycle fields (status, ended_reason, ended_detail, ended_at) taken
    from the durable ``WorkspaceSession`` row, the same one ``GET /v1/sessions/{id}`` serves, so the two routes cannot disagree about
    how a session ended (``primer.session.slot_view``). A slot with no row is served as it is.
    """
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    ws = await registry.get_workspace(workspace_id)
    session = await ws.get_session(session_id)
    if session is None:
        raise NotFoundError(
            f"Session {session_id!r} does not exist on workspace "
            f"{workspace_id!r}"
        )
    info = await overlay_row_on_slot_info(await session.info(), session_storage, workspace_id=workspace_id)
    return {
        "info": info.model_dump(mode="json"),
        "status": info.status.value if hasattr(info.status, "value") else str(info.status),
    }


@sessions_router.patch(
    "/workspaces/{workspace_id}/sessions/{session_id}",
    summary="Rename a session (set its friendly display name)",
    responses=common_responses(404, 422, 500),
)
@route_tool(scoped_id="workspace_sessions__rename_session")
async def rename_session(
    request: Request,
    body: SessionRenameBody = Body(...),
    workspace_id: str = Path(..., description="Workspace id"),
    session_id: str = Path(..., description="Session id"),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    session_storage=Depends(get_session_storage),
) -> dict:
    """Set (or clear) a session's friendly name.

    Rewrites the ``name`` on the on-disk :class:`SessionInfo`
    (``session.json``) via :meth:`AgentSession.set_name` - the authoritative
    display source for the workspace sessions list - and best-effort mirrors
    it onto the scheduler-visible :class:`WorkspaceSession` row so the
    top-level ``GET /sessions/{id}`` read agrees. An empty / null name clears
    the label (the console falls back to the id). Returns the updated
    :class:`SessionInfo`.

    Access (P2 Task 3): a rename is a full act in the session's workspace.
    """
    # The gate decides first: a stranger answers the session's missing-row text. The path workspace must be the session's own before
    # it is resolved, so a hidden workspace id reads like an unknown one (final access review F12).
    row = await _require_session(request, session_id, AccessLevel.FULL)
    if row.workspace_id != workspace_id:
        raise NotFoundError(
            f"Session {session_id!r} does not exist on workspace "
            f"{workspace_id!r}"
        )
    ws = await registry.get_workspace(workspace_id)
    session = await ws.get_session(session_id)
    if session is None:
        raise NotFoundError(
            f"Session {session_id!r} does not exist on workspace "
            f"{workspace_id!r}"
        )
    info = await session.set_name(body.name)

    # Best-effort: mirror the new name onto the scheduler row so reads that
    # go through WorkspaceSession storage (the top-level GET /sessions/{id}
    # and the Studio center panel) reflect the rename too. A missing row
    # (e.g. an on-disk-only session) must not fail the rename. session_storage
    # is the Storage[WorkspaceSession] (see get_session_storage).
    #
    # The mirror writes ONLY the name (one field-scoped patch_if), fenced on the
    # row's workspace_id, which never changes: the fence always holds, so a
    # running or parked session still renames, and a park, a flag or a wake
    # committed after the read is not written back over.
    try:
        row = await session_storage.get(session_id)
        if row is not None and row.workspace_id == workspace_id:
            written = await session_storage.patch_if(
                session_id, {"name": info.name},
                where={"workspace_id": [raw_generation(row, "workspace_id")]},
            )
            if written is None:
                logger.warning(
                    "rename_session: the scheduler row no longer matched its workspace; name not mirrored",
                    extra={"session_id": session_id, "workspace_id": workspace_id},
                )
    except Exception as exc:  # noqa: BLE001 - advisory mirror, never fatal
        logger.warning(
            "rename_session: failed to mirror name onto scheduler row",
            extra={
                "session_id": session_id,
                "workspace_id": workspace_id,
                "exception": type(exc).__name__,
                "error": str(exc),
            },
        )

    return info.model_dump(mode="json")


class CompactSessionResponse(BaseModel):
    """What a manual compaction did: the marker it wrote and the figures it measured."""

    compaction_marker_seq: int = Field(..., description="The seq of the compaction marker the fold wrote.")
    summary: str = Field(..., description="The summary that now stands for the folded history.")
    tokens_before: int = Field(..., description="Estimated size of the history and the fixed part before the fold.")
    tokens_after: int = Field(..., description="The same estimate after it.")
    summary_input_reduced: dict[str, int] | None = Field(
        default=None,
        description=(
            "Set when the summariser's own call overflowed and was made again on less: `pruned` (tool results left "
            "out), `folded_chunks` (chunks of the rolling fold, 0 for one call), `truncated_parts` (parts cut or "
            "replaced), and `tool_loop_cut_round` when a tool-using summariser's loop was cut in that round. A summary "
            "of a reduced input is a summary of less than the whole history. `null` when the call did not overflow."
        ),
    )


@sessions_router.post(
    "/workspaces/{workspace_id}/sessions/{session_id}/compact",
    summary="Compact a session's history into a summary marker",
    response_model=CompactSessionResponse,
    responses=common_responses(404, 409, 413, 422, 500),
)
@route_tool(scoped_id="workspace_sessions__compact_session")
async def compact_session_endpoint(
    request: Request,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    storage_provider=Depends(get_storage_provider),
    provider_registry=Depends(get_provider_registry),
    event_bus=Depends(get_event_bus),
) -> CompactSessionResponse:
    """Summarise the visible history and append the fold marker.

    The summarising call takes seconds and runs OUTSIDE the session's
    lifecycle lock; the marker's seq is reserved under it, from a row
    re-read afterwards (S2a PR-5b). A steer that ran a turn and parked
    while the model was working moves ``last_seq`` and sets the park
    columns, so the reservation's fence (the route's own idle-unparked
    guard plus ``last_seq ==`` the row just re-read) rejects it, nothing
    is written, and the answer is 409 (a retry re-summarises) instead of
    the marker reusing the steer's seq and a whole-row write erasing its
    park.
    """
    from primer.agent.compaction import CompactionStrategy
    from primer.agent.compaction_mixin import force_compact
    from primer.agent.prompt_render import render_system_prompt_or_raw
    from primer.agent.prompts import DEFAULT_COMPACTION_PROMPT
    from primer.model.agent import Agent
    from primer.model.chat import Message, TextPart
    from primer.model.graph import build_execution_context
    from primer.authz import ProfileUnusable
    from primer.model_profile import resolve_llm
    from primer.session.compaction import (
        append_compaction_marker,
        guard_compactable,
        summarise_session_history,
    )
    from primer.workspace.instructions import load_workspace_instructions, workspace_instructions_parts
    from primer.workspace.session import reconstruct_compacted_history, workspace_system_prompt_fragment
    from primer.worker.io_shim import _WorkspaceIOShim

    sessions = storage_provider.get_storage(WorkspaceSession)
    row = await sessions.get(session_id)
    if row is None or row.workspace_id != workspace_id:
        raise NotFoundError(f"Session {session_id!r} does not exist")
    await _require_session(request, session_id, AccessLevel.FULL)
    guard_compactable(row)  # 409: graph-bound, or a turn in flight

    # Snapshot-first, matching build_agent_executor: a frozen session
    # compacts under the definition it has been running with.
    agent = getattr(row.binding, "agent_snapshot", None)
    if agent is None:
        agent = await storage_provider.get_storage(Agent).get(
            row.binding.agent_id
        )
    if agent is None:
        raise NotFoundError(
            f"Agent {row.binding.agent_id!r} for session {session_id!r} "
            "no longer exists"
        )

    try:
        llm, llm_model = await resolve_llm(
            storage_provider,
            provider_registry,
            default_profile_id=agent.model.profile_id,
            override_profile_id=getattr(row.binding, "profile_id", None),
            person=person_from_request(request),
        )
    except ProfileUnusable as exc:
        # Compacting spends the model as the requester: a profile they may not use is a refusal (403), not a misconfiguration.
        raise AccessDeniedError(exc.message) from exc
    except (NotFoundError, ConfigError) as exc:
        raise ConfigError(
            f"Agent {agent.id!r} names model profile "
            f"{agent.model.profile_id!r}, which does not resolve to a "
            f"usable LLM: {exc}"
        ) from exc

    workspace = await registry.get_workspace(workspace_id)
    if workspace is None:
        raise NotFoundError(f"Workspace {workspace_id!r} is not available")
    from primer.workspace.segments import session_log_for

    log = session_log_for(workspace, session_id)

    async def _history_text() -> str:
        # Everything before the newest compaction marker is replaced by the marker's summary and kept tail: the segment that holds it is enough.
        return (await log.since_last_marker())[1].decode("utf-8", errors="replace")

    try:
        text = await _history_text()
    except Exception as exc:  # noqa: BLE001 - absent log is a 422, not a 5xx
        raise SemanticValidationError(
            "session has no recorded history to compact"
        ) from exc
    if not text:
        raise SemanticValidationError("session has no recorded history to compact")
    history = reconstruct_compacted_history(text.splitlines())
    if not history:
        raise SemanticValidationError(
            "session has no visible history to compact"
        )

    prompt_field = getattr(agent, "compaction_prompt", None)
    compaction_prompt = (
        "\n\n".join(prompt_field) if prompt_field else DEFAULT_COMPACTION_PROMPT
    )

    async def _reload():
        """The history as the reader sees it now: a steer can land while the summariser runs."""
        return reconstruct_compacted_history((await _history_text()).splitlines())

    # The fixed part of the prompt, as far as this route can count it: the system prompt as the executor
    # renders it (the session's launch-time base prompt when it has one, Wiki First W4, then the agent's own,
    # the workspace fragment it appends, and the workspace's agents.md, read now as the next turn will read
    # it). The tool schemas live behind the session's executor, which this route does not build, so they are
    # NOT counted here (the figures are a floor; the marker's ``fixed_overhead_tokens`` says what they include).
    system_prompt = [
        *([row.base_prompt] if row.base_prompt else []),
        *agent.system_prompt,
        workspace_system_prompt_fragment(session_id),
        *workspace_instructions_parts(agent, await load_workspace_instructions(workspace)),
    ]
    system_messages = [Message(role="system", parts=[TextPart(text=render_system_prompt_or_raw(
        system_prompt, build_execution_context(),
    ))])]
    fixed_overhead = CompactionStrategy.estimate_fixed_overhead(system_messages, [])

    async def _run(hist):
        return await force_compact(
            llm=llm,
            strategy=CompactionStrategy(),
            history=list(hist),
            compaction_prompt=compaction_prompt,
            # llm_model.model_name is None for an aggregated profile (see
            # ResolvedModel's docstring); it is also inert to
            # AggregatedLLM.stream/count_tokens (which resolve each
            # member's own model_name internally), but force_compact's
            # model_name is typed str and gets stored on a result shim
            # for display, so fall back to the profile id rather than
            # leak a raw None -- the same "no fabricated label, show the
            # profile's own id" fallback ruling (5) prescribes elsewhere.
            model_name=llm_model.model_name or llm_model.profile_id,
            context_length=llm_model.context_length,
            fixed_overhead=fixed_overhead,
            # The profile's reasoning level and extended reach the summariser, as on an in-turn compaction (audit G2-05).
            config=llm_model.config,
        )

    io_shim = _WorkspaceIOShim(workspace_registry=registry)
    io_shim.register_session(session_id, workspace_id)
    # Phase 1, OUTSIDE the session's lifecycle lock: the summarising call takes seconds, and
    # holding the lock that long would queue every Cancel, Stop, steer, pause and switch of the
    # session behind it.
    result = await summarise_session_history(history=history, run_compaction=_run)
    # Phase 2, under the lock: re-read the row and RESERVE the marker's seq instead of seeding it
    # from a read (S2a PR-5b). A steer that ran a turn and parked while the summariser worked moved
    # last_seq and set the park columns, so the reservation's fence (the route's own idle-unparked
    # guard plus last_seq == the row just re-read) rejects it and NOTHING is written; the answer is
    # 409 and a retry re-summarises. The reservation is the row's last_seq write, so no whole-row
    # write follows (the old one, of the row read before the summariser, erased the steer's park).
    import asyncio

    from primer.session import mutation_lock

    async with session_lifecycle_lock().acquire(session_id):
        fresh = await sessions.get(session_id)
        if fresh is None:
            raise NotFoundError(f"Session {session_id!r} does not exist")
        try:
            async with asyncio.timeout(mutation_lock.IN_LOCK_IO_TIMEOUT_S):
                outcome = await append_compaction_marker(
                    sessions=sessions, row=fresh, workspace_io=io_shim, result=result,
                    history=history, reload_history=_reload,
                )
        except TimeoutError:
            raise ConflictError(
                "the workspace did not answer in time; the marker was not written, retry the compaction"
            ) from None
    try:
        await event_bus.publish(
            f"session:{session_id}:tick",
            {"seq": outcome.compaction_marker_seq},
        )
    except Exception:  # noqa: BLE001 - the marker landed; the tick is a hint
        logger.exception("compaction tick publish failed for %s", session_id)
    return CompactSessionResponse(
        compaction_marker_seq=outcome.compaction_marker_seq,
        summary=outcome.summary,
        tokens_before=outcome.tokens_before,
        tokens_after=outcome.tokens_after,
        summary_input_reduced=outcome.summary_input_reduced,
    )


class BindingSwitchBody(BaseModel):
    """Body of ``POST .../sessions/{sid}/binding``."""

    kind: Literal["agent", "graph"] = Field(
        ...,
        description="Which kind of target this session should run next.",
    )
    agent_id: str | None = Field(default=None)
    graph_id: str | None = Field(default=None)
    profile_id: str | None = Field(
        default=None,
        description=(
            "Optional ModelProfile override to apply with the switch, so "
            "target and model change in one gesture."
        ),
    )

    @model_validator(mode="after")
    def _target_matches_kind(self) -> "BindingSwitchBody":
        if self.kind == "agent" and not self.agent_id:
            raise ValueError("kind 'agent' requires agent_id")
        if self.kind == "graph" and not self.graph_id:
            raise ValueError("kind 'graph' requires graph_id")
        return self


@sessions_router.post(
    "/workspaces/{workspace_id}/sessions/{session_id}/binding",
    response_model=WorkspaceSession,
    summary="Switch which agent or graph runs this session's next turn",
    responses=common_responses(403, 404, 409, 422, 500),
)
@route_tool(scoped_id="workspace_sessions__switch_session_binding")
async def switch_session_binding(
    body: BindingSwitchBody,
    request: Request,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    storage_provider=Depends(get_storage_provider),
) -> WorkspaceSession:
    """Point a session at a different agent or graph.

    An idle session switches immediately. A busy one queues the request
    and the drain checkpoint applies it before the next turn, so the
    running turn finishes under the binding it started with.

    Gated like a steer (G3-01 / ticket 01a16a35-a788): the switch
    re-points what the session's next turn runs, so the caller drives
    the creator's automation. Access (P2 Task 3): full on the session's
    workspace (it inherits its access), before anything is written; a
    stranger answers the session's missing-row text, an admin is never
    refused. The workspace the URL names is the scope the route reads
    in: a session in another workspace, and a session that is not there
    at all, both answer 404 as an unknown id.
    """
    from primer.model.agent import Agent
    from primer.model.graph import Graph
    from primer.model_profile.resolver import require_named_profile
    from primer.session.abandon import abandon_session_gate
    from primer.worker.io_shim import _WorkspaceIOShim

    sessions = storage_provider.get_storage(WorkspaceSession)
    row = await sessions.get(session_id)
    if row is None or row.workspace_id != workspace_id:
        raise NotFoundError(f"Session {session_id!r} does not exist")
    # Access (P2 Task 3): a switch re-points what the session's next turn runs, so the
    # caller drives the creator's automation: full on the session's workspace (G3-01 /
    # ticket 01a16a35-a788), before anything is written.
    await _require_session(request, session_id, AccessLevel.FULL)
    if row.status is SessionStatus.ENDED:
        raise ConflictError(
            f"session {session_id!r} has ended; reopen it before switching"
        )

    # Verified before anything is written: a switch to a target that
    # does not exist would strand the session on an unbuildable binding.
    # The switcher must be able to read the target (read = see it, run it): an unreadable one answers like a missing one.
    switcher = person_from_request(request)
    if body.kind == "graph":
        target = await storage_provider.get_storage(Graph).get(body.graph_id)
        if target is None or level_of(switcher, target.access) is None:
            raise NotFoundError(f"Graph {body.graph_id!r} does not exist")
    else:
        target = await storage_provider.get_storage(Agent).get(body.agent_id)
        if target is None or level_of(switcher, target.access) is None:
            raise NotFoundError(f"Agent {body.agent_id!r} does not exist")
    # The model override names a profile the switcher may use (session
    # model override plan, Task 1): unknown and unreadable answer the
    # same missing-row 404 as the target check, before anything is written.
    if body.profile_id is not None:
        await require_named_profile(storage_provider, switcher, body.profile_id)

    request = {
        "kind": body.kind,
        "agent_id": body.agent_id,
        "graph_id": body.graph_id,
        "profile_id": body.profile_id,
        "actor": "user",
    }

    io_shim = _WorkspaceIOShim(workspace_registry=registry)
    io_shim.register_session(session_id, workspace_id)

    async def _resolve(_binding):
        return target

    if row.parked_status is not None:
        # A parked session waits on a human, and the gate belongs to the
        # OUTGOING agent. Queueing would leave the switch stuck behind a
        # gate only the agent being replaced can answer, which is the
        # deadlock switching exists to escape. Close the gate, then
        # switch, both under the lifecycle lock so a racing resume
        # cannot interleave between them.
        async with session_lifecycle_lock().acquire(session_id):
            fresh = await sessions.get(session_id)
            if fresh is None:
                raise NotFoundError(
                    f"Session {session_id!r} does not exist"
                )
            abandoned = await abandon_session_gate(
                sessions=sessions,
                workspace_io=io_shim,
                row=fresh,
                reason="binding switched",
            )
            return await _apply_switch_in_lock(
                sessions=sessions, workspace_io=io_shim, row=abandoned, request=request,
                resolve_snapshot=_resolve, guard={"parked_status": [None]},
                changed="the session changed after its gate was closed; the gate is closed and the switch was not applied, retry",
                timed_out="the workspace did not answer in time; the session's gate is already closed (its parked turn was rejected) "
                          "and the switch was not applied, retry",
            )

    if row.turn_status in ("claimable", "running"):
        # PR-12b: the queue write is a field-scoped patch_if of pending_binding_switch ALONE,
        # under the lifecycle lock. Re-read the row under the lock, then write ONLY the queued
        # switch, fenced on the guard the route just read (still busy) and the re-read last_seq
        # (the shape reserve_seq uses). It never writes last_seq, the binding, or the park
        # columns back from the pre-read snapshot, so a checkpoint that applied the
        # previously-queued switch in between (reserving seq, writing its marker, closing with
        # a higher last_seq) is not written back over and no longer regresses last_seq below
        # the marker. If the row moved, the fence is refused -> 409, nothing written.
        async with session_lifecycle_lock().acquire(session_id):
            fresh = await sessions.get(session_id)
            if fresh is None:
                raise NotFoundError(f"Session {session_id!r} does not exist")
            written = await sessions.patch_if(
                session_id,
                to_jsonable_python({"pending_binding_switch": request}),
                where={"turn_status": ["claimable", "running"], "last_seq": [fresh.last_seq]},
            )
            if written is None:
                raise ConflictError(
                    f"session {session_id!r} changed while the switch was being queued; nothing was changed, retry"
                )
            return written

    # An idle session switches under the lifecycle lock, from a row read INSIDE it, by the shared protocol (reserve the
    # marker's seq, append, one fenced write): a steer that took the next seq or armed a turn since the read above
    # rejects the reservation and nothing is written (409), instead of the marker repeating the steer's seq and the
    # whole-row write erasing its armed turn.
    async with session_lifecycle_lock().acquire(session_id):
        fresh = await sessions.get(session_id)
        if fresh is None:
            raise NotFoundError(f"Session {session_id!r} does not exist")
        if fresh.status is SessionStatus.ENDED:
            raise ConflictError(f"session {session_id!r} has ended; reopen it before switching")
        if fresh.turn_status != "idle" or fresh.parked_status is not None:
            raise ConflictError(
                f"session {session_id!r} started a turn while the switch was being applied; nothing was changed, retry"
            )
        return await _apply_switch_in_lock(
            sessions=sessions, workspace_io=io_shim, row=fresh, request=request, resolve_snapshot=_resolve,
            guard={"turn_status": ["idle"], "parked_status": [None]},
            changed="the session changed while the switch was being applied; nothing was changed, retry",
            timed_out="the workspace did not answer in time; the switch was not applied, retry",
        )


async def _apply_switch_in_lock(
    *, sessions, workspace_io, row, request, resolve_snapshot, guard, changed: str, timed_out: str,
) -> WorkspaceSession:
    """Run the shared switch protocol from a route that already holds the session's lifecycle lock.

    Bounded by ``mutation_lock.IN_LOCK_IO_TIMEOUT_S`` (an unreachable workspace must not hold the lock every Cancel and
    steer of the session queue behind); a timeout or a rejected reservation is a 409. ``timed_out`` and ``changed`` are the
    caller's messages, because what a 409 means differs: the abandon branch has already closed the gate. The deadline covers the
    whole protocol, the guarded ``patch_if``s included, so a timeout that lands just after the closing write committed still
    answers 409 although the switch took effect: the retry then finds the new binding in place and switches to the same target
    again (one more marker and one more epoch bump).
    """
    import asyncio

    from primer.session import mutation_lock
    from primer.session.binding_switch import apply_binding_switch

    try:
        async with asyncio.timeout(mutation_lock.IN_LOCK_IO_TIMEOUT_S):
            applied = await apply_binding_switch(
                sessions=sessions, workspace_io=workspace_io, row=row, request=request, actor="user",
                resolve_snapshot=resolve_snapshot, guard=guard,
            )
    except TimeoutError:
        raise ConflictError(timed_out) from None
    if applied is None:
        raise ConflictError(changed)
    return applied


class ResponseFormatBody(BaseModel):
    """Body of ``PUT .../sessions/{sid}/response_format``."""

    response_format: dict[str, Any] | None = Field(
        default=None,
        description=(
            "JSON Schema to constrain this session's turns, or null to "
            "clear it and fall back to the agent default."
        ),
    )


@sessions_router.put(
    "/workspaces/{workspace_id}/sessions/{session_id}/response_format",
    response_model=WorkspaceSession,
    summary="Set or clear a session's persistent structured-output schema",
    responses=common_responses(404, 409, 422, 500),
)
@route_tool(scoped_id="workspace_sessions__set_session_response_format")
async def set_session_response_format(
    request: Request,
    body: ResponseFormatBody,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    storage_provider=Depends(get_storage_provider),
) -> WorkspaceSession:
    """Persist a schema for every later turn of this session.

    Refused mid-turn: the in-flight turn already resolved its format,
    so accepting would suggest an effect this call cannot have.

    The write is ONE field-scoped ``patch_if`` of ``response_format`` alone,
    fenced on the row's ``workspace_id`` (immutable, so the fence always
    holds): a turn, a park or a flag committed after the read is not written
    back over. The mid-turn refusal is decided on the row read, as before.

    Access (P2 Task 3): full on the session's workspace (it inherits its
    access), before the mid-turn refusal.
    """
    sessions = storage_provider.get_storage(WorkspaceSession)
    row = await sessions.get(session_id)
    if row is None or row.workspace_id != workspace_id:
        raise NotFoundError(f"Session {session_id!r} does not exist")
    await _require_session(request, session_id, AccessLevel.FULL)
    if row.turn_status != "idle":
        raise ConflictError(
            "session has a turn in flight; response_format applies from "
            "the next turn, so set it once the current one finishes"
        )
    # model_copy skips validation, so the schema is re-validated here and
    # the pydantic error converted: raw, it escapes as a 500 instead of
    # the 422 an invalid schema deserves.
    updated = row.model_copy(update={"response_format": body.response_format})
    try:
        WorkspaceSession.model_validate(updated.model_dump(mode="json"))
    except PydanticValidationError as exc:
        raise SemanticValidationError(
            f"response_format is not a valid JSON Schema: {exc}"
        ) from exc
    written = await sessions.patch_if(
        session_id, to_jsonable_python({"response_format": body.response_format}),
        where={"workspace_id": [raw_generation(row, "workspace_id")]},
    )
    if written is None:
        raise NotFoundError(f"Session {session_id!r} does not exist")
    return written


class RewindBody(BaseModel):
    """Body of ``POST /v1/workspaces/{id}/sessions/{sid}/rewind``."""

    to_seq: int = Field(
        ...,
        ge=1,
        description=(
            "Seq of the user_input record to keep. Every visible record "
            "after it is dropped from the reconstructed history; nothing "
            "is deleted from the log."
        ),
    )


@sessions_router.post(
    "/workspaces/{workspace_id}/sessions/{session_id}/rewind",
    summary="Rewind a session's visible history to a kept user_input",
    responses=common_responses(404, 409, 422, 500),
)
@route_tool(scoped_id="workspace_sessions__rewind_session")
async def rewind_session(
    request: Request,
    body: RewindBody,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """Cut a session's visible history back to an earlier user message.

    Appends a rewind marker; nothing is deleted. The read-time replay
    walk drops what follows, so the cut is auditable and the log stays
    append-only.

    Rejects unless the session is fully idle: rewinding under a running
    or parked turn would race the writer that turn is still using, and
    the seq the marker names could move underneath it. The marker's seq
    is RESERVED under the session's lifecycle lock, from a row re-read
    after the log read (S2a PR-5b): a steer that ran a turn and parked
    in that window moves ``last_seq`` and sets the park columns, so the
    reservation's fence (the route's own idle-unparked guard plus
    ``last_seq ==`` the row just re-read) rejects it, nothing is written,
    and the answer is 409 (a retry re-reads the log) instead of the
    marker reusing the steer's seq and a whole-row write erasing its
    park.
    """
    from primer.session.rewind import append_rewind_marker, check_rewind_target
    from primer.worker.io_shim import _WorkspaceIOShim

    sessions = storage_provider.get_storage(WorkspaceSession)
    row = await sessions.get(session_id)
    if row is None or row.workspace_id != workspace_id:
        raise NotFoundError(f"Session {session_id!r} does not exist")
    # Access (P2 Task 3): a rewind rewrites the run's visible history: full
    # on the session's workspace (it inherits its access).
    await _require_session(request, session_id, AccessLevel.FULL)
    if row.turn_status != "idle" or row.parked_status is not None:
        raise ConflictError(
            "session is not idle; rewind requires no turn in flight"
        )

    workspace = await registry.get_workspace(workspace_id)
    if workspace is None:
        raise NotFoundError(f"Workspace {workspace_id!r} is not available")
    from primer.workspace.segments import session_log_for

    try:
        raw = await session_log_for(workspace, session_id).read_all()
    except Exception as exc:  # noqa: BLE001 - absent log is a 422, not a 5xx
        raise SemanticValidationError(
            "session has no recorded history to rewind"
        ) from exc
    if not raw:
        raise SemanticValidationError("session has no recorded history to rewind")
    lines = raw.decode("utf-8", errors="replace").splitlines()

    # Raises ConflictError for the compaction case (amendment C2) and
    # ValidationError for a malformed target; both before any write.
    check_rewind_target(lines, to_seq=body.to_seq)

    io_shim = _WorkspaceIOShim(workspace_registry=registry)
    io_shim.register_session(session_id, workspace_id)
    # The marker's seq is RESERVED, not seeded from row.last_seq read before the log read (S2a PR-5b):
    # a steer that ran a turn and parked during that read moved last_seq and set the park columns, so
    # the reservation's fence (the route's own idle-unparked guard plus last_seq == the row just
    # re-read) rejects it and NOTHING is written; the answer is 409 and a retry re-reads the log. The
    # reservation is the row's last_seq write, so no whole-row write follows (the old one, of the row
    # read before the log read, erased the steer's park).
    import asyncio

    from primer.session import mutation_lock

    async with session_lifecycle_lock().acquire(session_id):
        fresh = await sessions.get(session_id)
        if fresh is None:
            raise NotFoundError(f"Session {session_id!r} does not exist")
        try:
            async with asyncio.timeout(mutation_lock.IN_LOCK_IO_TIMEOUT_S):
                marker_seq = await append_rewind_marker(
                    sessions=sessions, row=fresh, workspace_io=io_shim,
                    to_seq=body.to_seq, actor="user",
                )
        except TimeoutError:
            raise ConflictError(
                "the workspace did not answer in time; the marker was not written, retry the rewind"
            ) from None
    return {
        "session_id": session_id,
        "to_seq": body.to_seq,
        "marker_seq": marker_seq,
    }


class SteerSessionOut(WorkspaceSession):
    """Response-only shape of ``POST /v1/workspaces/{id}/sessions/{sid}/steer``: the session row plus the vision attachments the server dropped.

    Never persisted. The drop is a persistent condition (no artifact
    storage registry on this install, the file over the media cap, or the
    bytes unreadable), so the send still succeeds and the row is intact -
    the named files just are not in the model's multimodal input, and the
    composer's chip must say so (audit G12-09).
    """

    dropped_attachments: list[dict[str, str]] | None = Field(
        default=None,
        description=(
            "Attachments the server could not resolve to artifact-backed parts, each as {\"path\", \"reason\"}; "
            "None when nothing was dropped."
        ),
    )


@sessions_router.post(
    "/workspaces/{workspace_id}/sessions/{session_id}/steer",
    response_model=SteerSessionOut,
    summary="Send a message - invoke / steer / resume (auto-wake)",
    responses=common_responses(403, 404, 409, 422, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__steer_workspace_session",))
async def steer_session(
    request: Request,
    body: SteerBody,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    scheduler=Depends(get_scheduler),
    engine=Depends(get_claim_engine),
    storage_provider=Depends(get_storage_provider),
    event_bus=Depends(get_event_bus),
    artifact_registry=Depends(get_optional_artifact_storage_registry),
) -> SteerSessionOut:
    """Send a user message to a session and auto-wake it.

    One input, four behaviours (studio-agents-interact §5.1): a message to
    a CREATED session invokes it; to a RUNNING/WAITING session it queues as
    the next turn (steer); to a PAUSED session it resumes; to an ENDED
    session it reopens it as a fresh invocation (divider + run). 409 only
    when an ENDED session is non-restartable (workspace_lost/force_deleted).
    Access (P2 Task 3): full on the session's workspace (it inherits its
    access), before anything is routed, written or announced; a stranger
    answers the session's missing-row text.
    """
    from primer.model.external_tool import ExternalToolCall
    from primer.session.enqueue import (
        SessionWakeDeps,
        SessionWakeReceipt,
        wake_session,
    )
    from primer.session.external_tools import (
        CANCEL_REASON_SUPERSEDED,
        AlreadyDecidedError,
        _pending_targets,
        _rows_by_tcid,
        apply_tool_results,
        cancel_pending_external,
    )
    from primer.model.principal import PrincipalRef, person_ref
    from primer.session.external_calls import flip_external_row
    from primer.session.yields import durably_wake_session
    from primer.worker.yield_runtime import make_cancelled_payload

    sessions = storage_provider.get_storage(WorkspaceSession)
    call_storage = storage_provider.get_storage(ExternalToolCall)
    # Before anything is routed, written or announced: a results-only body resumes the run too.
    # Access (P2 Task 3): full on the session's workspace (it inherits its access).
    await _require_session(request, session_id, AccessLevel.FULL)
    # The person whose input this is (spec §13 Q1): the request's resolved actor (absent only when auth is off). The turn this steer starts
    # runs as them, now or when the queue realizes it.
    by = PrincipalRef.from_principal(request.state.actor) if getattr(request.state, "actor", None) is not None else None
    row = await sessions.get(session_id)
    if row is None or row.workspace_id != workspace_id:
        raise NotFoundError(
            f"Session {session_id!r} does not exist on workspace "
            f"{workspace_id!r}"
        )

    trusted_responder_input = _trusted_rest_responder_input(body, by)

    # Registration gate: external_tools requires allow_external_tools on
    # the session's agent (snapshot when frozen, else the live row).
    if body.external_tools and not await _binding_allows_external(
        row, storage_provider
    ):
        raise SemanticValidationError(
            "this session's agent does not have allow_external_tools "
            "enabled; external_tools rejected"
        )

    # The steer is accepted for delivery from here on (remaining
    # branches route it, they don't reject it).
    from primer.events.recorder import recorder_for
    await recorder_for(storage_provider, event_bus).emit(
        "session.steered",
        workspace_id=workspace_id,
        session_id=session_id,
        payload={
            "has_instruction": bool(body.instruction),
            "has_tool_results": bool(body.tool_results),
            "has_attachments": bool(body.attachments),
        },
    )

    # Dispatch rule (external-tools spec §6), in order:
    # 1+2. Validate then apply tool_results (409-atomic inside the helper).
    if body.tool_results:
        await apply_tool_results(
            row,
            body.tool_results,
            call_storage=call_storage,
            session_storage=sessions,
            engine=engine,
            event_bus=event_bus,
            storage_provider=storage_provider,
            by=by,  # results are model input: the resumed turn runs as their sender, as a steer's (final access review F6)
        )
        row = await sessions.get(session_id)  # refreshed park state

    # 3. Message content cancels every still-pending external call, waking
    #    the park with the synthetic cancelled payload so the turn resumes
    #    and pairs the call before the queued instruction is consumed.
    if body.instruction:
        # The park decides first (GS-6: the first decision wins, as for the yields cancel and a result): a call is cancelled only if its
        # park took the cancel, through the same guarded flip, and only then is its row written. A call whose park refused the cancel (a
        # result landed first) keeps its result and the steer answers 409 already_decided.
        pending_rows, _ = await _rows_by_tcid(call_storage, session_id=session_id)
        refused: list[str] = []
        won: dict[str, str] = {}  # tool_call_id -> the call row the park entry names
        if row is not None:
            # The cancel names the park whose calls it read (``row``, refreshed above): delivered by key alone and at least once, a copy that arrives after
            # the session re-parked under the same key must not cancel the new call (ticket 01a1208d, #702 review B2).
            payload = with_wake_park(make_cancelled_payload(reason=CANCEL_REASON_SUPERSEDED), row.parked_at)
            woken = None
            for tcid, (key, entry_row_id) in _pending_targets(row).items():
                # A call whose row already left pending (its result, a cancel or the timeout resolved it) has nothing to cancel.
                if tcid not in pending_rows:
                    continue
                # Each cancel is its own leaf of a multi-event park and the flip writes only that leaf, so the leaves
                # other wakes wrote stay whatever this request read (ticket 01a122cc-effa). A further wake still starts
                # from a fresh read of the row (#707 review N2) ...
                woken = row if woken is None else (await sessions.get(session_id) or woken)
                # ... and wakes only while the re-read park still waits on this call, under the same key and row: a park
                # that moved on between two wakes (the graph parked on another entry under the same raw id) would
                # take the cancel all the same and answer that entry with it (#707 review round 2, N1).
                if woken is not row and _pending_targets(woken).get(tcid) != (key, entry_row_id):
                    logger.info(
                        "external tool cancel of %r on session %s: the park moved on between two wakes and no "
                        "longer waits on it, so it is not woken", tcid, session_id,
                    )
                    continue
                if not await durably_wake_session(
                    woken,
                    event_key=key,
                    payload=payload,
                    session_storage=sessions,
                    engine=engine,
                ):
                    refused.append(tcid)
                    continue
                won[tcid] = entry_row_id or pending_rows[tcid].id
                try:
                    await event_bus.publish(key, payload)
                except Exception:  # noqa: BLE001 - durable flip landed
                    logger.exception(
                        "external tool cancel publish failed for %r", key
                    )
        # The rows follow. A call whose park took the cancel: its row, which may replace a timeout the lazy sweep wrote once the park
        # moved on. Every other pending call, except one whose park refused the cancel (its winner writes that row).
        for row_id in won.values():
            await flip_external_row(
                call_storage, row_id=row_id, status="cancelled",
                result={"cancelled": True, "reason": CANCEL_REASON_SUPERSEDED}, replace_timed_out=True,
            )
        await cancel_pending_external(
            call_storage=call_storage, session_id=session_id, tool_call_ids=set(pending_rows) - set(refused) - set(won),
        )
        if refused:
            raise AlreadyDecidedError(
                f"external tool call(s) {refused!r} on session {session_id!r} were already decided (a result landed first); "
                "the instruction was not delivered"
            )

        # Stamp the per-turn schema where the dispatch pops it. Written
        # before the wake so the turn it arms is the one that sees it.
        if body.response_format is not None and row is not None:
            from primer.session.response_format import EPHEMERAL_KEY

            # One metadata leaf, never the whole row read earlier: a wake on another process may have reserved a seq or armed a turn since
            # (audit G7-03, review M5).
            stamped = await sessions.patch_if(
                session_id, None,
                set_paths={("metadata", EPHEMERAL_KEY): body.response_format},
                where={"workspace_id": [row.workspace_id]},
            )
            if stamped is not None:
                row = stamped

        # Resolve attachments to artifact-backed Parts through the SAME
        # pipeline ask_user/inform_user already use for outbound files
        # (primer.channel.media.media_from_workspace_files). Best-effort,
        # matching that pipeline's own tolerance: a missing/oversized/
        # disallowed file or an unconfigured artifact store drops the
        # attachment with a log rather than failing the whole steer.
        extra_parts = None
        extra_payload = None
        dropped: list[dict[str, str]] = []
        if body.attachments:
            from primer.channel.media import media_from_workspace_files

            if artifact_registry is None:
                logger.warning(
                    "steer_session: attachments given but no artifact "
                    "storage registry is configured; dropping %d "
                    "attachment(s) for session %r",
                    len(body.attachments), session_id,
                )
                # G12-09: a persistent condition must not wedge every send
                # with a vision chip - report it: name the files the model
                # will not see.
                dropped.extend(
                    {"path": a.path, "reason": "no artifact storage registry configured"}
                    for a in body.attachments
                )
            else:
                workspace = await registry.get_workspace(workspace_id)
                artifact_store = await artifact_registry.get_default()
                extra_parts = await media_from_workspace_files(
                    workspace, artifact_store,
                    [a.path for a in body.attachments],
                    dropped=dropped,
                )
                if extra_parts:
                    extra_payload = {
                        "attachments": [a.path for a in body.attachments],
                    }

        deps = SessionWakeDeps(
            storage_provider=storage_provider,
            scheduler=scheduler,
            claim_engine=engine,
            workspace_registry=registry,
            event_bus=event_bus,
        )
        routing_receipt = (
            SessionWakeReceipt()
            if not body.tool_results
            and not body.external_tools
            and not body.attachments
            else None
        )
        row = await wake_session(
            workspace_id=workspace_id,
            session_id=session_id,
            instruction=body.instruction,
            # 01a08c08: this endpoint is the console/API "send a message"
            # action -- a live human (or a script acting on their behalf)
            # is the one re-engaging.
            human_intent=True,
            external_tools=body.external_tools,
            extra_parts=extra_parts,
            extra_payload=extra_payload,
            receipt=routing_receipt,
            deps=deps,
            by=by,
            trusted_responder_input=trusted_responder_input,
        )
        if routing_receipt is not None and routing_receipt.outcome == "queued":
            # The queue write can land just after the terminating turn's one
            # drain checkpoint read an empty queue. Nudge the exact same
            # queued-head realization the checkpoint uses; a still-busy or
            # paused session leaves the row in place, while an already-rested
            # session starts it now. The queued row remains the ownership
            # token, so concurrent nudges still deliver it at most once.
            from primer.session.dispatch import realize_queued_steer

            await realize_queued_steer(
                storage_provider=storage_provider,
                workspace_id=workspace_id,
                session_id=session_id,
                scheduler=scheduler,
                claim_engine=engine,
                workspace_registry=registry,
                event_bus=event_bus,
            )
            row = await sessions.get(session_id) or row
        # G12-09: the response names the dropped attachments (response-only,
        # like MainSessionOut.created): the send succeeded, the row is
        # intact, the named files just are not in the model's multimodal
        # input.
        return SteerSessionOut.model_validate(
            {**row.model_dump(), "dropped_attachments": dropped or None}
        )

    # 4. Pure-results body: the park is resumable; no new turn to trigger.
    return await sessions.get(session_id)


class RestartBody(BaseModel):
    """Body of ``POST /v1/workspaces/{id}/sessions/{sid}/restart``."""

    input: str | None = Field(
        default=None,
        description=(
            "Optional new initial input to invoke the re-opened session "
            "with. Omit to re-open and invoke with the existing queued "
            "state only."
        ),
    )


@sessions_router.post(
    "/workspaces/{workspace_id}/sessions/{session_id}/restart",
    response_model=WorkspaceSession,
    summary="Reset an ended session and re-invoke (reset-same-session + wake)",
    responses=common_responses(403, 404, 409, 422, 500),
)
@route_tool(scoped_id="workspace_sessions__restart_session")
async def restart_session_route(
    request: Request,
    body: RestartBody,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    scheduler=Depends(get_scheduler),
    engine=Depends(get_claim_engine),
    storage_provider=Depends(get_storage_provider),
    event_bus=Depends(get_event_bus),
) -> WorkspaceSession:
    """Re-open an ENDED session and invoke it (studio-agents-interact §5.3).

    A person's Restart: it reopens a session an operator cancelled, which no tool call or other message does. Access (P2 Task 3): full on the
    session's workspace (it inherits its access), before anything is touched; a stranger answers the session's missing-row text.
    """
    from primer.model.external_tool import ExternalToolCall
    from primer.session.enqueue import SessionWakeDeps
    from primer.session.external_tools import cancel_pending_external
    from primer.model.principal import PrincipalRef
    from primer.session.reset import SessionResetDeps, restart_session

    await _require_session(request, session_id, AccessLevel.FULL)

    # A restart discards the previous run's in-flight state; resolve any
    # audit rows a prior park left pending (a session that ENDED via
    # failure never went through the cancel route's sweep).
    await cancel_pending_external(
        call_storage=storage_provider.get_storage(ExternalToolCall),
        session_id=session_id,
        reason="session restarted",
    )

    return await restart_session(
        workspace_id=workspace_id,
        session_id=session_id,
        instruction=body.input,
        human_intent=True,  # 01a08c08: console/API restart action
        reset_deps=SessionResetDeps(
            storage_provider=storage_provider,
            workspace_registry=registry,
            event_bus=event_bus,
            claim_engine=engine,
        ),
        wake_deps=SessionWakeDeps(
            storage_provider=storage_provider,
            scheduler=scheduler,
            claim_engine=engine,
            workspace_registry=registry,
            event_bus=event_bus,
        ),
        # The person whose input starts the reopened turn (spec §13 Q1): the request's resolved actor.
        by=PrincipalRef.from_principal(request.state.actor) if getattr(request.state, "actor", None) is not None else None,
    )


@sessions_router.post(
    "/workspaces/{workspace_id}/sessions/{session_id}/interrupt",
    response_model=WorkspaceSession,
    summary="Stop the in-flight turn but keep the session alive",
    responses=common_responses(403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__interrupt_workspace_session",))
async def interrupt_session(
    request: Request,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    storage_provider=Depends(get_storage_provider),
    event_bus=Depends(get_event_bus),
) -> WorkspaceSession:
    """Stop (interrupt) the running turn without ending the session.

    RUNNING: flag ``interrupt_requested`` on the session row, then publish
    ``session:{sid}:cancel``. The worker running the turn stops it at its next wait for
    the model and lands the session in WAITING (alive). The bus message is the fast path
    (milliseconds); the flag is the durable one, which the worker re-reads every couple of
    seconds while the turn runs (``primer.session.dispatch._INTERRUPT_POLL_S``). So a publish
    that fails here is logged and counted but still answers 200: the Stop is delayed, not lost.
    Non-running: 200 no-op. ENDED: 409 (studio-agents-interact §4.4). PARKED (waiting on an
    approval, an answer or a timer): 409, and nothing is recorded, because no turn is running
    and a flag left on the row would kill the continuation after a later decision. RESUMABLE
    (the event fired and a worker is resuming the parked turn): 409 as well, with its own
    text, because a graph or subagent resume runs model calls inline. Access (P2 Task 3):
    full on the session's workspace (it inherits its access), before anything is recorded
    or published; a stranger answers the session's missing-row text.
    """
    from primer.workspace.session_factory import (
        SessionInterruptDeps,
        interrupt_session as _interrupt_session_helper,
    )

    await _require_session(request, session_id, AccessLevel.FULL)
    return await _interrupt_session_helper(
        workspace_id=workspace_id,
        session_id=session_id,
        deps=SessionInterruptDeps(storage_provider=storage_provider, event_bus=event_bus),
    )


class SessionAttachBody(BaseModel):
    """Body of ``POST /v1/workspaces/{id}/sessions/{sid}/attach``."""

    client_id: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description=(
            "Opaque per-tab client identifier. Re-posting with the same id "
            "is the heartbeat: it extends the TTL and leaves the "
            "attach-time high-water mark untouched."
        ),
    )


@sessions_router.post(
    "/workspaces/{workspace_id}/sessions/{session_id}/attach",
    summary="Attach a client to a session (also the heartbeat)",
    responses=common_responses(404, 422, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def attach_session(
    request: Request,
    body: SessionAttachBody = Body(...),
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """Register (or refresh) a live client attachment for this session.

    Turns STARTED while an attachment is live carry the client toolset
    (S3 spec section 4). ``attached_seq`` is the replay fence the caller
    must apply to delivery records: execute above it, render at or below.
    """
    await _require_workspace(request, workspace_id, AccessLevel.FULL)
    from primer.model.client_attachment import ClientAttachment
    from primer.session.attachment import ATTACH_TTL_SECONDS, attach_or_refresh

    sessions = storage_provider.get_storage(WorkspaceSession)
    row = await sessions.get(session_id)
    if row is None or row.workspace_id != workspace_id:
        raise NotFoundError(
            f"Session {session_id!r} does not exist on workspace "
            f"{workspace_id!r}"
        )
    att = await attach_or_refresh(
        storage_provider.get_storage(ClientAttachment),
        workspace_id=workspace_id,
        session_id=session_id,
        client_id=body.client_id,
        last_seq=row.last_seq,
    )
    return {
        "client_id": att.client_id,
        "attached_seq": att.attached_seq,
        "expires_at": att.expires_at.isoformat(),
        "ttl_seconds": ATTACH_TTL_SECONDS,
    }


@sessions_router.delete(
    "/workspaces/{workspace_id}/sessions/{session_id}/attach",
    summary="Detach a client from a session",
    responses=common_responses(404, 422, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def detach_session(
    request: Request,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    client_id: str = Query(..., min_length=1),
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """Best-effort detach. The TTL covers a client that never calls it."""
    await _require_workspace(request, workspace_id, AccessLevel.FULL)
    from primer.model.client_attachment import ClientAttachment
    from primer.session.attachment import detach

    sessions = storage_provider.get_storage(WorkspaceSession)
    row = await sessions.get(session_id)
    if row is None or row.workspace_id != workspace_id:
        raise NotFoundError(
            f"Session {session_id!r} does not exist on workspace "
            f"{workspace_id!r}"
        )
    removed = await detach(
        storage_provider.get_storage(ClientAttachment),
        session_id=session_id,
        client_id=client_id,
    )
    return {"detached": removed}


@sessions_router.delete(
    "/workspaces/{workspace_id}/sessions/{session_id}"
    "/pending_messages/{pending_id}",
    status_code=204,
    summary="Dismiss one queued follow-up steer",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="workspace_sessions__dismiss_pending_message")
async def dismiss_pending_message(
    request: Request,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    pending_id: str = Path(...),
    storage_provider=Depends(get_storage_provider),
) -> None:
    """Drop a queued steer before a turn realizes it.

    The console has offered this dismiss since the flag day (a failed
    turn otherwise leaves the queued follow-up parked forever), but the
    route never existed: the X on a queued chip threw client-side and
    the row was undismissable (BDD round 2, 2026-08-24).
    """
    from primer.model.workspace_session import PendingSessionMessage

    # Access (P2 Task 3): a dismiss drops a queued steer the session's next
    # turn would run: full on the session's workspace (it inherits its access).
    # The gate decides first, so a hidden session reads like an unknown one (final access review F12).
    row = await _require_session(request, session_id, AccessLevel.FULL)
    if row.workspace_id != workspace_id:
        raise NotFoundError(
            f"Session {session_id!r} does not exist on workspace "
            f"{workspace_id!r}"
        )
    storage = storage_provider.get_storage(PendingSessionMessage)
    pending = await storage.get(pending_id)
    if pending is None or pending.session_id != session_id:
        raise NotFoundError(
            f"Pending message {pending_id!r} does not exist on session "
            f"{session_id!r}"
        )
    await storage.delete(pending_id)


# ===========================================================================
# Files sub-resource
# ===========================================================================

files_router = APIRouter(tags=["workspace-files"])

# The runtime writes this at the workspace root so the backend can tell it is serving (``_wait_for_ready``). It is plumbing, not
# the user's file: hidden from the listings the way ``.state`` is. Only the root one: a file of that name below it is the user's.
_RUNTIME_READY_MARKER = ".runtime.ready"


def _is_runtime_marker(entry_path: str) -> bool:
    return posixpath.normpath(entry_path) == _RUNTIME_READY_MARKER


def _is_admin(user: Any) -> bool:
    """``require_user`` always yields a user on HTTP; an unknown caller
    (``None``) is not an admin: fail closed, as the tools do."""
    return user is not None and getattr(user, "role", None) == "admin"


async def _refuse_reserved_read(ws: Any, path: str, user: Any) -> None:
    """403 ``forbidden_role`` when a non-admin names a path in the runtime's
    ``.state`` / ``.tmp`` trees (A-22). Admins may read them, for debugging.
    The path is classified the way the backend resolves it."""
    if _is_admin(user):
        return
    # Resolved as the backend does, links included: ``ln -s .state x`` must not make ``x/...`` readable (W55d).
    tree = await reserved_tree_for_resolved(ws, path)
    if tree is not None:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "forbidden_role",
                "message": (
                    f"{path!r} is inside the workspace runtime's reserved "
                    f"{tree!r} tree; only an admin may read it"
                ),
            },
        )


def _visible_entries(ws: Any, entries: list, user: Any) -> list:
    """Drop entries inside the reserved trees for a non-admin."""
    if _is_admin(user):
        return entries
    trees = reserved_trees(ws)
    return [e for e in entries if reserved_tree(e.path, trees) is None]


_MAX_TREE_ITEMS = 5_000


@files_router.get(
    "/workspaces/{workspace_id}/files/tree",
    summary="Return a one-level directory tree",
    responses=common_responses(400, 404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def file_tree(
    request: Request,
    workspace_id: str = Path(...),
    path: str = Query(default=".", description="Workspace-relative path"),
    depth: int = Query(default=1, ge=1, description="Tree depth (only depth=1 is supported; deeper values are accepted but treated as 1)"),
    hidden: bool = Query(default=False, description="Include hidden entries (the runtime's .state and .tmp trees; admins only)"),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    user=Depends(require_user),
) -> dict:
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    ws = await registry.get_workspace(workspace_id)
    await _refuse_reserved_read(ws, path, user)
    # No origin decoration: with collection mounting retired, every entry
    # is workspace-native and nothing is collection-backed.
    # hidden=true never reveals the reserved trees to a non-admin.
    entries = _visible_entries(ws, await ws.list_files(path, recursive=False), user)
    # The runtime's own trees (.state, .tmp, or wherever the template moved them) and its ready marker are plumbing, not the user's files:
    # out of the default listing for an admin too (who may still ask for them with hidden=true), so a new workspace's tree can be empty.
    reserved = reserved_trees(ws)
    items = []
    for entry in entries:
        name = entry.path.rsplit("/", 1)[-1] if "/" in entry.path else entry.path
        if not hidden and (
            entry.path == ".state"
            or entry.path.endswith("/.state")
            or reserved_tree(entry.path, reserved) is not None
            or _is_runtime_marker(entry.path)
        ):
            continue
        items.append(
            {
                "name": name,
                "path": entry.path,
                "is_dir": entry.kind == "dir",
                "size_bytes": entry.size_bytes,
                "mtime": entry.modified_at.timestamp(),
                "mtime_iso": entry.modified_at.isoformat(),
                "origin": entry.origin,
            }
        )
    items.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"]))
    # A directory with tens of thousands of entries (node_modules, a data dir) is capped: directories first, then files by name, and the
    # response says so (``truncated``, ``total``) instead of dropping the rest silently; ``GET .../files`` pages the whole listing.
    total = len(items)
    return {"path": path, "items": items[:_MAX_TREE_ITEMS], "truncated": total > _MAX_TREE_ITEMS, "total": total}


_MAX_RECURSIVE_WALK_ENTRIES = 10_000


@files_router.get(
    "/workspaces/{workspace_id}/files",
    summary="List files at a workspace path",
    responses=common_responses(400, 404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__list_workspace_files",))
async def list_files(
    request: Request,
    workspace_id: str = Path(...),
    path: str = Query(default=".", description="Workspace-relative path"),
    recursive: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=2000),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    user=Depends(require_user),
) -> dict:
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    ws = await registry.get_workspace(workspace_id)
    await _refuse_reserved_read(ws, path, user)
    # No origin decoration: with collection mounting retired, every
    # entry is workspace-native and nothing is collection-backed.
    #
    # 01a0644b: recursive=True used to walk the ENTIRE subtree before
    # this route got a chance to slice it - expensive on a large
    # workspace (e.g. a vendored node_modules) regardless of how small
    # a page the caller actually asked for. max_entries bounds the walk
    # itself to just enough to satisfy this page (capped so a huge
    # offset can't still trigger an unbounded walk). This makes the
    # already-supported recursive=True finally safe to use for what it
    # was added for (e.g. the palette's cross-directory recent-files
    # group), no new endpoint or query param needed.
    #
    # Trade-off: when a tree has more entries than the walk cap, the
    # page is a bounded sample in filesystem traversal order (then
    # sorted among itself), not a mathematically exact slice of the
    # tree's true global alphabetical ordering - unavoidable without
    # walking (and therefore paying for) the whole tree regardless of
    # page size. Fine for "browse/recent", not a fit for bulk export
    # (download_archive already exists for that).
    #
    # One extra entry is walked on top of the page: the runtime's ready marker is dropped after the walk (it is plumbing, see
    # ``_is_runtime_marker``), and a walk capped at exactly offset+limit that met it would otherwise leave the page one entry short.
    max_entries = (
        min(offset + limit, _MAX_RECURSIVE_WALK_ENTRIES) + 1 if recursive else None
    )
    # A non-admin's recursive walk never enters the reserved trees (W55c): they would fill the capped walk with entries the page drops.
    entries = await ws.list_files(
        path, recursive=recursive, max_entries=max_entries, **({} if _is_admin(user) else {"skip_reserved": True}),
    )
    entries = [e for e in entries if not _is_runtime_marker(e.path)]
    # A recursive walk from the root descends into .state / .tmp: a
    # non-admin's page drops those entries (A-22), so it can come back
    # shorter than `limit` when they fill part of the capped walk.
    entries = _visible_entries(ws, entries, user)
    sliced = entries[offset : offset + limit]
    return {
        "items": [e.model_dump(mode="json") for e in sliced],
        "offset": offset,
        "length": len(sliced),
        "total": len(entries),
        "path": path,
    }


@files_router.get(
    "/workspaces/{workspace_id}/files/info",
    response_model=FileEntry,
    summary="Get info for a single file or directory",
    responses=common_responses(400, 404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__get_workspace_file_info",))
async def file_info(
    request: Request,
    workspace_id: str = Path(...),
    path: str = Query(..., description="Workspace-relative path"),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    user=Depends(require_user),
) -> FileEntry:
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    ws = await registry.get_workspace(workspace_id)
    await _refuse_reserved_read(ws, path, user)
    return await ws.file_info(path)


#: Serialises a file write's precondition check and the write itself, per (workspace, path) (W55b).
_FILE_WRITE_LOCKS = KeyedLock()


def _file_etag(entry) -> str:
    """The etag of a file as ``file_info`` reports it: the read serves it and the write's precondition compares against it (one formula)."""
    return hashlib.md5(f"{entry.modified_at.isoformat()}:{entry.size_bytes}".encode()).hexdigest()


@files_router.get(
    "/workspaces/{workspace_id}/files/read",
    response_model=FileReadResponse,
    summary="Read a file's content",
    responses=common_responses(400, 404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__read_workspace_file",))
async def read_file(
    request: Request,
    workspace_id: str = Path(...),
    path: str = Query(..., description="Workspace-relative path"),
    encoding: Literal["text", "base64"] = Query(
        default="text",
        description=(
            "How to encode the response payload. ``text`` UTF-8 decodes "
            "the bytes; ``base64`` returns the raw bytes as base64."
        ),
    ),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    user=Depends(require_user),
) -> FileReadResponse:
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    ws = await registry.get_workspace(workspace_id)
    await _refuse_reserved_read(ws, path, user)
    # The etag describes the file as it was BEFORE the bytes were read (review of workspaces, W55b): a write landing in between then makes the
    # client's etag stale (its own write is refused) instead of newer than the content it holds.
    entry = await ws.file_info(path)
    raw = await ws.read_file(path)
    if encoding == "text":
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BadRequestError(
                f"file at {path!r} is not valid UTF-8; request "
                "encoding=base64 instead"
            ) from exc
    else:
        content = base64.b64encode(raw).decode("ascii")
    mtime_iso = entry.modified_at.isoformat()
    mtime = entry.modified_at.timestamp()
    etag = _file_etag(entry)
    return FileReadResponse(
        path=path,
        encoding=encoding,
        content=content,
        size_bytes=len(raw),
        mtime=mtime,
        mtime_iso=mtime_iso,
        etag=etag,
    )


@files_router.get(
    "/workspaces/{workspace_id}/files/download",
    summary="Download a file's raw bytes",
    responses=common_responses(400, 404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def download_file(
    request: Request,
    workspace_id: str = Path(...),
    path: str = Query(..., description="Workspace-relative path"),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    user=Depends(require_user),
) -> StreamingResponse:
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    ws = await registry.get_workspace(workspace_id)
    await _refuse_reserved_read(ws, path, user)
    raw = await ws.read_file(path)

    async def _gen():
        yield raw

    filename = _safe_attachment_filename(path)
    return StreamingResponse(
        _gen(),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": _content_disposition(filename),
            "Content-Length": str(len(raw)),
        },
    )


@files_router.post(
    "/workspaces/{workspace_id}/files/dir",
    status_code=204,
    summary="Create a directory (and any missing parents)",
    responses=common_responses(400, 404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def make_dir(
    request: Request,
    workspace_id: str = Path(...),
    path: str = Query(..., description="Workspace-relative path"),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    scheduler=Depends(get_scheduler),
    event_bus=Depends(get_event_bus),
) -> None:
    await _require_workspace(request, workspace_id, AccessLevel.FULL)
    ws = await registry.get_workspace(workspace_id)
    await ws.make_dir(path)
    await wake_watchers_best_effort(workspace_id=workspace_id, path=path, scheduler=scheduler, event_bus=event_bus, event_type="created")


@files_router.delete(
    "/workspaces/{workspace_id}/files",
    status_code=204,
    summary="Delete a file or directory",
    responses=common_responses(400, 404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__delete_workspace_file",))
async def delete_file(
    request: Request,
    workspace_id: str = Path(...),
    path: str = Query(..., description="Workspace-relative path"),
    recursive: bool = Query(
        default=False,
        description="Delete a non-empty directory and all its contents",
    ),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    scheduler=Depends(get_scheduler),
    event_bus=Depends(get_event_bus),
) -> None:
    await _require_workspace(request, workspace_id, AccessLevel.FULL)
    ws = await registry.get_workspace(workspace_id)
    await ws.delete_file(path, recursive=recursive)
    await wake_watchers_best_effort(workspace_id=workspace_id, path=path, scheduler=scheduler, event_bus=event_bus, event_type="deleted")


@files_router.post(
    "/workspaces/{workspace_id}/files/move",
    status_code=204,
    summary="Move or rename a file or directory within the workspace",
    responses=common_responses(400, 404, 409, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def move_file(
    request: Request,
    workspace_id: str = Path(...),
    src: str = Query(..., description="Source workspace-relative path"),
    dst: str = Query(..., description="Destination workspace-relative path"),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    scheduler=Depends(get_scheduler),
    event_bus=Depends(get_event_bus),
) -> None:
    """Move / rename ``src`` to ``dst`` within one workspace.

    Query params ``src`` + ``dst`` mirror the other file endpoints' use of
    ``path``. The backend enforces the safety envelope (root-relative, no
    reserved-tree escape, no clobber of an existing ``dst``, no dir-into-its-
    own-descendant); violations surface as 400 / 404 / 409. Backends that do
    not implement move return 501.
    """
    await _require_workspace(request, workspace_id, AccessLevel.FULL)
    ws = await registry.get_workspace(workspace_id)
    try:
        await ws.move_file(src, dst)
    except NotImplementedError as exc:
        raise HTTPException(
            status_code=501,
            detail={
                "error": "not_implemented",
                "message": str(exc) or (
                    "move_file is not implemented for this workspace backend"
                ),
            },
        ) from exc
    # The source is gone and the destination is new: a session watching either path is woken.
    await wake_watchers_best_effort(workspace_id=workspace_id, path=src, scheduler=scheduler, event_bus=event_bus, event_type="deleted")
    await wake_watchers_best_effort(workspace_id=workspace_id, path=dst, scheduler=scheduler, event_bus=event_bus, event_type="created")


@files_router.put(
    "/workspaces/{workspace_id}/files",
    status_code=204,
    summary="Replace (or create) a file's contents",
    responses={
        **common_responses(400, 422, 500),
        412: {
            "model": ProblemDetails,
            "description": "Precondition Failed",
            "content": {PROBLEM_JSON_MEDIA_TYPE: {}},
        },
    },
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__write_workspace_file",))
async def write_file(
    request: Request,
    workspace_id: str = Path(...),
    path: str = Query(..., description="Workspace-relative path"),
    body: FileWriteBody = Body(...),
    etag: str | None = Query(
        default=None,
        description="Optimistic-concurrency etag from a prior read response",
    ),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    scheduler=Depends(get_scheduler),
    event_bus=Depends(get_event_bus),
) -> Response:
    await _require_workspace(request, workspace_id, AccessLevel.FULL)
    ws = await registry.get_workspace(workspace_id)
    if body.encoding == "text":
        try:
            raw = body.content.encode("utf-8")
        except UnicodeEncodeError as exc:
            # Lone surrogates and other unencodable characters arrive
            # via JSON `\uXXXX` escapes; reject as invalid input rather
            # than crashing the request.
            raise BadRequestError(
                f"text content is not valid UTF-8: {exc}"
            ) from exc
    else:
        try:
            raw = base64.b64decode(body.content, validate=True)
        except Exception as exc:  # noqa: BLE001 - base64.binascii.Error
            raise BadRequestError(f"invalid base64 content: {exc}") from exc
    if_unmodified_since_hdr = request.headers.get("if-unmodified-since")
    # Writes into the reserved trees are refused for everyone (the backend's
    # _refuse_reserved). Refuse BEFORE the precondition stat below, or
    # 404-vs-412 tells a caller whether a .state / .tmp file exists (A-22).
    reserved = await reserved_tree_for_resolved(ws, path)
    if reserved is not None:
        raise BadRequestError(
            f"refusing to mutate path inside reserved tree {reserved!r}: "
            f"{path!r}"
        )
    # The precondition check and the write are ONE step per (workspace, path): without the lock two editors holding one etag both passed the
    # check and both wrote (review of workspaces, W55b). In-process only (one event loop per API worker): another worker is not covered.
    async with _FILE_WRITE_LOCKS.acquire(f"{workspace_id}\0{path}"):
        if etag is not None or if_unmodified_since_hdr is not None:
            try:
                entry = await ws.file_info(path)
            except NotFoundError:
                entry = None
            if entry is not None:
                conflict = False
                if etag is not None:
                    if etag != _file_etag(entry):
                        conflict = True
                elif if_unmodified_since_hdr is not None:
                    try:
                        parsed_date = email.utils.parsedate_to_datetime(
                            if_unmodified_since_hdr
                        )
                        if entry.modified_at > parsed_date:
                            conflict = True
                    except Exception:  # noqa: BLE001 - ignore malformed header
                        pass
                if conflict:
                    problem = ProblemDetails(
                        type="/errors/precondition-failed",
                        title="Precondition Failed",
                        status=412,
                        detail="The file has been modified since the precondition was recorded.",
                        instance=request.url.path,
                    )
                    return JSONResponse(
                        status_code=412,
                        content=problem.model_dump(exclude_none=True),
                        media_type=PROBLEM_JSON_MEDIA_TYPE,
                    )
        await ws.write_file(path, raw)
    # Deterministically wake any watch_files-parked session in this workspace whose watched paths match the just-written file (the event-bus ->
    # YieldEventListener resume path; inotify stays as the backstop). Best-effort: a wake failure never fails the write itself.
    await wake_watchers_best_effort(
        workspace_id=workspace_id, path=path, scheduler=scheduler, event_bus=event_bus, event_type="modified",
    )
    return Response(status_code=204)


# ===========================================================================
# Log sub-resource
# ===========================================================================

log_router = APIRouter(tags=["workspace-log"])


@log_router.get(
    "/workspaces/{workspace_id}/log",
    summary="Workspace state-repo git log",
    responses=common_responses(404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def workspace_log(
    request: Request,
    workspace_id: str = Path(...),
    limit: int = Query(default=50, ge=1, le=500),
    with_files: bool = Query(
        default=False,
        description=(
            "Include per-file line deltas on each commit's `files`. Off by "
            "default because it widens the response; on the local backend it "
            "costs no extra git process (--numstat rides the same git log). "
            "Backends that cannot supply file data leave `files` null rather "
            "than empty -- null means unknown, not zero."
        ),
    ),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
) -> dict:
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    ws = await registry.get_workspace(workspace_id)
    commits = await ws.log(limit=limit, with_files=with_files)
    return {"commits": [c.model_dump(mode="json") for c in commits]}


@log_router.get(
    "/workspaces/{workspace_id}/commit/{sha}",
    summary="Show one commit: header + per-file unified diff",
    responses=common_responses(404, 422, 500, 501),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def workspace_show_commit(
    request: Request,
    workspace_id: str = Path(...),
    sha: str = Path(..., pattern=r"^[0-9a-fA-F]{7,64}$", description="Commit object name: 7 to 64 hexadecimal digits"),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
    user=Depends(require_user),
) -> dict:
    """Return the diff payload for a single commit in the workspace
    state repo. The returned shape is
    ``{sha, subject, body, parent, files: [{path, status, patch}]}``.

    The state repo IS the ``.state`` tree (every path in it is runtime
    state: transcripts with any legacy traceback, session.json,
    mounts.json), so a non-admin gets the header with ``files: []`` and
    ``files_hidden: true`` (A-22). Admins get the full diff.
    """
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    ws = await registry.get_workspace(workspace_id)
    state_repo = ws.state_repo
    show = getattr(state_repo, "show_commit", None) if state_repo else None
    if show is None:
        raise HTTPException(
            status_code=501,
            detail={
                "error": "not_implemented",
                "message": (
                    "Backend does not expose a state-repo show_commit "
                    "hook. Upgrade the backend to support diff inspection."
                ),
            },
        )
    try:
        detail = await show(sha)
    except FileNotFoundError as exc:
        raise NotFoundError(str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(
            status_code=501,
            detail={"error": "not_implemented", "message": str(exc)},
        ) from exc
    if not _is_admin(user):
        detail = {**detail, "files": [], "files_hidden": True}
    return detail


# ===========================================================================
# Yields pending sub-resource (Studio A3)
# ===========================================================================

yields_pending_router = APIRouter(tags=["workspace-yields"])


def _extract_yield_kind(tool_name: str) -> str:
    """Map the internal ``tool_name`` stored in the parked_state blob to the
    human-facing ``kind`` field exposed in the API response.

    * ``_approval`` → ``"approval"`` (tool-approval gate)
    * everything else is returned verbatim (``ask_user``, ``watch_files``,
      ``sleep``, ``invoke_graph``, …).
    """
    if tool_name == "_approval":
        return "approval"
    return tool_name


def _extract_yield_prompt(tool_name: str, metadata: dict) -> str:
    """Return the best human-facing description for a parked yield.

    ``metadata`` is ``blob["yielded"]["resume_metadata"]`` (or ``{}``).

    Per-kind extraction:
    * ``ask_user``   → the ``prompt`` string the agent emitted.
    * ``_approval``  → ``original_call.name`` (the tool awaiting approval).
    * ``watch_files``→ the watched paths joined as a comma-separated string.
    * ``sleep``      → ``"<N>s"`` from ``requested_seconds``.
    * others         → empty string (callers may flag as unknown).
    """
    if tool_name == "ask_user":
        return str(metadata.get("prompt") or "")
    if tool_name == "_approval":
        original = metadata.get("original_call") or {}
        return str(original.get("name") or "")
    if tool_name == "watch_files":
        paths = metadata.get("paths") or []
        return ", ".join(str(p) for p in paths)
    if tool_name == "sleep":
        secs = metadata.get("requested_seconds")
        if secs is not None:
            return f"{secs}s"
        return ""
    return ""


def _tool_call_id_from_blob(blob: dict) -> str | None:
    """Resolve the tool_call_id from a raw parked_state blob.

    Mirrors the logic in ``yields.py::_tool_call_id_for``: top-level key
    first, then fallback into ``yielded.resume_metadata``.
    """
    tcid = blob.get("tool_call_id")
    if tcid:
        return str(tcid)
    yielded = blob.get("yielded") or {}
    meta = yielded.get("resume_metadata") or {}
    tcid = meta.get("tool_call_id")
    return str(tcid) if tcid else None


@yields_pending_router.get(
    "/workspaces/{workspace_id}/yields/pending",
    summary="Aggregated pending yields across all sessions (Studio Action Required)",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="workspace_yields__list_pending_yields")
async def list_pending_yields(
    request: Request,
    workspace_id: str = Path(..., description="Workspace id"),
    session_storage=Depends(get_session_storage),
) -> dict:
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    """Return every pending yield across **all** parked sessions in the
    workspace.

    Drives the Studio right-sidebar "Action Required" panel on load;
    live deltas arrive via ``yielded``/``done`` tap events.

    Response shape::

        {
            "items": [
                {
                    "session_id": str,
                    "kind": "ask_user" | "approval" | "watch_files" | "sleep" | …,
                    "prompt": str,           # human-facing description
                    "tool_call_id": str | null,
                    "parked_at": str | null  # ISO-8601
                },
                …
            ]
        }

    Only sessions with ``parked_status == "parked"`` are included; running
    and ended sessions are excluded. Sessions from other workspaces are never
    returned.
    """
    from primer.model.storage import OffsetPage
    from primer.storage.q import Q
    from primer.model.workspace_session import WorkspaceSession

    predicate = (
        Q(WorkspaceSession)
        .where("workspace_id", workspace_id)
        .where("parked_status", "parked")
        .build()
    )

    items = []
    offset = 0
    page_size = 200
    while True:
        resp = await session_storage.find(
            predicate,
            OffsetPage(offset=offset, length=page_size),
        )
        for sess in resp.items:
            blob: dict = sess.parked_state or {}
            yielded_blob: dict = blob.get("yielded") or {}
            tool_name: str = yielded_blob.get("tool_name") or ""
            metadata: dict = yielded_blob.get("resume_metadata") or {}

            kind = _extract_yield_kind(tool_name)
            prompt = _extract_yield_prompt(tool_name, metadata)
            tcid = _tool_call_id_from_blob(blob)
            parked_at = (
                sess.parked_at.isoformat() if sess.parked_at is not None else None
            )

            items.append(
                {
                    "session_id": sess.id,
                    "kind": kind,
                    "prompt": prompt,
                    "tool_call_id": tcid,
                    # The id of THIS gate, sent back with the decision (C-033); None for a park from before gates had ids.
                    "gate_id": gate_id_of(metadata),
                    "parked_at": parked_at,
                    # Who may decide (P6 approver routing); None = anyone.
                    "approvers": metadata.get("approvers"),
                    # The literal gated call, so the decision card can
                    # show the command being judged (design section 8:
                    # never a free-text question). BDD pass 2026-08-24.
                    "resume_metadata": {
                        "original_call": metadata.get("original_call"),
                        # UX reconcile wave 5: an ask_user park stamps this
                        # at yield time (_system_tools.py) and the
                        # dedicated ask_user/pending route already returns
                        # it (AskUserPendingResponse.response_schema) -
                        # this route dropped it, so a card built from the
                        # aggregate list could never offer discrete answer
                        # options, only free text.
                        "response_schema": metadata.get("response_schema"),
                        # A choices question: the card draws the
                        # options and posts the {choices, other} answer the
                        # respond route validates (primer/model/ask_choices.py).
                        "choices": metadata.get("choices"),
                        "multiple": metadata.get("multiple"),
                        "allow_other": metadata.get("allow_other"),
                    },
                }
            )
        if len(resp.items) < page_size:
            break
        offset += page_size

    return {"items": items}


# The Inbox row says what it is waiting on (console review C-033). An approval carries the tool and a short preview of its decisive
# arguments, so a card (above all the phone's inline Approve) never asks for a decision on a call it does not describe; the other kinds
# carry the question or the wait. Previews are bounded: this route is polled by every open console.
#
# The preview is SHOULDER-SURFING protection, not access control: it keeps a credential from being drawn on a screen without anyone
# asking (the phone card shows values to the person deciding, so they are scrubbed; the desktop rail, drawn in every open console, shows
# only the tool and the argument NAMES: ``argument_keys``). It does not stop anyone who may read the call: "show all" and the session's
# own pending-yields route return the whole of it. A scrubber is a heuristic, so it errs towards hiding: a false positive costs a "show
# all", a false negative leaks a key.
_ATTENTION_TEXT_CHARS = 240
_ATTENTION_ARG_CHARS = 80
_ATTENTION_KEY_COUNT = 12
_ATTENTION_KEY_CHARS = 40
# The arguments that say WHAT a call acts on, in the order they lead the preview.
_LEAD_ARG_KEYS = ("path", "file_path", "filepath", "command", "cmd", "url", "target", "name", "id", "query")
# Arguments that are payload, not target: counted as "<N chars>" instead of shipped.
_BULKY_ARG_KEYS = frozenset({"content", "contents", "text", "body", "data", "new_string", "old_string", "patch", "diff", "input"})
# An argument whose NAME looks like a credential is never shown in a preview, at any depth. A broad match on purpose (it also catches
# "author"). "key" is a whole word (key, api_key, ssh-key; not keyword or monkey); "session_id" is a target, "session_token" is not.
_SECRET_ARG_KEY = re.compile(
    r"secret|token|passw|passphrase|(?<![a-z])(?:pwd|pass|pw|pswd)(?![a-z])|(?-i:(?<=[a-z0-9])(?:Pass|Pw|Pwd|Pswd)(?![a-z]))"
    r"|api[_-]?key|access[_-]?key|private[_-]?key|authoriz|auth|credential|cookie"
    r"|session[_-]?(?:token|key|cookie|secret)|sessionid|(?:^|[^a-z0-9])key(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_REDACTED = "<redacted>"
# A match starts where a whitespace run starts: a bare leading \\s* rescans the rest of the run from every space in it (quadratic).
_LINE_BREAKS = re.compile("(?<!\\s)\\s*[\\r\\n\\t\\v\\f\\u2028\\u2029\\u0085]+\\s*")
_REDACT_MAX_TEXT = 2000
_PROMPT_SCAN_CHARS = 1000          # an ask/wait prompt is cut to this BEFORE it is scrubbed (only 240 characters are ever shown)

# "pass", "pw" and "pswd" are credentials only as a whole name component (DB_PASS, login-pw, --pass), never inside another word (bypass, compass,
# passenger): a letter on either side means it is part of a longer word. A camelCase component counts too (dbPass, adminPw, rootPwd, sshPass: a capital
# right after a lowercase letter or a digit, case-sensitive inside the case-insensitive pattern, so "Bypass" and "trespass" stay words).
_SECRET_WORDS = (
    r"(?:secret|token|passw\w*|passphrase|pwd|(?<![A-Za-z])(?:pass|pw|pswd)(?![A-Za-z])|(?-i:(?<=[a-z0-9])(?:Pass|Pw|Pwd|Pswd)(?![a-z]))"
    r"|api[_-]?key|access[_-]?key|private[_-]?key|authoriz\w*|credential\w*|cookie)"
)
# "api_key=abc", "Authorization: Bearer abc", '"password": "x"', "?token=abc&": the value after a secret-looking name.
#
# LINEAR on purpose (the first version was quadratic: `token` x 8000 took seconds). The name is matched once per run of name characters (the
# lookbehind stops a start after every `.` or `-`), and its secret word is found inside an ATOMIC group, so a name that has the word but no `=` or `:`
# after it is abandoned instead of being retried at every other occurrence of the word.
_SECRET_ASSIGNMENT = re.compile(
    r"(?P<lead>(?<![\w.\-])(?>[\w.\-]*?" + _SECRET_WORDS + r"[\w.\-]*+)[\"']?\s*[=:]\s*)"
    r"(?:(?:bearer|basic|digest)\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;&\"'<>]+)",
    re.IGNORECASE,
)
# "--password hunter2", "--api-key abc", "--key abc": the word after a secret-looking flag.
_SECRET_FLAG = re.compile(
    r"(?P<lead>(?<![\w\-])--?(?>[\w\-]*?" + _SECRET_WORDS + r"[\w\-]*+|key)\s+)(?!-)(?:\"[^\"]*\"|'[^']*'|[^\s\"'<>]+)",
    re.IGNORECASE,
)
# "mysql -u root -phunter2 db": mysql's -p takes its password ATTACHED (a separate word would be the database), so after a mysql-family command
# (mysql, mysqldump, mysqladmin, mariadb, mariadb-dump, ...: the command NAME is case-insensitive, the flag is NOT, because -P is the port) an attached
# -p<value> is a password, digits included. Only after such a command: ssh -p22, nc -p80 and find -print are not. At most 32 words between the command and the
# flag and none of them a command separator, so the scan is bounded and ends at "&&", ";" and "|". Known false positives, accepted (a click on "Show all"):
# "find /var/lib/mysql -print" and "docker run -p3306:3306 mysql" read -p as the password.
_MYSQL_ATTACHED_PASSWORD = re.compile(
    r"(?P<lead>(?<![\w\-])(?i:mysql|mariadb)[\w\-]*(?:\s+[^\s;&|]+){0,32}?\s+-p)(?=\S)(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)",
)
# The same flag behind ONE quote: the line wraps a spaced word in single quotes ('-pcorrect horse' in an argv list), so the password is the rest of the quote. A SECOND pass,
# after the one above and not a looser version of it: a quoted word that merely starts with -p (LIKE '-p%', -w '-price > 0') is a decoy, and when it ended the match of the
# first rule re.sub resumed after it and a real -phunter2 further on was shown. Here the match stops at the closing quote, so a decoy costs one quote, not the rest of the command.
_MYSQL_QUOTED_FLAG_PASSWORD = re.compile(
    r"(?P<lead>(?<![\w\-])(?i:mysql|mariadb)[\w\-]*(?:\s+[^\s;&|]+){0,32}?\s+'-p)(?=[^\s'])[^']*'?",
)
# "curl -u admin:hunter2", "-uadmin:hunter2", "-u :hunter2", "-U user:pass" (short for --proxy-user), "--user admin:hunter2", "--user=admin:hunter2",
# "--proxy-user ...": a user:password pair after the flag, quoted ("-u 'deploy:correct horse'") or not, with the user empty, attached or numeric. A match
# starts only after whitespace, a quote, "=" or the start of the text, and every run is bounded by the next separator or quote with no nested quantifier
# (possessive), so it is linear; "=" is not allowed in the user part, which made the first version quadratic on "-u=" repeated. Without a colon the tool
# prompts (curl -u admin), and a value of the form digits:digits is a uid:gid (docker run -u 1000:1000), so neither is a credential. Accepted false
# positive: "docker run -u root:root" reads as user:password.
_USER_PASSWORD_FLAG = re.compile(
    r"(?P<lead>(?<![^\s'\"=])(?:-[uU]|--(?:proxy-)?user)(?:\s+|=)?)"
    r"(?:\"(?!\d+:\d+\")[^\":]*+:[^\"]*+\"|'(?!\d+:\d+')[^':]*+:[^']*+'|(?!\d+:\d+(?:\s|$))[^\s:'\"<>=]*+:[^\s'\"<>]+)",
)
_BEARER = re.compile(r"\b(bearer)\s+[^\s'\"<>]+", re.IGNORECASE)
# "Basic" is also a plain word ("basic Authentication"): only a base64-looking word after it is a credential, one with a digit, padding, "+" or "/", or a
# capital after its first letter. Case-insensitive for the word alone: under re.IGNORECASE the [A-Z] would match any letter and every word would qualify.
_BASIC = re.compile(r"\b((?i:basic))\s+(?=[A-Za-z0-9+/_\-]*[0-9=+/]|[A-Za-z0-9+/_\-]+[A-Z])[A-Za-z0-9+/_\-]{6,}={0,2}")
_URL_USERINFO = re.compile(r"(?<=://)[^/\s:@'\"<>]+:[^/\s@'\"<>]*@")
_SECRET_TOKEN_SHAPES = re.compile(
    r"\bsk-[A-Za-z0-9_\-]{8,}|\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{8,}|\bxox[a-z]-[A-Za-z0-9\-]{8,}|\b(?:AKIA|ASIA)[0-9A-Z]{12,}"
    r"|(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}(?:\.[A-Za-z0-9_\-]*)?",
)
# A run of more than 32 base64/hex-looking characters is a blob (a key, a signature, a digest); a UUID and a plain word are not.
_BLOB = re.compile(r"[A-Za-z0-9+_=\-]{33,}")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_HEX = re.compile(r"[0-9a-fA-F]+")


def _cut(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters, ending in an ellipsis when it was cut."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _one_line(text: str) -> str:
    """Line breaks (including U+2028, U+2029 and U+0085) and tabs collapsed to a single space, so a multi-line value cannot pose as
    several arguments."""
    return _LINE_BREAKS.sub(" ", text)


def _bounded(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters, never ending on the front half of a token: a cut that lands inside a word goes back to
    the whitespace before it (a 64-character digest cut after 21 is too short for the blob rule and would be drawn). One token longer than the
    limit keeps its head, which is all there is."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    if text[limit].isspace():
        return head
    i = len(head) - 1
    while i >= 0 and not head[i].isspace():
        i -= 1
    return head[:i] if i > 0 else head


def _open_quote(text: str) -> str:
    """The quote character ``text`` ends inside, or ``""``: ``password='correct horse`` ends inside ``'``, ``echo 'a b'`` inside none. A quote opens at the start, after a character
    that is not a letter or a digit (``=``, a space, ``:``, ``(``) or directly after a short flag (``-p'..'``, ``-u'..'``), so the apostrophe of ``don't`` opens nothing; inside a
    quote the other kind is just text. One linear pass."""
    quote = ""
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"" and (
            index == 0 or not text[index - 1].isalnum() or (index >= 2 and text[index - 2] == "-" and (index == 2 or not text[index - 3].isalnum()))
        ):
            quote = char
    return quote


def _hidden(piece: str, mark: "str | None") -> str:
    """What a rule leaves of a piece it hides: ``<redacted>``, or, for the marking scrub, as many ``mark`` characters as the piece had."""
    return _REDACTED if mark is None else mark * len(piece)


def _hide_after_lead(match: "re.Match[str]", mark: "str | None") -> str:
    lead = match.group("lead")
    return lead + _hidden(match.group(0)[len(lead) :], mark)


def _hide_after_word(match: "re.Match[str]", mark: "str | None") -> str:
    """``Bearer x``: the word stays, the gap after it stays (a plain space for the plain scrub), the credential goes."""
    head = match.group(1)
    rest = match.group(0)[len(head) :]
    token = rest.lstrip()
    return head + (" " if mark is None else rest[: len(rest) - len(token)]) + _hidden(token, mark)


def _blob_or_text(match: "re.Match[str]", mark: "str | None" = None) -> str:
    run = match.group(0)
    if _UUID.fullmatch(run):
        return run
    looks_encoded = _HEX.fullmatch(run) or (re.search(r"\d", run) and re.search(r"[A-Za-z]", run))
    return _hidden(run, mark) if looks_encoded else run


def _scrub_text(text: str, mark: "str | None" = None) -> str:
    """``text`` with every secret-shaped piece replaced: a value after a secret-looking name or flag, a mysql ``-p`` password, a ``user:password``
    after ``-u``/``--user``, a bearer or basic credential, URL userinfo, a well-known token prefix (sk-, ghp_, gho_, xox?-, AKIA, a JWT) and any
    long base64 or hex run.

    With ``mark`` (one character) each piece is replaced by as many marks as it had instead of ``<redacted>``: the result has the length of ``text``, so
    WHERE the marks fall says which characters a rule hid (``_redact_command_line`` reads them per word).

    The marks are the plain scrub's replacements. A later rule sees a mark where the plain scrub shows ``<redacted>`` (which no rule matches), so the marking scrub may mark MORE
    than the plain scrub hides: once ``token:value`` is hidden, ``-utoken:value`` is still a user part with a password to a rule that sees marks. A line the plain scrub
    changes has at least one mark; the marks are not the plain scrub's replacements position for position (``tests/api/test_inbox_preview_argv_lists.py`` pins both)."""
    text = _SECRET_ASSIGNMENT.sub(lambda m: _hide_after_lead(m, mark), text)
    text = _SECRET_FLAG.sub(lambda m: _hide_after_lead(m, mark), text)
    text = _MYSQL_ATTACHED_PASSWORD.sub(lambda m: _hide_after_lead(m, mark), text)
    text = _MYSQL_QUOTED_FLAG_PASSWORD.sub(lambda m: _hide_after_lead(m, mark), text)
    text = _USER_PASSWORD_FLAG.sub(lambda m: _hide_after_lead(m, mark), text)
    text = _BEARER.sub(lambda m: _hide_after_word(m, mark), text)
    text = _BASIC.sub(lambda m: _hide_after_word(m, mark), text)
    text = _URL_USERINFO.sub(lambda m: _hidden(m.group(0)[:-1], mark) + "@", text)
    text = _SECRET_TOKEN_SHAPES.sub(lambda m: _hidden(m.group(0), mark), text)
    return _BLOB.sub(lambda m: _blob_or_text(m, mark), text)


def _display_name(key: Any) -> str:
    """An argument NAME as the preview may show it: cut before it is scrubbed (a name can be anything), scrubbed like a value (a token used as
    a key must not show in the line or in the rail's list of names), then one line and short."""
    return _cut(_one_line(_scrub_text(str(key)[:_NAME_SCAN_CHARS])), _ATTENTION_KEY_CHARS)


def _attention_prompt(prompt: Any) -> str:
    """The question or wait of an ask or parked row as the Inbox shows it: cut to ``_PROMPT_SCAN_CHARS`` BEFORE it is scrubbed (it is
    unbounded text from a tool; scrubbing all of it blocked the event loop), scrubbed, one line, and cut to what is drawn."""
    return _cut(_one_line(_scrub_text(_bounded(str(prompt), _PROMPT_SCAN_CHARS))), _ATTENTION_TEXT_CHARS)


def _chars_of(value: Any) -> str:
    """The size of a payload argument for its ``<N chars>`` stand-in; a structure too deep to measure is "many"."""
    if isinstance(value, str):
        return str(len(value))
    try:
        return str(len(json.dumps(value, ensure_ascii=False, default=str)))
    except (ValueError, TypeError, RecursionError):
        return "many"


def _pair_names_a_secret(mapping: dict) -> bool:
    """Whether ``mapping`` is a name/value pair (``{"name": "DB_PASSWORD", "value": ...}``) whose name is a secret, so its value must not show."""
    return any(
        isinstance(inner, str) and _SECRET_ARG_KEY.search(inner[:_NAME_SCAN_CHARS])
        for key, inner in itertools.islice(mapping.items(), _REDACT_MAX_ITEMS)
        if str(key)[:_NAME_SCAN_CHARS].lower() in _PAIR_NAME_KEYS
    )


# The words of a command line are joined with U+001F (the unit separator) for the LINE pass. It is whitespace to every rule (``str.isspace()``, so ``\\s`` and ``\\b`` see a gap).
# A word with whitespace and no quote is wrapped in single quotes in the line (so ``-u 'deploy:correct horse'`` is one value); a quote character inside a word with no
# whitespace is swapped for a private-use stand-in in the line (so a ``'`` in the middle of a secret, ``abc'hunter2``, does not end the value the unquoted alternatives
# match); a word with both is an inner command line (``sh -c "..."``) and enters the line as it is. A word that is a structure (an object, a list, a JSON document) was
# walked key by key: it enters the line as one opaque stand-in, so its position still counts and its text is not scanned twice. The line is scrubbed with a MARK (see
# ``_scrub_text``), and the marks are read per word; nothing of the line is ever shown.
_WORD_SEP = "\x1f"
_OPAQUE_WORD = "\ue002"
_LINE_MARK = "\ue003"
_QUOTES_HIDDEN = str.maketrans({"'": "\ue000", '"': "\ue001"})
_WHITESPACE = re.compile(r"\s")


def _line_word(text: str) -> "tuple[str, bool]":
    """``text`` as it enters the line, and whether it was wrapped in quotes (the wrapping is cut off again to line the word up with itself alone; a swapped quote keeps its place).

    A word with spaces and no quote is wrapped so it stays ONE value (``-u 'deploy:correct horse'``), whatever it starts with: ``_SECRET_FLAG`` refuses a value that starts with a
    dash (``(?!-)``, ``--password --verbose`` is two flags), and the quote is what lets ``--password '-p4ss word'`` through. A flag with its value attached
    (``'-pcorrect horse'``) is found by the mysql rule, which sees a ``-p`` behind the quote."""
    quoted = "'" in text or '"' in text
    spaced = _WHITESPACE.search(text) is not None
    if spaced and not quoted:
        return f"'{text}'", True
    if quoted and not spaced and "\ue000" not in text and "\ue001" not in text:
        return text.translate(_QUOTES_HIDDEN), False
    return text, False


def _is_command_line(members: "list | tuple") -> bool:
    """Whether ``members`` reads as the words of ONE command: at least two of them and at least one a string (among the first ``_REDACT_MAX_ITEMS``, the only ones ever looked at).
    Numbers, ``None``, booleans, objects and lists are words too: an object between a flag and its value must not hide the pair from the rules. A list of one has no program word
    for a flag rule to hang on, and a list with no string in it holds no text to scrub as a command."""
    if len(members) < 2:
        return False
    return any(isinstance(m, str) for m in itertools.islice(members, _REDACT_MAX_ITEMS))


def _adds_marks(found: str, alone: str) -> bool:
    """Whether the line marked a character of a word that the word alone does not mark. A line that marks LESS than the word alone adds nothing (the floor already hides
    what the word alone shows a rule); lengths that differ cannot be compared, so they count as an addition."""
    if found == alone:
        return False
    return len(found) != len(alone) or any(f == _LINE_MARK and a != _LINE_MARK for f, a in zip(found, alone, strict=True))


def _redact_command_line(members: "list | tuple", depth: int, budget: "list[int]") -> tuple[Any, bool]:
    """A list of words scrubbed as the command line it is: ``["mysql", "-u", "root", "-phunter2"]``.

    The flag rules (``-p<value>`` after mysql, ``-u user:password``, ``--pass value``, ``Bearer value``) read TEXT, so walking the members one by one showed each rule a single
    word and none of them matched. Safe by construction: the result is always a LIST with one entry per word, and an entry is only ever

    * the FLOOR: what ``_redact`` gives the member on its own, exactly as the member-by-member walk always did (a string by ``_scrub_text``, a JSON document or an object or
      list by the walk, a number as it is), or
    * the literal ``<redacted>``.

    The second happens when the LINE finds something in the word that the word alone does not: the ORIGINAL words (not the floors: a half-hidden word would leave a residue
    the rules cannot match) are joined into one line and scrubbed ONCE with a length-preserving mark, and a word with a mark on a character that its own text does not get
    alone is hidden whole. Text derived from the line is never shown, so whatever the line pass does, the result hides at least what the floor hides. A word the line pass finds the
    same things in as the word alone (``sh -c "export DB_PASSWORD=x; run"``) keeps its floor, with the secret replaced and the rest readable.

    Bounded by construction, from constants: at most ``_REDACT_MAX_ITEMS`` words, and only as many as fit in ``_REDACT_MAX_TEXT`` characters of line (the rest are counted in a final
    ``<N more>``: what is not looked at is not shown); every word's text is cut to ``_REDACT_MAX_TEXT`` first, and everything handed to the scrubber (the floor's text, the word
    alone, the line) is charged to ``budget`` as a string's is. Nothing is expanded or re-serialised, so no input can make the work grow.
    """
    shown: list[Any] = []                                    # per word taken: its floor
    words: list[tuple[int, int, bool, str]] = []             # per word taken: its span in the line, whether the line wrapped it in quotes, and what the scrub finds in it ALONE
    pieces: list[str] = []
    length = 0
    changed = False
    for member in members:
        if len(shown) >= _REDACT_MAX_ITEMS or budget[0] - _REDACT_MEMBER_COST <= 0:
            break
        if isinstance(member, str):
            text = _bounded(member, min(_REDACT_MAX_TEXT, budget[0] - _REDACT_MEMBER_COST))      # the text _redact is about to look at
            text = _OPAQUE_WORD if _parse_container(text) is not None else text
        elif isinstance(member, (dict, list, tuple)):
            text = _OPAQUE_WORD
        else:
            text = json.dumps(member, default=str)[:_NAME_SCAN_CHARS]
        word, wrapped = _line_word(text)
        start = length + 1 if pieces else 0
        if start + len(word) > _REDACT_MAX_TEXT:
            if pieces:
                break
            word, wrapped = text, False         # the first word alone is at most the ceiling: it never needs its dress
        budget[0] -= _REDACT_MEMBER_COST
        value, inner_changed = _redact(member, depth + 1, budget)
        budget[0] -= len(text) + len(word) + 1                # the word alone and its place in the line
        shown.append(value)
        pieces.append(word)
        words.append((start, start + len(word), wrapped, _scrub_text(text, _LINE_MARK)))
        length = start + len(word)
        changed = changed or inner_changed
    marked = _scrub_text(_WORD_SEP.join(pieces), _LINE_MARK)
    for index, (start, end, wrapped, alone) in enumerate(words):
        found = marked[start:end]
        if _adds_marks(found[1:-1] if wrapped else found, alone):
            shown[index], changed = _REDACTED, True
    left_out = len(members) - len(shown)
    if left_out:
        shown.append(f"<{left_out} more>")
        changed = True
    return shown, changed


def _redact(value: Any, depth: int = 0, budget: "list[int] | None" = None) -> tuple[Any, bool]:
    """``value`` with every secret in it replaced, and whether anything was.

    Secret-looking KEY names at any depth, a name/value pair (``{"name": "Authorization", "value": ...}``, ``["Authorization", ...]``)
    whose name is secret, a JSON document inside a string at any depth, secret-shaped text in any string (see ``_scrub_text``), a list of
    words scrubbed as the command line it is (see ``_redact_command_line``), and a credential used as a NAME. Bounded by constants: nothing past ``_REDACT_MAX_DEPTH`` levels, ``_REDACT_MAX_ITEMS`` members (a cut
    container ends in a "<N more>" marker), ``_REDACT_MAX_TEXT`` characters of one string, or ``budget`` (a one-element list holding the
    characters one walk may still look at; callers walking several values share one) is looked at, and what is not looked at is hidden.
    """
    if budget is None:
        budget = [_REDACT_BUDGET]
    if isinstance(value, dict):
        if depth > _REDACT_MAX_DEPTH:
            return _REDACTED, True
        pair_names_a_secret = _pair_names_a_secret(value)
        out: dict[Any, Any] = {}
        changed = False
        for index, (key, inner) in enumerate(value.items()):
            if index >= _REDACT_MAX_ITEMS or budget[0] <= 0:
                out["..."] = f"<{len(value) - index} more>"
                changed = True
                break
            budget[0] -= _REDACT_MEMBER_COST
            name = str(key)[:_NAME_SCAN_CHARS]
            shown = _display_name(key)
            if shown != key:                      # a credential used as a name, or a name cut short: the original text must not be passed on
                changed = True
            if _SECRET_ARG_KEY.search(name) or (pair_names_a_secret and name.lower() in _PAIR_VALUE_KEYS):
                out[shown], changed = _REDACTED, True
            else:
                out[shown], inner_changed = _redact(inner, depth + 1, budget)
                changed = changed or inner_changed
        return out, changed
    if isinstance(value, (list, tuple)):
        if depth > _REDACT_MAX_DEPTH:
            return _REDACTED, True
        if len(value) == 2 and isinstance(value[0], str) and _SECRET_ARG_KEY.search(value[0][:_NAME_SCAN_CHARS]):
            return [_display_name(value[0]), _REDACTED], True
        if _is_command_line(value):
            return _redact_command_line(value, depth, budget)
        items: list[Any] = []
        changed = False
        for index, member in enumerate(value):
            if index >= _REDACT_MAX_ITEMS or budget[0] <= 0:
                items.append(f"<{len(value) - index} more>")
                changed = True
                break
            budget[0] -= _REDACT_MEMBER_COST
            inner, inner_changed = _redact(member, depth + 1, budget)
            items.append(inner)
            changed = changed or inner_changed
        return items, changed
    if isinstance(value, str):
        if depth > _REDACT_MAX_DEPTH or budget[0] <= 0:
            return _REDACTED, True
        limit = min(_REDACT_MAX_TEXT, budget[0])
        text = _bounded(value, limit)
        capped = len(text) < len(value)
        budget[0] -= len(text)
        if capped and limit < _REDACT_MAX_TEXT and not value[len(text)].isspace():
            # A token the BUDGET cut in two: its head is too short for the blob rule to know it (a 64-character digest cut after 18 was previewed), so it is not drawn.
            # A cut at a space keeps the whole tokens before it, and the ceiling is different: it leaves the blob rule 2000 characters to work with.
            return _REDACTED, True
        document = _parse_container(text)
        if document is not None:
            inner, changed = _redact(document, depth + 1, budget)
            return (json.dumps(inner, ensure_ascii=False, default=str) if changed else text), changed or capped
        # AFTER the document check, as on main: the scan for an open quote does not know JSON escapes, so a document with an escaped quote in a value ('{"auth": "s3cret",
        # "m": "a\" "}') looks like a quote that never closed, and scrubbing it as text hides nothing its key names say.
        quote = _open_quote(text) if capped else ""
        if quote:
            # A cut that ends inside an open quote (password='correct horse battery' cut at its inner space): nothing closes the quote for the rules, so the first word of a quoted
            # secret was kept. The kept text is scrubbed with the quote CLOSED (the rules see the whole quoted value they start and hide it), and the closer that was added for
            # them is dropped again when it is still the last character; the head of a harmless command (bash -lc '...', git commit -m '...') stays. The closer is one more
            # character handed to the scrubber, so it is CHARGED like the rest: the scrubber is never handed more than the budget paid for. (Cutting the text one character shorter
            # instead changes what the rules see at the limit: blindly it can drop the closing quote of a secret, and at a token boundary it can split the secret itself; the
            # reviewer's cut fuzz found both, so the window stays as it was and the extra character is paid for.)
            budget[0] -= 1
            scrubbed = _scrub_text(text + quote)
            return (scrubbed[:-1] if scrubbed.endswith(quote) else scrubbed), True
        scrubbed = _scrub_text(text)
        return scrubbed, capped or scrubbed != text
    return value, False


_NO_ALLOWLIST = object()           # the scrubber alone: what the unit tests of the scrubber call; the API always passes a stamp or None


# A lead value up to this many characters is drawn whole; a longer one as its head and its tail with its fingerprint (review of #860, R2-2).
_LEAD_WHOLE_CHARS = 1200
_LEAD_END_CHARS = 400
# What a lead value draws where the scrubber hid a part of it by its name or shape: the person must open the whole call to see it.
_LEAD_REDACTED = "redacted, see Show all"


def _lead_parts(args: dict, preview: dict, budget: list[int]) -> tuple[list[str], bool]:
    """The ``path=value`` parts an approval card draws FIRST, for the paths the tool leads with (``Tool.preview_lead``: the code a person
    approves), and whether any of them is partial (review of #860, R860-4, R860-5, R2-1, R2-2).

    ``args`` is the call's arguments AFTER the allowlist (withheld values are ``<hidden>``). A lead path the allowlist shows is drawn as its
    scrubbed value, never cut by the card's line limits: whole up to ``_LEAD_WHOLE_CHARS``, else its head and tail; an object with its keys
    sorted; a part the scrubber hid by its name or shape as ``redacted, see Show all``. It is followed by the fingerprint the park stamped
    (text, lists and objects) and, on an update, whether it changes the stored row (``[unchanged]`` / ``[changed from ...]``). A withheld lead
    path is drawn as that fingerprint alone, which the park computed, so the card never reads it. A path with nothing to draw is skipped.
    """
    digests = preview.get("digests") or {}
    changes = preview.get("changes") or {}
    parts: list[str] = []
    partial = False
    for path in preview.get("lead") or []:
        found, value = value_at(args, path)
        digest, change = digests.get(path), changes.get(path)
        if found and value is not _HIDDEN:
            if isinstance(value, str) and len(value) > _LEAD_WHOLE_CHARS:
                # Long text: its head and its tail, each scrubbed on its own (the scrubber reads a bounded prefix of a string, so scrubbing the
                # whole and cutting after would lose the tail).
                head, head_hidden = _redact(value[:_LEAD_END_CHARS], 0, budget)
                tail, tail_hidden = _redact(value[-_LEAD_END_CHARS:], 0, budget)
                text, hidden = _one_line(f"{head} … {tail}"), True
            else:
                shown, hidden = _redact(value, 0, budget)
                text = _one_line(shown if isinstance(shown, str) else json.dumps(shown, ensure_ascii=False, sort_keys=True, default=str))
                if len(text) > _LEAD_WHOLE_CHARS:
                    text, hidden = f"{text[:_LEAD_END_CHARS]} … {text[-_LEAD_END_CHARS:]}", True
            if _REDACTED in text:
                text = text.replace(_REDACTED, _LEAD_REDACTED)
                hidden = True
            partial = partial or hidden
            part = f"{path}={text}" + (f" ({digest})" if digest else "")
        elif digest:
            part = f"{path}=<{digest}>"
        else:
            continue
        parts.append(part + (f" [{change}]" if change else ""))
    return parts, partial


def _approval_preview(original_call: Any, preview: Any = _NO_ALLOWLIST) -> dict[str, Any] | None:
    """``{tool_name, arguments, truncated, argument_keys}`` for the call an ``_approval`` park is waiting on, or ``None`` when the
    park does not say.

    ``arguments`` is a one-line ``key=value`` list: the keys that name a target lead (``path`` before ``command``...), the rest
    follow alphabetically, payload keys (``content``, ``text``...) come last as ``<N chars>``, and every secret is scrubbed (see
    ``_redact``). Line breaks collapse to a space, a value past 80 characters is cut and the whole line at 240. ``truncated`` is
    true whenever anything was left out or hidden, which is what the card's "show all" keys on; the full call is one
    ``GET .../yields/pending`` away. ``arguments`` sent as a JSON string is parsed first so the same rules apply.

    ``argument_keys`` is the argument NAMES in the same order (at most 12, each cut to 40 characters): what the passive desktop rail
    line shows instead of any value.

    ``preview`` is the allowlist the park stamped (:func:`_preview_stamp`): a dict applies it (an argument not allowed is drawn as its name and
    ``<hidden>``, never read), ``None`` is a row with no stamp and takes the default rule (:func:`_value_rule`, design ruling D5). Either way the
    result also carries ``hidden_keys`` (what was withheld, as dotted paths, at most 12) and ``preview`` (who decided: ``policy``, ``tool``,
    ``default``, or ``unstamped``), and ``truncated`` is true when anything was withheld. The default argument is the scrubber alone, for the tests of
    the scrubber: the API never uses it (a static test checks every caller).

    A stamp with ``lead`` paths (``Tool.preview_lead``) draws them FIRST and whole (:func:`_lead_parts`), outside the line limit; a top-level lead
    argument is not drawn a second time.
    """
    if not isinstance(original_call, dict) or not original_call.get("name"):
        return None
    args = original_call.get("arguments")
    if isinstance(args, str) and len(args) <= _BIG_DOCUMENT_CHARS:
        document = _parse_container(args)
        if document is not None:
            args = document
    budget = [_REDACT_BUDGET]          # one budget for the whole preview, however many arguments there are
    truncated = False
    lead_line = ""                     # the lead paths' parts: drawn first and never cut by the line limit (Tool.preview_lead)
    withheld: list[str] = []
    if preview is not _NO_ALLOWLIST:
        args, withheld = scrub_args_for_display(args, preview)
        if args is _HIDDEN:
            truncated = True            # no path can name a bare value: it is withheld whole
    keys: list[str] = []
    if isinstance(args, dict):
        truncated = bool(withheld)
        lead = [k for k in _LEAD_ARG_KEYS if k in args and k not in _BULKY_ARG_KEYS]
        rest = sorted(k for k in args if k not in lead and k not in _BULKY_ARG_KEYS)
        bulky = sorted(k for k in args if k in _BULKY_ARG_KEYS)
        keys = [_display_name(k) for k in (lead + rest + bulky)[:_ATTENTION_KEY_COUNT]]
        pair_names_a_secret = _pair_names_a_secret(args)       # the arguments may themselves be one name/value pair
        if isinstance(preview, dict):
            lead_parts, lead_partial = _lead_parts(args, preview, budget)
            lead_line, truncated = ", ".join(lead_parts), truncated or lead_partial
            led = {path for path in preview.get("lead") or [] if "." not in path}       # a top-level lead argument is drawn once, first
        else:
            led = set()
        parts: list[str] = []
        size = 0
        for key in lead + rest:
            if key in led:
                continue
            if size > _ATTENTION_TEXT_CHARS:
                truncated = True
                break
            shown = _display_name(key)
            if _SECRET_ARG_KEY.search(str(key)[:_NAME_SCAN_CHARS]) or (pair_names_a_secret and str(key).lower() in _PAIR_VALUE_KEYS):
                parts.append(f"{shown}={_REDACTED}")          # a withheld value under a secret-looking name is drawn as the scrubber's word, and listed in hidden_keys all the same
                truncated = True
            elif args[key] is _HIDDEN:
                parts.append(f"{shown}={_HIDDEN}")
            else:
                value, hidden = _redact(args[key], 0, budget)
                truncated = truncated or hidden
                text = _one_line(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))
                if len(text) > _ATTENTION_ARG_CHARS:
                    text, truncated = _cut(text, _ATTENTION_ARG_CHARS), True
                parts.append(f"{shown}={text}")
            size += len(parts[-1]) + 2
        for key in bulky:
            if key in led:
                continue
            if args[key] is _HIDDEN:
                parts.append(f"{_display_name(key)}={_HIDDEN}")        # a withheld value is not measured either
            else:
                parts.append(f"{_display_name(key)}=<{_chars_of(args[key])} chars>")
            truncated = True
        line = ", ".join(parts)
    elif args is None or args == "":
        line = ""
    elif args is _HIDDEN:
        line = _HIDDEN
    else:
        value, hidden = _redact(args, 0, budget)
        truncated = hidden
        line = _one_line(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))
    if len(line) > _ATTENTION_TEXT_CHARS:
        line, truncated = _cut(line, _ATTENTION_TEXT_CHARS), True
    if lead_line:
        line = f"{lead_line}, {line}" if line else lead_line
    result = {"tool_name": str(original_call["name"]), "arguments": line, "truncated": truncated, "argument_keys": keys}
    if preview is not _NO_ALLOWLIST:
        result["hidden_keys"] = [_display_name(path) for path in withheld[:_ATTENTION_KEY_COUNT]]
        result["preview"] = "unstamped" if preview is None else preview["source"]
    return result


@yields_pending_router.get(
    "/yields/pending",
    summary="Aggregated pending attention across all workspaces (Inbox / System dashboard)",
    responses=common_responses(500),
)
@route_tool(scoped_id="workspace_yields__list_pending_attention")
async def list_pending_attention(
    request: Request,
    workspace_id: str | None = Query(
        default=None, description="Optional: restrict to a single workspace"
    ),
    limit: int = Query(100, ge=1, le=500),
    session_storage=Depends(get_session_storage),
    workspace_storage=Depends(get_workspace_storage),
) -> dict:
    """Aggregate pending attention (approvals, ask_user, and everything else
    parked on a human) across every workspace the caller can see.

    Drives the cross-workspace Inbox rail and the System dashboard's
    "needs a human, every workspace" table. Unlike
    ``GET /workspaces/{workspace_id}/yields/pending`` (session-shaped,
    single-workspace), this endpoint is workspace-shaped for the Inbox row
    contract::

        {
            "items": [
                {
                    "workspace_id": str,
                    "workspace_name": str | None,
                    "session_id": str,
                    "session_name": str | None,
                    "kind": "approval" | "ask" | "parked",
                    "agent_binding": dict,
                    "initiated_by": dict | null,  # creator projection for
                                                  # rank-aware console controls
                    "created_at": str,   # ISO-8601; parked_at, falling back
                                         # to the session's created_at
                    "tool_call_id": str | None,   # the parked call a decision names
                    "gate_id": str | None,   # the id of that gate: send it back with the decision (409 approval_stale if replaced)
                    "approval": {"tool_name", "arguments", "truncated",
                                 "argument_keys"} | None,
                                         # approval rows only; None when the park
                                         # does not say what it is waiting on
                    "approvers": dict | None,   # approval rows only: who may decide
                                         # (ApproverSpec); None = anyone
                    "prompt": str,       # ask / parked rows only: the question or
                                         # the wait, cut to 240 characters
                },
                …
            ],
            "total": int,
        }

    ``kind`` collapses the full yield-tool vocabulary down to the three
    buckets the Inbox cares about: ``"approval"`` (tool-approval gate),
    ``"ask"`` (``ask_user``), and ``"parked"`` (everything else parked
    pending a human -- ``watch_files``, ``sleep``, etc).

    Only sessions with ``parked_status == "parked"`` are included. Items are
    ordered newest-first by the same timestamp exposed as ``created_at`` and
    capped at ``limit`` (default 100); ``total`` reports the full matching
    count regardless of the cap. A non-admin sees only the sessions of
    workspaces they read (access-control P2 Task 5): the filter is part of
    the query, so ``total`` counts what they may read.
    """
    from primer.model.storage import OffsetPage
    from primer.storage.q import Q
    from primer.model.workspace_session import WorkspaceSession

    predicate_q = Q(WorkspaceSession).where("parked_status", "parked")
    if workspace_id is not None:
        predicate_q = predicate_q.where("workspace_id", workspace_id)
    nothing, predicate = await scope_to_readable_workspaces(
        get_storage_provider(request), person_from_request(request), predicate_q.build(),
    )
    if nothing:
        return {"items": [], "total": 0}

    sessions: list[WorkspaceSession] = []
    offset = 0
    page_size = 200
    while True:
        resp = await session_storage.find(
            predicate,
            OffsetPage(offset=offset, length=page_size),
        )
        sessions.extend(resp.items)
        if len(resp.items) < page_size:
            break
        offset += page_size

    workspace_names: dict[str, str | None] = {}

    async def _workspace_name(wid: str) -> str | None:
        if wid not in workspace_names:
            row = await workspace_storage.get(wid)
            workspace_names[wid] = row.name if row is not None else None
        return workspace_names[wid]

    rows = []
    for sess in sessions:
        blob: dict = sess.parked_state or {}
        yielded_blob: dict = blob.get("yielded") or {}
        tool_name: str = yielded_blob.get("tool_name") or ""

        if tool_name == "_approval":
            kind = "approval"
        elif tool_name == "ask_user":
            kind = "ask"
        else:
            kind = "parked"

        created_at = sess.parked_at if sess.parked_at is not None else sess.created_at

        row = {
            "workspace_id": sess.workspace_id,
            "workspace_name": await _workspace_name(sess.workspace_id),
            "session_id": sess.id,
            "session_name": sess.name,
            "kind": kind,
            "agent_binding": sess.binding.model_dump(mode="json"),
            # The console mirrors the rank floor before offering a human-input
            # control. The server remains authoritative on the mutation.
            "initiated_by": (
                sess.initiated_by.model_dump(mode="json")
                if sess.initiated_by is not None else None
            ),
            "created_at": created_at.isoformat(),
            "tool_call_id": _tool_call_id_from_blob(blob),
        }
        metadata: dict = yielded_blob.get("resume_metadata") or {}
        # The id of THIS gate (the primary one, like tool_call_id), sent back with the decision (C-033).
        row["gate_id"] = gate_id_of(metadata)
        if kind == "approval":
            row["approval"] = _approval_preview(metadata.get("original_call"), _preview_stamp(metadata))
            row["approvers"] = metadata.get("approvers")
        else:
            row["prompt"] = _attention_prompt(_extract_yield_prompt(tool_name, metadata))
        rows.append((created_at, row))

    rows.sort(key=lambda row: row[0], reverse=True)
    items = [row[1] for row in rows]

    return {"items": items[:limit], "total": len(items)}


@yields_pending_router.get(
    "/workspaces/{workspace_id}/sessions/{session_id}/yields/pending",
    summary="Pending yields for one session (inline session-stream affordances)",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="workspace_yields__list_session_pending_yields")
async def list_session_pending_yields(
    request: Request,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    session_storage=Depends(get_session_storage),
) -> dict:
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    """Return the pending yield(s) for a single session.

    Same item shape as the aggregated ``/workspaces/{wid}/yields/pending``
    but scoped to one session, so the run-view can render Approve/Deny /
    respond affordances inline in the stream while the right sidebar keeps
    the global Action-Required list (studio-agents-interact §5.4 / §4.5).

    01a06c94: a graph superstep can park on SEVERAL nodes at once (e.g. a
    fan-out with concurrent approval gates) - this is the console's actual
    DecisionCard data source (nv-session-doc.jsx's `gates` resource), so
    every pending entry is returned now via the shared
    ``primer.session.pending_gates`` resolver, not just the primary one
    the old single-``yielded``-blob read projected. Non-primary gates were
    previously invisible here and therefore unanswerable in the console.

    Ticket 01a16ca6: a gate whose decision is already stamped on the row
    (a respond landed and no worker has claimed the row yet) is not
    returned, and a ``resumable`` row is read as well as a ``parked`` one,
    so the undecided sibling of a graph park with one gate decided stays on
    offer in that window instead of vanishing until the worker re-parks.
    A single-event park that is ``resumable`` has nothing left to decide.
    """
    sess = await session_storage.get(session_id)
    if sess is None or sess.workspace_id != workspace_id:
        raise NotFoundError(
            f"Session {session_id!r} does not exist on workspace "
            f"{workspace_id!r}"
        )
    items: list[dict] = []
    if sess.parked_status in ("parked", "resumable"):
        for gate in undecided_pending_gates(sess):
            tool_name = gate["kind"]
            metadata: dict = gate["resume_metadata"]
            items.append({
                "session_id": sess.id,
                "kind": _extract_yield_kind(tool_name),
                "prompt": _extract_yield_prompt(tool_name, metadata),
                "tool_call_id": gate["tool_call_id"],
                # The id of THIS gate, sent back with the decision (C-033); None for a park from before gates had ids.
                "gate_id": gate_id_of(metadata),
                # The wake key this gate waits on: a stable per-gate identity for readers that need to tell apart two gates sharing one tool_call_id (a provider repeating a raw id across a graph fan-out). None when the park did not record one.
                "event_key": gate.get("event_key"),
                "parked_at": (
                    sess.parked_at.isoformat()
                    if sess.parked_at is not None else None
                ),
                # Who may decide (P6 approver routing); None = anyone.
                "approvers": metadata.get("approvers"),
                # The literal gated call (see the aggregated route above).
                "resume_metadata": {
                    "original_call": metadata.get("original_call"),
                    # UX reconcile wave 5 - see the aggregated route above.
                    "response_schema": metadata.get("response_schema"),
                    # A choices question - see the aggregated route above.
                    "choices": metadata.get("choices"),
                    "multiple": metadata.get("multiple"),
                    "allow_other": metadata.get("allow_other"),
                },
            })
    return {"items": items}


# ===========================================================================
# Workspace events history sub-resource (Studio activity backfill)
# ===========================================================================

events_router = APIRouter(tags=["workspace-events"])


@events_router.get(
    "/workspaces/{workspace_id}/events",
    summary="Recent workspace-scoped tap events across all sessions (Studio activity backfill)",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="workspace_events__list_workspace_events")
async def list_workspace_events(
    request: Request,
    workspace_id: str = Path(..., description="Workspace id"),
    limit: int = Query(
        default=200,
        ge=1,
        le=500,
        description=(
            "Maximum number of most-recent events to return, aggregated across "
            "all of the workspace's sessions."
        ),
    ),
    session_storage=Depends(get_session_storage),
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
) -> dict:
    await _require_workspace(request, workspace_id, AccessLevel.READ)
    """Return the most-recent ``limit`` tap events across ALL sessions in the
    workspace, oldest-first.

    The workspace tap SSE stream connects **live-from-now**, so a panel that
    opens after events already happened (e.g. a completed session) sees nothing.
    This bounded backfill seeds the Studio activity stream on open; the live tap
    then tails from now and the client dedupes the seam by ``(session_id, seq)``.

    Each item is a wire-shape :class:`~primer.tap.event.TapEvent`
    (``class`` / ``ts`` / ``seq`` / ``session_id`` / ``payload`` …) so it merges
    1:1 with live tap frames - the same reader (:func:`read_session_since`) that
    backs the SSE tick loop produces these, read from the end of each log (at most ``limit`` records and 4 MiB per session).

    Response shape::

        {"items": [ {"class": str, "seq": int, "session_id": str,
                     "ts": str, "payload": {...}, ...}, … ]}

    Events are ordered ascending by ``(ts, session_id, seq)`` and the newest
    ``limit`` are returned. A missing ``messages.jsonl`` (a session that has not
    flushed yet) contributes nothing rather than erroring.
    """
    from primer.model.storage import OffsetPage
    from primer.storage.q import Q
    from primer.model.workspace_session import WorkspaceSession
    from primer.tap.reader import read_session_since
    from primer.tap.selector import TapSelector

    # Resolve the live workspace IO handle (read_file + state_path). A missing
    # workspace raises NotFoundError → 404, mirroring the tap SSE surface.
    workspace_io = await registry.get_workspace(workspace_id)

    predicate = Q(WorkspaceSession).where("workspace_id", workspace_id).build()
    selector = TapSelector()  # empty = pass-through (every session + event)

    collected = []
    offset = 0
    page_size = 200
    while True:
        resp = await session_storage.find(
            predicate, OffsetPage(offset=offset, length=page_size)
        )
        for sess in resp.items:
            events, _ = await read_session_since(
                workspace_io,
                workspace_id=workspace_id,
                session=sess,
                after_seq=0,
                selector=selector,
                from_offset=0,
                tail_limit=limit,
            )
            # Keep only each session's most-recent `limit` events: the global
            # recent-N is a subset of the union of per-session tails, so this
            # bounds memory without dropping any event that could land in the
            # final window.
            if len(events) > limit:
                events = events[-limit:]
            collected.extend(events)
        if len(resp.items) < page_size:
            break
        offset += page_size

    # Global order by (ts, session_id, seq); return the most-recent `limit`
    # oldest-first so the client appends them like the live tail.
    collected.sort(key=lambda e: (e.ts, e.session_id, e.seq))
    recent = collected[-limit:]
    return {"items": [ev.model_dump(mode="json", by_alias=True) for ev in recent]}


# ===========================================================================
# Helpers
# ===========================================================================


import re as _re
from urllib.parse import quote as _urlquote

# RFC 6266: filenames in `Content-Disposition: attachment; filename=...`
# must be quoted; characters outside this safe set get either stripped
# (in the legacy ``filename=`` parameter) or percent-encoded (via
# RFC 5987 ``filename*``). The strict ``filename=`` value uses only
# this set so a malicious basename cannot inject a CR/LF (header
# injection) or break out of the quoted string.
_SAFE_FILENAME_CHARS = _re.compile(r"[^A-Za-z0-9._\- ]")


def _safe_attachment_filename(path: str) -> str:
    """Strip the basename of a workspace-relative path down to a
    header-injection-proof ASCII slug. Empty results fall back to
    ``"download"``."""
    base = path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    base = _SAFE_FILENAME_CHARS.sub("_", base).strip(". ")
    return base or "download"


def _content_disposition(filename: str) -> str:
    """Build a Content-Disposition header that carries both the
    ASCII-only ``filename=`` (for legacy clients) and an RFC 5987
    ``filename*`` parameter (UTF-8) so non-ASCII filenames survive."""
    encoded = _urlquote(filename, safe="")
    return (
        f'attachment; filename="{filename}"; '
        f"filename*=UTF-8''{encoded}"
    )


__all__ = [
    "events_router",
    "files_router",
    "log_router",
    "provider_choices_router",
    "provider_router",
    "sessions_router",
    "template_router",
    "workspace_access_router",
    "workspace_router",
    "yields_pending_router",
]
