"""Executor and invocation-services builders for the worker pool.

The pool keeps thin delegating methods, and a builder that calls another goes through ``pool._build_X``, so test
monkeypatches still take effect. Per-kind imports stay lazy so importing ``pool`` does not pull the executor and LLM
dependency tree at startup.
"""

from __future__ import annotations

from primer.access.person import Person, person_from_ref
from primer.access.policy import level_of
from primer.model.access import LEVEL_RANK, AccessLevel

import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from primer.authz import RunRefused, WorkspaceAccessRevoked
from primer.model.principal import ActorRef, PrincipalRef
from primer.model.tool_call_task import parse_scoped_task_id
from primer.model.workspace_session import GraphSessionBinding, WorkspaceSession, SessionStatus
from primer.worker.pool import _toolset_ids_from_scoped


logger = logging.getLogger(__name__)


def _pool_event_recorder(pool):
    """Platform event recorder over the pool's storage + bus refs.

    None when the pool was built without storage (unit-test pools), so
    the tool manager simply skips tool.called emission.
    """
    storage = getattr(pool, "_storage", None)
    if storage is None:
        return None
    from primer.events.recorder import recorder_for

    return recorder_for(storage, getattr(pool, "_event_bus", None))


def session_run_principal(session) -> PrincipalRef:
    """The principal a turn of ``session`` runs as: its ``turn_person`` (whose input started the turn), else its
    ``initiated_by``, else an unattributed (ordinary) user.

    Never the system principal, which clears every role floor: a row saved before attribution names no initiator and a
    user can reach it. The person's role is re-read by :func:`resolve_run_principal`.
    """
    return getattr(session, "turn_person", None) or getattr(session, "initiated_by", None) or PrincipalRef.unattributed()


def _is_unattributed(ref: PrincipalRef) -> bool:
    unknown = PrincipalRef.unattributed()
    return (ref.type, ref.id) == (unknown.type, unknown.id)


async def resolve_run_principal(storage_provider, session) -> PrincipalRef:
    """The principal a run of ``session`` executes as NOW: the recorded one, with the role its creator holds today,
    capped by the recorded role. The single place a run's rank is computed, once per build, so a demotion applies from
    the next turn or resume and a promotion never raises an older session.

    A creator that cannot be resolved (deleted, disabled, revoked or expired) raises :class:`RunRefused`. Kept as
    recorded: ``system``, ``trigger``, the unattributed stand-in, and every principal when there is no storage to ask.
    """
    ref = session_run_principal(session)
    if storage_provider is None or ref.type in ("system", "trigger") or _is_unattributed(ref):
        return ref
    from primer.trigger.owner import resolve_current_role

    role = await resolve_current_role(ref, storage_provider)
    if role is None:
        raise RunRefused(
            f"session {getattr(session, 'id', '?')!r} does not run: the account or API token that started it is deleted, disabled, revoked or expired"
        )
    if role == ref.role:
        return ref
    logger.info(
        "session %s runs at its creator's current role %r, not the recorded %r", getattr(session, "id", "?"), role, ref.role,
    )
    return ref.model_copy(update={"role": role})


async def refuse_run_without_workspace_access(storage_provider, session, principal: PrincipalRef) -> None:
    """Raise :class:`WorkspaceAccessRevoked` unless ``principal`` (the turn's person) still holds full on the session's
    workspace.

    A revoked grant stops the next turn and every resume, wherever it was queued or parked. Asked once per build, with
    the read check's fallbacks: a pool with no storage (tests only) asks nothing, admins and the system principal pass,
    and a workspace row that is gone asks nothing (the registry serves no such workspace).
    """
    if storage_provider is None:
        return
    person = person_from_ref(principal)
    if person.is_admin:
        return
    from primer.model.workspace import Workspace

    row = await storage_provider.get_storage(Workspace).get(session.workspace_id)
    if row is None:
        return
    level = level_of(person, row.access)
    if level is None or LEVEL_RANK[level] < LEVEL_RANK[AccessLevel.FULL]:
        raise WorkspaceAccessRevoked(
            f"session {getattr(session, 'id', '?')!r} does not run: {principal.display!r} no longer has full access to workspace "
            f"{session.workspace_id!r}"
        )


