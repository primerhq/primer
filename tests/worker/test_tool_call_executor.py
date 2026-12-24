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
import copy
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import BaseModel

from primer.model.access import Access
from primer.claim.adapters.tool_calls import ToolCallClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.int.claim import CLAIM_PRIORITY_RESUME, ClaimAdapter, ClaimKind
from primer.int.toolset import ToolsetProvider
from primer.model.agent import Agent, AgentModel
from primer.model.chat import Tool, ToolCallResult, ToolResultPart
from primer.model.scheduler import WorkerConfig
from primer.model.tool_approval import ToolApprovalRecord
from primer.model.tool_call_task import (
    TaskGateRepairStage,
    ToolCallTask,
    ToolCallTaskState,
)
from primer.model.yield_ import Yielded
from primer.model.workspace_session import (
    AgentSessionBinding,
    ResponderReservation,
    SessionMessageKind,
    SessionMessageRecord,
    SessionStatus,
    WorkspaceSession,
)
from primer.scheduler.in_memory import InMemoryScheduler
from primer.session.pending_gates import enumerate_pending_gates
from primer.session.task_gates import forward_task_wakes
from primer.session.yields import durably_mark_session_resumable, tool_wait_event_key
from primer.worker.pool import WorkerPool
from primer.worker.yield_runtime import ToolWaitParkedState
from tests.conftest import _InMemoryStorage

TOOLSET_ID = "testtools"
SESSION_ID = "sess-exec"
SCOPED = "x:tool:0:1"
TASK_ID = f"{SESSION_ID}/{SCOPED}"
CALL_ID = "call-raw-1"


@pytest.fixture(autouse=True)
def _exercise_reserved_resolved_gate_executor(request, monkeypatch) -> None:
    """Keep A2 covered while production S0 refuses human task gates."""
    if "task_gate_execution_disabled" in request.fixturenames:
        return
    monkeypatch.setattr(
        "primer.worker.engine_handlers._task_gate_human_execution_enabled",
        lambda _pool: True,
    )


