"""Focused coverage for the built TOOL_CALL claim executor (BPF wave 1).

These tests prove the standalone non-gated agent path: the pool claims a task,
runs it through the owning session's tool surface, records its terminal state,
and wakes the parked session when the batch is terminal. They also pin orphan,
retry, gate, takeover, mismatch, refusal, and deletion handling.

They are not evidence that the default-off feature is ready for production.
Graph binding execution is unsupported, GATED decisions are unwired, and cancel,
nested topology, and live flag-on coverage remain. Exact terminal-batch wake
reconciliation is covered separately.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from primer.model.access import Access
from primer.claim.adapters.tool_calls import ToolCallClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.graph._node_identity import current_graph_node_id
from primer.int.claim import CLAIM_PRIORITY_RESUME, ClaimAdapter, ClaimKind
from primer.int.toolset import ToolsetProvider
from primer.model.agent import Agent, AgentModel
from primer.model.chat import Tool, ToolCallResult, ToolResultPart
from primer.model.scheduler import WorkerConfig
from primer.model.tool_approval import ToolApprovalRecord
from primer.model.tool_call_task import (
    ToolCallTask,
    ToolCallTaskState,
)
from primer.model.workspace_session import (
    AgentSessionBinding,
    GraphSessionBinding,
    SessionMessageKind,
    SessionMessageRecord,
    SessionStatus,
    WorkspaceSession,
)
from primer.scheduler.in_memory import InMemoryScheduler
from primer.session.pending_gates import enumerate_pending_gates
from primer.session.task_gates import forward_task_wakes
from primer.session.yields import durably_mark_session_resumable, tool_wait_event_key
from primer.worker import engine_handlers
from primer.worker.pool import WorkerPool
from primer.worker.yield_runtime import ToolWaitParkedState
from tests.conftest import _InMemoryStorage

TOOLSET_ID = "testtools"
SESSION_ID = "sess-exec"
SCOPED = "x:tool:0:1"
TASK_ID = f"{SESSION_ID}/{SCOPED}"
CALL_ID = "call-raw-1"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _NeverClaimedSessionAdapter(ClaimAdapter):
    """The SESSION lease the last-sibling wake re-arms is never claimed in these
    probes: the probes assert the wake's own durable flip (its hook return), not
    the resumed turn (the resume coordinator has its own test coverage)."""

    entity_table = "sessions"

    def eligibility_sql(self, *, schema: str | None = None) -> str:
        return "false"

    async def is_eligible(self, entity_id: str, now: object) -> bool:
        return False

    async def on_release(self, conn, entity_id: str, *, outcome) -> None:
        return None


class FakeToolset(ToolsetProvider):
    """One in-process toolset: ``do_thing`` succeeds, ``boom`` always raises."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.role_checks: list[str] = []
        self.contexts: list[object | None] = []

    def required_role(self, tool_name: str) -> str:
        # The ABC default is "admin" (fail-closed for MCP proxies); these are
        # ordinary user tools, so the unattributed/user-rank test principal clears
        # the floor.
        self.role_checks.append(tool_name)
        return "user"

    async def list_tools(self, *, principal: str | None = None):
        for name in ("do_thing", "boom"):
            yield Tool(
                id=name,
                description=f"the {name} test tool",
                toolset_id=TOOLSET_ID,
                args_schema={"type": "object", "properties": {}},
            )

    async def call(
        self,
        *,
        tool_name: str,
        arguments: dict,
        principal: str | None = None,
        ctx: object | None = None,
    ) -> ToolCallResult:
        self.calls.append(tool_name)
        self.contexts.append(ctx)
        if tool_name == "boom":
            raise RuntimeError("the boom tool failed")
        return ToolCallResult(output=f"ok-from-{tool_name}", is_error=False)


class _WorkspaceProbeArgs(BaseModel):
    n: int


class FakeWorkspaceTool:
    id = "probe"
    description = "workspace probe"
    examples: list = []
    requires_workspace_context = True
    read_only = False
    interruptible = True
    preview_args = None

    def __init__(self) -> None:
        self.calls: list[int] = []

    def parameters(self):
        return _WorkspaceProbeArgs

    async def execute(self, args, ctx):
        del ctx
        from primer.workspace.tool import ToolResult

        self.calls.append(args.n)
        return ToolResult(output=f"workspace-ok-{args.n}")


class FakeAgentSession:
    """The on-disk AgentSession slot the builder looks up by session id."""

    def __init__(self, session_id: str, *, workspace_tools: list | None = None) -> None:
        self.workspace_id = "ws-1"
        self.session_id = session_id
        self.agent_id = "agent-1"
        self.workspace_tools = list(workspace_tools or [])
        self.system_prompt_fragment = ""