if TYPE_CHECKING:
    from primer.model.tool_call_task import ToolCallTask
    from primer.worker.pool import WorkerPool


def _external_defs_for(session_row, agent) -> "list | None":
    """Parse the row's stored external tool defs, ``None`` when the agent flag is off: the API already rejected
    registration, so a populated row with the flag off can only mean the agent definition changed mid-session.
    """
    raw = getattr(session_row, "external_tools", None)
    if not raw:
        return None
    if not getattr(agent, "allow_external_tools", False):
        return None
    from primer.model.external_tool import ExternalToolDef

    return [ExternalToolDef.model_validate(d) for d in raw]


async def client_tools_attached(pool: "WorkerPool", session_row) -> bool:
    """Does THIS turn carry the client toolset?

    Decided ONCE per turn. A parked row already carries its turn's decision, which a resume reuses: otherwise a park
    outliving the 30s attachment TTL would drop the toolset mid-turn and the resumed prompt would disagree.
    """
    blob = session_row.parked_state or {}
    if "client_tools_attached" in blob:
        return bool(blob["client_tools_attached"])
    if pool._storage is None:
        return False
    from primer.model.client_attachment import ClientAttachment
    from primer.session.attachment import live_attachments

    live = await live_attachments(
        pool._storage.get_storage(ClientAttachment), session_row.id,
    )
    return bool(live)


async def client_toolset_for(pool: "WorkerPool", session_row) -> dict:
    """``{client: ClientToolsetProvider()}`` when attached, else ``{}``."""
    if not await client_tools_attached(pool, session_row):
        return {}
    from primer.toolset.client import CLIENT_TOOLSET_ID, ClientToolsetProvider

    return {CLIENT_TOOLSET_ID: ClientToolsetProvider()}


async def _resolve_default_artifact_storage(pool: "WorkerPool"):
    """The deployment's default ArtifactStorage, or ``None``: the registry is optional, and ``None`` builds the turn's
    prompt without hydration, not a failure.
    """
    if pool._artifact_storage_registry is None:
        return None
    try:
        return await pool._artifact_storage_registry.get_default()
    except Exception:  # noqa: BLE001 -- degrade to no hydration
        logger.warning(
            "executor_builders: default artifact storage resolve failed",
            exc_info=True,
        )
        return None


async def _workspace_is_prime(storage: Any, workspace_id: str | None) -> bool:
    """Whether the given workspace is the install's default, from ``SystemState.default_workspace_id``.

    Feeds ``ExecutionContext.workspace_is_prime``: the Primer agent's manager prompt part renders only on runs in the
    prime workspace. Takes the storage provider directly, so every build site computes the flag through this one helper.
    """
    if storage is None or not workspace_id:
        return False
    state = await storage.get_system_state()
    return state.default_workspace_id == workspace_id


async def build_executor(pool: "WorkerPool", session: WorkspaceSession, workspace):
    """Construct an executor for ``session`` against ``workspace``, dispatching on ``session.binding.kind``."""
    if session.binding.kind == "agent":
        return await pool._build_agent_executor(session, workspace)
    if session.binding.kind == "graph":
        return await pool._build_graph_executor(session, workspace)
    raise ValueError(
        f"unknown session binding kind: {session.binding.kind!r}"
    )


async def build_session_executor(pool: "WorkerPool", session: WorkspaceSession):
    """Callable passed as ``SessionDispatchDeps.build_executor``.

    The dispatch path iterates ``invoke()`` with ``async for``, so the turn-driver shim is unwrapped and the streaming
    executor is returned.
    """
    workspace = await pool._load_workspace_for_persist(session.workspace_id)
    wrapped = await pool._build_executor(session, workspace)
    inner = getattr(wrapped, "_executor", None)
    return inner if inner is not None else wrapped


