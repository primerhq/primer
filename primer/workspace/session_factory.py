"""Create workspace sessions, publish their initial turn and manage lifecycle transitions."""

from __future__ import annotations

from primer.access.person import Person, person_from_ref
from primer.access.policy import level_of

import asyncio
import contextvars
import functools
import json
import logging
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from pydantic_core import to_jsonable_python

import primer.observability.metrics as _metrics
from primer.int.claim import ClaimKind
from primer.model.agent import Agent
from primer.model.except_ import (
    ConfigError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from primer.model.graph import Graph
from primer.model.principal import PrincipalRef, person_ref
from primer.session.responder_attribution import (
    NewSessionResponderLedger,
    new_session_responder_ledger,
)
from primer.model.workspace import Workspace as WorkspaceRow
from primer.session.mutation_lock import session_lifecycle_lock
from primer.storage import raw_generation
from primer.workspace.session_creation import CreationAttempt, preparing_creation
from primer.model.workspace_session import (
    AgentBinding as OnDiskAgentBinding,
)
from primer.model.workspace_session import (
    AgentSessionBinding,
    BaseRunbookRef,
    GraphSessionBinding,
    SessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.session.runbook_seed import resolve_base_runbook
from primer.session.tool_wait_batches import is_tool_wait_park, park_has_jobs
from primer.session.yields import durably_mark_session_resumable


if TYPE_CHECKING:
    from primer.trigger.subscribers import TriggerFireMetadata


logger = logging.getLogger(__name__)

# Keys the runtime reads off a session's metadata and trusts, so only an internal writer sets them (security review GS-1): the channel
# reply binding and its relay flag, the trigger provenance whose subscription_id is the skip gate, the one-turn schema, restart's
# invocation counter, and graph_input (validated only when it comes through the create's own graph_input field).
RESERVED_SESSION_METADATA_KEYS = frozenset({
    "reply_binding", "relay_every_turn", "subscription_id", "trigger_id", "fire_id", "fired_at",
    "ephemeral_response_format", "invocation", "graph_input",
})


@dataclass
class SessionFactoryDeps:
    """Slot-backed starts need a workspace registry; auto-start also needs a claim engine."""

    storage_provider: Any
    claim_engine: Any
    scheduler: Any
    workspace_registry: Any | None = None


# X3.8: graph_input arrives over the session-create body, which the body-cap
# middleware admits up to the app's request-body cap (32 MiB by default). The
# pre-check uses that cap as its instance bound, so a body the middleware
# admitted is not refused here at the historical 1 MiB default.
_GRAPH_INPUT_MAX_INSTANCE_BYTES = 32 * 1024 * 1024

# X3.8: the pre-check validates on its own small pool, not the interactive
# user-regex pool that tap LIKE reads share (validate_bounded_off_loop's
# run_interactive): a slow tap read must not queue a session-create or
# invoke_graph pre-check, and vice versa.
_GRAPH_INPUT_SCHEMA_POOL = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="graph-input-schema"
)


async def validate_graph_input(
    value: Any, input_schema: dict[str, Any],
    *, max_instance_bytes: int = _GRAPH_INPUT_MAX_INSTANCE_BYTES,
) -> None:
    """Check ``value`` against a graph's ``Begin.input_schema``; raise :class:`ValidationError` (a 422) when it does not match.

    The one pre-check of a graph's input, for session create and for ``invoke_graph`` (lane K2 round 1, ruling
    K2-4). The schema is the graph author's and the instance the caller's, so its regex keywords run bounded
    and off the event loop, on this module's own small pool (X3.8: not the interactive user-regex pool that
    tap LIKE reads share): a backtracking pattern in Begin.input_schema must not hold this replica's loop for
    minutes (review 2026-11-23, 7.1), and a slow tap read must not queue a session-create or invoke_graph
    pre-check. A schema that cannot be checked in time is refused with a clear 422, not a hang; a stored
    schema that is itself invalid (a ``jsonschema.SchemaError`` from the check) is refused the same way
    (X3.8: it used to escape as a 500). The instance bound is the app's request-body cap (X3.8), so a
    graph_input the body-cap middleware admitted is not refused here at the historical 1 MiB default.
    """
    import jsonschema as _jsonschema  # local import keeps top clean

    from primer.common.bounded_jsonschema import validate_bounded
    from primer.common.user_regex import UserRegexError, UserRegexTimeout

    # The same context-copy + run_in_executor shape run_interactive uses, on the dedicated pool above.
    context = contextvars.copy_context()
    call = functools.partial(
        context.run, validate_bounded, value, input_schema,
        label="input_schema", max_instance_bytes=max_instance_bytes,
    )
    try:
        await asyncio.get_running_loop().run_in_executor(
            _GRAPH_INPUT_SCHEMA_POOL, call
        )
    except _jsonschema.SchemaError as exc:
        # The stored schema is not a valid JSON schema (the graph author's
        # error, not the caller's): a clear 422 naming it (X3.8: it used to
        # escape the pre-check as a 500).
        raise ValidationError(
            f"the graph's input_schema is not a valid JSON schema: {exc.message}"
        ) from exc
    except _jsonschema.ValidationError as exc:
        raise ValidationError(
            f"graph_input invalid at path "
            f"{list(exc.absolute_path)!r}: {exc.message}"
        ) from exc
    except UserRegexTimeout as exc:
        raise ValidationError(
            f"graph_input cannot be validated in time: the input_schema "
            f"patterns used their {exc.seconds:g} s matching budget "
            "(a pattern with overlapping or nested repeats, such as "
            "(a|aa)+, backtracks on long values)"
        ) from exc
    except UserRegexError as exc:
        raise ValidationError(
            f"graph input_schema has a pattern that cannot be used: {exc}"
        ) from exc


async def create_report_subscription(sp: Any, *, child_id: str, target_session_id: str) -> None:
    """The report-back one-shot: a ``session.ended`` subscription that reports the child to its target when it ends.

    The cursor is pinned at the event store's STABLE HEAD before the subscription row lands, the way a new subscriber
    must start (``primer/events/stable_head``): a fresh subscription with no stored cursor would start at the dispatcher's
    CURRENT max id and skip an end event that committed between the row write and the first drain, so the report would
    never go out. A cursor with no subscription (a crash between the two writes) is harmless.
    """
    from primer.events.stable_head import stable_head
    from primer.model.event import EventFilter, EventSubscription, FieldMatcher, SessionReportSink

    store = sp.get_event_store()
    subscription = EventSubscription(
        id=f"evsub-{uuid.uuid4().hex[:12]}",
        description=f"report the end of session {child_id} to session {target_session_id}",
        filter=EventFilter(
            event_types=["session.ended"],
            fields=[FieldMatcher(path="session_id", op="eq", value=child_id)],
        ),
        sink=SessionReportSink(source_session_id=child_id, target_session_id=target_session_id),
        managed_by="system",
    )
    await store.set_cursor(subscription.id, await stable_head(store))
    await sp.get_storage(EventSubscription).create(subscription)


async def start_workspace_session(
    *,
    workspace_id: str,
    binding: SessionBinding,
    initial_instructions: str | None,
    base_prompt: str | None = None,
    base_runbook: str | None = None,
    graph_input: Any | None,
    auto_start: bool,
    metadata: dict | None,
    parent_session_id: str | None,
    autonomous: bool | None = None,
    deps: SessionFactoryDeps,
    name: str | None = None,
    initiated_by: PrincipalRef | None = None,
    trusted_starter: PrincipalRef | None = None,
    external_tools: "list | None" = None,
    system_metadata: dict | None = None,
    workspace_person: Person | None = None,
    calling_session_id: str | None = None,
    calling_turn_no: int | None = None,
    priority: int | None = None,
    fire_priority: int | None = None,
    fire_metadata: TriggerFireMetadata | None = None,
    report_back: bool = False,
) -> WorkspaceSession:
    """Full create flow shared by the REST route and the workspaces tool:
    validate workspace + binding (+ graph_input vs Begin.input_schema),
    allocate the on-disk slot via deps.workspace_registry, then persist
    via create_session. Raises NotFoundError (workspace) / ValidationError
    (agent, graph, graph_input).

    Shared with ``POST /v1/workspaces/{wid}/sessions``
    (:mod:`primer.api.routers.sessions`) so the REST endpoint and the
    ``create_workspace_session`` MCP tool share one canonical path.

    ``metadata`` is the caller's and may not name a key in
    :data:`RESERVED_SESSION_METADATA_KEYS` (ValidationError, 422);
    ``system_metadata`` is an internal creator's (a trigger fire's
    provenance) and is stored over it. ``trusted_starter`` is separate from
    ``initiated_by`` on purpose: only a server-authenticated human create path
    may opt the initial USER_INPUT into responder attribution.
    ``fire_priority`` is the priority a trigger fire configured on its
    subscription: on a fire it overrides whatever the fire would otherwise
    choose (the agent default, or 0 on an interactive fire); ``None`` keeps
    today's behaviour.
    """
    reserved = sorted(RESERVED_SESSION_METADATA_KEYS.intersection(metadata or {}))
    if reserved:
        raise ValidationError(
            f"metadata may not set the system key(s) {', '.join(reserved)}: the runtime sets them itself. Bind a channel with "
            "PUT /v1/workspaces/{id}/reply_binding, and pass graph input in the graph_input field."
        )
    # report-back (design 3.1): the report target is the explicit parent, else the calling session. Neither is a target, and the
    # report has nowhere to go: a bad request naming the field, before anything is written.
    if report_back and not (parent_session_id or calling_session_id):
        raise ValidationError(
            "report_back needs a target: the new session would report its end to no one. Pass parent_session_id, or call this "
            "from a session (the report goes to the calling session by default)."
        )
    workspaces = deps.storage_provider.get_storage(WorkspaceRow)
    agents = deps.storage_provider.get_storage(Agent)
    graphs = deps.storage_provider.get_storage(Graph)

    workspace = await workspaces.get(workspace_id)
    if workspace is None:
        raise NotFoundError(f"Workspace {workspace_id!r} does not exist")
    # A workspace being destroyed takes no new session (review of #874, D1): its delete has ranked the open sessions it will end, and a
    # session started after that scan would be ended unranked. Answered as a workspace that no longer exists, which it is about to be.
    # ``is_being_destroyed`` sees a destroy in this process from its first step; the row's ``terminating`` phase, which the destroy writes once
    # its rank scan has passed, sees one in any process (round 2 of #917, item 10). A start already past this check when the mark lands can
    # publish only if its final locked check still admits it.
    being_destroyed = getattr(deps.workspace_registry, "is_being_destroyed", None)
    if workspace.phase == "terminating" or (callable(being_destroyed) and being_destroyed(workspace_id)):
        raise NotFoundError(f"Workspace {workspace_id!r} does not exist")

    resolved_agent = None
    resolved_graph = None
    if isinstance(binding, AgentSessionBinding):
        resolved_agent = await agents.get(binding.agent_id)
        # An agent the starting person cannot read answers like a missing one (read = see it, run it; spec 6.2).
        if resolved_agent is None or level_of(person_from_ref(initiated_by), resolved_agent.access) is None:
            raise ValidationError(
                f"Agent {binding.agent_id!r} does not exist"
            )
    elif isinstance(binding, GraphSessionBinding):
        resolved_graph = await graphs.get(binding.graph_id)
        if resolved_graph is None or level_of(person_from_ref(initiated_by), resolved_graph.access) is None:
            raise ValidationError(
                f"Graph {binding.graph_id!r} does not exist"
            )
        # Enforce runnability at session-start (the canonical create path
        # for REST + create_workspace_session MCP). Graph *creation* now
        # permits empty / partial drafts; a graph must actually be runnable
        # — exactly one Begin, >=1 End, End reachable, bounded loops —
        # before a session may bind to it. Surface as 422, not a mid-run
        # crash.
        try:
            resolved_graph.assert_runnable()
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        # Pre-validate graph_input against the graph's Begin.input_schema
        # before persisting the session row. The workspace executor reads
        # ``session.metadata['graph_input']`` as the initial input, so any
        # shape mismatch must surface as a 422 at create time rather than
        # blowing up the first turn. When no Begin or no schema is
        # present we accept whatever was sent (back-compat).
        from primer.model.graph import _BeginNode

        begin = next(
            (n for n in resolved_graph.nodes if isinstance(n, _BeginNode)),
            None,
        )
        if begin is not None and begin.input_schema is not None:
            resolved_input: Any | None = graph_input
            if resolved_input is None and initial_instructions:
                # Legacy fallback: parse initial_instructions as JSON so
                # callers that still drive graphs through that field
                # continue to work.
                try:
                    resolved_input = json.loads(initial_instructions)
                except json.JSONDecodeError as exc:
                    raise ValidationError(
                        "initial_instructions for graph with "
                        "input_schema must be valid JSON (or pass "
                        "graph_input directly)"
                    ) from exc
            if resolved_input is None:
                raise ValidationError(
                    f"graph {binding.graph_id!r} requires graph_input"
                )
            await validate_graph_input(resolved_input, begin.input_schema)
            # Normalise so the persistence block below writes the
            # validated value (covers the legacy
            # initial_instructions-as-JSON fallback path).
            graph_input = resolved_input

    # A seed runbook (base_runbook) is read here, before the sid and the
    # on-disk slot exist: a 422 or a 404 must not leave a slot behind. The
    # page's stored text becomes the session's base prompt, ahead of the
    # caller's own base_prompt when one is given (one blank line between),
    # and the row records the page with the wiki hash it was read from.
    base_runbook_ref: BaseRunbookRef | None = None
    if base_runbook is not None:
        runbook_text, base_runbook_ref = await resolve_base_runbook(
            deps.storage_provider, base_runbook,
        )
        if base_prompt is None:
            base_prompt = runbook_text
        else:
            # One blank line between the page text (stored with a trailing
            # newline) and the caller's prompt, never two.
            base_prompt = runbook_text.rstrip("\n") + "\n\n" + base_prompt

    # Pre-generate the sid so we can allocate the on-disk slot BEFORE
    # the factory's auto_start path makes the row claimable. Spec §12.5
    # (Plan §3.2): persist + auto-start + claim registration live in
    # create_session so the trigger dispatcher, this helper and the
    # REST handler share one canonical create path.
    # Registration gate for invoker-supplied tools on the initial turn,
    # BEFORE any slot allocation. Agent bindings check the resolved
    # agent's flag; graph bindings need at least one agent node whose
    # agent allows them (injection is then gated per node, so flag-off
    # nodes never see the defs).
    bound_source = resolved_agent if resolved_agent is not None else resolved_graph
    if bound_source is None:
        raise ValidationError("session creation requires an agent or graph binding")
    sources = [bound_source]
    if external_tools:
        if resolved_agent is not None:
            if not resolved_agent.allow_external_tools:
                raise ValidationError(
                    "this session's agent does not have "
                    "allow_external_tools enabled; external_tools rejected"
                )
        elif resolved_graph is not None:
            node_agent_ids = {
                n.agent_id
                for n in resolved_graph.nodes
                if getattr(n, "kind", None) == "agent"
            }
            any_allows = False
            for aid in sorted(node_agent_ids):
                a = await agents.get(aid)
                if a is not None and a.allow_external_tools:
                    sources.append(a)
                    any_allows = True
                    break
            if not any_allows:
                raise ValidationError(
                    f"no agent node in graph {resolved_graph.id!r} has "
                    "allow_external_tools enabled; external_tools rejected"
                )
        else:
            raise ValidationError(
                "external_tools requires an agent or graph binding"
            )

    sid = f"sess-{uuid.uuid4().hex[:12]}"

    # report-back (design 3.1): the report target is the explicit parent, else the calling session. The row records that
    # target as parent_session_id (the Audit list nests on it); without report_back the row keeps the explicit parent only.
    report_target = (parent_session_id or calling_session_id) if report_back else parent_session_id

    if auto_start and deps.claim_engine is None:
        raise ConfigError("an auto-starting workspace session requires a ClaimEngine")
    async with preparing_creation(
        deps.storage_provider, sid=sid, workspace=workspace, person=workspace_person,
        sources=sources, caller_id=calling_session_id, caller_turn=calling_turn_no,
        requested_priority=priority, fire=fire_metadata, fire_override=fire_priority,
        binding_default=bound_source.default_priority,
    ) as attempt:
        initial_last_seq, initial_responder_ledger = await _materialize_initial_slot(
            deps=deps, workspace_id=workspace_id, sid=sid, binding=binding, resolved_agent=resolved_agent,
            initial_instructions=initial_instructions, parent_session_id=report_target, name=name,
            trusted_starter=trusted_starter,
        )
        row = await create_session(
            workspace_id=workspace_id,
            binding=binding,
            initial_instructions=initial_instructions,
            base_prompt=base_prompt,
            base_runbook=base_runbook_ref,
            graph_input=graph_input,
            auto_start=auto_start,
            metadata={**(metadata or {}), **(system_metadata or {})},
            parent_session_id=report_target,
            autonomous=autonomous,
            session_id=sid,
            name=name,
            initiated_by=initiated_by,
            external_tools=external_tools,
            initial_last_seq=initial_last_seq,
            initial_responder_ledger=initial_responder_ledger,
            creation_attempt=attempt,
            deps=deps,
        )
    # report-back (design 3.1): beside the committed row, the one-shot subscription that reports the child's end to its
    # target (the row's parent_session_id, resolved above).
    if report_back:
        try:
            await create_report_subscription(
                deps.storage_provider,
                child_id=row.id,
                target_session_id=report_target,
            )
        except Exception:
            # All-or-nothing from the caller's view (review F2): a subscription write that fails after the row commits would
            # leave a session that exists and never reports, and a retry would duplicate it. Delete the just-written row
            # (its slot, ledger and claim) and return the error: the caller sees either a session that reports, or nothing.
            from primer.session.purge import delete_session_rows

            logger.exception(
                "report-back subscription write failed for session %s; deleting the just-written row (all-or-nothing create)",
                row.id,
            )
            if deps.claim_engine is not None:
                try:
                    await deps.claim_engine.delete_lease(ClaimKind.SESSION, row.id)
                except Exception:  # noqa: BLE001 - the row delete below is the rollback; a stale claim of a missing row is inert
                    logger.warning(
                        "all-or-nothing create: the claim of session %s could not be deleted", row.id, exc_info=True,
                    )
            await delete_session_rows(
                deps.storage_provider, row.id,
                workspace_registry=deps.workspace_registry, workspace_id=workspace_id,
            )
            raise
    from primer.events.recorder import actor_of, recorder_for
    await recorder_for(deps.storage_provider).emit(
        "session.invoked",
        actor=actor_of(initiated_by),
        workspace_id=workspace_id,
        session_id=row.id,
        payload={
            "binding": binding.model_dump(mode="json"),
            "auto_start": auto_start,
        },
    )
    return row


async def _materialize_initial_slot(
    *, deps: SessionFactoryDeps, workspace_id: str, sid: str, binding: SessionBinding,
    resolved_agent: Agent | None, initial_instructions: str | None, parent_session_id: str | None,
    name: str | None, trusted_starter: PrincipalRef | None,
) -> tuple[int, NewSessionResponderLedger]:
    """Flush the initial USER_INPUT and bind its provenance before a worker can acquire the child."""
    if isinstance(binding, AgentSessionBinding):
        assert resolved_agent is not None  # guarded above
        on_disk_binding = OnDiskAgentBinding(
            agent_id=resolved_agent.id,
            agent_name=resolved_agent.id,
            registered_tool_ids=list(resolved_agent.tools or []),
            allow_external_tools=resolved_agent.allow_external_tools,
        )
    elif isinstance(binding, GraphSessionBinding):
        # Synthetic AgentBinding for the graph-holder slot. The
        # registered_tool_ids list is informational only; the per-node
        # tool managers register their own toolsets via the worker
        # pool's tool_manager_resolver. The workspace tools (ls/read/
        # write/exec/...) become available to every graph node via the
        # AgentSession the executor consumes.
        on_disk_binding = OnDiskAgentBinding(
            agent_id=f"graph:{binding.graph_id}",
            agent_name=f"graph:{binding.graph_id}",
            registered_tool_ids=[],
        )
    else:
        raise ValidationError("unsupported session binding")
    live_workspace = await deps.workspace_registry.get_workspace(workspace_id)
    await live_workspace.start_session(
        on_disk_binding, id=sid, instructions=initial_instructions,
        parent_session_id=parent_session_id, name=name,
    )

    initial_last_seq = 0
    initial_input_at: datetime | None = None
    initial_input_payload: dict[str, Any] | None = None
    creation_occurrence_id: str | None = None
    if initial_instructions:
        from primer.model.workspace_session import (
            SessionMessageKind,
            SessionMessageRecord,
        )
        from primer.session.persistence import WorkspaceMessageWriter

        writer = WorkspaceMessageWriter(
            workspace_io=live_workspace, session_id=sid, start_seq=0,
        )
        initial_input_at = datetime.now(timezone.utc)
        initial_input_payload = {"text": initial_instructions}
        creation_occurrence_id = uuid.uuid4().hex
        initial_last_seq = await writer.append(SessionMessageRecord(
            seq=1,  # overwritten by the writer's monotonic counter
            kind=SessionMessageKind.USER_INPUT,
            payload=initial_input_payload,
            created_at=initial_input_at,
        ))
        await writer.flush()

    starter = person_ref(trusted_starter)
    initial_responder_ledger = new_session_responder_ledger(
        session_id=sid,
        starter=starter if initial_last_seq else None,
        creation_occurrence_id=creation_occurrence_id,
        user_input_seq=initial_last_seq or None,
        user_input_payload=initial_input_payload,
        accepted_at=initial_input_at,
    )

    return initial_last_seq, initial_responder_ledger


async def revive_stale_ended_slot(slot: Any) -> None:
    """A slot handle that reads ENDED under a row that is alive is a stale mirror: bring it back to what the row says.

    Two ways it goes stale. Another process reopened the session (the API's wake, a sibling worker): the disk says running, this handle never
    rewinds its ENDED view, so ``adopt_reopen_from_disk``. Or a turn failed and its slot was ended on disk while the row rests: the reopen the
    failure exit makes did not land, so ``reopen``. Without either, ``WorkspaceAgentExecutor.invoke`` refuses a turn on a live session ("cannot
    invoke ENDED session"). A slot without these members (a test double) is left alone.
    """
    adopt = getattr(slot, "adopt_reopen_from_disk", None)
    reopen = getattr(slot, "reopen", None)
    if adopt is None or reopen is None:
        return
    await adopt()
    if await slot.status() == SessionStatus.ENDED:
        await reopen()


async def ensure_agent_slot(workspace: Any, session: WorkspaceSession, agent: Any) -> Any:
    """The on-disk slot of an agent-bound session row on ``workspace``: the one that exists, else a new one allocated now under the row's id.

    A row made by :func:`create_session` alone (the main operator session, before it allocated its slot at creation) has no slot, and a turn cannot be
    built without one; a sandbox workspace rehydrates a slot from its state repo and finds nothing. The binding is the one :func:`start_workspace_session`
    writes. Called when a session is created and when its turn is built, so a row that predates the fix is repaired on its next turn.
    """
    existing = await workspace.get_session(session.id)
    if existing is not None:
        if session.status is not SessionStatus.ENDED:
            await revive_stale_ended_slot(existing)
        return existing
    return await workspace.start_session(
        OnDiskAgentBinding(
            agent_id=agent.id,
            agent_name=agent.id,
            registered_tool_ids=list(agent.tools or []),
            allow_external_tools=agent.allow_external_tools,
        ),
        id=session.id,
        instructions=None,
        parent_session_id=session.parent_session_id,
        name=session.name,
    )


async def ensure_session_slot(workspace: Any, session: WorkspaceSession, storage_provider: Any) -> Any | None:
    """The on-disk slot of a session row, made now when it has none; ``None`` when it cannot be made (an agent binding whose agent is gone).

    For a writer that must put something into the slot BEFORE the turn is built: the API-side steer appends the instruction to the slot's history, and a
    steer that ran while the slot was missing wrote only the display log, so the model was sent a conversation with no user message. An agent binding
    uses its snapshot or the stored agent; a graph binding gets the same holder slot :func:`start_workspace_session` gives it.
    """
    existing = await workspace.get_session(session.id)
    if existing is not None:
        return existing
    binding = session.binding
    if isinstance(binding, GraphSessionBinding):
        return await workspace.start_session(
            OnDiskAgentBinding(agent_id=f"graph:{binding.graph_id}", agent_name=f"graph:{binding.graph_id}", registered_tool_ids=[]),
            id=session.id, instructions=None, parent_session_id=session.parent_session_id, name=session.name,
        )
    agent = getattr(binding, "agent_snapshot", None) or await storage_provider.get_storage(Agent).get(binding.agent_id)
    if agent is None:
        return None
    return await ensure_agent_slot(workspace, session, agent)


async def create_session(
    *,
    workspace_id: str,
    binding: SessionBinding,
    initial_instructions: str | None,
    base_prompt: str | None = None,
    base_runbook: BaseRunbookRef | None = None,
    graph_input: Any | None,
    auto_start: bool,
    metadata: dict | None,
    deps: SessionFactoryDeps,
    parent_session_id: str | None = None,
    session_id: str | None = None,
    autonomous: bool | None = None,
    name: str | None = None,
    initiated_by: PrincipalRef | None = None,
    external_tools: "list | None" = None,
    initial_last_seq: int = 0,
    initial_responder_ledger: NewSessionResponderLedger | None = None,
    creation_attempt: CreationAttempt | None = None,
) -> WorkspaceSession:
    """Persist a :class:`WorkspaceSession` row + optionally auto-start.

    Steps mirror :func:`primer.api.routers.sessions.create_session` so
    the two call paths produce identical rows:

    1. Build the complete initial row before inserting it.
    2. Fold ``graph_input`` into ``metadata['graph_input']`` for graph
       bindings.
    3. If ``auto_start``: insert ``RUNNING/claimable`` with ``started_at``,
       call ``scheduler.enqueue(sid)`` (best-effort - a broken
       scheduler must not strand the row), and upsert with the
       :class:`ClaimEngine` so the worker pool sees the row.
    4. If NOT ``auto_start``: the session stays in ``CREATED`` with no
       lease registered. The worker never claims it until the caller
       later calls the resume route (POST .../resume), which performs
       its own upsert.

    Returns the persisted (and possibly auto-started) session row.

    ``session_id`` lets the caller pre-generate the id so it can run
    its own setup (e.g., on-disk slot allocation) before the row lands
    in storage. When ``None``, a fresh ``sess-<hex>`` id is generated.

    ``initial_last_seq`` (01a04dde-b331): when the caller already wrote
    a modern USER_INPUT record for ``initial_instructions`` before this
    call (``start_workspace_session`` does, immediately after on-disk
    slot allocation), the row must be PERSISTED with ``last_seq`` set to
    that record's seq from the moment it first exists - baked into the
    initial ``WorkspaceSession(...)`` construction below, before
    ``sessions_storage.create`` or any auto_start claim/enqueue call, so
    there is no window where the row reads a stale ``last_seq=0`` while
    the log already holds a real seq that a worker's own turn-start
    writer could collide with. Defaults to 0 (today's implicit
    behaviour) for every other caller of this shared factory function
    (trigger subscribers, the workspaces MCP tool) that doesn't
    pre-write anything.

    ``base_prompt`` (Wiki First W4): the launch-time base prompt, written
    to the row exactly once, here, and never again - every other session
    writer is field-scoped or a read, so the create is the only write and
    the field is immutable by construction.

    ``base_runbook``: the reference to the system runbook the page text
    was read from (``start_workspace_session`` resolves it); the create
    writes it to the row the same once-only way, and it stays with the
    stored text for the row's life, after the page has moved on.
    """
    # Config guard: an auto_start session that has no ClaimEngine to register
    # with flips to RUNNING but is NEVER claimed by any worker -- it hangs in
    # RUNNING forever (the "None-deps silently hangs a session" class of bug;
    # see the webhook background-task path that historically passed
    # claim_engine=None). Fail loud at construction instead of stranding the
    # row. The non-auto_start path is exempt: it deliberately leaves the row
    # in CREATED with no lease until an explicit resume/start (which performs
    # its own upsert), so a None claim_engine there is legitimate.
    if auto_start and deps.claim_engine is None:
        raise ConfigError(
            "create_session(auto_start=True) requires a ClaimEngine: with "
            "deps.claim_engine=None the session would flip to RUNNING but "
            "never be claimed by a worker, hanging forever. Thread the real "
            "claim_engine into SessionFactoryDeps (and DispatchDeps for the "
            "trigger/webhook dispatch paths)."
        )

    sid = session_id if session_id is not None else f"sess-{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)

    md: dict[str, Any] = dict(metadata or {})
    # Graph bindings carry graph_input on metadata so the workspace
    # graph executor can pick it up as the initial input. Mirrors the
    # router's behaviour at primer/api/routers/sessions.py.
    if isinstance(binding, GraphSessionBinding) and graph_input is not None:
        md["graph_input"] = graph_input

    responder_ledger = initial_responder_ledger or new_session_responder_ledger(
        session_id=sid,
    )
    session = WorkspaceSession(
        id=sid,
        priority=creation_attempt.receipt.priority if creation_attempt is not None else 0,
        workspace_id=workspace_id,
        binding=binding,
        status=SessionStatus.RUNNING if auto_start else SessionStatus.CREATED,
        turn_status="claimable" if auto_start else "idle",
        started_at=now if auto_start else None,
        name=(name.strip() or None) if isinstance(name, str) else name,
        parent_session_id=parent_session_id,
        initial_instructions=initial_instructions,
        base_prompt=base_prompt,
        base_runbook=base_runbook,
        metadata=md,
        autonomous=autonomous,
        initiated_by=initiated_by,
        created_at=now,
        last_seq=initial_last_seq,
        **responder_ledger.fields(),
        external_tools=(
            [d.model_dump(by_alias=True) for d in external_tools]
            if external_tools
            else None
        ),
    )
    if creation_attempt is None:
        await deps.storage_provider.get_storage(WorkspaceSession).create(session)
    else:
        await creation_attempt.publish(deps.storage_provider, session)

    if auto_start:
        # Best-effort scheduler enqueue: the row is the source of truth.
        # A scheduler outage must not roll back the session.
        try:
            await deps.scheduler.enqueue(sid)
        except Exception as exc:  # noqa: BLE001 — defensive perimeter
            logger.warning(
                "session_factory: scheduler.enqueue(%r) raised: %s",
                sid, exc,
            )

    # ClaimEngine upsert - only when the session is actually starting now
    # (auto_start=True). When auto_start=False the session stays in CREATED
    # with no lease, so the worker never claims it. The explicit-start path
    # (POST .../resume) performs its own upsert when the operator later
    # transitions the row to RUNNING. The claim_engine-None case is impossible
    # here: the auto_start guard at the top of this function already raised.
    if auto_start:
        try:
            await deps.claim_engine.upsert(ClaimKind.SESSION, sid)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "session_factory: claim_engine.upsert(%r) raised: %s",
                sid, exc,
            )

    return session