class FakeWorkspace:
    """A workspace whose messages.jsonl holds the batch's TOOL_CALL record."""

    id = "ws-1"
    state_path = ".state"

    def __init__(
        self,
        records_by_session: dict[str, list[SessionMessageRecord]],
        *,
        workspace_tools: list | None = None,
    ) -> None:
        self._records = records_by_session
        self._workspace_tools = list(workspace_tools or [])
        self.session_gets: list[str] = []

    async def get_session(self, session_id: str) -> FakeAgentSession:
        self.session_gets.append(session_id)
        return FakeAgentSession(
            session_id,
            workspace_tools=self._workspace_tools,
        )

    def _log_sid(self, path: str) -> str | None:
        parts = path.split("/")
        if len(parts) == 4 and parts[0] == self.state_path and parts[1] == "sessions" and parts[2] in self._records:
            return parts[2]
        return None

    async def list_files(self, path: str = ".", **_kw) -> list:
        from types import SimpleNamespace

        parts = path.split("/")
        if len(parts) == 3 and parts[0] == self.state_path and parts[1] == "sessions" and parts[2] in self._records:
            return [SimpleNamespace(path=f"{path}/messages.jsonl", kind="file", size_bytes=0)]
        return []

    async def read_file_from(self, path: str, offset: int) -> bytes:
        return (await self.read_file(path))[offset:]

    async def file_info(self, path: str):
        from types import SimpleNamespace

        from primer.model.except_ import NotFoundError

        if path.endswith("/messages.jsonl") and self._log_sid(path) is not None:
            return SimpleNamespace(size_bytes=len(await self.read_file(path)))
        raise NotFoundError(f"no such file {path!r}")

    async def read_file(self, path: str) -> bytes:
        # .state/sessions/<sid>/messages.jsonl
        parts = path.split("/")
        if len(parts) == 4 and parts[0] == self.state_path and parts[1] == "sessions":
            sid = parts[2]
            if sid in self._records:
                # Every record line is newline-terminated (the writer's own
                # shape): _complete_lines treats a dangling final line as
                # in-flight, so the last record must carry its terminator.
                return (
                    "\n".join(
                        json.dumps(r.model_dump(mode="json"))
                        for r in self._records[sid]
                    )
                    + "\n"
                ).encode("utf-8")
        from primer.model.except_ import NotFoundError

        raise NotFoundError(f"no such file {path!r}")


class FakeWorkspaceRegistry:
    def __init__(self, workspace: FakeWorkspace) -> None:
        self._workspace = workspace

    async def get_workspace(self, workspace_id: str) -> FakeWorkspace | None:
        return self._workspace if workspace_id == "ws-1" else None

    async def check_workspace_allowed(self, *args, **kwargs):
        return True


class FakeProviderRegistry:
    def __init__(self, toolset: FakeToolset) -> None:
        self._toolsets = {TOOLSET_ID: toolset}
        self.requests: list[str] = []

    def add_toolset(self, toolset_id: str, toolset: ToolsetProvider) -> None:
        self._toolsets[toolset_id] = toolset

    async def get_toolset(self, toolset_id: str):
        self.requests.append(toolset_id)
        return self._toolsets.get(toolset_id)


class FakeStorageProvider:
    """One ``_InMemoryStorage`` per model class, behind the StorageProvider seam."""

    def __init__(self) -> None:
        self._by_cls: dict = {}

    def get_storage(self, model_cls):
        return self._by_cls.setdefault(model_cls, _InMemoryStorage(model_cls))

    async def get_system_state(self):
        from types import SimpleNamespace
        return SimpleNamespace(default_workspace_id=None)  # none of these tests' workspaces is prime


def _tool_call_record(
    tool: str = "do_thing",
    *,
    scoped_tool_name: str | None = None,
) -> SessionMessageRecord:
    return SessionMessageRecord(
        seq=1,
        kind=SessionMessageKind.TOOL_CALL,
        created_at=_now(),
        payload={
            "id": SCOPED,
            "name": scoped_tool_name or f"{TOOLSET_ID}__{tool}",
            "arguments": {"n": 7},
        },
    )


def _parked_session(
    workspace_session_cls_rows: dict,
    *,
    outstanding_task_ids: list[str],
    agent_tools: list[str] | None = None,
    binding: GraphSessionBinding | None = None,
) -> WorkspaceSession:
    wake_key = tool_wait_event_key(SESSION_ID, scoped_task_id=outstanding_task_ids[0])
    parked_state = ToolWaitParkedState(
        outstanding_task_ids=outstanding_task_ids,
        notifying_task_ids=[],
        event_key=wake_key,
        llm_messages=[],
        turn_no=0,
        started_at=_now(),
    ).to_jsonable()
    session = WorkspaceSession(
        id=SESSION_ID,
        workspace_id="ws-1",
        binding=binding or AgentSessionBinding(
            agent_id="agent-1",
            agent_snapshot=Agent(id="agent-1", access=Access(public=True),
                model=AgentModel(profile_id="profile-1"),
                description="the probe agent",
                tools=(
                    list(agent_tools)
                    if agent_tools is not None
                    else [f"{TOOLSET_ID}__do_thing", f"{TOOLSET_ID}__boom"]
                ),
            ),
        ),
        binding_epoch=1,
        status=SessionStatus.RUNNING,
        created_at=_now(),
        turn_no=0,
        parked_status="parked",
        parked_state=parked_state,
        parked_event_key=wake_key,
        parked_at=_now(),
    )
    workspace_session_cls_rows[session.id] = session
    return session