def build_graph_invocation_services(
    pool: "WorkerPool",
    *,
    workspace,
    workspace_session,
    graph_session_id: str,
    initiated_by: "PrincipalRef | None" = None,
):
    """Build the GraphInvocationServices bundle for invoke_graph, or ``None`` when this workspace can't host a child
    graph executor (no state_repo or holder session).

    ``initiated_by`` is the durable session's attribution, threaded onto the child graph so a nested
    ``create_workspace_session`` inherits the run's identity instead of the system principal.
    """
    from primer.agent.tool_manager import ToolExecutionManager
    from primer.graph.invoke_graph import GraphInvocationServices
    from primer.graph.workspace_executor import WorkspaceGraphExecutor
    from primer.model.agent import Agent
    from primer.model.except_ import NotFoundError
    from primer.model.graph import Graph
    from primer.workspace.instructions import load_workspace_instructions

    state_repo = getattr(workspace, "state_repo", None)
    if state_repo is None or workspace_session is None:
        return None

    async def agent_resolver(agent_id: str):
        row = await pool._storage.get_storage(Agent).get(agent_id)
        # The run's person must be able to read it (read = see it, run it): unreadable answers like missing.
        if row is None or level_of(person_from_ref(initiated_by), row.access) is None:
            raise NotFoundError(f"Agent {agent_id!r} not found")
        return row

    async def llm_resolver(agent, profile_id: str | None = None):
        return await resolve_llm_and_model(pool, agent, profile_id, person=person_from_ref(initiated_by))

    async def tool_manager_resolver(agent):
        toolset_ids = _toolset_ids_from_scoped(agent.tools)
        toolset_providers: dict = {}
        for tid in toolset_ids:
            toolset_providers[tid] = await pool._provider_registry.get_toolset(tid)
        return ToolExecutionManager.for_workspace(
            toolset_providers=toolset_providers,
            session=workspace_session,
            approval_resolver=pool._approval_resolver,
            provider_registry=pool._provider_registry,
            parallel_readonly=pool.config.parallel_readonly_tool_calls,
            tools=agent.tools,
            initiated_by=initiated_by,
            event_recorder=_pool_event_recorder(pool),
            actor=ActorRef(kind="agent", id=agent.id),
        )

    async def graph_resolver(graph_id: str):
        row = await pool._storage.get_storage(Graph).get(graph_id)
        if row is None or level_of(person_from_ref(initiated_by), row.access) is None:
            raise NotFoundError(f"Graph {graph_id!r} not found")
        return row

    async def toolset_resolver(toolset_id: str):
        return await pool._provider_registry.get_toolset(toolset_id)

    router_registry = getattr(pool, "_router_registry", None)

    async def build_child_executor(*, graph, gsid: str):
        # One read per graph run, not one per turn: the file is what it is when this graph starts.
        workspace_instructions = await load_workspace_instructions(workspace)
        return WorkspaceGraphExecutor(
            graph=graph,
            agent_resolver=agent_resolver,
            llm_resolver=llm_resolver,
            tool_manager_resolver=tool_manager_resolver,
            state_repo=state_repo,
            graph_session_id=gsid,
            workspace_session=workspace_session,
            workspace_instructions=workspace_instructions,
            graph_resolver=graph_resolver,
            router_registry=router_registry,
            principal=None,
            identity=initiated_by,
            workspace_is_prime=await _workspace_is_prime(pool._storage, workspace_session.workspace_id),
            owns_session_lifecycle=False,
            toolset_resolver=toolset_resolver,
            approval_resolver=pool._approval_resolver,
            provider_registry=pool._provider_registry,
            max_parallel_nodes=pool.config.max_parallel_nodes,
        )

    return GraphInvocationServices(
        resolve_graph=graph_resolver,
        build_child_executor=build_child_executor,
        session_id=workspace_session.session_id,
        workspace_id=workspace_session.workspace_id,
        graph_session_id=graph_session_id,
    )