@dataclass
class SessionCancelDeps:
    """Bundle of collaborators :func:`cancel_session` needs.

    ``event_bus`` is optional: when present, the ``running`` cancel path
    publishes ``session:{id}:cancel`` so the engine-path worker's
    ``_cancel_watcher`` preempts the in-flight turn. When ``None`` the
    publish is skipped (the legacy ``scheduler.signal_cancel`` still
    fires).
    """

    storage_provider: Any
    scheduler: Any
    claim_engine: Any
    event_bus: Any | None = None
    # Optional: when present, an INLINE cancel (created/waiting/paused, i.e.
    # no worker is leasing the turn) also mirrors the terminal status onto
    # the workspace's on-disk AgentSession slot (``session.json``) so the
    # workspace-side reads (``get_workspace_session`` / ``list_*``) agree
    # with the scheduler row. Absent it, the inline-cancel path still
    # updates the scheduler row (back-compat); only the on-disk mirror is
    # skipped.
    workspace_registry: Any | None = None


async def _mirror_inline_cancel_to_slot(
    *, workspace_id: str, session_id: str, deps: SessionCancelDeps,
) -> None:
    """Best-effort: commit ENDED/cancelled onto the on-disk AgentSession.

    Only the inline-cancel path needs this: a RUNNING cancel is converged
    by the worker's dispatch terminal transition (which already mirrors the
    slot), but a created/waiting/paused session is ended here without a
    worker ever touching its slot. Never raises -- a registry / slot /
    commit failure must not fail the cancel (the authoritative scheduler
    row is already written by the caller).
    """
    registry = getattr(deps, "workspace_registry", None)
    if registry is None:
        return
    try:
        ws = await registry.get_workspace(workspace_id)
        session = await ws.get_session(session_id)
        if session is None:
            return
        if (await session.status()) == SessionStatus.ENDED:
            return
        await session.set_status(SessionStatus.ENDED, ended_reason="cancelled")
    except Exception:  # noqa: BLE001 -- advisory; never block the cancel
        logger.warning(
            "cancel_session: failed to mirror inline cancel onto slot for %s",
            session_id, exc_info=True,
        )