async def _build_pool(
    *,
    outstanding_task_ids: list[str],
    config: WorkerConfig | None = None,
    tool: str = "do_thing",
    scoped_tool_name: str | None = None,
    agent_tools: list[str] | None = None,
    workspace_tools: list | None = None,
    binding: GraphSessionBinding | None = None,
):
    """A flag-on pool whose reserved tool slice could claim ``TASK_ID``.

    ``tool`` names the tool both the durable TOOL_CALL record and the task row
    carry (the record is the rehydration source of truth; the row's own
    tool_name is a denormalized copy of it). Returns
    ``(pool, engine, provider, toolset, session_rows, task_rows, scheduler,
    wake_calls)``. The engine carries the real ToolCallClaimAdapter and the
    factory's own wake hook (last sibling terminal ->
    durably_mark_session_resumable), exactly as the claim factory wires it.
    """
    provider = FakeStorageProvider()
    toolset = FakeToolset()
    effective_tool_name = scoped_tool_name or f"{TOOLSET_ID}__{tool}"
    workspace = FakeWorkspace(
        {SESSION_ID: [_tool_call_record(tool, scoped_tool_name=effective_tool_name)]},
        workspace_tools=workspace_tools,
    )
    registry = FakeWorkspaceRegistry(workspace)
    provider_registry = FakeProviderRegistry(toolset)

    session_rows: dict = {}
    session = _parked_session(
        session_rows,
        outstanding_task_ids=outstanding_task_ids,
        agent_tools=agent_tools,
        binding=binding,
    )
    session_storage = provider.get_storage(WorkspaceSession)
    await session_storage.create(session)

    task_rows: dict = {}

    def _task(task_id: str) -> ToolCallTask:
        task = ToolCallTask(
            id=task_id,
            session_id=SESSION_ID,
            turn_no=0,
            tool_name=effective_tool_name,
            state=ToolCallTaskState.QUEUED,
            record_seq=1,
            call_id=CALL_ID,
            batch_task_ids=outstanding_task_ids,
            created_at=_now(),
        )
        task_rows[task.id] = task
        return task

    task_storage = provider.get_storage(ToolCallTask)
    await task_storage.create(_task(TASK_ID))

    engine = InMemoryClaimEngine(adapters={
        ClaimKind.TOOL_CALL: ToolCallClaimAdapter(task_storage=task_storage, session_storage=session_storage),
        ClaimKind.SESSION: _NeverClaimedSessionAdapter(),
    })
    wake_calls: list = []

    async def _wake_session_on_tool_wait_ready(signal) -> None:
        row = await session_storage.get(signal.session_id)
        if row is None:
            wake_calls.append((signal, False))
            return
        flipped = await durably_mark_session_resumable(
            row,
            event_key=signal.event_key,
            payload=signal.payload,
            session_storage=session_storage,
            engine=engine,
        )
        wake_calls.append((signal, flipped))

    engine.bind_post_release_hook(_wake_session_on_tool_wait_ready)
    await engine.upsert(ClaimKind.TOOL_CALL, TASK_ID, priority=CLAIM_PRIORITY_RESUME)

    scheduler = InMemoryScheduler()
    await scheduler.initialize()
    if config is None:
        config = WorkerConfig(
            concurrency=2,
            heartbeat_interval_seconds=1,
            lease_ttl_seconds=5,
            poll_interval_seconds=0.1,
            drain_timeout_seconds=3,
            tool_calls_as_claims_enabled=True,
        )
    pool = WorkerPool(
        config=config,
        scheduler=scheduler,
        storage=provider,  # type: ignore[arg-type]
        workspace_registry=registry,  # type: ignore[arg-type]
        provider_registry=provider_registry,  # type: ignore[arg-type]
        engine=engine,
    )

    async def _fake_resolve_llm(agent, override_profile_id=None):
        return object(), object()

    # The documented resolution seam (executor_builders.resolve_llm_and_model routes
    # through pool._resolve_llm precisely so a test can steer it).
    pool._resolve_llm = _fake_resolve_llm  # type: ignore[method-assign]
    return pool, engine, provider, toolset, session_rows, task_rows, scheduler, wake_calls


async def _not_claimed_until_its_turn_is_over(engine, sessions) -> None:
    """A job its session's park does not list waits while its turn lasts; then the session moves past that turn."""
    assert await engine.claim_due("w-early", max_count=1, kinds=[ClaimKind.TOOL_CALL]) == []
    await sessions.update((await sessions.get(SESSION_ID)).model_copy(update={"turn_no": 1}))