async def _resolve_bound_agent(pool: "WorkerPool", session: WorkspaceSession):
    """Resolve the session's snapshot-first agent without building a turn."""
    from primer.model.agent import Agent
    from primer.model.except_ import NotFoundError

    binding = session.binding
    agent = binding.agent_snapshot
    if agent is None:
        agent = await pool._storage.get_storage(Agent).get(binding.agent_id)
        if agent is None:
            raise NotFoundError(
                f"Agent {binding.agent_id!r} not found for session {session.id!r}"
            )
    return agent


@dataclass(frozen=True)
class _AgentToolManagerContext:
    """The authorized inputs of an agent's tool manager."""

    agent: object
    tools: list[str]
    toolset_providers: dict
    agent_session: object
    initiated_by: PrincipalRef


async def _prepare_agent_tool_manager_context(
    pool: "WorkerPool",
    session: WorkspaceSession,
    workspace,
    *,
    agent,
) -> _AgentToolManagerContext:
    """Resolve the authorized context without constructing a manager, so the executor keeps its LLM and
    graph-materialisation order.
    """
    from primer.model.agent import Agent
    from primer.model.except_ import NotFoundError

    binding = session.binding
    tools = list(agent.tools)
    toolset_ids = _toolset_ids_from_scoped(tools)
    toolset_providers: dict = {}
    for toolset_id in toolset_ids:
        toolset_providers[toolset_id] = (
            await pool._provider_registry.get_toolset(toolset_id)
        )
    toolset_providers.update(await client_toolset_for(pool, session))

    from primer.workspace.session_factory import ensure_agent_slot

    agent_session = await ensure_agent_slot(workspace, session, agent)

    initiated_by = await resolve_run_principal(pool._storage, session)
    await refuse_run_without_workspace_access(
        pool._storage, session, initiated_by,
    )
    if pool._storage is not None:
        live_agent = (
            agent
            if binding.agent_snapshot is None
            else (
                await pool._storage.get_storage(Agent).get(binding.agent_id)
                or agent
            )
        )
        if (
            live_agent is None
            or level_of(person_from_ref(initiated_by), live_agent.access) is None
        ):
            raise NotFoundError(f"Agent {binding.agent_id!r} not found")

    return _AgentToolManagerContext(
        agent=agent,
        tools=tools,
        toolset_providers=toolset_providers,
        agent_session=agent_session,
        initiated_by=initiated_by,
    )


def _construct_agent_tool_manager(
    pool: "WorkerPool",
    session: WorkspaceSession,
    context: _AgentToolManagerContext,
    *,
    graph_services=None,
):
    """Construct the manager after its caller's prerequisite ordering."""
    from primer.agent.inform import SessionInformSink
    from primer.agent.tool_manager import ToolExecutionManager
    from primer.model.external_tool import ExternalToolCall

    agent = context.agent
    agent_session = context.agent_session
    manager = ToolExecutionManager.for_workspace(
        toolset_providers=context.toolset_providers,
        session=agent_session,
        approval_resolver=pool._approval_resolver,
        provider_registry=pool._provider_registry,
        parallel_readonly=pool.config.parallel_readonly_tool_calls,
        tools=context.tools,
        graph_invocation_services=graph_services,
        initiated_by=context.initiated_by,
        event_recorder=_pool_event_recorder(pool),
        external_tools=_external_defs_for(session, agent),
        external_call_storage=(
            pool._storage.get_storage(ExternalToolCall)
            if pool._storage is not None
            else None
        ),
        turn_no=session.turn_no,
        actor=ActorRef(kind="agent", id=agent.id),
    )
    manager.set_inform_sink(SessionInformSink(
        dispatcher=pool._channel_dispatcher,
        workspace_id=agent_session.workspace_id,
        session_id=agent_session.session_id,
        session=session,
        workspace_registry=pool._workspace_registry,
        artifact_registry=pool._artifact_storage_registry,
    ))
    return manager