@pytest.fixture
def task_gate_execution_disabled() -> None:
    """Use the production S0 executor capability state."""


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
        binding=AgentSessionBinding(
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


class _ResolvedGateToolManager:
    def __init__(
        self, *, re_yield: bool = False, error: str | None = None,
    ) -> None:
        self.calls: list[tuple[object, dict]] = []
        self.re_yield = re_yield
        self.error = error

    async def execute(self, call, **kwargs):
        self.calls.append((call, kwargs))
        if self.error is not None:
            raise RuntimeError(self.error)
        if self.re_yield:
            from primer.model.yield_ import YieldToWorker, Yielded

            raise YieldToWorker(
                Yielded(
                    tool_name="test_task_gate_followup",
                    event_key=f"followup:{SESSION_ID}:{CALL_ID}",
                    resume_metadata={"phase": 2},
                ),
                tool_call_id=CALL_ID,
            )
        return ToolResultPart(id=call.id, output="resumed-ok", error=False)


def _resolve_task_gate(provider, *, payload, tool_name="_approval", metadata=None):
    from primer.model.principal import PrincipalRef
    from primer.worker.task_gate_runtime import (
        TaskGateState,
        gate_state_sha256,
        make_task_ask_resolution_receipt,
        make_resolution_receipt,
    )

    task_storage = provider.get_storage(ToolCallTask)
    task = task_storage._data[TASK_ID]  # noqa: SLF001
    token = "a" * 32
    event_key = f"tool_approval:{SESSION_ID}:{CALL_ID}"
    gate = TaskGateState(
        occurrence_token=token,
        gate_seq=1,
        event_key=event_key,
        yielded=Yielded(
            tool_name=tool_name,
            event_key=event_key,
            resume_metadata=metadata or {
                "original_call": {
                    "id": CALL_ID,
                    "name": task.tool_name,
                    "arguments": {"n": 7},
                },
            },
        ),
        tool_call_id=CALL_ID,
        tool_arguments={"n": 7},
        parked_at=_now(),
        deadline=_now() + timedelta(minutes=5),
        binding_epoch=1,
    )
    if tool_name == "ask_user":
        person = PrincipalRef(
            type="user", id="person-1", display="Person One",
            role="user", source="local", user_id="person-1",
        )
        accepted_at = _now()
        receipt = make_task_ask_resolution_receipt(
            state=gate,
            task=task,
            payload=payload,
            person=person,
            responder_epoch="e" * 32,
            accepted_at=accepted_at,
        )
        gate = gate.with_resolution(receipt)
        responder = receipt.responder
        assert responder is not None
        session_storage = provider.get_storage(WorkspaceSession)
        session = session_storage._data[SESSION_ID]  # noqa: SLF001
        reservation = ResponderReservation(
            domain=responder.domain,
            source_identity=responder.source_identity,
            person=responder.person,
            seq=1,
            accepted_at=responder.accepted_at,
        )
        session_storage._data[SESSION_ID] = session.model_copy(update={  # noqa: SLF001
            "responder_seq": 1,
            "responder_epoch": responder.responder_epoch,
            "responder_reservation_version": 1,
            "responder_reservations": {responder.source_key: reservation},
            "turn_person": responder.person,
            "turn_person_seq": 1,
            "turn_person_at": responder.accepted_at,
            "turn_person_epoch": responder.responder_epoch,
            "turn_person_source_key": responder.source_key,
        })
    else:
        receipt = make_resolution_receipt(
            occurrence_token=token,
            gate_seq=1,
            event_key=event_key,
            payload=payload,
        )
        gate = gate.with_resolution(receipt)
    encoded_gate = gate.to_jsonable()
    task_storage._data[TASK_ID] = task.model_copy(update={  # noqa: SLF001
        "gate_occurrence_token": token,
        "gate_event_key": event_key,
        "gate_until": gate.deadline,
        "gate_seq": 1,
        "gate_state": encoded_gate,
        "gate_resolution": receipt.to_jsonable(),
        "gate_state_sha256": (
            gate_state_sha256(encoded_gate) if tool_name == "ask_user" else None
        ),
        "repair_stage": (
            TaskGateRepairStage.PROMOTED
            if tool_name == "ask_user"
            else TaskGateRepairStage.NONE
        ),
    })
    return gate


def _allow_task_ask_access(monkeypatch, seen=None) -> None:
    from primer.worker import executor_builders

    async def _principal(_storage, session):
        if seen is not None:
            seen.append(("principal", session.turn_person))
        return session.turn_person

    async def _workspace(_storage, _session, principal):
        if seen is not None:
            seen.append(("workspace", principal))

    monkeypatch.setattr(executor_builders, "resolve_run_principal", _principal)
    monkeypatch.setattr(
        executor_builders, "refuse_run_without_workspace_access", _workspace,
    )


def _executor_with(tool_manager) -> object:
    import types

    return types.SimpleNamespace(
        _executor=types.SimpleNamespace(_tool_manager=tool_manager),
    )


@pytest.mark.asyncio
async def test_s0_seeded_resolved_human_gate_has_no_resume_or_tool_side_effect(
    task_gate_execution_disabled, monkeypatch,
) -> None:
    pool, engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    gate = _resolve_task_gate(
        provider, payload={"response": "blue"}, tool_name="ask_user",
        metadata={"prompt": "colour?"},
    )
    hook_lookups: list[str] = []

    def _unexpected_hook(name: str):
        hook_lookups.append(name)
        raise AssertionError("S0 must not resolve a task-gate resume hook")

    monkeypatch.setattr(
        "primer.worker.yield_resume_registry.get_resume_hook", _unexpected_hook,
    )

    async def _unexpected_workspace(_workspace_id):
        raise AssertionError("S0 must not resolve task execution dependencies")

    pool._workspace_registry.get_workspace = _unexpected_workspace  # type: ignore[method-assign]
    try:
        await pool.start()
        await _until(
            lambda: (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases,  # noqa: SLF001
            "S0 did not remove the seeded human-gate lease",
        )
        stored = await provider.get_storage(ToolCallTask).get(TASK_ID)
        assert stored is not None
        assert stored.state is ToolCallTaskState.QUEUED
        assert stored.gate_state == gate.to_jsonable()
        assert hook_lookups == []
        assert toolset.calls == []
        assert pool._provider_registry.requests == []  # noqa: SLF001
    finally:
        await pool.drain_and_stop(timeout=2.0)
        await scheduler.aclose()


@pytest.mark.parametrize(
    "payload,expected_calls,expected_output",
    [
        ({"decision": "approved", "decided_by": "user-1"}, 1, "resumed-ok"),
        ({"decision": "rejected", "reason": "no"}, 0, '"reason": "no"'),
        ({"__yield_timeout__": True}, 0, '"reason": "timed-out"'),
        ({"__yield_cancelled__": True, "reason": "stopped"}, 0, '"reason": "stopped"'),
    ],
)
@pytest.mark.asyncio
async def test_resolved_approval_uses_shared_resume_semantics(
    payload, expected_calls, expected_output,
):
    pool, engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    gate = _resolve_task_gate(provider, payload=payload)
    manager = _ResolvedGateToolManager()
    setup_calls = []
    original_get_workspace = pool._workspace_registry.get_workspace

    async def _workspace(workspace_id):
        setup_calls.append("workspace")
        return await original_get_workspace(workspace_id)

    async def _manager(_session, _workspace, *, required_tool_name):
        setup_calls.append(("manager", required_tool_name))
        return manager

    async def _executor(_session, _workspace):
        raise AssertionError("a resolved approval must not build a full executor")

    pool._workspace_registry.get_workspace = _workspace  # type: ignore[method-assign]
    pool._build_agent_tool_manager = _manager  # type: ignore[method-assign]
    pool._build_agent_executor = _executor  # type: ignore[method-assign]
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the resolved gate did not reach DONE",
        )
        assert len(manager.calls) == expected_calls
        if expected_calls:
            assert manager.calls[0][1] == {"bypass_approval": True}
            assert setup_calls == [
                "workspace", ("manager", f"{TOOLSET_ID}__do_thing"),
            ]
        else:
            assert setup_calls == [], (
                "a rejected, timed-out or cancelled approval needs no ordinary-call setup"
            )
        assert expected_output in task_storage._data[TASK_ID].result_state["output"]  # noqa: SLF001
        from primer.model.tool_approval import ToolApprovalRecord

        records = provider.get_storage(ToolApprovalRecord)._data.values()  # noqa: SLF001
        assert [r.gate_event_key for r in records] == [
            f"{gate.event_key}@{gate.occurrence_token}",
        ]
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_approved_builds_only_narrow_authorized_manager(
    monkeypatch,
):
    from primer.model.principal import PrincipalRef
    from primer.worker import executor_builders
    from primer.workspace import instructions, session_factory

    pool, _engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _resolve_task_gate(provider, payload={"decision": "approved"})

    async def _unused_async(*_args, **_kwargs):
        raise AssertionError("approved resume reached a full-executor dependency")

    def _unused_graph(*_args, **_kwargs):
        raise AssertionError("approved resume built graph services")

    pool._build_agent_executor = _unused_async  # type: ignore[method-assign]
    pool._build_graph_invocation_services = _unused_graph  # type: ignore[method-assign]
    monkeypatch.setattr(executor_builders, "resolve_llm_and_model", _unused_async)
    monkeypatch.setattr(session_factory, "ensure_agent_slot", _unused_async)
    monkeypatch.setattr(instructions, "load_workspace_instructions", _unused_async)
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the approved gate did not complete through the narrow manager",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        workspace = pool._workspace_registry._workspace  # noqa: SLF001
        registry = pool._provider_registry
        assert task.result_state["output"] == "ok-from-do_thing"
        assert registry.requests == [TOOLSET_ID]
        assert workspace.session_gets == [SESSION_ID]
        assert toolset.role_checks and set(toolset.role_checks) == {"do_thing"}
        assert toolset.calls == ["do_thing"]
        (ctx,) = toolset.contexts
        assert (ctx.session_id, ctx.workspace_id) == (SESSION_ID, "ws-1")
        assert ctx.initiated_by == PrincipalRef.unattributed()
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_approval_refuses_ordinary_tool_absent_from_agent_surface(
    monkeypatch,
):
    from primer.worker import engine_handlers

    pool, _engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
        agent_tools=[f"{TOOLSET_ID}__boom"],
    )
    _resolve_task_gate(provider, payload={"decision": "approved"})

    async def _must_not_retry(*_args, **_kwargs):
        raise AssertionError("an unauthorized resolved tool reached transient retry")

    monkeypatch.setattr(
        engine_handlers, "_transient_tool_call_failure", _must_not_retry,
    )
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the unauthorized resolved tool did not terminalize",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        body = json.loads(task.result_state["output"])
        assert pool._provider_registry.requests == []
        assert toolset.calls == []
        assert body["is_error"] is True
        assert body["tool_name"] == "_approval"
        assert "not in the agent's registered tool list" in body["reason"]
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_approval_preserves_implicit_workspace_tool_grant():
    workspace_tool = FakeWorkspaceTool()
    pool, _engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
        scoped_tool_name="workspace__probe",
        agent_tools=[],
        workspace_tools=[workspace_tool],
    )
    _resolve_task_gate(provider, payload={"decision": "approved"})
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the approved workspace-tool gate did not complete",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert task.result_state["output"] == "workspace-ok-7"
        assert pool._provider_registry.requests == []
        assert workspace_tool.calls == [7]
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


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
async def test_resolved_generic_gate_calls_hook_with_exact_state(monkeypatch):
    from primer.toolset._system_tools import ask_user_resume
    from primer.worker import yield_resume_registry

    seen = []

    def _hook(metadata, payload, context):
        seen.append((metadata, payload, context))
        return ask_user_resume(metadata, payload, context)

    monkeypatch.setitem(
        yield_resume_registry._registry, "ask_user", _hook,  # noqa: SLF001
    )
    access_seen = []
    _allow_task_ask_access(monkeypatch, access_seen)
    pool, _engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    gate = _resolve_task_gate(
        provider,
        payload={"response": "yes"},
        tool_name="ask_user",
        metadata={"question": "continue?"},
    )

    async def _workspace(_workspace_id):
        raise AssertionError("a resolved ask_user gate must not resolve a workspace")

    async def _executor(_session, _workspace):
        raise AssertionError("a resolved ask_user gate must not build an executor")

    async def _manager(_session, _workspace, *, required_tool_name):
        raise AssertionError(
            f"a resolved ask_user gate must not build a manager for {required_tool_name}"
        )

    pool._workspace_registry.get_workspace = _workspace  # type: ignore[method-assign]
    pool._build_agent_tool_manager = _manager  # type: ignore[method-assign]
    pool._build_agent_executor = _executor  # type: ignore[method-assign]
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the generic resolved gate did not reach DONE",
        )
        metadata, payload, context = seen.pop()
        assert metadata == {
            "question": "continue?",
            "parked_at_iso": gate.parked_at.isoformat(),
        }
        assert payload == {"response": "yes"}
        assert (context.tool_name, context.tool_call_id, context.session_id) == (
            "ask_user", CALL_ID, SESSION_ID,
        )
        assert "parked_at_iso" not in gate.yielded.resume_metadata
        assert task_storage._data[TASK_ID].result_state["output"] == '{"response": "yes"}'  # noqa: SLF001
        assert access_seen == [
            ("principal", gate.resolution.responder.person),
            ("workspace", gate.resolution.responder.person),
        ]
        resumed_session = provider.get_storage(WorkspaceSession)._data[SESSION_ID]  # noqa: SLF001
        assert resumed_session.turn_person == gate.resolution.responder.person
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stale_part",
    [
        "reservation",
        "projection",
        "epoch",
        "turn",
        "binding",
        "park",
        "paused",
        "pause_requested",
        "interrupt_requested",
        "same_seq_source",
        "same_seq_person",
    ],
)
async def test_resolved_task_ask_stale_authority_executes_no_hook_or_tool(
    monkeypatch, stale_part,
):
    from primer.model.principal import PrincipalRef
    from primer.model.responder_source import canonical_responder_source
    from primer.worker import yield_resume_registry

    hook_calls = []

    def _hook(*args):
        hook_calls.append(args)
        return ToolCallResult(output="must-not-run", is_error=False)

    monkeypatch.setitem(
        yield_resume_registry._registry, "ask_user", _hook,  # noqa: SLF001
    )
    _allow_task_ask_access(monkeypatch)
    pool, _engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    gate = _resolve_task_gate(
        provider, payload={"response": "yes"}, tool_name="ask_user",
        metadata={"question": "continue?"},
    )
    responder = gate.resolution.responder
    assert responder is not None
    session_storage = provider.get_storage(WorkspaceSession)
    session = session_storage._data[SESSION_ID]  # noqa: SLF001
    changes = {}
    if stale_part == "reservation":
        changes["responder_reservations"] = {}
    elif stale_part == "projection":
        changes.update({
            "turn_person_seq": None,
            "turn_person_at": None,
            "turn_person_epoch": None,
            "turn_person_source_key": None,
        })
    elif stale_part == "epoch":
        changes["responder_epoch"] = "f" * 32
    elif stale_part == "turn":
        changes["turn_no"] = 1
    elif stale_part == "binding":
        changes["binding_epoch"] = 2
    elif stale_part == "park":
        changes["parked_state"] = {
            "kind": "tool_wait", "outstanding_task_ids": [],
        }
    elif stale_part == "paused":
        changes["status"] = SessionStatus.PAUSED
    elif stale_part == "pause_requested":
        changes.update({
            "pause_requested": True,
            "pause_requested_at": _now(),
        })
    elif stale_part == "interrupt_requested":
        changes.update({
            "interrupt_requested": True,
            "interrupt_requested_at": _now(),
        })
    elif stale_part == "same_seq_person":
        changes["turn_person"] = PrincipalRef(
            type="user", id="other", display="Other", role="user",
            source="local", user_id="other",
        )
    else:
        other = canonical_responder_source(
            "ask_user", {"session_id": SESSION_ID, "other": True},
        )
        reservations = dict(session.responder_reservations)
        reservations[other.key] = ResponderReservation(
            domain=other.domain,
            source_identity=other.identity,
            person=responder.person,
            seq=1,
            accepted_at=responder.accepted_at,
        )
        changes.update({
            "responder_reservations": reservations,
            "turn_person_source_key": other.key,
        })
    session_storage._data[SESSION_ID] = session.model_copy(update=changes)  # noqa: SLF001
    if stale_part == "park":
        await _not_claimed_until_its_turn_is_over(_engine, session_storage)
    transient = stale_part in {
        "paused", "pause_requested", "interrupt_requested",
    }
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state  # noqa: SLF001
            in (
                {ToolCallTaskState.GATED}
                if transient
                else {ToolCallTaskState.DONE, ToolCallTaskState.FAILED}
            ),
            f"the {stale_part} task ask did not fail closed",
        )
        assert hook_calls == []
        assert toolset.calls == []
        if transient:
            task = task_storage._data[TASK_ID]  # noqa: SLF001
            assert task.repair_stage is TaskGateRepairStage.PROJECTED
            assert task.gate_resolution is not None
            assert task.claim_token is None
            assert (ClaimKind.TOOL_CALL, TASK_ID) not in _engine._leases
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_task_ask_worker_win_holds_then_repair_resumes(
    monkeypatch,
):
    from primer.claim.task_ask_reconcile import repair_task_ask_decision
    from primer.worker import yield_resume_registry

    hook_calls = []

    def _hook(metadata, payload, context):
        hook_calls.append((metadata, payload, context))
        return ToolCallResult(output="resumed-after-repair", is_error=False)

    monkeypatch.setitem(
        yield_resume_registry._registry,
        "ask_user",
        _hook,
    )
    _allow_task_ask_access(monkeypatch)
    pool, engine, provider, toolset, _sessions, _tasks, scheduler, wake_calls = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _resolve_task_gate(
        provider, payload={"response": "yes"}, tool_name="ask_user",
        metadata={"question": "continue?"},
    )
    sessions = provider.get_storage(WorkspaceSession)
    session = sessions._data[SESSION_ID]  # noqa: SLF001
    sessions._data[SESSION_ID] = session.model_copy(update={  # noqa: SLF001
        "status": SessionStatus.PAUSED,
    })
    try:
        await pool.start()
        tasks = provider.get_storage(ToolCallTask)
        await _until(
            lambda: tasks._data[TASK_ID].state is ToolCallTaskState.GATED,  # noqa: SLF001
            "the worker did not hold the transient claimed ask",
        )
        held = tasks._data[TASK_ID]  # noqa: SLF001
        assert held.repair_stage is TaskGateRepairStage.PROJECTED
        assert held.claim_token is None
        assert held.gate_resolution is not None
        assert hook_calls == []
        assert toolset.calls == []
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases

        current = sessions._data[SESSION_ID]  # noqa: SLF001
        sessions._data[SESSION_ID] = current.model_copy(update={  # noqa: SLF001
            "status": SessionStatus.RUNNING,
        })
        assert await repair_task_ask_decision(
            TASK_ID,
            task_storage=tasks,
            session_storage=sessions,
            engine=engine,
            source="periodic",
        ) == "promoted"
        await _until(
            lambda: tasks._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the repaired task ask was not reclaimed and released terminally",
        )
        finished = tasks._data[TASK_ID]  # noqa: SLF001
        assert len(hook_calls) == 1
        assert toolset.calls == []
        assert finished.result_state == {
            "type": "tool_result",
            "id": CALL_ID,
            "output": "resumed-after-repair",
            "error": False,
            "media": None,
            "metadata": None,
        }
        assert finished.gate_state is None
        assert finished.gate_resolution is None
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases
        assert len(wake_calls) == 1
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["principal", "workspace"])
async def test_resolved_task_ask_rechecks_current_access_before_hook(
    monkeypatch, refusal,
):
    from primer.authz import RunRefused, WorkspaceAccessRevoked
    from primer.worker import executor_builders, yield_resume_registry

    hook_calls = []
    monkeypatch.setitem(
        yield_resume_registry._registry,
        "ask_user",
        lambda *args: hook_calls.append(args),  # noqa: ARG005
    )
    pool, _engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _resolve_task_gate(
        provider, payload={"response": "yes"}, tool_name="ask_user",
        metadata={"question": "continue?"},
    )

    async def _principal(_storage, session):
        if refusal == "principal":
            raise RunRefused("responder role was revoked")
        return session.turn_person

    async def _workspace(_storage, _session, _principal):
        raise WorkspaceAccessRevoked("workspace full access was revoked")

    monkeypatch.setattr(executor_builders, "resolve_run_principal", _principal)
    monkeypatch.setattr(
        executor_builders, "refuse_run_without_workspace_access", _workspace,
    )
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the access-refused task ask did not terminate",
        )
        assert hook_calls == []
        assert toolset.calls == []
        assert task_storage._data[TASK_ID].result_state["error"] is True  # noqa: SLF001
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_task_ask_accepts_later_projected_authority(monkeypatch):
    from primer.model.principal import PrincipalRef
    from primer.model.responder_source import canonical_responder_source
    from primer.worker import yield_resume_registry

    hook_calls = []
    monkeypatch.setitem(
        yield_resume_registry._registry,
        "ask_user",
        lambda _metadata, _payload, _context: (
            hook_calls.append("ask")
            or ToolCallResult(output="later-authority", is_error=False)
        ),
    )
    access_seen = []
    _allow_task_ask_access(monkeypatch, access_seen)
    pool, _engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    gate = _resolve_task_gate(
        provider, payload={"response": "yes"}, tool_name="ask_user",
        metadata={"question": "continue?"},
    )
    receipt_responder = gate.resolution.responder
    assert receipt_responder is not None
    later_person = PrincipalRef(
        type="user", id="person-2", display="Person Two", role="user",
        source="local", user_id="person-2",
    )
    later_source = canonical_responder_source(
        "ask_user", {"session_id": SESSION_ID, "decision": "later"},
    )
    later_at = _now() + timedelta(seconds=1)
    sessions = provider.get_storage(WorkspaceSession)
    session = sessions._data[SESSION_ID]  # noqa: SLF001
    reservations = dict(session.responder_reservations)
    reservations[later_source.key] = ResponderReservation(
        domain=later_source.domain,
        source_identity=later_source.identity,
        person=later_person,
        seq=2,
        accepted_at=later_at,
    )
    sessions._data[SESSION_ID] = session.model_copy(update={  # noqa: SLF001
        "responder_seq": 2,
        "responder_reservation_version": 2,
        "responder_reservations": reservations,
        "turn_person": later_person,
        "turn_person_seq": 2,
        "turn_person_at": later_at,
        "turn_person_source_key": later_source.key,
    })
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the task ask with later authority did not finish",
        )
        assert hook_calls == ["ask"]
        assert access_seen == [
            ("principal", later_person),
            ("workspace", later_person),
        ]
        assert sessions._data[SESSION_ID].turn_person == later_person  # noqa: SLF001
        assert receipt_responder.source_key in reservations
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "post_access_change",
    ["binding", "paused", "pause_requested", "interrupt_requested"],
)
async def test_resolved_task_ask_fresh_reads_after_access_boundary(
    monkeypatch, post_access_change,
):
    from primer.worker import executor_builders, yield_resume_registry

    hook_calls = []
    monkeypatch.setitem(
        yield_resume_registry._registry,
        "ask_user",
        lambda *args: hook_calls.append(args),  # noqa: ARG005
    )
    pool, _engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _resolve_task_gate(
        provider, payload={"response": "yes"}, tool_name="ask_user",
        metadata={"question": "continue?"},
    )
    sessions = provider.get_storage(WorkspaceSession)

    async def _principal(_storage, session):
        return session.turn_person

    async def _workspace(_storage, _session, _principal):
        current = sessions._data[SESSION_ID]  # noqa: SLF001
        changes = {
            "binding": {"binding_epoch": current.binding_epoch + 1},
            "paused": {"status": SessionStatus.PAUSED},
            "pause_requested": {
                "pause_requested": True,
                "pause_requested_at": _now(),
            },
            "interrupt_requested": {
                "interrupt_requested": True,
                "interrupt_requested_at": _now(),
            },
        }[post_access_change]
        sessions._data[SESSION_ID] = current.model_copy(update=changes)  # noqa: SLF001

    monkeypatch.setattr(executor_builders, "resolve_run_principal", _principal)
    monkeypatch.setattr(
        executor_builders, "refuse_run_without_workspace_access", _workspace,
    )
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        transient = post_access_change != "binding"
        await _until(
            lambda: task_storage._data[TASK_ID].state  # noqa: SLF001
            is (
                ToolCallTaskState.GATED
                if transient else ToolCallTaskState.FAILED
            ),
            "the post-access binding race did not fail closed",
        )
        assert hook_calls == []
        assert toolset.calls == []
        if transient:
            task = task_storage._data[TASK_ID]  # noqa: SLF001
            assert task.repair_stage is TaskGateRepairStage.PROJECTED
            assert task.gate_resolution is not None
            assert task.claim_token is None
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_task_ask_refuses_projection_changed_during_access(
    monkeypatch,
):
    from primer.authz import RunRefused, WorkspaceAccessRevoked
    from primer.model.principal import PrincipalRef
    from primer.model.responder_source import canonical_responder_source
    from primer.worker import executor_builders, yield_resume_registry

    hook_calls = []
    monkeypatch.setitem(
        yield_resume_registry._registry,
        "ask_user",
        lambda *args: hook_calls.append(args),  # noqa: ARG005
    )
    pool, engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    gate = _resolve_task_gate(
        provider, payload={"response": "yes"}, tool_name="ask_user",
        metadata={"question": "continue?"},
    )
    responder = gate.resolution.responder
    assert responder is not None
    person_b = PrincipalRef(
        type="user", id="revoked-b", display="Revoked B", role="user",
        source="local", user_id="revoked-b",
    )
    source_b = canonical_responder_source(
        "ask_user", {"session_id": SESSION_ID, "decision": "concurrent-b"},
    )
    accepted_b = _now() + timedelta(seconds=1)
    sessions = provider.get_storage(WorkspaceSession)
    auth_calls = []

    async def _principal(_storage, session):
        auth_calls.append(("principal", session.turn_person))
        if session.turn_person == person_b:
            raise RunRefused("B is revoked")
        return session.turn_person

    async def _workspace(_storage, _session, principal):
        auth_calls.append(("workspace", principal))
        if principal == person_b:
            raise WorkspaceAccessRevoked("B has no FULL workspace access")
        current = sessions._data[SESSION_ID]  # noqa: SLF001
        reservations = dict(current.responder_reservations)
        reservations[source_b.key] = ResponderReservation(
            domain=source_b.domain,
            source_identity=source_b.identity,
            person=person_b,
            seq=2,
            accepted_at=accepted_b,
        )
        sessions._data[SESSION_ID] = current.model_copy(update={  # noqa: SLF001
            "responder_seq": 2,
            "responder_reservation_version": 2,
            "responder_reservations": reservations,
            "turn_person": person_b,
            "turn_person_seq": 2,
            "turn_person_at": accepted_b,
            "turn_person_source_key": source_b.key,
        })

    monkeypatch.setattr(executor_builders, "resolve_run_principal", _principal)
    monkeypatch.setattr(
        executor_builders, "refuse_run_without_workspace_access", _workspace,
    )
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.FAILED,  # noqa: SLF001
            "the projection TOCTOU did not fail closed",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert auth_calls == [
            ("principal", responder.person),
            ("workspace", responder.person),
        ]
        assert hook_calls == []
        assert toolset.calls == []
        assert task.result_state == {
            "id": CALL_ID,
            "output": "resolved task ask_user authority changed during access checks",
            "error": True,
        }
        assert task.attempts == 0
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_task_ask_reyield_mints_a_fresh_occurrence(monkeypatch):
    from primer.model.yield_ import YieldToWorker
    from primer.worker import yield_resume_registry

    calls = 0

    def _hook(_metadata, _payload, context):
        nonlocal calls
        calls += 1
        raise YieldToWorker(
            Yielded(
                tool_name="ask_user",
                event_key=f"ask_user:{SESSION_ID}:again",
                resume_metadata={"question": "again?"},
            ),
            tool_call_id=context.tool_call_id,
        )

    monkeypatch.setitem(
        yield_resume_registry._registry, "ask_user", _hook,  # noqa: SLF001
    )
    _allow_task_ask_access(monkeypatch)
    pool, _engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    old = _resolve_task_gate(
        provider, payload={"response": "yes"}, tool_name="ask_user",
        metadata={"question": "continue?"},
    )
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.GATED,  # noqa: SLF001
            "the resumed task ask did not re-gate",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert calls == 1
        assert task.gate_seq == old.gate_seq + 1
        assert task.gate_occurrence_token != old.occurrence_token
        assert task.gate_resolution is None
        assert task.repair_stage is TaskGateRepairStage.NONE
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_approved_manager_failure_is_redacted_terminal_not_retry(
    monkeypatch,
):
    from primer.worker import engine_handlers

    pool, engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _resolve_task_gate(provider, payload={"decision": "approved"})
    secret = "Authorization: Bearer sk-resolved-setup-secret"
    manager_build_calls = 0

    async def _manager(_session, _workspace, *, required_tool_name):
        nonlocal manager_build_calls
        manager_build_calls += 1
        assert required_tool_name == f"{TOOLSET_ID}__do_thing"
        raise RuntimeError(secret)

    async def _executor(_session, _workspace):
        raise AssertionError("manager failure must not build a full executor")

    async def _must_not_retry(*_args, **_kwargs):
        raise AssertionError("a resolved dependency failure reached transient retry")

    pool._build_agent_tool_manager = _manager  # type: ignore[method-assign]
    pool._build_agent_executor = _executor  # type: ignore[method-assign]
    monkeypatch.setattr(
        engine_handlers, "_transient_tool_call_failure", _must_not_retry,
    )
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the resolved setup failure did not terminate",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        body = json.loads(task.result_state["output"])
        assert manager_build_calls == 1
        assert toolset.calls == [], "the ordinary tool path must not run"
        assert body["is_error"] is True and body["tool_name"] == "_approval"
        assert "sk-resolved-setup-secret" not in body["reason"]
        assert task.attempts == 0
        assert (ClaimKind.TOOL_CALL, TASK_ID) not in engine._leases
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_approval_reyield_gets_a_new_occurrence():
    pool, _engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    old = _resolve_task_gate(provider, payload={"decision": "approved"})
    manager = _ResolvedGateToolManager(re_yield=True)

    async def _manager(_session, _workspace, *, required_tool_name):
        assert required_tool_name == f"{TOOLSET_ID}__do_thing"
        return manager

    pool._build_agent_tool_manager = _manager  # type: ignore[method-assign]
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.GATED,  # noqa: SLF001
            "the resumed task did not re-gate",
        )
        task = task_storage._data[TASK_ID]  # noqa: SLF001
        assert task.gate_seq == 2
        assert task.gate_occurrence_token != old.occurrence_token
        assert len(manager.calls) == 1
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_gate_binding_mismatch_executes_nothing():
    pool, _engine, provider, _toolset, sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _resolve_task_gate(provider, payload={"decision": "approved"})
    sessions[SESSION_ID] = sessions[SESSION_ID].model_copy(update={
        "binding_epoch": 2,
    })
    provider.get_storage(WorkspaceSession)._data[SESSION_ID] = sessions[SESSION_ID]  # noqa: SLF001
    manager = _ResolvedGateToolManager()

    async def _manager(_session, _workspace, *, required_tool_name):
        raise AssertionError(
            f"the stale-binding gate reached manager setup for {required_tool_name}"
        )

    pool._build_agent_tool_manager = _manager  # type: ignore[method-assign]
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.FAILED,  # noqa: SLF001
            "the stale-binding gate did not fail closed",
        )
        assert manager.calls == []
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_gate_with_stale_session_park_executes_nothing():
    pool, _engine, provider, _toolset, sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _resolve_task_gate(provider, payload={"decision": "approved"})
    sessions[SESSION_ID] = sessions[SESSION_ID].model_copy(update={
        "parked_state": {"kind": "tool_wait", "outstanding_task_ids": []},
    })
    provider.get_storage(WorkspaceSession)._data[SESSION_ID] = sessions[SESSION_ID]  # noqa: SLF001
    await _not_claimed_until_its_turn_is_over(_engine, provider.get_storage(WorkspaceSession))
    manager = _ResolvedGateToolManager()

    async def _manager(_session, _workspace, *, required_tool_name):
        raise AssertionError(
            f"the stale-session gate reached manager setup for {required_tool_name}"
        )

    pool._build_agent_tool_manager = _manager  # type: ignore[method-assign]
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.FAILED,  # noqa: SLF001
            "the stale-session gate did not fail closed",
        )
        assert manager.calls == []
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_approval_audit_failure_does_not_block_resumed_execution():
    from primer.model.tool_approval import ToolApprovalRecord

    pool, _engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _resolve_task_gate(provider, payload={"decision": "approved"})
    audit_storage = provider.get_storage(ToolApprovalRecord)

    async def _fail_audit(_record):
        raise RuntimeError("audit unavailable")

    audit_storage.create = _fail_audit
    manager = _ResolvedGateToolManager()

    async def _manager(_session, _workspace, *, required_tool_name):
        assert required_tool_name == f"{TOOLSET_ID}__do_thing"
        return manager

    pool._build_agent_tool_manager = _manager  # type: ignore[method-assign]
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the audit failure blocked resolved execution",
        )
        assert len(manager.calls) == 1
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_resolved_resume_exception_is_redacted_and_terminal():
    pool, _engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _resolve_task_gate(provider, payload={"decision": "approved"})
    secret = "Authorization: Bearer sk-task-gate-secret"
    manager = _ResolvedGateToolManager(error=secret)

    async def _manager(_session, _workspace, *, required_tool_name):
        assert required_tool_name == f"{TOOLSET_ID}__do_thing"
        return manager

    pool._build_agent_tool_manager = _manager  # type: ignore[method-assign]
    try:
        await pool.start()
        task_storage = provider.get_storage(ToolCallTask)
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.DONE,  # noqa: SLF001
            "the failed resolved resume did not terminate",
        )
        result = task_storage._data[TASK_ID].result_state  # noqa: SLF001
        body = json.loads(result["output"])
        assert result["error"] is True and body["is_error"] is True
        assert body["tool_name"] == "_approval"
        assert body["reason"].startswith("resume failed: RuntimeError")
        assert "sk-task-gate-secret" not in body["reason"]
        assert len(manager.calls) == 1
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_post_claim_gate_mutation_uses_json_typed_equality(monkeypatch):
    from primer.model.tool_approval import ToolApprovalRecord

    pool, _engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _resolve_task_gate(
        provider,
        payload={"decision": "approved"},
        metadata={
            "flag": True,
            "original_call": {
                "id": CALL_ID,
                "name": f"{TOOLSET_ID}__do_thing",
                "arguments": {"n": 7},
            },
        },
    )
    task_storage = provider.get_storage(ToolCallTask)
    original_get = task_storage.get
    mutated = False

    async def _mutate_on_post_claim_read(task_id, *, conn=None):
        nonlocal mutated
        row = await original_get(task_id, conn=conn)
        if (
            task_id == TASK_ID
            and row.state is ToolCallTaskState.RUNNING
            and not mutated
        ):
            mutated = True
            gate_state = copy.deepcopy(row.gate_state)
            gate_state["yielded"]["resume_metadata"]["flag"] = 1
            row = row.model_copy(update={"gate_state": gate_state})
            task_storage._data[task_id] = row  # noqa: SLF001
        return row

    monkeypatch.setattr(task_storage, "get", _mutate_on_post_claim_read)
    setup_calls = []

    async def _manager(session, workspace, *, required_tool_name):
        setup_calls.append((session, workspace, required_tool_name))
        raise AssertionError("the changed gate reached manager setup")

    pool._build_agent_tool_manager = _manager  # type: ignore[method-assign]
    try:
        await pool.start()
        await _until(
            lambda: task_storage._data[TASK_ID].state is ToolCallTaskState.FAILED,  # noqa: SLF001
            "the post-claim envelope mutation did not fail closed",
        )
        assert setup_calls == []
        assert provider.get_storage(ToolApprovalRecord)._data == {}  # noqa: SLF001
    finally:
        await pool.drain_and_stop(timeout=3)
        await scheduler.aclose()