async def _until(predicate, message: str, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, message
        await asyncio.sleep(0.02)


# ---- probe (i): the flagship C4 case ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_flag_on_pool_claims_runs_and_wakes_a_parked_tool_call():
    """A real park with a claimable tool: the pool CLAIMS the TOOL_CALL lease, RUNS the
    tool through the session's own tool surface, lands the DONE row with its
    result_state, and the last-sibling wake flips the session resumable."""
    pool, engine, provider, toolset, session_rows, task_rows, scheduler, wake_calls = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the claimed tool call never reached DONE (the lease was never claimed or run)",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert toolset.calls == ["do_thing"], f"the tool did not run exactly once: {toolset.calls}"
        assert task.result_state is not None, "the DONE row carries no result_state"
        assert task.result_state.get("output") == "ok-from-do_thing"
        assert task.finished_at is not None
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases, "the lease was not dropped"
        # The last-sibling wake fired through the engine's post-release hook
        # (the factory's own wake) and durably flipped the session's park to
        # resumable. The pool's own session claim may then start the resumed
        # turn and clear the park - the flip's own return is the wake's proof.
        await _until(
            lambda: len(wake_calls) == 1,
            "the last-sibling wake never fired (the engine post-release hook was not called)",
        )
        signal, flipped = wake_calls[0]
        assert signal.session_id == SESSION_ID
        assert flipped, "the wake's parked->resumable flip was refused"
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


# ---- probe (ii): orphan liveness ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_task_not_referenced_by_the_live_park_is_voided_never_executed():
    """A task whose id the owning session's live tool_wait parked_state does not list (the non-byte-identical crash-retry
    orphan, D-A2-06) is not claimed while its turn lasts, and once the session has moved past that turn the claim voids
    it: terminal FAILED without running the tool, lease dropped, never QUEUED again."""
    other_task_id = f"{SESSION_ID}/x:tool:9:1"
    pool, engine, provider, toolset, session_rows, task_rows, scheduler, _wake = await _build_pool(
        # The session parked on another batch: TASK_ID is not in it.
        outstanding_task_ids=[other_task_id],
    )
    await _not_claimed_until_its_turn_is_over(engine, provider.get_storage(WorkspaceSession))
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state in (
                ToolCallTaskState.DONE, ToolCallTaskState.FAILED,
            ),
            "the orphan task never reached a terminal state",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert task.state is ToolCallTaskState.FAILED, "an orphan is voided FAILED, never DONE"
        assert task.last_error, "the void must record why the task never ran"
        assert toolset.calls == [], f"the orphan's tool must never run: {toolset.calls}"
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases, "the orphan lease must drop"
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


# ---- probe (iii): the poison cap (D-A2-03) ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_poisoned_tool_call_reaches_terminal_failed_with_a_synthesized_result_state():
    """An execution that always fails must stop requeueing: at attempt_count == max_attempts
    the task goes terminal FAILED carrying a synthesized error result_state (the resume
    coordinator hands the model a tool_result for its tool_use instead of wedging).

    The poison is a failure BEFORE the call (the executor cannot be built): only that is
    retried. Once a call is made, what it raises is its result (the next test)."""
    config = WorkerConfig(
        concurrency=2,
        heartbeat_interval_seconds=1,
        lease_ttl_seconds=5,
        poll_interval_seconds=0.1,
        drain_timeout_seconds=3,
        tool_calls_as_claims_enabled=True,
        max_attempts=2,
        base_backoff_seconds=0.1,
        max_backoff_seconds=1.0,
    )
    pool, engine, provider, toolset, session_rows, task_rows, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
        config=config,
        tool="boom",
    )
    builds: list[str] = []

    async def _poison_executor(session, workspace):
        builds.append(session.id)
        raise RuntimeError("the executor cannot be built")

    pool._build_agent_executor = _poison_executor  # type: ignore[method-assign]
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state in (
                ToolCallTaskState.DONE, ToolCallTaskState.FAILED,
            ),
            "the poisoned task never reached a terminal state",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert task.state is ToolCallTaskState.FAILED
        assert len(builds) == config.max_attempts, (
            f"the build ran {len(builds)} times; it must run exactly max_attempts "
            f"({config.max_attempts}) times before the cap"
        )
        assert task.attempts >= config.max_attempts, "the row's unclean-execution count did not advance"
        assert task.result_state is not None, "the poison must write a synthesized result_state"
        assert task.result_state.get("error") is True
        assert task.result_state.get("id") == CALL_ID, "the synthesized part carries the wire call id"
        assert task.last_error
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases, "the poisoned lease must drop"
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_takeover_of_a_crashed_holder_reaches_the_retry_cap():
    """GR-7: the tool-call retry cap must count the row's unclean executions,
    not only the lease's attempt_count (which a crashed holder never bumps:
    reclaiming an expired lease starts at 0, and only a release counts). A
    row RUNNING under a dead holder's token with attempts far above
    max_attempts is taken over and, at the cap, fails terminal with a
    synthesized result_state instead of running the tool that keeps killing
    the worker."""
    from primer.worker.engine_handlers import run_engine_tool_call

    config = WorkerConfig(
        concurrency=2,
        heartbeat_interval_seconds=1,
        lease_ttl_seconds=5,
        poll_interval_seconds=0.1,
        drain_timeout_seconds=3,
        tool_calls_as_claims_enabled=True,
        max_attempts=2,
        base_backoff_seconds=0.1,
        max_backoff_seconds=1.0,
    )
    pool, engine, provider, toolset, _s, _t, scheduler, _w = await _build_pool(
        outstanding_task_ids=[TASK_ID], config=config,
    )
    try:
        task_storage = provider.get_storage(ToolCallTask)
        max_attempts = pool.config.max_attempts
        # Simulate max_attempts + 3 previous holders that each claimed the row (state
        # RUNNING, attempts bumped on every takeover) and died with the process (no
        # release ran).
        row = task_storage._data[TASK_ID]  # noqa: SLF001
        task_storage._data[TASK_ID] = row.model_copy(update={  # noqa: SLF001
            "state": ToolCallTaskState.RUNNING,
            "claim_token": "dead-worker:2026-10-31T00:00:00+00:00:abcdef",
            "attempts": max_attempts + 3,
        })
        leases = await engine.claim_due("w-next", max_count=1, kinds=[ClaimKind.TOOL_CALL])
        assert leases, "the lease was not claimable"
        lease = leases[0]
        # The fresh lease counted none of the crashes ...
        assert lease.attempt_count == 0
        await run_engine_tool_call(pool, lease)
        after = task_storage._data[TASK_ID]  # noqa: SLF001
        # ... so the cap must count the row's own unclean executions (the
        # takeover itself bumped them to max_attempts + 4): the tool that
        # keeps killing its worker is failed terminal, never re-run.
        assert toolset.calls == []
        assert after.state is ToolCallTaskState.FAILED
        assert after.result_state is not None
        assert after.result_state.get("error") is True
        assert after.result_state.get("id") == CALL_ID
        assert after.last_error
        assert after.attempts == max_attempts + 4
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases
    finally:
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_a_tool_that_raises_is_done_with_an_error_result_on_its_first_attempt():
    """W16 (ruling D1): a tool that raises is answered by the tool manager as an error result, so the task is DONE on its first
    attempt carrying that result (the model sees its own error under its own tool_use), and it is not retried: a retry would run
    the tool, and whatever it did before raising, again."""
    config = WorkerConfig(
        concurrency=2, heartbeat_interval_seconds=1, lease_ttl_seconds=5, poll_interval_seconds=0.1, drain_timeout_seconds=3,
        tool_calls_as_claims_enabled=True, max_attempts=2, base_backoff_seconds=0.1, max_backoff_seconds=1.0,
    )
    pool, engine, provider, toolset, session_rows, task_rows, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID], config=config, tool="boom",
    )
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state in (ToolCallTaskState.DONE, ToolCallTaskState.FAILED),  # noqa: SLF001
            "the task never reached a terminal state",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert task.state is ToolCallTaskState.DONE
        assert toolset.calls == ["boom"], "the tool ran once and was not retried"
        assert task.result_state["error"] is True and task.result_state["id"] == CALL_ID
        assert f"{TOOLSET_ID}__boom" in task.result_state["output"]
        assert "the boom tool failed" not in task.result_state["output"], "the exception's own text stays in the server log"
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