async def build_agent_executor(pool: "WorkerPool", session: WorkspaceSession, workspace):
    """Build a turn-driver around :class:`WorkspaceAgentExecutor`.

    The agent definition is the snapshot first, then storage; the :class:`AgentSession` slot has id ``session.id``. The
    adapter drains ``invoke`` so the worker can await it as one coroutine, and exposes ``last_done_reason``.
    """
    from primer.agent.workspace_executor import WorkspaceAgentExecutor
    from primer.session.autonomy import session_is_autonomous
    from primer.worker.pool import _TurnDriver
    from primer.workspace.instructions import load_workspace_instructions

    binding = session.binding  # AgentSessionBinding
    agent = await _resolve_bound_agent(pool, session)

    # Resolve the profile, then the adapter it names. The profile
    # carries the provider id, the provider-side model name, the
    # context_length compaction needs, and any API-level tunables.
    # binding.profile_id overrides the agent's default for THIS run; the
    # agent definition is unchanged and other sessions are unaffected.
    # (The adapter is resolved below, once the run's person is known: use of the profile is checked as that person.)

    manager_context = await _prepare_agent_tool_manager_context(
        pool,
        session,
        workspace,
        agent=agent,
    )
    initiated_by = manager_context.initiated_by
    agent_session = manager_context.agent_session
    # The profile the turn runs on (the session's override, else the agent's) is used as the turn's person: it and the
    # LLM providers behind it must be usable by them, else the turn is refused (ProfileUnusable).
    llm, llm_model = await resolve_llm_and_model(
        pool, agent, getattr(binding, "profile_id", None), person=person_from_ref(initiated_by),
    )
    graph_services = pool._build_graph_invocation_services(
        workspace=workspace,
        workspace_session=agent_session,
        graph_session_id=session.id,
        initiated_by=initiated_by,
    )
    tool_manager = _construct_agent_tool_manager(
        pool,
        session,
        manager_context,
        graph_services=graph_services,
    )

    # The workspace's agents.md, read now: one executor is built per turn, so an
    # edit to the file reaches the next turn. A missing file is None; an
    # unreadable one is logged and None (it never fails the build).
    workspace_instructions = await load_workspace_instructions(workspace)

    executor = WorkspaceAgentExecutor(
        agent=agent,
        llm=llm,
        llm_model=llm_model,
        tool_manager=tool_manager,
        session=agent_session,
        identity=initiated_by,
        artifact_storage=await _resolve_default_artifact_storage(pool),
        turn_no=session.turn_no,
        tool_calls_as_claims_enabled=pool.config.tool_calls_as_claims_enabled,
        workspace_instructions=workspace_instructions,
        # The row's launch-time base prompt (Wiki First W4): read on every
        # build, so the claim re-read, every turn and every resume carry it
        # without any resume plumbing.
        session_base_prompt=session.base_prompt,
        # The row's interactive-vs-autonomous signal for this turn: the loop's
        # turn-continuation gate applies to self-driving turns only.
        autonomous=session_is_autonomous(session),
        # The prime-workspace flag the Primer agent's manager prompt part renders on.
        workspace_is_prime=await _workspace_is_prime(pool._storage, session.workspace_id),
    )
    return _TurnDriver(executor)


async def build_job_executor(
    pool: "WorkerPool", session: WorkspaceSession, workspace, task: "ToolCallTask",
) -> "tuple[Any, str | None]":
    """What ``task``'s call runs with (an object holding ``_tool_manager``) and, for a graph node's job, that node's id.

    The node is the one the job's id names; its manager, person and access checks are those of the node's own run.
    """
    if not isinstance(session.binding, GraphSessionBinding):
        executor = await pool._build_agent_executor(session, workspace)
        return getattr(executor, "_executor", executor), None
    node_id = parse_scoped_task_id(task.id, session.id).node
    driver = await pool._build_graph_executor(session, workspace)
    return SimpleNamespace(_tool_manager=await driver._executor.tool_manager_for_node(node_id)), node_id