async def cancel_session(
    *, workspace_id: str, session_id: str, deps: SessionCancelDeps
) -> WorkspaceSession:
    """Hard-cancel a session (shared by the REST route + the workspaces tool).

    created/waiting/paused -> ended/cancelled inline + drop the claim lease;
    running -> set cancel_requested + publish session:{id}:cancel +
    signal_cancel; a parked running row (waiting on an approval / ask_user
    answer) also gets its park flipped to 'resumable' (a row already
    'resumable' gets no flip) and its lease re-armed as an idempotent
    upsert, so the next claim ends it at the pool's resumable-cancel
    branch, which uses the same full cancelled terminal as a normal
    turn's claim-time exit -- a parked session holds no worker scope, so
    the flag alone would sit until someone answered or parked_until
    passed (review 2026-11-23, 1.4). A row that ended between the read
    and the flip gets no lease; a failed re-arm is logged, not raised
    (the cancel still answers, publishes and signals).
    Raises NotFoundError (missing/mismatched) / ConflictError (already ended).

    Shared with ``POST .../sessions/{sid}/cancel``
    (:mod:`primer.api.routers.sessions`) so the REST endpoint and the
    ``cancel_workspace_session`` MCP tool share one canonical path.
    """
    sessions = deps.storage_provider.get_storage(WorkspaceSession)

    # Serialize the whole read-modify-write (+ lease mutation) against a
    # concurrent resume/pause on the same session. Without this, a resume
    # racing this cancel can clobber the ENDED write back to RUNNING while
    # this branch drops the lease, leaving a RUNNING row no worker can
    # claim (T0432). See primer.session.mutation_lock.
    async with session_lifecycle_lock().acquire(session_id):
        # Each write is ONE field-scoped patch_if fenced on the status it was decided from, never the whole row read here: the lock is this
        # process's alone, and a wake on another process may have reserved a seq or armed a turn since the read (its last_seq and turn
        # would be put back, and the next writer would repeat its seq: review N5 of the G7-03 fix). A refused fence is decided again.
        for _attempt in range(3):
            s = await sessions.get(session_id)
            if s is None or s.workspace_id != workspace_id:
                raise NotFoundError(
                    f"Session {session_id!r} does not exist on workspace "
                    f"{workspace_id!r}"
                )
            if s.status == SessionStatus.ENDED:
                raise ConflictError(f"Session {session_id!r} has ended")
            if s.status in {
                SessionStatus.CREATED,
                SessionStatus.WAITING,
                SessionStatus.PAUSED,
            }:
                try:
                    ended = await sessions.patch_if(
                        session_id,
                        to_jsonable_python({
                            "status": SessionStatus.ENDED, "ended_reason": "cancelled", "ended_at": datetime.now(timezone.utc),
                        }),
                        where={"status": [raw_generation(s, "status")]},
                    )
                except NotFoundError:
                    raise NotFoundError(
                        f"Session {session_id!r} does not exist on workspace {workspace_id!r}"
                    ) from None
                if ended is None:
                    continue
                # Mirror onto the on-disk slot so workspace-side reads agree (no
                # worker runs for an inline-cancelled session, so nothing else
                # would update session.json).
                await _mirror_inline_cancel_to_slot(
                    workspace_id=workspace_id, session_id=session_id, deps=deps,
                )
                # This row ends HERE, with no worker to reach the terminal transition that lands session.ended (the
                # report-back delivery, design 3.3, reads that event): land it directly.
                from primer.session.dispatch import publish_session_ended

                await publish_session_ended(
                    storage_provider=deps.storage_provider, event_bus=deps.event_bus,
                    session=ended, ended_reason="cancelled", claim_engine=deps.claim_engine,
                )
                # Drop the lease -- session is gone, no point claiming it.
                if deps.claim_engine is not None:
                    await deps.claim_engine.delete_lease(
                        ClaimKind.SESSION, session_id
                    )
                return ended
            now = datetime.now(timezone.utc)
            try:
                flagged = await sessions.patch_if(
                    session_id,
                    to_jsonable_python({"cancel_requested": True, "cancel_requested_at": now}),
                    where={"status": [raw_generation(s, "status")]},
                )
            except NotFoundError:
                raise NotFoundError(
                    f"Session {session_id!r} does not exist on workspace {workspace_id!r}"
                ) from None
            if flagged is None:
                continue
            s = flagged
            break
        else:
            raise ConflictError(f"Session {session_id!r} changed status while it was being cancelled; try again")
        # A parked RUNNING row (waiting on an approval or an ask_user
        # answer) holds no worker scope: the park dropped its lease, so
        # the cancel_requested flag above would sit until a person
        # answers or parked_until passes. Flip the park to 'resumable'
        # -- the same guarded patch a wake of it lands, fenced on the
        # park it was read from -- and re-arm the lease as an
        # idempotent upsert, so the next claim ends it at the pool's
        # resumable-cancel branch (primer/worker/pool.py), which takes
        # the same full cancelled terminal as a normal turn's claim-time
        # exit (_end_cancelled_at_claim in dispatch.py; review 2026-11-23,
        # 1.4 + K1 round 1). A row a wake already flipped (resumable)
        # gets the same re-arm: the upsert is idempotent, and a lease
        # lost to a failed or crashed re-arm is exactly what a retried
        # cancel restores.
        if s.parked_status in {"parked", "resumable"}:
            if s.parked_status == "parked":
                parked_at_spellings = [raw_generation(s, "parked_at")]
                if (
                    s.parked_at is not None
                    and s.parked_at.isoformat() not in parked_at_spellings
                ):
                    parked_at_spellings.append(s.parked_at.isoformat())
                flipped = await sessions.patch_if(
                    session_id,
                    to_jsonable_python({
                        "parked_status": "resumable",
                        "resumable_at": now,
                    }),
                    where={
                        "status": [raw_generation(s, "status")],
                        "parked_status": [raw_generation(s, "parked_status")],
                        "parked_at": parked_at_spellings,
                    },
                )
                if flipped is not None:
                    s = flipped
            # Re-arm only while the row is still a non-ENDED park, decided
            # from a fresh read: the flip just proved it for a row we
            # flipped, and for a row a wake already flipped the fresh row
            # settles whether it ended in the meantime -- a row that ended
            # gets no lease.
            fresh = await sessions.get(session_id)
            if fresh is not None:
                s = fresh
                if (
                    fresh.status != SessionStatus.ENDED
                    and fresh.parked_status in {"parked", "resumable"}
                ):
                    if deps.claim_engine is not None:
                        try:
                            await deps.claim_engine.mark_resumable(
                                ClaimKind.SESSION, session_id
                            )
                        except Exception as exc:  # noqa: BLE001
                            # A failed re-arm must not fail the cancel:
                            # the flag stands and the publish and signal
                            # below still fire, so a worker holding a turn
                            # acts on it; a retried cancel re-arms (the
                            # upsert is idempotent).
                            logger.warning(
                                "cancel_session: could not re-arm the claim "
                                "lease of parked session %s; the cancel still "
                                "applies and a retried cancel re-arms",
                                session_id,
                                exc_info=True,
                            )
        # Publish on the bus so the engine-path worker's _cancel_watcher
        # preempts the running turn. The WS interrupt handler publishes the
        # same key.
        if deps.event_bus is not None:
            try:
                await deps.event_bus.publish(f"session:{session_id}:cancel", {})
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "cancel_session: event_bus.publish failed "
                    "(legacy path still signalled)",
                    extra={
                        "session_id": session_id,
                        "exception": type(exc).__name__,
                    },
                )
        await deps.scheduler.signal_cancel(session_id)
        return s