# ---- branch coverage (green-only; the three probes above are the red-first core) ----


class _GatingToolManager:
    """A tool manager whose execute hits the approval gate (YieldToWorker)."""

    def __init__(self) -> None:
        self.executed = 0

    async def execute(self, call, *, principal=None):
        self.executed += 1
        from primer.model.yield_ import YieldToWorker, Yielded

        raise YieldToWorker(
            Yielded(
                tool_name="_approval",
                event_key=f"tool_approval:{SESSION_ID}:{CALL_ID}",
                resume_metadata={
                    "approval": "pending",
                    "policy_id": "pol-1",
                    "original_call": {
                        "id": CALL_ID,
                        "name": f"{TOOLSET_ID}__do_thing",
                        "arguments": {"n": 7},
                    },
                },
            ),
            tool_call_id=CALL_ID,
        )


def _executor_with(tool_manager) -> object:
    import types

    return types.SimpleNamespace(
        _executor=types.SimpleNamespace(_tool_manager=tool_manager),
    )


@pytest.mark.parametrize("failure", ["external_defs", "manager"])
@pytest.mark.asyncio
async def test_full_executor_preserves_manager_construction_order(
    monkeypatch,
    failure,
):
    from types import SimpleNamespace

    from primer.agent.tool_manager import ToolExecutionManager
    from primer.model.principal import PrincipalRef
    from primer.worker import executor_builders
    from primer.workspace import session_factory

    pool, _engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    session = await provider.get_storage(WorkspaceSession).get(SESSION_ID)
    workspace = pool._workspace_registry._workspace  # noqa: SLF001
    events: list[str] = []

    async def _get_toolset(toolset_id):
        events.append(f"provider:{toolset_id}")
        return toolset

    async def _client_toolset(_pool, _session):
        events.append("client_toolset")
        return {}

    async def _ensure_slot(_workspace, _session, _agent):
        events.append("slot")
        return FakeAgentSession(SESSION_ID)

    async def _principal(_storage, _session):
        events.append("principal")
        return PrincipalRef.unattributed()

    async def _workspace_access(_storage, _session, _principal):
        events.append("workspace_access")

    async def _llm(*_args, **_kwargs):
        events.append("llm")
        return object(), SimpleNamespace(context_length=4096)

    def _graph(**_kwargs):
        events.append("graph")
        return object()

    def _external_defs(_session, _agent):
        events.append("external_defs")
        if failure == "external_defs":
            raise RuntimeError("external defs failed")
        return None

    def _manager(_cls, **_kwargs):
        events.append("manager")
        raise RuntimeError("manager failed")

    monkeypatch.setattr(pool._provider_registry, "get_toolset", _get_toolset)
    monkeypatch.setattr(executor_builders, "client_toolset_for", _client_toolset)
    monkeypatch.setattr(session_factory, "ensure_agent_slot", _ensure_slot)
    monkeypatch.setattr(executor_builders, "resolve_run_principal", _principal)
    monkeypatch.setattr(
        executor_builders, "refuse_run_without_workspace_access", _workspace_access,
    )
    monkeypatch.setattr(executor_builders, "resolve_llm_and_model", _llm)
    pool._build_graph_invocation_services = _graph  # type: ignore[method-assign]
    monkeypatch.setattr(executor_builders, "_external_defs_for", _external_defs)
    monkeypatch.setattr(ToolExecutionManager, "for_workspace", classmethod(_manager))

    try:
        with pytest.raises(RuntimeError, match=f"{failure.replace('_', ' ')} failed"):
            await pool._build_agent_executor(session, workspace)
        expected = [
            f"provider:{TOOLSET_ID}",
            "client_toolset",
            "slot",
            "principal",
            "workspace_access",
            "llm",
            "graph",
            "external_defs",
        ]
        if failure == "manager":
            expected.append("manager")
        assert events == expected
    finally:
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_a_tool_job_that_waits_keeps_its_gate_and_the_session_lists_it():
    """The JOB waits, not the session: its row keeps the gate and its lease (released, not dropped), the session row lists
    the gate and waits on its key too, the channel prompt goes out once, and nothing wakes the session."""
    pool, engine, provider, toolset, session_rows, task_rows, scheduler, wake_calls = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    tool_manager = _GatingToolManager()
    prompts: list = []

    class _Channels:
        async def dispatch_prompt(self, *, envelope, session):
            prompts.append((envelope.kind, session.id))

    async def _gate_executor(session, workspace):
        return _executor_with(tool_manager)

    pool._build_agent_executor = _gate_executor  # type: ignore[method-assign]
    pool._channel_dispatcher = _Channels()  # type: ignore[assignment]
    event_key = f"tool_approval:{SESSION_ID}:{CALL_ID}"
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        sessions = provider.get_storage(WorkspaceSession)

        def _released_and_listed() -> bool:
            lease = engine._leases.get((ClaimKind.TOOL_CALL, TASK_ID))  # noqa: SLF001
            row = sessions._data[SESSION_ID]  # noqa: SLF001
            return (
                lease is not None and lease.claimed_by is None
                and bool((row.parked_state or {}).get("pending_task_gates"))
            )

        await _until(_released_and_listed, "the job never gated, or the session never listed its gate")
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert task.state is ToolCallTaskState.GATED
        assert task.claim_token is None, "nobody owns a gated row"
        assert task.gate["yielded"]["event_key"] == event_key
        assert task.gate["scoped_tool_call_id"] == SCOPED
        assert toolset.calls == [], "a gated call must not run the real tool"
        assert tool_manager.executed == 1
        assert prompts == [("tool_approval", SESSION_ID)]

        session = await sessions.get(SESSION_ID)
        (entry,) = enumerate_pending_gates(session.parked_state)
        assert (entry["task_id"], entry["event_key"], entry["tool_call_id"]) == (TASK_ID, event_key, CALL_ID)
        assert session.parked_event_keys == [session.parked_event_key, event_key]
        assert session.parked_until is not None
        assert session.parked_status == "parked", "one job waiting does not wake the session"
        assert not any(flipped for _signal, flipped in wake_calls)
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