@pytest.mark.asyncio
async def test_cancelled_resolved_hook_keeps_receipt_for_takeover(monkeypatch):
    from primer.worker import yield_resume_registry
    from primer.worker.engine_handlers import run_engine_tool_call

    calls = 0

    async def _hook(metadata, payload, context):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise asyncio.CancelledError
        return ToolCallResult(output="resumed-after-takeover", is_error=False)

    monkeypatch.setitem(
        yield_resume_registry._registry, "ask_user", _hook,  # noqa: SLF001
    )
    _allow_task_ask_access(monkeypatch)
    pool, engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    gate = _resolve_task_gate(
        provider,
        payload={"answer": "yes"},
        tool_name="ask_user",
        metadata={"question": "continue?"},
    )
    try:
        first = (await engine.claim_due(
            "worker-one", max_count=1, kinds=[ClaimKind.TOOL_CALL],
        ))[0]
        with pytest.raises(asyncio.CancelledError):
            await run_engine_tool_call(pool, first)

        task_storage = provider.get_storage(ToolCallTask)
        retained = task_storage._data[TASK_ID]  # noqa: SLF001
        assert retained.state is ToolCallTaskState.RUNNING
        assert retained.gate_occurrence_token == gate.occurrence_token
        assert retained.gate_resolution == gate.resolution.to_jsonable()
        assert retained.gate_state == gate.to_jsonable()

        lease_row = engine._leases[(ClaimKind.TOOL_CALL, TASK_ID)]  # noqa: SLF001
        lease_row.expires_at = _now() - timedelta(seconds=1)
        second = (await engine.claim_due(
            "worker-two", max_count=1, kinds=[ClaimKind.TOOL_CALL],
        ))[0]
        await run_engine_tool_call(pool, second)

        finished = task_storage._data[TASK_ID]  # noqa: SLF001
        assert calls == 2
        assert finished.state is ToolCallTaskState.DONE
        assert finished.result_state["output"] == "resumed-after-takeover"
        assert finished.gate_state is None and finished.gate_resolution is None
    finally:
        await pool.drain_and_stop(timeout=3)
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
        self.then_ask = then_ask
        self.then_die = then_die
        self.then_same_key = then_same_key

    async def execute(self, call, **kwargs):
        from primer.model.yield_ import Yielded, YieldToWorker, wait_key

        approved = bool(kwargs.get("bypass_approval"))
        self.calls.append(approved)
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


async def _job_pool(tool_manager):
    """A pool whose one job runs its call through ``tool_manager``."""
    built = await _build_pool(outstanding_task_ids=[TASK_ID])
    pool = built[0]

    async def _executor(session, workspace):
        return _executor_with(tool_manager)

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
@pytest.mark.parametrize(
    "decision, runs, output",
    [("approved", [False, True], "ran after approval"), ("rejected", [False], "rejected")],
)
async def test_a_job_goes_on_with_the_answer_to_its_gate(decision, runs, output):
    tool_manager = _ApprovalToolManager()
    pool, engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _job_pool(tool_manager)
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