async def build_graph_executor(pool: "WorkerPool", session: WorkspaceSession, workspace):
    """Build a turn-driver around :class:`WorkspaceGraphExecutor`.

    The graph is the snapshot first, then storage. The workspace's git-backed state repo is required (only the local
    workspace has one). The whole graph runs in one ``invoke()``, so the session goes straight to ``ENDED``. A
    graph-bound session made before the holder slot existed has no ``workspace_session``.
    """
    from primer.agent.tool_manager import ToolExecutionManager
    from primer.graph.workspace_executor import WorkspaceGraphExecutor
    from primer.model.agent import Agent
    from primer.model.except_ import ConfigError, NotFoundError
    from primer.model.graph import Graph
    from primer.worker.pool import _GraphTurnDriver
    from primer.workspace.instructions import load_workspace_instructions

    binding = session.binding  # GraphSessionBinding

    # (1) Resolve the Graph: snapshot first, then storage. Falls back
    # gracefully so the executor sees a consistent definition even
    # if the row is edited mid-session.
    graph = binding.graph_snapshot
    if graph is None:
        graph_storage = pool._storage.get_storage(Graph)
        graph = await graph_storage.get(binding.graph_id)
        if graph is None:
            raise NotFoundError(
                f"Graph {binding.graph_id!r} not found for session "
                f"{session.id!r}"
            )

    # (2) Workspace state-repo: required for the executor's git-backed
    # state persistence. Only LocalWorkspace exposes one today.
    # getattr-with-default tolerates legacy fakes that predate the
    # state_repo addition to the ABC.
    state_repo = getattr(workspace, "state_repo", None)
    if state_repo is None:
        raise ConfigError(
            f"workspace {workspace.id!r} ({type(workspace).__name__}) "
            "does not expose a state_repo; graph-bound sessions "
            "require a workspace with StateRepo support "
            "(LocalWorkspace or SandboxWorkspace)."
        )

    # (3) Per-node resolvers - closures over self so each resolver
    # can use the same provider/storage caches as the agent path.

    async def agent_resolver(agent_id: str):
        agent_storage = pool._storage.get_storage(Agent)
        row = await agent_storage.get(agent_id)
        # A node's agent is run by the run's person: unreadable answers like missing.
        if row is None or level_of(person_from_ref(initiated_by), row.access) is None:
            raise NotFoundError(
                f"Agent {agent_id!r} referenced by graph "
                f"{graph.id!r} not found"
            )
        return row

    # The binding's profile_id is this run's model profile for every agent node that names none; a node's own profile_id
    # still wins (the node passes it as ``profile_id``). A ``graph`` node's child shares this resolver
    # (``_build_sub_executor``), so its nodes take it too. The agent rows are unchanged and other sessions are
    # unaffected.
    run_profile_id = binding.profile_id

    async def llm_resolver(agent, profile_id: str | None = None):
        return await resolve_llm_and_model(pool, agent, profile_id or run_profile_id, person=person_from_ref(initiated_by))

    # (4) Holder AgentSession allocated by POST /workspaces/{id}/sessions. Optional: None for graph sessions created
    # before holder allocation. With it, the graph's agents get composite system prompt augmentation and workspace tools
    # per node.
    workspace_session = await workspace.get_session(session.id)

    # This graph session's own attribution, propagated onto every
    # per-node ToolExecutionManager so a tool_call node's
    # create_workspace_session inherits it (see build_agent_executor). An
    # unattributed row fails closed, as in build_agent_executor, and the role is the creator's current one (resolve_run_principal).
    initiated_by = await resolve_run_principal(pool._storage, session)
    await refuse_run_without_workspace_access(pool._storage, session, initiated_by)
    # The turn's person must still be able to read the bound graph (a revoked grant stops the next turn); a frozen snapshot's
    # access may be stale, so the live row decides.
    if pool._storage is not None:
        live_graph = graph if binding.graph_snapshot is None else (await pool._storage.get_storage(Graph).get(binding.graph_id) or graph)
        if live_graph is None or level_of(person_from_ref(initiated_by), live_graph.access) is None:
            raise NotFoundError(f"Graph {binding.graph_id!r} not found for session {session.id!r}")

    async def tool_manager_resolver(agent):
        toolset_ids = _toolset_ids_from_scoped(agent.tools)
        toolset_providers: dict = {}
        for toolset_id in toolset_ids:
            provider = await pool._provider_registry.get_toolset(
                toolset_id
            )
            toolset_providers[toolset_id] = provider
        # Invoker-supplied tools: the graph session's stored defs are
        # injected per NODE, gated by each node agent's flag (the
        # resolver receives the node's Agent). Rows for graph-node calls
        # carry node attribution in the checkpoint, not on the row.
        from primer.model.external_tool import ExternalToolCall

        node_external_tools = _external_defs_for(session, agent)
        node_call_storage = (
            pool._storage.get_storage(ExternalToolCall)
            if pool._storage is not None
            else None
        )
        if workspace_session is not None:
            gis = pool._build_graph_invocation_services(
                workspace=workspace,
                workspace_session=workspace_session,
                graph_session_id=session.id,
                initiated_by=initiated_by,
            )
            return ToolExecutionManager.for_workspace(
                toolset_providers=toolset_providers,
                session=workspace_session,
                approval_resolver=pool._approval_resolver,
                provider_registry=pool._provider_registry,
                parallel_readonly=pool.config.parallel_readonly_tool_calls,
                tools=agent.tools,
                graph_invocation_services=gis,
                initiated_by=initiated_by,
                external_tools=node_external_tools,
                external_call_storage=node_call_storage,
                event_recorder=_pool_event_recorder(pool),
                turn_no=session.turn_no,
                actor=ActorRef(kind="agent", id=agent.id),
            )
        # No holder slot (a graph session created before holder allocation): the manager still runs for THIS session, so
        # every context it builds names the row's session and workspace. Without them a node's tools saw no calling
        # session, which the reach rule reads as a person's call: every workspace.
        return ToolExecutionManager(
            toolset_providers=toolset_providers,
            approval_resolver=pool._approval_resolver,
            provider_registry=pool._provider_registry,
            tools=agent.tools,
            initiated_by=initiated_by,
            external_tools=node_external_tools,
            external_call_storage=node_call_storage,
            event_recorder=_pool_event_recorder(pool),
            turn_no=session.turn_no,
            run_scope=(session.id, session.workspace_id),
            actor=ActorRef(kind="agent", id=agent.id),
        )

    # (4) Optional handles wired in later phases.

    async def graph_resolver(subgraph_id: str):
        graph_storage = pool._storage.get_storage(Graph)
        row = await graph_storage.get(subgraph_id)
        if row is None or level_of(person_from_ref(initiated_by), row.access) is None:
            raise NotFoundError(
                f"Subgraph {subgraph_id!r} referenced by graph "
                f"{graph.id!r} not found"
            )
        return row

    # RouterRegistry singleton stashed on app.state at startup
    # (None if no callables registered). Pass through; the
    # executor only needs it for _CallableRouter edges.
    router_registry = getattr(pool, "_router_registry", None)

    # Relay ``session.metadata['graph_input']`` into the executor: Begin materialises its NodeOutput from it, and
    # without it any node reading a field of ``initial_input`` fails to render.
    graph_input = (session.metadata or {}).get("graph_input")

    # Resolve a toolset_id -> provider so tool_call nodes can invoke
    # internal-toolset tools (web__web_search, system__...), not just
    # workspace tools. Mirrors the agent path's per-toolset resolution.
    async def toolset_resolver(toolset_id: str):
        return await pool._provider_registry.get_toolset(toolset_id)

    # The workspace's agents.md, read now: every node agent of this graph run
    # follows it (see build_agent_executor for the missing / unreadable cases).
    workspace_instructions = await load_workspace_instructions(workspace)

    executor = WorkspaceGraphExecutor(
        graph=graph,
        agent_resolver=agent_resolver,
        llm_resolver=llm_resolver,
        tool_manager_resolver=tool_manager_resolver,
        state_repo=state_repo,
        graph_session_id=session.id,
        workspace_session=workspace_session,
        workspace_instructions=workspace_instructions,
        graph_resolver=graph_resolver,
        router_registry=router_registry,
        graph_input=graph_input,
        principal=None,
        identity=initiated_by,
        owns_session_lifecycle=True,
        toolset_resolver=toolset_resolver,
        approval_resolver=pool._approval_resolver,
        provider_registry=pool._provider_registry,
        max_parallel_nodes=pool.config.max_parallel_nodes,
        artifact_storage=await _resolve_default_artifact_storage(pool),
        turn_no=session.turn_no,
        tool_calls_as_claims_enabled=pool.config.tool_calls_as_claims_enabled,
        # The row's launch-time base prompt (Wiki First W4), for every node
        # agent of this run; read on every build, so resume carries it too.
        session_base_prompt=session.base_prompt,
        # The prime-workspace flag the Primer agent's manager prompt part renders on.
        workspace_is_prime=await _workspace_is_prime(pool._storage, session.workspace_id),
    )
    # The run's identity, from the session row. A reclaim of the same turn keeps it (turn_no only bumps on a successful
    # release); a new turn, a reopen or a restart changes it. reset_session bumps the invocation, not turn_no, so
    # turn_no alone would resume a reopened session's stale state.
    executor.bind_run_id(
        f"{int((session.metadata or {}).get('invocation', 1))}.{session.turn_no}"
    )
    return _GraphTurnDriver(executor)