class _ApprovalToolManager:
    """Gates a call for approval; the approved re-dispatch runs, and may then ask, or die with its worker."""

    def __init__(self, *, then_ask: bool = False, then_die: bool = False, then_same_key: bool = False) -> None:
        self.calls: list[bool] = []
        self.nodes: list[str | None] = []
        self.then_ask = then_ask
        self.then_die = then_die
        self.then_same_key = then_same_key

    async def execute(self, call, **kwargs):
        from primer.model.yield_ import Yielded, YieldToWorker, wait_key

        approved = bool(kwargs.get("bypass_approval"))
        self.calls.append(approved)
        self.nodes.append(current_graph_node_id())
        if approved and self.then_same_key:
            raise YieldToWorker(
                Yielded(tool_name="ask_user", event_key=self.first_key, resume_metadata={"prompt": "again?"}),
                tool_call_id=CALL_ID,
            )
        if not approved:
            self.first_key = wait_key("tool_approval", SESSION_ID, None, CALL_ID)
            raise YieldToWorker(
                Yielded(
                    tool_name="_approval",
                    event_key=self.first_key,
                    resume_metadata={
                        "policy_id": "pol-1",
                        "original_call": {"id": CALL_ID, "name": f"{TOOLSET_ID}__do_thing", "arguments": {"n": 7}},
                    },
                ),
                tool_call_id=CALL_ID,
            )
        if self.then_die:
            raise asyncio.CancelledError
        if self.then_ask:
            raise YieldToWorker(
                Yielded(
                    tool_name="ask_user",
                    event_key=wait_key("ask_user", SESSION_ID, None, CALL_ID),
                    resume_metadata={"prompt": "Which colour?", "tool_call_id": CALL_ID},
                ),
                tool_call_id=CALL_ID,
            )
        return ToolResultPart(id=call.id, output="ran after approval", error=False)


