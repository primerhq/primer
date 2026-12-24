"""Agent and Graph routers: the standard CRUD + Find shape plus a status check that references resolve."""

from __future__ import annotations

from primer.api.route_tools import CrudToolDeclaration, route_tool
from primer.toolset._system_guards import AGENT_GUARDS, GRAPH_GUARDS

import json
import logging

import re
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError, field_validator

from primer.model.storage import MAX_OFFSET
from primer.access.person import Person, person_from_request
from primer.access.policy import require
from primer.access.workspaces import require_session
from primer.agent.agent_checks import (
    AGENT_FIELD_CODES,
    check_agent_on_create,
    check_agent_on_update,
    check_graph_node_profiles,
    missing_toolset_ids,
)
from primer.api.deps import (
    get_agent_storage,
    get_graph_storage,
    get_llm_provider_storage,
    get_model_profile_storage,
    get_provider_registry,
    get_session_storage,
    get_storage_provider,
    get_toolset_storage,
    get_workspace_registry,
)
from primer.api.errors import common_responses
from primer.api.routers._crud import make_crud_router
from primer.api.routers._references import ReferenceCheck
from primer.api.routers.access import make_access_router
from primer.common.context_overflow import output_cap_warning
from primer.common.entity_checks import EntityCheckError
from primer.common.log import redact_credentials
from primer.model.access import AccessLevel
from primer.model.agent import Agent
from primer.model.chat import Message
from primer.model.except_ import ConflictError, NotFoundError, PrimerError
from primer.model.graph import Graph
from primer.model.problem_details import record_without_traceback
from primer.model.workspace_session import GraphSessionBinding, WorkspaceSession
from primer.storage.references import AGENT_REFERENCES, GRAPH_REFERENCES, default_agent_refusal


# ---- Agent router ----------------------------------------------------------


def _agent_check_as_rest_error(exc: EntityCheckError) -> HTTPException | RequestValidationError:
    """The 422 for a refused reference; the id and description rules answer the request-validation envelope at
    ``body.<field>``.
    """
    if exc.code in AGENT_FIELD_CODES:
        return RequestValidationError([{"type": exc.code, "loc": ("body", exc.field), "msg": exc.message}])
    return HTTPException(
        status_code=422, detail={"error": exc.code or "", "field": exc.field or "", "message": exc.message},
    )


# The checks are shared with the system tools and the builder's ``crud`` toolset (primer/agent/agent_checks.py): these adapters call
# the shared check and re-raise it in the router's shape.


async def _agent_pre_create(entity: Agent, request: Request) -> None:
    try:
        await check_agent_on_create(
            entity,
            storage_provider=get_storage_provider(request),
            person=person_from_request(request),
            provider_registry=get_provider_registry(request),
        )
    except EntityCheckError as exc:
        raise _agent_check_as_rest_error(exc) from exc


async def _agent_pre_update(entity: Agent, existing: Agent, request: Request) -> None:
    try:
        await check_agent_on_update(
            entity, existing,
            storage_provider=get_storage_provider(request), person=person_from_request(request),
            provider_registry=get_provider_registry(request),
        )
    except EntityCheckError as exc:
        raise _agent_check_as_rest_error(exc) from exc


logger = logging.getLogger(__name__)


async def _agent_pre_delete(entity: Agent, request: Request) -> None:
    """Refuse to delete the system default agent while it is the default (the seeded primer agent excepted).

    Runs after the reference blocks; ``delete_agent`` asks the same ``primer.storage.references.default_agent_refusal``.
    """
    from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT

    refusal = await default_agent_refusal(get_storage_provider(request), entity.id, exempt=RESERVED_PRIMER_AGENT)
    if refusal is not None:
        raise ConflictError(refusal)


# The access sub-resource (GET/PUT /agents/{id}/access) is mounted
# BEFORE the CRUD router (route-order rule in _crud.py).
agent_access_router = make_access_router(
    model_cls=Agent,
    plural="agents",
    storage_dep=get_agent_storage,
    tag="agents",
    tool_resource_id="agents",
)