async def resolve_llm_and_model(
    pool: "WorkerPool", agent, override_profile_id: str | None = None, person: Person | None = None,
):
    """Resolve both the adapter and the model facts for one turn, through :func:`primer.model_profile.resolve_llm`,
    which builds an :class:`~primer.llm.aggregated.AggregatedLLM` for an aggregated profile (its ``provider_id`` is
    null).
    """
    # ``person`` makes this a USE of the profile: asked first, so an unusable profile is refused before any adapter is built. The member
    # recursion below the resolver carries no person (an aggregate's grant covers its members; their providers are checked here too).
    if person is not None and pool._storage is not None:
        from primer.model.model_profile import ModelProfile
        from primer.model_profile.resolver import require_profile_use

        row = await pool._storage.get_storage(ModelProfile).get(override_profile_id or agent.model.profile_id)
        if row is not None:
            await require_profile_use(pool._storage, person, row)
    # Through pool._resolve_llm, not the module function directly: this
    # module's contract is that builders route via the pool so a test
    # monkeypatching pool._resolve_llm still steers resolution.
    return await pool._resolve_llm(agent, override_profile_id)


def infer_post_turn_status(
    pool: "WorkerPool", executor, session: WorkspaceSession,
) -> SessionStatus:
    """Map the executor's last ``Done.stop_reason`` to a SessionStatus.

    The executor itself sets WAITING for explicit waits (user-input prompt, tool approval) inside ``invoke``; this only
    covers an exit without a wait.
    """
    last_reason = getattr(executor, "last_done_reason", None)
    # Graph dispatch sets a sentinel - the graph executor runs the
    # whole graph in one invoke() call, so there's no follow-up
    # turn for the worker to schedule.
    if last_reason in ("graph_ended", "graph_failed"):
        return SessionStatus.ENDED
    if last_reason in ("max_tokens", "error", "content_filter"):
        return SessionStatus.WAITING
    return SessionStatus.RUNNING