async def _job_pool(tool_manager, *, of_a_graph_node: bool = False):
    """A pool whose one job runs its call through ``tool_manager``: the session's agent's, or its graph node's."""
    built = await _build_pool(
        outstanding_task_ids=[TASK_ID],
        binding=GraphSessionBinding(graph_id="g-1") if of_a_graph_node else None,
    )
    pool = built[0]

    async def _executor(session, workspace):
        return _executor_with(tool_manager)

    async def _tool_manager_for_node(node_id):
        return tool_manager

    async def _graph_executor(session, workspace):
        return SimpleNamespace(_executor=SimpleNamespace(tool_manager_for_node=_tool_manager_for_node))

    if of_a_graph_node:
        pool._build_graph_executor = _graph_executor  # type: ignore[method-assign]
    else:
        pool._build_agent_executor = _executor  # type: ignore[method-assign]
    return built


def _open_gates(provider) -> list[dict]:
    row = provider.get_storage(WorkspaceSession)._data[SESSION_ID]  # noqa: SLF001
    return enumerate_pending_gates(row.parked_state or {})


async def _answer_the_open_gate(provider, engine, payload: dict) -> str:
    """Answer the one open gate as the respond routes and the round's resume do; returns its key."""
    sessions = provider.get_storage(WorkspaceSession)
    (entry,) = _open_gates(provider)
    session = await sessions.get(SESSION_ID)
    assert await durably_mark_session_resumable(
        session, event_key=entry["event_key"], payload=payload, session_storage=sessions, engine=engine,
    )
    await forward_task_wakes(await sessions.get(SESSION_ID), provider.get_storage(ToolCallTask), engine=engine)
    return entry["event_key"]


def _job(provider) -> ToolCallTask:
    return provider.get_storage(ToolCallTask)._data[TASK_ID]  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize("of_a_graph_node", [False, True], ids=["agent", "graph node"])