AGENT_ROUTE_TOOLS = CrudToolDeclaration(
    resource_id="agents",
    generated_operations=frozenset({"find"}),
    curated_tool_ids={
        "create": ("crud__create_agent", "system__create_agent"),
        "get": ("system__get_agent",),
        "list": ("system__list_agents",),
        "update": ("crud__update_agent", "system__update_agent"),
        "delete": ("system__delete_agent",),
    },
    guards=AGENT_GUARDS,
)


agent_router = make_crud_router(
    model_cls=Agent,
    storage_dep=get_agent_storage,
    plural="agents",
    tool_declaration=AGENT_ROUTE_TOOLS,
    tag="agents",
    cdc_kind="agent",
    search_fields=["id", "description"],
    on_pre_create=_agent_pre_create,
    on_pre_update=_agent_pre_update,
    # Refuse (409 in_use_by) while a graph node, live session or trigger names it; list shared with the delete_agent
    # tool.
    references=[ReferenceCheck.from_spec(spec) for spec in AGENT_REFERENCES],
    on_pre_delete=_agent_pre_delete,
    owned=True,
)


@agent_router.get(
    "/agents/{agent_id}/status",
    summary="Validate the agent's external references",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="agents__agent_status")
async def agent_status(
    request: Request,
    agent_id: str = Path(..., description="Agent id"),
    agents=Depends(get_agent_storage),
    llm_providers=Depends(get_llm_provider_storage),
    toolsets=Depends(get_toolset_storage),
    model_profiles=Depends(get_model_profile_storage),
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """Returns ``{"ok": bool, "issues": [...], "warnings": [...]}``.

    ``issues`` describe unresolved references on the agent (they make ``ok``
    false). ``warnings`` are things that may work but probably do not (01a10c6b):
    an output cap that fills the model's context window. Does NOT call the live
    LLM or toolset providers — that would belong on a future ``/ready``
    endpoint with stronger semantics.
    """
    agent: Agent | None = await agents.get(agent_id)
    if agent is None:
        raise NotFoundError(f"Agent {agent_id!r} does not exist")
    # The status reveals the agent's reference links: reading it needs read,
    # and an out-of-access id answers the missing-row 404 above.
    require(person_from_request(request), agent.access, AccessLevel.READ, what=f"Agent {agent_id!r}")

    issues: list[str] = []
    warnings: list[str] = []

    # The agent names a profile that names a provider, or for kind="aggregated" a pool of profiles; report each hop so a
    # broken agent says which link is missing.
    profile_id = agent.model.profile_id
    profile = await model_profiles.get(profile_id)
    window: int | None = None
    member_windows: list[int] = []
    unusable = False
    if profile is not None:
        from primer.authz import ProfileUnusable
        from primer.model_profile.resolver import require_profile_use

        try:
            await require_profile_use(storage_provider, person_from_request(request), profile)
        except ProfileUnusable:
            unusable = True
    if profile is None:
        issues.append(f"ModelProfile {profile_id!r} does not exist")
    elif unusable:
        # ONE issue, and the provider and member walk is skipped: a reader who may not use the profile learns nothing of what it points at.
        issues.append(f"ModelProfile {profile_id!r} is not available to you")
    elif profile.kind == "single":
        window = profile.context_length
        if await llm_providers.get(profile.provider_id) is None:
            issues.append(
                f"LLMProvider {profile.provider_id!r} referenced by ModelProfile "
                f"{profile_id!r} does not exist"
            )
    else:  # kind == "aggregated": no provider_id of its own -- walk members.
        for member_id in profile.members or []:
            member = await model_profiles.get(member_id)
            if member is not None and member.kind == "single" and member.context_length:
                member_windows.append(member.context_length)
            if member is None:
                issues.append(
                    f"ModelProfile {profile_id!r} member {member_id!r} "
                    f"does not exist"
                )
            elif member.kind != "single":
                issues.append(
                    f"ModelProfile {profile_id!r} member {member_id!r} is "
                    f"not a single-kind profile (nested aggregation is "
                    f"not supported)"
                )
            elif await llm_providers.get(member.provider_id) is None:
                issues.append(
                    f"LLMProvider {member.provider_id!r} referenced by "
                    f"ModelProfile {profile_id!r} member {member_id!r} "
                    f"does not exist"
                )

    if profile is not None and profile.kind != "single" and member_windows:
        # Warn only when NO member could ever take the call.
        window = max(member_windows)
    cap_warning = output_cap_warning(agent.max_output_tokens, window)
    if cap_warning is not None:
        warnings.append(cap_warning)

    # Verify each tool's Toolset row exists, grouped by toolset, with the create check's resolution (built-ins have
    # none).
    for ts_id in await missing_toolset_ids(
        agent.tools, toolsets=toolsets, storage_provider=storage_provider,
    ):
        issues.append(
            f"Toolset {ts_id!r} referenced by tools does not exist"
        )

    return {"ok": not issues, "issues": issues, "warnings": warnings}


# ---- Graph router ----------------------------------------------------------


async def _graph_pre_create(entity: Graph, request: Request) -> None:
    from primer.knowledge.checks import check_graph_id

    try:
        check_graph_id(entity)
        await check_graph_node_profiles(
            entity, storage_provider=get_storage_provider(request), person=person_from_request(request),
        )
    except EntityCheckError as exc:
        raise _agent_check_as_rest_error(exc) from exc


async def _graph_pre_update(entity: Graph, existing: Graph, request: Request) -> None:
    try:
        await check_graph_node_profiles(
            entity, storage_provider=get_storage_provider(request), person=person_from_request(request), existing=existing,
        )
    except EntityCheckError as exc:
        raise _agent_check_as_rest_error(exc) from exc


# The access sub-resource (GET/PUT /graphs/{id}/access) is mounted
# BEFORE the CRUD router (route-order rule in _crud.py).
graph_access_router = make_access_router(
    model_cls=Graph,
    plural="graphs",
    storage_dep=get_graph_storage,
    tag="graphs",
    tool_resource_id="graphs",
)


GRAPH_ROUTE_TOOLS = CrudToolDeclaration(
    resource_id="graphs",
    generated_operations=frozenset({"find"}),
    curated_tool_ids={
        "create": ("crud__create_graph", "system__create_graph"),
        "get": ("system__get_graph",),
        "list": ("system__list_graphs",),
        "update": ("crud__update_graph", "system__update_graph"),
        "delete": ("system__delete_graph",),
    },
    guards=GRAPH_GUARDS,
)


graph_router = make_crud_router(
    model_cls=Graph,
    storage_dep=get_graph_storage,
    plural="graphs",
    tool_declaration=GRAPH_ROUTE_TOOLS,
    tag="graphs",
    cdc_kind="graph",
    search_fields=["id", "description"],
    on_pre_create=_graph_pre_create,
    on_pre_update=_graph_pre_update,
    # Another graph's sub-graph node, a session that is not ended and a trigger subscription still name the graph (shared with the
    # system delete_graph tool).
    references=[ReferenceCheck.from_spec(spec) for spec in GRAPH_REFERENCES],
    owned=True,
)


@graph_router.get(
    "/graphs/{graph_id}/status",
    summary="Validate the graph's external references",
    responses=common_responses(404, 500, 503),
)
@route_tool(scoped_id="graphs__graph_status")
async def graph_status(
    request: Request,
    graph_id: str = Path(..., description="Graph id"),
    graphs=Depends(get_graph_storage),
    agents=Depends(get_agent_storage),
) -> dict:
    """Returns ``{"ok": bool, "issues": [...]}`` describing any
    unresolved references on the graph (agent-node and subgraph-node
    references)."""
    graph: Graph | None = await graphs.get(graph_id)
    if graph is None:
        raise NotFoundError(f"Graph {graph_id!r} does not exist")
    # The status reveals the graph's reference links: reading it needs read,
    # and an out-of-access id answers the missing-row 404 above.
    require(person_from_request(request), graph.access, AccessLevel.READ, what=f"Graph {graph_id!r}")

    issues: list[str] = []

    for node in graph.nodes:
        agent_ref_id = getattr(node, "agent_id", None)
        subgraph_ref_id = getattr(node, "graph_id", None)

        if agent_ref_id is not None:
            if await agents.get(agent_ref_id) is None:
                issues.append(
                    f"node {node.id!r} references missing Agent {agent_ref_id!r}"
                )
        elif subgraph_ref_id is not None:
            if await graphs.get(subgraph_ref_id) is None:
                issues.append(
                    f"node {node.id!r} references missing Graph {subgraph_ref_id!r}"
                )

    return {"ok": not issues, "issues": issues}


# ---- Graph run turn-log routes ---------------------------------------------


@graph_router.get(
    "/graphs/{graph_id}/runs/{run_id}/turn_log",
    summary="Read graph-level turn log (superstep events)",
    responses=common_responses(404, 500, 503),
)
@route_tool(scoped_id="graphs__get_graph_run_turn_log")
async def get_graph_run_turn_log(
    request: Request,
    graph_id: str = Path(..., description="Graph id"),
    run_id: str = Path(..., description="Run id (WorkspaceSession or GraphThread id)"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    since_seq: int | None = Query(default=None, ge=0),
    graphs=Depends(get_graph_storage),
    sessions=Depends(get_session_storage),
    workspace_registry=Depends(get_workspace_registry),
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """Read the per-run graph-level turn log.

    Resolution order:
    1. ``run_id`` matches a WorkspaceSession bound to a graph → read
       ``<state_path>/graphs/<run_id>/turns.jsonl`` via the workspace.
    2. ``run_id`` matches a GraphThread → query TurnLogRecord storage
       for ``run_id == run_id`` AND ``node_id IS NULL``.
    3. Neither → 404.
    """
    # The run log reveals the graph's execution: reading it needs read on
    # the graph, and an out-of-access id answers the missing-row 404.
    graph: Graph | None = await graphs.get(graph_id)
    if graph is None:
        raise NotFoundError(f"Graph {graph_id!r} does not exist")
    require(person_from_request(request), graph.access, AccessLevel.READ, what=f"Graph {graph_id!r}")
    return await _serve_graph_turn_log(
        graph_id=graph_id,
        run_id=run_id,
        node_id=None,
        limit=limit,
        offset=offset,
        since_seq=since_seq,
        sessions=sessions,
        workspace_registry=workspace_registry,
        storage_provider=storage_provider,
        person=person_from_request(request),
    )


@graph_router.get(
    "/graphs/{graph_id}/runs/{run_id}/nodes/{node_id}/turn_log",
    summary="Read a single node's turn log within a graph run",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="graphs__get_graph_node_turn_log")
async def get_graph_node_turn_log(
    request: Request,
    graph_id: str = Path(..., description="Graph id"),
    run_id: str = Path(..., description="Run id (WorkspaceSession or GraphThread id)"),
    node_id: str = Path(..., description="Node id"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    since_seq: int | None = Query(default=None, ge=0),
    graphs=Depends(get_graph_storage),
    sessions=Depends(get_session_storage),
    workspace_registry=Depends(get_workspace_registry),
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """Same dispatch as the graph-level route but scoped to a single
    node. For workspace runs this reads
    ``<state_path>/graphs/<run_id>/nodes/<node_id>/turns.jsonl``.
    For storage runs it filters on ``node_id == node_id``."""
    # The node log reveals the graph's execution: reading it needs read on
    # the graph, and an out-of-access id answers the missing-row 404.
    graph: Graph | None = await graphs.get(graph_id)
    if graph is None:
        raise NotFoundError(f"Graph {graph_id!r} does not exist")
    require(person_from_request(request), graph.access, AccessLevel.READ, what=f"Graph {graph_id!r}")
    return await _serve_graph_turn_log(
        graph_id=graph_id,
        run_id=run_id,
        node_id=node_id,
        limit=limit,
        offset=offset,
        since_seq=since_seq,
        sessions=sessions,
        workspace_registry=workspace_registry,
        storage_provider=storage_provider,
        person=person_from_request(request),
    )


# The node id reaches a file path under the run's state, so anything outside this grammar is refused first; "." and ".."
# too, which would escape nodes/. The graph model itself puts no character rule on node ids.
_NODE_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,200}(\[\d{1,6}\])?$")


@graph_router.get(
    "/graphs/{graph_id}/runs/{run_id}/nodes/{node_id}/messages",
    summary="Read one graph node's model-facing thread within a graph run",
    responses=common_responses(404, 500, 503),
)
@route_tool(scoped_id="graphs__get_graph_node_messages")
async def get_graph_node_messages(
    request: Request,
    graph_id: str = Path(..., description="Graph id"),
    run_id: str = Path(..., description="Run id (a workspace session id)"),
    node_id: str = Path(..., description="Node id; a fan-out instance suffix (worker[2]) is allowed"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    graphs=Depends(get_graph_storage),
    sessions=Depends(get_session_storage),
    workspace_registry=Depends(get_workspace_registry),
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """Read one agent node's model-facing thread and its soft-compaction
    edits. Workspace runs only (spec decision 10). The thread lives in the
    run workspace's state at
    ``<state_path>/graphs/<run_id>/nodes/<node_id>/messages.jsonl`` with the
    edits beside it in ``context_edits.json``, and a storage-backed
    GraphThread run has no such file, so it answers the missing-run 404.
    The access is the node turn-log route's own, read on the graph plus read
    on the run session's workspace. Lines that do not parse are skipped; the
    thread rows carry no seq or time (the file has none), so each comes back
    with its position as ``index``."""
    # The node log reveals the graph's execution: reading it needs read on
    # the graph, and an out-of-access id answers the missing-row 404.
    graph: Graph | None = await graphs.get(graph_id)
    if graph is None:
        raise NotFoundError(f"Graph {graph_id!r} does not exist")
    require(person_from_request(request), graph.access, AccessLevel.READ, what=f"Graph {graph_id!r}")
    # fullmatch, not match, so the $ cannot be satisfied by a trailing
    # newline ("worker[2]\n" is not a node id).
    if node_id in (".", "..") or not _NODE_THREAD_ID_RE.fullmatch(node_id):
        raise NotFoundError(f"Node {node_id!r} does not exist")
    sess: WorkspaceSession | None = await sessions.get(run_id)
    if sess is not None:
        # Only a run of THIS graph: like the turn-log route, a run of another
        # graph answers like a missing one.
        if not isinstance(sess.binding, GraphSessionBinding) or sess.binding.graph_id != graph_id:
            raise NotFoundError(f"Graph run {run_id!r} does not exist")
    else:
        # A storage-backed run keeps node messages in storage; this route serves workspace runs only.
        from primer.model.graph import GraphThread

        thread: GraphThread | None = await storage_provider.get_storage(GraphThread).get(run_id)
        if thread is not None and thread.graph_id == graph_id:
            raise NotFoundError(
                f"Graph run {run_id!r} is not a workspace run; only workspace runs are served"
            )
        raise NotFoundError(f"Graph run {run_id!r} does not exist")
    # The run id is a session id and the thread is that session's state: a stranger gets the missing run's text.
    await _require_run_session(storage_provider, person_from_request(request), run_id)
    workspace = await workspace_registry.get_workspace(sess.workspace_id)
    if workspace is None:
        return {"items": [], "total": 0, "offset": offset, "limit": limit, "context_edits": []}
    state_path = getattr(workspace, "state_path", ".state")
    base_rel = f"{state_path}/graphs/{run_id}/nodes/{node_id}"
    # Lazy import to defer the sessions-router dependency, as _serve_graph_turn_log does.
    from primer.api.routers.sessions import _read_log_bytes

    raw = await _read_log_bytes(
        workspace=workspace,
        relative_path=f"{base_rel}/messages.jsonl",
        workspace_id=sess.workspace_id,
        session_id=run_id,
    )
    items: list[dict] = []
    for line in raw.decode("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            msg = Message.model_validate_json(line)
        except ValidationError:
            # A line that is not a Message is skipped, like the turn-log
            # reader skips bogus lines.
            continue
        items.append({"index": len(items), "message": msg.model_dump(mode="json")})
    edits_raw = await _read_log_bytes(
        workspace=workspace,
        relative_path=f"{base_rel}/context_edits.json",
        workspace_id=sess.workspace_id,
        session_id=run_id,
    )
    context_edits: list = []
    if edits_raw:
        try:
            loaded = json.loads(edits_raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            # A corrupt edits file (or one that is not a list) must not look absent, as the audit hides nothing: 500.
            raise PrimerError(
                f"Node thread edits for graph run {run_id!r} are corrupt", cause=exc,
            ) from exc
        if not isinstance(loaded, list):
            raise PrimerError(
                f"Node thread edits for graph run {run_id!r} are corrupt",
            )
        context_edits = list(loaded)
    return {
        "items": items[offset:offset + limit],
        "total": len(items),
        "offset": offset,
        "limit": limit,
        "context_edits": context_edits,
    }


# A broadcast/map instance id is "{target}[{i}]"; a tee id has no bracket and is its own base.
_FANOUT_INSTANCE_RE = re.compile(r"^(?P<base>.+)\[(?P<idx>\d+)\]$")


def _base_node_id(node_id: str) -> str:
    """Strip a fan-out instance suffix ("worker[2]" -> "worker").
    Returns node_id unchanged when it isn't instance-qualified."""
    m = _FANOUT_INSTANCE_RE.match(node_id)
    return m.group("base") if m else node_id


def _instance_sort_key(node_id: str) -> tuple[str, int]:
    m = _FANOUT_INSTANCE_RE.match(node_id)
    if m:
        return (m.group("base"), int(m.group("idx")))
    return (node_id, -1)


class _NodeStateOut(BaseModel):
    """One node's runtime snapshot for the run-view canvas + inspector."""

    node_id: str
    kind: str
    status: str
    iteration: int | None = None
    last_run_at: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    duration_ms: int | None = None
    error: str | None = None

    @field_validator("error")
    @classmethod
    def _error_carries_no_credentials(cls, value: str | None) -> str | None:
        """A run recorded before node failures were masked keeps raw text in ``state.json``, so it is masked on the way
        out.
        """
        return redact_credentials(value) if isinstance(value, str) else value


@graph_router.get(
    "/graphs/{graph_id}/runs/{run_id}/node_states",
    summary="Per-node runtime status snapshot for a graph run",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="graphs__get_graph_run_node_states")
async def get_graph_run_node_states(
    request: Request,
    graph_id: str = Path(..., description="Graph id"),
    run_id: str = Path(..., description="Run id (WorkspaceSession or GraphThread id)"),
    graphs=Depends(get_graph_storage),
    sessions=Depends(get_session_storage),
    workspace_registry=Depends(get_workspace_registry),
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """Project the persisted per-node ``NodeRuntimeState`` for a run,
    joined with the graph definition so every node id carries its
    ``kind``. Nodes that have not run yet (absent from the persisted
    state map) surface as ``pending``.

    A fan-out target (broadcast/map) runs as N instances keyed
    ``"{base}[{i}]"`` in the state map (``_FanoutInstance.synthesized_id``),
    not under its bare graph-definition id -- each live instance is
    surfaced as its own row (``node_id="worker[0]"`` etc.), grouped
    under the base node's declared ``kind``, rather than one row per
    graph-definition node that a bare-id lookup would never match (the
    lookup always missed, so every fan-out node showed "pending"
    forever regardless of its real status -- 01a05935 item 1).

    Resolution mirrors the graph turn-log routes:
    1. ``run_id`` is a WorkspaceSession bound to a graph -> read
       ``<state_path>/graphs/<run_id>/state.json`` via the workspace.
    2. ``run_id`` is a GraphThread -> read ``thread.node_states``.
    3. Neither -> 404.
    """
    graph: Graph | None = await graphs.get(graph_id)
    if graph is None:
        raise NotFoundError(f"Graph {graph_id!r} does not exist")
    # The node states reveal the graph's execution: reading them needs read
    # on the graph, and an out-of-access id answers the missing-row 404 above.
    require(person_from_request(request), graph.access, AccessLevel.READ, what=f"Graph {graph_id!r}")
    kinds: dict[str, str] = {node.id: node.kind for node in graph.nodes}

    state_map = await _load_run_node_states(
        graph_id=graph_id,
        run_id=run_id,
        sessions=sessions,
        workspace_registry=workspace_registry,
        storage_provider=storage_provider,
        person=person_from_request(request),
    )

    by_base_id: dict[str, list[str]] = defaultdict(list)
    for state_key in state_map:
        by_base_id[_base_node_id(state_key)].append(state_key)
    for instance_keys in by_base_id.values():
        instance_keys.sort(key=_instance_sort_key)

    items: list[dict] = []
    for node_id, kind in kinds.items():
        instance_keys = by_base_id.get(node_id) or [None]
        for key in instance_keys:
            ns = (state_map.get(key) or {}) if key is not None else {}
            items.append(
                _NodeStateOut(
                    node_id=key if key is not None else node_id,
                    kind=kind,
                    status=ns.get("status", "pending"),
                    iteration=ns.get("last_run_iteration"),
                    last_run_at=ns.get("last_run_at"),
                    error=ns.get("error"),
                ).model_dump()
            )
    return {"items": items, "run_id": run_id, "graph_id": graph_id}


async def _load_run_node_states(
    *,
    graph_id: str,
    run_id: str,
    sessions,
    workspace_registry,
    storage_provider,
    person: Person,
) -> dict[str, dict]:
    """``{node_id: {status, last_run_iteration, last_run_at, error}}`` of a workspace or graph run; NotFoundError when
    neither.

    ``{}`` only when the state file does not exist: a missing workspace, a failed read or corrupt JSON raise, so a
    crashed run never looks pending.
    """
    import json

    # 1. WorkspaceSession (workspace-backed graph): read state.json.
    sess: WorkspaceSession | None = await sessions.get(run_id)
    # Only a run of THIS graph: the route's READ check is on graph_id, so a run of another graph must answer like a missing one.
    if sess is not None and isinstance(sess.binding, GraphSessionBinding) and sess.binding.graph_id == graph_id:
        # The run id is a session id: read on the workspace it lives in; a stranger gets the missing run's text.
        await _require_run_session(storage_provider, person, run_id)
        workspace = await workspace_registry.get_workspace(sess.workspace_id)
        if workspace is None:
            raise NotFoundError(
                f"Workspace {sess.workspace_id!r} for graph run {run_id!r} "
                "no longer exists; its node state cannot be read"
            )
        state_path = getattr(workspace, "state_path", ".state")
        rel = f"{state_path}/graphs/{run_id}/state.json"
        try:
            raw = await workspace.read_file(rel)
        except NotFoundError:
            # Both workspace backends raise NotFoundError for an absent
            # file: the run has not written any state yet.
            return {}
        except PrimerError:
            raise
        except Exception as exc:  # noqa: BLE001 -- surfaced, not swallowed
            logger.exception("compute: reading the node state of graph run %r failed", run_id)
            raise PrimerError(f"Could not read node state for graph run {run_id!r}", cause=exc) from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError as exc:  # JSONDecodeError + UnicodeDecodeError
            logger.exception("compute: the node state of graph run %r is corrupt", run_id)
            raise PrimerError(f"Node state for graph run {run_id!r} is corrupt", cause=exc) from exc
        node_states = payload.get("node_states") if isinstance(payload, dict) else None
        if not isinstance(node_states, dict):
            raise PrimerError(
                f"Node state for graph run {run_id!r} is malformed: "
                "expected an object with a 'node_states' mapping"
            )
        return node_states

    # 2. GraphThread (storage-backed graph): read thread.node_states.
    from primer.model.graph import GraphThread

    thread_storage = storage_provider.get_storage(GraphThread)
    thread = await thread_storage.get(run_id)
    if thread is not None and thread.graph_id == graph_id:
        return {
            nid: {
                "status": ns.status.value,
                "last_run_iteration": ns.last_run_iteration,
                "last_run_at": (
                    ns.last_run_at.isoformat() if ns.last_run_at else None
                ),
                "error": ns.error,
            }
            for nid, ns in thread.node_states.items()
        }

    raise NotFoundError(f"Graph run {run_id!r} does not exist")


async def _require_run_session(storage_provider, person: Person, run_id: str) -> None:
    """Read on the run session's workspace; a person with no level gets the unknown run's answer, byte for byte."""
    try:
        await require_session(storage_provider, person, run_id, AccessLevel.READ)
    except NotFoundError:
        raise NotFoundError(f"Graph run {run_id!r} does not exist") from None


async def _serve_graph_turn_log(
    *,
    graph_id: str,
    run_id: str,
    node_id: str | None,
    limit: int,
    offset: int,
    since_seq: int | None,
    sessions,
    workspace_registry,
    storage_provider,
    person: Person,
) -> dict:
    # 1. WorkspaceSession (workspace-backed graph)
    sess: WorkspaceSession | None = await sessions.get(run_id)
    # Only a run of THIS graph: the route's READ check is on graph_id, so a run of another graph must answer like a missing one.
    if sess is not None and isinstance(sess.binding, GraphSessionBinding) and sess.binding.graph_id == graph_id:
        # The run id is a session id: read on the workspace it lives in; a stranger gets the missing run's text.
        await _require_run_session(storage_provider, person, run_id)
        # Lazy import to defer the sessions-router dependency.
        from primer.api.routers.sessions import _read_workspace_turn_log
        workspace = await workspace_registry.get_workspace(sess.workspace_id)
        if workspace is None:
            return {
                "items": [], "total": 0,
                "offset": offset, "limit": limit,
            }
        state_path = getattr(workspace, "state_path", ".state")
        if node_id is None:
            rel = f"{state_path}/graphs/{run_id}/turns.jsonl"
        else:
            rel = f"{state_path}/graphs/{run_id}/nodes/{node_id}/turns.jsonl"
        return await _read_workspace_turn_log(
            workspace=workspace,
            relative_path=rel,
            limit=limit,
            offset=offset,
            since_seq=since_seq,
            workspace_id=sess.workspace_id,
            session_id=run_id,
        )

    # 2. GraphThread (storage-backed graph)
    from primer.model.graph import GraphThread
    from primer.model.turn_log import TurnLogRecord

    thread_storage = storage_provider.get_storage(GraphThread)
    thread = await thread_storage.get(run_id)
    if thread is not None and thread.graph_id == graph_id:
        log_storage = storage_provider.get_storage(TurnLogRecord)
        return await _query_storage_turn_log(
            storage=log_storage,
            run_id=run_id,
            node_id=node_id,
            limit=limit,
            offset=offset,
            since_seq=since_seq,
        )

    raise NotFoundError(f"Graph run {run_id!r} does not exist")


async def _query_storage_turn_log(
    *,
    storage,
    run_id: str,
    node_id: str | None,
    limit: int,
    offset: int,
    since_seq: int | None,
) -> dict:
    """Build a Predicate for (run_id [, node_id [, since_seq]]) and
    fetch one offset page of TurnLogRecord rows."""
    from primer.model.storage import (
        FieldRef,
        OffsetPage,
        Op,
        OrderBy,
        Predicate,
        Value,
    )

    predicate: Predicate = Predicate(
        left=FieldRef(name="run_id"),
        op=Op.EQ,
        right=Value(value=run_id),
    )
    # node_id filter: graph-level events have node_id NULL; the SQL
    # `= NULL` predicate is always UNKNOWN, so use IS_NULL explicitly.
    if node_id is None:
        predicate = Predicate(
            left=predicate,
            op=Op.AND,
            right=Predicate(
                left=FieldRef(name="node_id"),
                op=Op.IS_NULL,
                right=Value(value=None),
            ),
        )
    else:
        predicate = Predicate(
            left=predicate,
            op=Op.AND,
            right=Predicate(
                left=FieldRef(name="node_id"),
                op=Op.EQ,
                right=Value(value=node_id),
            ),
        )
    if since_seq is not None:
        predicate = Predicate(
            left=predicate,
            op=Op.AND,
            right=Predicate(
                left=FieldRef(name="seq"),
                op=Op.GT,
                right=Value(value=since_seq),
            ),
        )
    page = OffsetPage(offset=offset, length=limit)
    # By seq, so seq 2 comes before seq 10 whatever order the rows were stored in (GS-30).
    response = await storage.find(predicate, page, order_by=[OrderBy(field="seq", direction="asc")])
    items = [_record_to_event_dict(r) for r in response.items]
    return {
        "items": items,
        "total": response.total,
        "offset": offset,
        "limit": limit,
    }


def _record_to_event_dict(rec) -> dict:
    """A TurnLogRecord row in the wire shape the JSONL writer emits, so the UI need not know the backend."""
    base = {
        "seq": rec.seq,
        "kind": rec.kind.value if hasattr(rec.kind, "value") else rec.kind,
        "ts": rec.created_at.isoformat()
            if hasattr(rec.created_at, "isoformat") else rec.created_at,
        "node_id": rec.node_id,
        "iteration": rec.iteration,
        "superstep_id": rec.superstep_id,
    }
    # A legacy FAILED row's error.extensions.traceback is never served.
    base.update(record_without_traceback(rec.payload or {}))
    return base


__all__ = ["agent_router", "graph_router"]