@dataclass
class SessionInterruptDeps:
    """Bundle of collaborators :func:`interrupt_session` needs.

    ``event_bus`` is optional: when present, a Stop on a RUNNING session publishes ``session:{id}:cancel`` (the fast path). Without a
    bus the Stop is still recorded on the session row, which the worker polls, so it is delayed, not lost. No scheduler. The claim
    engine is optional too: it only wakes a round of jobs at once, and without it the periodic repair does.
    """

    storage_provider: Any
    event_bus: Any | None = None
    claim_engine: Any | None = None


def graph_round_is_resuming(s: WorkspaceSession) -> bool:
    """A graph's round park that a worker may be resuming: the graph runs inside that resume, where no Stop reaches it."""
    state = s.parked_state or {}
    return (
        s.status == SessionStatus.RUNNING and s.parked_status == "resumable" and not s.interrupt_requested
        and is_tool_wait_park(state) and bool(state.get("graph_checkpoint"))
    )


async def interrupt_session(
    *, workspace_id: str, session_id: str, deps: SessionInterruptDeps, guard: SessionGuard | None = None,
) -> WorkspaceSession:
    """Stop (interrupt) the running turn without ending the session (shared by the REST route + the workspaces tool).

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
    text, because a graph or subagent resume runs model calls inline.

    A session parked on a round of tool jobs is different: its jobs are running or waiting, so the Stop is recorded (also while
    the session is paused or the round resumable), the round is woken and its jobs are told to stop. A graph's round that is
    resumable is refused as resuming, and a graph that waits at a step of its own while jobs run is refused as waiting.

    Raises NotFoundError (missing/mismatched) / ConflictError (ended, parked, resuming). ``guard``
    (:data:`SessionGuard`) is the caller's rank rule (ticket 01a16d3c-a8bc), run on the row read under
    the lock before anything is recorded or published.

    Shared with ``POST .../sessions/{sid}/interrupt``
    (:mod:`primer.api.routers.workspaces`) so the REST endpoint and the
    ``interrupt_workspace_session`` MCP tool share one canonical path, as
    :func:`cancel_session` does for Cancel.
    """
    sessions = deps.storage_provider.get_storage(WorkspaceSession)
    event_bus = deps.event_bus

    async with session_lifecycle_lock().acquire(session_id):
        s = await sessions.get(session_id)
        if s is None or s.workspace_id != workspace_id:
            raise NotFoundError(
                f"Session {session_id!r} does not exist on workspace "
                f"{workspace_id!r}"
            )
        if guard is not None:
            guard(s)
        if s.status == SessionStatus.ENDED:
            raise ConflictError(f"Session {session_id!r} has ended")
        round_of_jobs = s.parked_status is not None and is_tool_wait_park(s.parked_state)
        nothing_to_stop = s.parked_status is not None and (not round_of_jobs or graph_round_is_resuming(s))
        if s.status == SessionStatus.RUNNING and nothing_to_stop:
            # Parked (waiting on an approval, an answer or a timer): no turn is running, so there
            # is nothing to stop. Recording the flag anyway would let it outlive the park and kill
            # the continuation after a LATER human decision (approve hours later, the approved tool
            # runs, then the continuation is killed before its first token). A later explicit human
            # action wins over an earlier Stop, so the Stop is refused instead of parked on the row.
            if s.parked_status == "resumable":
                # The event already fired and a worker is resuming the parked turn. A graph or subagent
                # resume runs model calls inline, so "no turn is running" would be untrue; the Stop is
                # refused for the same reason as above (no flag may outlive the resume).
                raise ConflictError(
                    f"Session {session_id!r}: the session is resuming; Stop is not available "
                    "during a resume. Use Cancel to end it."
                )
            if park_has_jobs(s.parked_state):
                raise ConflictError(
                    f"Session {session_id!r}: a step of its graph waits for you while tool calls of another step run; "
                    "Stop is not available until that is answered. Use Cancel to end it."
                )
            raise ConflictError(
                f"Session {session_id!r}: no turn is running; the session is waiting for you "
                "(an approval, an answer or a timer). Use Cancel to end it."
            )
        if s.status == SessionStatus.RUNNING or (round_of_jobs and s.status == SessionStatus.PAUSED):
            now = datetime.now(timezone.utc)
            where = {
                field: [raw_generation(s, field)]
                for field in (
                    "status", "parked_status", "parked_event_key", "turn_no",
                    "turn_status", "binding_epoch", "pause_requested",
                    "cancel_requested",
                )
            }
            written = await sessions.patch_if(
                session_id,
                to_jsonable_python({
                    "interrupt_requested": True,
                    "cancel_requested_at": now,
                }),
                where=where,
            )
            if written is None:
                raise ConflictError(
                    f"Session {session_id!r} changed while it was being interrupted; try again"
                )
            s = written
            if round_of_jobs:
                # The same wake a job that ends sends: a claim of the session then ends the round.
                await durably_mark_session_resumable(
                    s, event_key=s.parked_event_key, payload={"tool_wait_ready": True},
                    session_storage=sessions, engine=deps.claim_engine,
                )
            if event_bus is not None:
                try:
                    await event_bus.publish(
                        f"session:{session_id}:cancel", {}
                    )
                except Exception as exc:  # noqa: BLE001
                    _metrics.session_interrupt_publish_failures_total.inc()
                    logger.warning(
                        "interrupt_session: bus publish failed for %s (%s: %s); the Stop is "
                        "recorded on the session row and the worker will find it by polling",
                        session_id, type(exc).__name__, exc,
                    )
        return s