@pytest.mark.parametrize(
    "decision, runs, output",
    [("approved", [False, True], "ran after approval"), ("rejected", [False], "rejected")],
)
async def test_a_job_goes_on_with_the_answer_to_its_gate(decision, runs, output, of_a_graph_node, monkeypatch):
    """A graph node's job makes both calls as that node ("x" of its id), and its result is the node's."""
    tool_manager = _ApprovalToolManager()
    pool, engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _job_pool(
        tool_manager, of_a_graph_node=of_a_graph_node,
    )
    node = "x" if of_a_graph_node else None
    written: list[str | None] = []
    write_job_result = engine_handlers._write_job_result  # noqa: SLF001

    async def _write(pool, log, task_storage, task, token, node_id, result):
        written.append(node_id)
        await write_job_result(pool, log, task_storage, task, token, node_id, result)

    monkeypatch.setattr(engine_handlers, "_write_job_result", _write)
    try:
        await pool.start()
        await _until(lambda: bool(_open_gates(provider)), "the job never gated")
        key = _job(provider).gate["yielded"]["event_key"]
        assert key.startswith(f"tool_approval:{SESSION_ID}:{SCOPED}:"), "a job's gate key carries the job's scope"
        assert key.endswith(f":{CALL_ID}")
        assert _job(provider).started_at is None, "a gated call has not been made"
        asked_at = datetime.fromisoformat(_job(provider).gate["parked_at"])

        await _answer_the_open_gate(provider, engine, {"decision": decision})
        await _until(lambda: _job(provider).state is ToolCallTaskState.DONE, "the answered job never finished")

        job = _job(provider)
        assert tool_manager.calls == runs
        assert (tool_manager.nodes, written) == ([node] * len(runs), [node])
        assert output in job.result_state["output"]
        assert job.gate is None
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases  # noqa: SLF001
        (record,) = provider.get_storage(ToolApprovalRecord)._data.values()  # noqa: SLF001
        assert (record.decision, record.requested_at) == (decision, asked_at), "the audit record is a classic gate's"
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_an_approved_call_that_asks_a_question_gates_the_job_again_under_a_new_key():
    import primer.toolset.system  # noqa: F401 - registers the ask_user resume hook

    tool_manager = _ApprovalToolManager(then_ask=True)
    pool, engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _job_pool(tool_manager)
    try:
        await pool.start()
        await _until(lambda: bool(_open_gates(provider)), "the job never gated")
        first_key = await _answer_the_open_gate(provider, engine, {"decision": "approved"})
        await _until(
            lambda: [entry["kind"] for entry in _open_gates(provider)] == ["ask_user"],
            "the job never asked its question",
        )
        assert _job(provider).state is ToolCallTaskState.GATED
        (asked,) = _open_gates(provider)
        assert asked["event_key"].startswith(f"ask_user:{SESSION_ID}:{SCOPED}:")
        assert asked["event_key"].split(":")[-2] != first_key.split(":")[-2], "the new claim has a new scope"

        await _answer_the_open_gate(provider, engine, {"response": "blue"})
        await _until(lambda: _job(provider).state is ToolCallTaskState.DONE, "the answered job never finished")

        assert "blue" in _job(provider).result_state["output"]
        assert tool_manager.calls == [False, True], "the approved call ran once"
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_a_reply_is_used_once_even_when_the_next_gate_repeats_its_key():
    tool_manager = _ApprovalToolManager(then_same_key=True)
    pool, engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _job_pool(tool_manager)
    try:
        await pool.start()
        await _until(lambda: bool(_open_gates(provider)), "the job never gated")
        await _answer_the_open_gate(provider, engine, {"decision": "approved"})
        await _until(
            lambda: _job(provider).state is ToolCallTaskState.GATED and len(tool_manager.calls) == 2,
            "the job never gated again",
        )
        await asyncio.sleep(0.3)

        assert _job(provider).state is ToolCallTaskState.GATED, "the used reply does not queue it again"
        assert tool_manager.calls == [False, True]
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_an_approved_call_whose_worker_died_is_not_made_again():
    from primer.worker.engine_handlers import run_engine_tool_call

    tool_manager = _ApprovalToolManager(then_die=True)
    pool, engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _job_pool(tool_manager)
    try:
        first = (await engine.claim_due("worker-one", max_count=1, kinds=[ClaimKind.TOOL_CALL]))[0]
        await run_engine_tool_call(pool, first)
        await _answer_the_open_gate(provider, engine, {"decision": "approved"})

        second = (await engine.claim_due("worker-one", max_count=1, kinds=[ClaimKind.TOOL_CALL]))[0]
        with pytest.raises(asyncio.CancelledError):
            await run_engine_tool_call(pool, second)
        assert _job(provider).started_at is not None

        engine._leases[(ClaimKind.TOOL_CALL, TASK_ID)].expires_at = _now() - timedelta(seconds=1)  # noqa: SLF001
        third = (await engine.claim_due("worker-two", max_count=1, kinds=[ClaimKind.TOOL_CALL]))[0]
        await run_engine_tool_call(pool, third)

        assert tool_manager.calls == [False, True]
        assert _job(provider).state is ToolCallTaskState.FAILED
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_a_running_row_is_taken_over_with_a_fresh_token():
    """A row left RUNNING by a holder that died before it made the call (stale token, no
    ``started_at``) is taken over: the token is replaced and the call runs to DONE."""
    pool, engine, provider, toolset, session_rows, task_rows, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    task_storage = provider.get_storage(ToolCallTask)
    row = task_storage._data[TASK_ID]  # noqa: SLF001
    row.state = ToolCallTaskState.RUNNING
    row.claim_token = "stale-token-from-crashed-holder"
    row.attempts = 1
    try:
        await pool.start()
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the taken-over row never reached DONE",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert toolset.calls == ["do_thing"]
        assert task.result_state is not None
        assert task.claim_token != "stale-token-from-crashed-holder", (
            "the takeover must replace the crashed holder's token"
        )
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_a_record_mismatch_fails_terminally_without_running_the_tool():
    """The 'record durable before task claimable' invariant broke upstream: the
    task's own TOOL_CALL record is missing (record_seq points past the stored
    record). Terminal FAILED, no requeue, no tool run - a known-bad row must not
    burn the retry budget."""
    pool, engine, provider, toolset, session_rows, task_rows, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    task_storage = provider.get_storage(ToolCallTask)
    task_storage._data[TASK_ID].record_seq = 99  # noqa: SLF001
    try:
        await pool.start()
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.FAILED,  # noqa: SLF001
            "the record-mismatched task never reached terminal FAILED",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert toolset.calls == [], f"the mismatched tool must never run: {toolset.calls}"
        assert task.last_error, "the mismatch must be recorded"
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases, "no requeue for a known-bad row"
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_a_refused_run_is_a_transient_failure_that_requeues():
    """The executor build refuses the run (RunRefused: the session's creator was
    deleted/disabled): the tool never runs, the row re-queues with an advanced
    attempt count and a last_error, and the lease survives for the backoff."""
    from primer.authz import RunRefused

    pool, engine, provider, toolset, session_rows, task_rows, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )

    async def _refused(session, workspace):
        raise RunRefused("the session creator can no longer be resolved")

    pool._build_agent_executor = _refused  # type: ignore[method-assign]
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].attempts >= 1  # noqa: SLF001
            and task_storage._data[TASK_ID].state is ToolCallTaskState.QUEUED,  # noqa: SLF001
            "the refused task never re-queued with an advanced attempt count",
            timeout=15.0,
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert toolset.calls == [], "a refused run must never run the tool"
        assert task.last_error, "the refusal must be recorded"
        assert (ClaimKind.TOOL_CALL, TASK_ID) in engine._leases, "the lease must survive for the backoff"
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_a_deleted_row_is_dropped_without_error():
    """The row vanished between the lease and the claim (a race window: the
    adapter's eligibility read saw it, the handler's read does not): the handler
    drops the lease cleanly instead of crashing the slice. Driven at the handler
    directly - the engine's own missing-entity rule (not the claim cycle) is
    what reaps a lease whose row is gone for good."""
    from primer.worker.engine_handlers import run_engine_tool_call

    pool, engine, provider, toolset, session_rows, task_rows, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    task_storage = provider.get_storage(ToolCallTask)
    task_storage._data.pop(TASK_ID)  # noqa: SLF001
    lease = engine._leases[(ClaimKind.TOOL_CALL, TASK_ID)]  # noqa: SLF001
    await run_engine_tool_call(pool, lease)
    assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases
    assert toolset.calls == []
    await pool.drain_and_stop(timeout=3)
    await scheduler.aclose()