#: The statuses resume starts from: a session never started (``auto_start: false``), paused, or waiting for its next message.
_RESUMABLE = {SessionStatus.CREATED, SessionStatus.PAUSED, SessionStatus.WAITING}

#: A caller's refusal of a session it may not act on (the rank rule, ``primer.authz.may_drive``), run on the row the helper reads under the session's
#: lifecycle lock, once it is known to exist on the workspace and before anything is decided or written. It raises to refuse, each surface in its own
#: words: the REST routes a 403 ``forbidden_rank``, the tools a ``forbidden`` answer. The rank is decided on the same read as the write.
SessionGuard = Callable[[WorkspaceSession], None]


async def pause_session(
    *, workspace_id: str, session_id: str, sessions: Any, guard: SessionGuard | None = None,
) -> WorkspaceSession:
    """Soft pause (shared by ``POST .../sessions/{sid}/pause`` and the ``pause_workspace_session`` tool; ticket 01a16d3c-9984).

    * A session no worker holds a lease on (CREATED / WAITING) goes PAUSED at once.
    * Any other live session (RUNNING, or PAUSED already) gets ``pause_requested=True`` on its ROW: the worker that claims it next, in whatever
      process, reads the flag off the row before it builds an executor (``primer.session.dispatch.run_one_session_turn``), moves it to PAUSED and
      runs no turn. A turn already in flight does not see it and finishes (or a Stop cuts it short): the turn's end then rests the row PAUSED,
      ``pause_requested`` still set (ticket 01a16d9f; an autonomous session whose turn ends it still ends), and ``wake_session``'s pause hold
      keeps every machine wake off it until a resume or a person's message.
    * ``NotFoundError`` when the session does not exist on the workspace, ``ConflictError`` when it has ended.

    Returns the row as written. ``sessions`` is the ``WorkspaceSession`` storage handle; ``guard`` (:data:`SessionGuard`) is the caller's rank rule.
    """
    # Serialize against a concurrent resume/cancel on the same session so the
    # PAUSED write is not clobbered (and does not clobber) a racing
    # transition. See primer.session.mutation_lock / T0432.
    async with session_lifecycle_lock().acquire(session_id):
        # ONE field-scoped write fenced on the status it decided from, never a whole row read earlier: the lock is this process's alone, and a
        # wake on another process may have reserved a seq or armed a turn since the read (audit G7-03, review M5). A refused fence is decided
        # again on a fresh read.
        for _attempt in range(2):
            s = await sessions.get(session_id)
            if s is None or s.workspace_id != workspace_id:
                raise NotFoundError(
                    f"Session {session_id!r} does not exist on workspace "
                    f"{workspace_id!r}"
                )
            if guard is not None:
                guard(s)
            if s.status == SessionStatus.ENDED:
                raise ConflictError(f"Session {session_id!r} has ended")
            patch = (
                {"status": SessionStatus.PAUSED}
                if s.status in {SessionStatus.WAITING, SessionStatus.CREATED}
                else {"pause_requested": True}
            )
            written = await sessions.patch_if(
                session_id, to_jsonable_python(patch), where={"status": [raw_generation(s, "status")]},
            )
            if written is not None:
                return written
        raise ConflictError(f"Session {session_id!r} changed status twice while pausing; try again")


async def resume_session(
    *, workspace_id: str, session_id: str, sessions: Any, scheduler: Any, claim_engine: Any | None, guard: SessionGuard | None = None,
    by: PrincipalRef | None = None,
) -> WorkspaceSession:
    """Idempotent start-or-resume (shared by ``POST .../sessions/{sid}/resume`` and the ``resume_workspace_session`` tool; ticket 01a16d3c-9984).

    * No-op when the session is already RUNNING: nothing written, nothing armed, the row returned as read.
    * CREATED (never started: ``auto_start: false``), PAUSED and WAITING go RUNNING: ``started_at`` is stamped if unset (or restarted after a
      rested failure), the pause flag and a workspace refusal are cleared, and the session is enqueued and its claim lease upserted.
    * ``NotFoundError`` when the session does not exist on the workspace, ``ConflictError`` when it has ended.

    ``by`` (access-control spec §13 Q1) retains the legacy-row behaviour: an
    all-null responder ledger may still name the first resumer as
    ``turn_person``. An active ledger is preserved by a no-instruction resume;
    it gains no inferred reservation, projection or person. A parked turn keeps
    the person it parked with.

    The write is ONE field-scoped ``patch_if`` of the fields resume changes (``status``, ``pause_requested``, ``workspace_refusal``,
    ``turn_person`` when the row it read never ran a turn, and ``started_at`` when the row it read has none), fenced on the status it read ALONE. It writes no park field, so a park, the hook's
    ``parked -> resumable`` flip or a cancel flag committed after the read is never written back over, and a PAUSED row whose park is
    ``resumable`` still resumes (the hook flips ``parked`` to ``resumable`` under a PAUSED row, so a park term in the fence would reject resume in
    normal use). A rejected write means the status moved: the row is re-read ONCE and the decision taken again (ENDED is a conflict, RUNNING the
    no-op, any other resumable status retries the write once; a second rejection is a conflict). The session is enqueued and its lease upserted
    only after a write that LANDED. ``guard`` (:data:`SessionGuard`) is the caller's rank rule, run on the first read.
    """
    # Serialize against a concurrent cancel/pause on the same session: the
    # status read-modify-write and the lease upsert must not interleave with
    # a cancel's ENDED write + delete_lease, or the row can land RUNNING with
    # no lease - a stuck session no worker can claim (T0432). See
    # primer.session.mutation_lock.
    async with session_lifecycle_lock().acquire(session_id):
        s = await sessions.get(session_id)
        if s is None or s.workspace_id != workspace_id:
            raise NotFoundError(
                f"Session {session_id!r} does not exist on workspace "
                f"{workspace_id!r}"
            )
        if guard is not None:
            guard(s)
        for attempt in range(2):
            if s.status == SessionStatus.ENDED:
                raise ConflictError(f"Session {session_id!r} has ended")
            if s.status == SessionStatus.RUNNING:
                return s  # idempotent no-op: nothing written, nothing armed
            if s.status not in _RESUMABLE:
                raise ConflictError(
                    f"Session {session_id!r} cannot resume from status {s.status.value}"
                )
            # workspace_refusal: a session paused because its workspace was refused (ticket 01a1072f) shows why
            # until it is resumed; the retry is a fresh attempt, so the reason goes now and not at the next turn.
            patch: dict[str, Any] = {
                "status": SessionStatus.RUNNING, "pause_requested": False, "workspace_refusal": None,
            }
            if s.started_at is None or s.last_turn_error is not None:
                # a rested failure (C-024) restarts the clock the stuck-session sweeper's age check reads: it is RUNNING with no lease row until
                # the claim below is armed, and the sweeper may be on another pod (see ``wake_session``)
                patch["started_at"] = datetime.now(timezone.utc)
            if by is not None and s.turn_person is None and s.responder_epoch is None:
                # Backward compatibility for a legacy all-null responder row.
                # Active epochs get authority only from a durable input source.
                patch["turn_person"] = by
            written = await sessions.patch_if(
                session_id, to_jsonable_python(patch),
                where={"status": [raw_generation(s, "status")]},
            )
            if written is not None:
                await scheduler.enqueue(session_id)
                if written.parked_status == "parked" and park_has_jobs(written.parked_state):
                    # A job that ended while the session was paused could not wake the round. A resume with a job still open parks again.
                    # A graph that also waits at a step of its own is woken on a round's key, never on that step's.
                    keys = written.parked_event_keys or [written.parked_event_key]
                    round_key = next((k for k in keys if k and k.startswith("tool_wait:")), None)
                    if round_key is not None:
                        await durably_mark_session_resumable(
                            written, event_key=round_key, payload={"tool_wait_ready": True},
                            session_storage=sessions, engine=claim_engine,
                        )
                # Notify the ClaimEngine (forward-compat; no-op when not wired).
                if claim_engine is not None:
                    await claim_engine.upsert(ClaimKind.SESSION, session_id)
                return written
            logger.warning(
                "resume of session %s: its status moved from %s under the write; %s",
                session_id, s.status.value, "re-reading once" if attempt == 0 else "giving up",
            )
            if attempt == 0:
                fresh = await sessions.get(session_id)
                if fresh is None:
                    raise NotFoundError(
                        f"Session {session_id!r} does not exist on workspace "
                        f"{workspace_id!r}"
                    )
                s = fresh
        raise ConflictError(
            f"Session {session_id!r} changed status twice while resuming; try again"
        )


__all__ = [
    "SessionCancelDeps",
    "SessionFactoryDeps",
    "SessionGuard",
    "SessionInterruptDeps",
    "cancel_session",
    "create_session",
    "interrupt_session",
    "pause_session",
    "resume_session",
    "start_workspace_session",
]
