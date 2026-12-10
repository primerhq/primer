"""Mid-turn steering: the source, its wiring and its guarantees (plan Task 3).

Spec docs/superpowers/specs/2026-12-09-mid-turn-steering-design.md sections
5.2 and 5.3. ``MidTurnSteers`` reads this session's qualifying
``PendingSessionMessage`` rows at the round boundaries of a running turn
(the seam ``run_agent_turn`` calls, plan Task 2), writes one
``SessionMessageKind.STEER`` record per delivery through the turn's own
event log, raises the session row's ``peer_hops`` to a peer row's hop
count, and deletes the delivered rows only once the turn's messages are
durable (``_persist_turn`` committed, or the park state committed):
at-least-once, never lost. A turn that ends without persisting leaves
them queued, and a later turn delivers them again.

asyncio_mode=auto, so async tests need no marker. The tests that drive a
real ``WorkspaceAgentExecutor`` against a real workspace are gated on git
(the StateRepo needs it), like tests/agent/test_workspace_executor.py.
"""

from __future__ import annotations

import json
import shutil
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from primer.agent.workspace_executor import WorkspaceAgentExecutor
from primer.int.claim import ClaimKind, Lease
from primer.model.agent import Agent, AgentModel
from primer.model.chat import (
    Done,
    Message,
    StreamEvent,
    TextDelta,
    TextPart,
    Tool,
    ToolCallEnd,
    ToolCallPart,
    ToolCallStart,
    ToolResultPart,
    Usage,
)
from primer.model.model_profile import ModelProfileConfig
from primer.model.principal import PrincipalRef
from primer.model.storage import OffsetPage
from primer.model.workspace_session import (
    AgentSessionBinding,
    BY_ATTRIBUTION_KEY,
    CANVAS_EVENT_PAYLOAD_KEY,
    GraphSessionBinding,
    PeerAttribution,
    PendingResponderProof,
    PendingSessionMessage,
    SessionMessageKind,
    SessionMessageRecord,
    WorkspaceSession,
)
from primer.model.yield_ import Yielded, YieldToWorker
from primer.model_profile import ResolvedModel
from tests.session._peer_fakes import make_world, seed_session
from primer.session.dispatch import SessionDispatchDeps, run_one_session_turn
from primer.session.mid_turn_steer import MidTurnSteers, row_qualifies
from primer.session.peer_messages import MAX_PEER_HOPS, PeerMessageRefused, next_peer_hops
from primer.session.pending_messages import store_pending_steer, text_of_pending
from primer.session.persistence import WorkspaceMessageWriter

ALICE = PrincipalRef(type="user", id="u-alice", display="Alice", source="local")
BOB = PrincipalRef(type="user", id="u-bob", display="Bob", source="local")

TOOL = Tool(id="loop_tool", description="d", toolset_id="t",
            args_schema={"type": "object", "properties": {}})
WAIT_TOOL = Tool(id="wait_tool", description="d", toolset_id="t",
                 args_schema={"type": "object", "properties": {}})

_NEEDS_GIT = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="git CLI not available on PATH (StateRepo needs it)",
)


# ---------------------------------------------------------------------------
# Fakes shared by the tests
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


def _pending(row_id: str = "p1", *, text: str = "hello", attribution: dict | None = None,
             proof: PendingResponderProof | None = None) -> PendingSessionMessage:
    return PendingSessionMessage(
        id=row_id,
        session_id="s1",
        parts=[{"type": "text", "text": text}],
        attribution=attribution,
        enqueued_at=_now(),
        created_at=_now(),
        responder_proof=proof,
    )


class _Log:
    """A recording stand-in for the turn's event-log writer: keeps every record appended."""

    def __init__(self) -> None:
        self.records: list[SessionMessageRecord] = []

    async def append(self, record: SessionMessageRecord) -> int:
        seq = len(self.records) + 1
        self.records.append(record.model_copy(update={"seq": seq}))
        return seq


def _steer_records(log: Any) -> list[SessionMessageRecord]:
    return [r for r in log.records if r.kind == SessionMessageKind.STEER]


class _FakeWorkspaceIO:
    """The writer's backend: keeps every line appended to the session's log."""

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], bytes] = defaultdict(bytes)

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        self._data[(session_id, "messages.jsonl")] += line

    def read_lines(self, session_id: str) -> list[str]:
        raw = self._data.get((session_id, "messages.jsonl"), b"")
        return [ln for ln in raw.decode().splitlines() if ln.strip()]


def _io_records(io: _FakeWorkspaceIO, session_id: str = "s1") -> list[dict[str, Any]]:
    """The decoded log lines a real ``WorkspaceMessageWriter`` wrote to ``io``."""
    return [json.loads(ln) for ln in io.read_lines(session_id)]


def _io_steer_records(io: _FakeWorkspaceIO, session_id: str = "s1") -> list[dict[str, Any]]:
    return [r for r in _io_records(io, session_id) if r.get("kind") == SessionMessageKind.STEER.value]


# ---------------------------------------------------------------------------
# 1. The qualification rules (spec 5.2)
# ---------------------------------------------------------------------------


async def test_row_qualifies_rules() -> None:
    # A legacy row with no attribution at all qualifies. The realized turn
    # would run as the session's turn_person, which is the running turn's.
    assert row_qualifies(_pending(), turn_person=ALICE, paused=False) is True
    # The row's identity is its attribution's `by` when well formed ...
    assert row_qualifies(_pending(attribution={BY_ATTRIBUTION_KEY: ALICE.model_dump(mode="json")}),
                         turn_person=ALICE, paused=False) is True
    # ... and a row from another person stays queued.
    assert row_qualifies(_pending(attribution={BY_ATTRIBUTION_KEY: BOB.model_dump(mode="json")}),
                         turn_person=ALICE, paused=False) is False
    # A row that names a person the running turn does not run as stays queued.
    assert row_qualifies(_pending(attribution={BY_ATTRIBUTION_KEY: ALICE.model_dump(mode="json")}),
                         turn_person=None, paused=False) is False
    # A malformed `by` counts as absent, so the row qualifies.
    assert row_qualifies(_pending(attribution={BY_ATTRIBUTION_KEY: {"type": "nonsense"}}),
                         turn_person=ALICE, paused=False) is True
    # A pause holds delivery, as it holds a wake.
    assert row_qualifies(_pending(), turn_person=ALICE, paused=True) is False
    # A responder answer keeps its own path: a proof outside the steer domains.
    answer_proof = PendingResponderProof(starter=ALICE, domain="ask_user", accepted_at=_now(),
                                         payload_sha256="a" * 64)
    assert row_qualifies(_pending(proof=answer_proof), turn_person=ALICE, paused=False) is False
    # A plain REST steer or an MCP steer IS what the boundary delivers: the
    # routes stamp every plain instruction with a proof for the turn its
    # realization would run, and the identity rule is what keeps another
    # person's row out.
    steer_proof = PendingResponderProof(starter=ALICE, domain="user_input", accepted_at=_now(),
                                        payload_sha256="a" * 64)
    assert row_qualifies(_pending(proof=steer_proof), turn_person=ALICE, paused=False) is True
    mcp_proof = PendingResponderProof(starter=ALICE, domain="mcp_steer", accepted_at=_now(),
                                      payload_sha256="a" * 64)
    assert row_qualifies(_pending(proof=mcp_proof), turn_person=ALICE, paused=False) is True
    # ... and a steer-domain proof from another person stays queued.
    assert row_qualifies(
        _pending(proof=steer_proof, attribution={BY_ATTRIBUTION_KEY: BOB.model_dump(mode="json")}),
        turn_person=ALICE, paused=False,
    ) is False
    # A canvas click belongs to the canvas wait tool.
    assert row_qualifies(_pending(attribution={CANVAS_EVENT_PAYLOAD_KEY: {"id": "e1"}}),
                         turn_person=ALICE, paused=False) is False


# ---------------------------------------------------------------------------
# 2. Delivery order and the foreign row (Review Focus 4)
# ---------------------------------------------------------------------------


async def test_take_delivers_in_order_and_skips_foreign() -> None:
    world = make_world()
    row = await seed_session(world, sid="s1", turn_status="running")
    await store_pending_steer(storage_provider=world.sp, session=row, text="first",
                              workspace_registry=None, by=ALICE)
    b = await store_pending_steer(storage_provider=world.sp, session=row, text="foreign",
                                  workspace_registry=None, by=BOB)
    await store_pending_steer(storage_provider=world.sp, session=row, text="third",
                              workspace_registry=None, by=ALICE)
    log = _Log()
    source = MidTurnSteers(
        storage_provider=world.sp, workspace_id="ws-1", session_id="s1",
        turn_person=ALICE, event_log=log,
    )
    delivered = await source.take()
    assert [p.text for m in delivered for p in m.parts if isinstance(p, TextPart)] == ["first", "third"]
    assert all(m.role == "user" for m in delivered)
    # The foreign row keeps its place ...
    pending = world.sp.get_storage(PendingSessionMessage)
    assert (await pending.get(b.id)) is not None
    # ... and the delivered ones are not handed out twice within the turn.
    assert await source.take() == []


# ---------------------------------------------------------------------------
# 3. One STEER record per delivered row, through the turn's writer
# ---------------------------------------------------------------------------


async def test_take_writes_a_steer_record() -> None:
    world = make_world()
    row = await seed_session(world, sid="s1", turn_status="running")
    queued = await store_pending_steer(
        storage_provider=world.sp, session=row, text="change course",
        workspace_registry=None, by=ALICE,
    )
    log = _Log()
    source = MidTurnSteers(
        storage_provider=world.sp, workspace_id="ws-1", session_id="s1",
        turn_person=ALICE, event_log=log,
    )
    await source.take()
    records = _steer_records(log)
    assert len(records) == 1
    record = records[0]
    assert record.kind == SessionMessageKind.STEER
    assert record.payload == {
        "text": "change course",
        "attribution": queued.attribution,
        "pending_id": queued.id,
    }


# ---------------------------------------------------------------------------
# 4. The peer hop count rides the delivery (spec 5.3 step 3)
# ---------------------------------------------------------------------------


async def test_peer_hops_raised() -> None:
    world = make_world()
    row = await seed_session(world, sid="s1", turn_status="running", peer_hops=1)
    peer = PeerAttribution(
        from_session_id="s-other", from_workspace_id="ws-2", from_agent_id="a-other", hops=3,
    )
    await store_pending_steer(
        storage_provider=world.sp, session=row, text="[from session s-other (agent a-other)]\nreply",
        workspace_registry=None, attribution=peer.as_attribution(),
    )
    log = _Log()
    source = MidTurnSteers(
        storage_provider=world.sp, workspace_id="ws-1", session_id="s1",
        turn_person=None, event_log=log,
    )
    delivered = await source.take()
    assert len(delivered) == 1
    # The session row carries the row's hop count, so a reply sent later in
    # this turn continues the chain instead of restarting it.
    updated = await world.sessions.get("s1")
    assert updated is not None
    assert updated.peer_hops == 3
    # A reply chain still stops at MAX_PEER_HOPS: a session at the limit is
    # refused its next send.
    await world.sessions.patch_if("s1", {"peer_hops": MAX_PEER_HOPS}, where={"peer_hops": [3]})
    at_limit = await world.sessions.get("s1")
    assert at_limit is not None
    with pytest.raises(PeerMessageRefused) as refused:
        next_peer_hops(at_limit)
    assert refused.value.error_type == "hop-limit"


# ---------------------------------------------------------------------------
# The real-executor harness (git-gated tests below)
# ---------------------------------------------------------------------------


def _agent() -> Agent:
    return Agent(id="ag", description="x", model=AgentModel(profile_id="p--m"), max_tool_turns=10)


def _model() -> ResolvedModel:
    return ResolvedModel(
        profile_id="p", provider_id="prov", model_name="m",
        context_length=128_000, config=ModelProfileConfig(),
    )


class _RoundsLLM:
    """``tool_rounds`` rounds that call ``tool_name``, then one that answers.

    ``fail_on`` makes that round's stream raise instead (a transport
    failure with no assistant message). Records every prompt it was sent.
    """

    def __init__(self, *, tool_rounds: int = 1, tool_name: str = "loop_tool",
                 fail_on: int | None = None) -> None:
        self.tool_rounds = tool_rounds
        self.tool_name = tool_name
        self.fail_on = fail_on
        self.calls: list[list[Message]] = []

    def stream(self, *, model, messages, tools=None, **kwargs):
        self.calls.append(list(messages))
        n = len(self.calls)

        async def _gen() -> AsyncIterator[StreamEvent]:
            if n == self.fail_on:
                raise RuntimeError("model down")
            if n <= self.tool_rounds:
                yield ToolCallStart(id=f"tc{n}", name=self.tool_name, index=0)
                yield ToolCallEnd(id=f"tc{n}", arguments={}, index=0)
                yield Usage(input_tokens=10 * n, output_tokens=5, cumulative=False)
                yield Done(stop_reason="tool_use", raw_reason="tool_use")
            else:
                yield TextDelta(text="done", index=0)
                yield Usage(input_tokens=100 * n, output_tokens=7, cumulative=False)
                yield Done(stop_reason="stop", raw_reason="stop")

        return _gen()


class _Manager:
    """A scripted tool manager. Every call succeeds, runs ``on_call`` first,
    or parks on the ``park_on_call``-th call with a ``YieldToWorker``."""

    def __init__(self, *, on_call=None, park_on_call: int | None = None) -> None:
        self.on_call = on_call
        self.park_on_call = park_on_call
        self.n_calls = 0

    def is_notifying(self, tool_name: str) -> bool:
        return False

    async def list_tools(self, *, principal=None):
        return [TOOL, WAIT_TOOL]

    async def execute(self, call: ToolCallPart, *, principal=None) -> ToolResultPart:
        self.n_calls += 1
        if self.on_call is not None:
            await self.on_call(call)
        if self.park_on_call is not None and self.n_calls == self.park_on_call:
            raise YieldToWorker(
                Yielded(tool_name=call.name, event_key=f"timer:{call.id}"),
                tool_call_id=call.id,
            )
        return ToolResultPart(id=call.id, output="ok", error=False)


async def _build_workspace(tmp_path: Path) -> tuple[Any, Any]:
    """A real workspace and its session. One session is the slot every turn
    of a test shares, as the on-disk slot does across a park and a resume."""
    from primer.model.workspace import (
        FileMount,
        LocalWorkspaceConfig,
        WorkspaceProvider,
        WorkspaceProviderType,
        WorkspaceTemplate,
    )
    from primer.workspace import LocalWorkspaceBackend, WorkspaceBackendFactory

    config_entry = WorkspaceProvider(
        id="local-1",
        provider=WorkspaceProviderType.LOCAL,
        config=LocalWorkspaceConfig(root_path=str(tmp_path / "wsroot")),
    )
    backend = WorkspaceBackendFactory.create(config_entry)
    assert isinstance(backend, LocalWorkspaceBackend)
    await backend.initialize()
    workspace = await backend.create(WorkspaceTemplate(
        id="research",
        description="research workstation",
        provider_id="local-1",
        files=[FileMount(path="src/main.py",
                         source={"kind": "inline", "content": "def main(): return 'TODO'\n"})],
    ))
    session = await workspace.start_session(
        AgentSessionBinding(agent_id="ag", agent_name="Ag", registered_tool_ids=[]),
        instructions="hello",
    )
    return backend, session


def _make_executor(session: Any, llm: Any, manager: Any) -> WorkspaceAgentExecutor:
    """An executor over the scripted LLM and manager, on the shared session."""
    return WorkspaceAgentExecutor(
        agent=_agent(),
        llm=llm,  # type: ignore[arg-type]
        llm_model=_model(),
        tool_manager=manager,
        session=session,
    )


def _text(msg: Message) -> str:
    return "".join(p.text for p in msg.parts if isinstance(p, TextPart))


def _user_texts(messages: list[Message]) -> list[str]:
    return [_text(m) for m in messages if m.role == "user"]


async def _drain(it: AsyncIterator[StreamEvent]) -> list[StreamEvent]:
    return [ev async for ev in it]


# ---------------------------------------------------------------------------
# 5. Settle only after the turn persists (spec 5.3 step 4)
# ---------------------------------------------------------------------------


@_NEEDS_GIT
async def test_settle_after_persist_only(tmp_path: Path) -> None:
    world = make_world()
    row = await seed_session(world, sid="s1", turn_status="running")
    queued = await store_pending_steer(
        storage_provider=world.sp, session=row, text="change course",
        workspace_registry=None, by=ALICE,
    )
    pending = world.sp.get_storage(PendingSessionMessage)
    backend, session = await _build_workspace(tmp_path)

    # Turn 1 delivers the row, then fails before it persists anything. The
    # STEER record stays in the log as history, the row stays queued.
    io1 = _FakeWorkspaceIO()
    writer1 = WorkspaceMessageWriter(workspace_io=io1, session_id="s1")
    llm1 = _RoundsLLM(fail_on=1)
    executor1 = _make_executor(session, llm1, _Manager())
    source1 = MidTurnSteers(
        storage_provider=world.sp, workspace_id="ws-1", session_id="s1",
        turn_person=ALICE, event_log=writer1,
    )
    executor1.bind_steer_source(source1)
    executor1.bind_event_log(writer1)
    with pytest.raises(RuntimeError):
        await _drain(executor1.invoke([Message(role="user", parts=[TextPart(text="start")])]))
    assert (await pending.get(queued.id)) is not None, "a failed turn leaves the row queued"
    # The failed turn ended the on-disk slot (as invoke does on every failure);
    # reopen it, the way the resting path does, so the next turn can run.
    await session.reopen()

    # Turn 2 delivers it again and persists. The history holds it once.
    io2 = _FakeWorkspaceIO()
    writer2 = WorkspaceMessageWriter(workspace_io=io2, session_id="s1")
    llm2 = _RoundsLLM()
    executor2 = _make_executor(session, llm2, _Manager())
    source2 = MidTurnSteers(
        storage_provider=world.sp, workspace_id="ws-1", session_id="s1",
        turn_person=ALICE, event_log=writer2,
    )
    executor2.bind_steer_source(source2)
    executor2.bind_event_log(writer2)
    await _drain(executor2.invoke([Message(role="user", parts=[TextPart(text="start again")])]))
    await writer2.flush()

    assert (await pending.get(queued.id)) is None, "the persisted turn settles the row"
    assert _user_texts(await executor2._read_messages_jsonl()).count("change course") == 1, \
        "the persisted history holds each delivered row once"
    # The failed attempt's STEER record stays in the log as history; the
    # payload's pending_id tells the two deliveries apart.
    await writer1.flush()
    ids = [r["payload"]["pending_id"] for r in _io_steer_records(io1) + _io_steer_records(io2)]
    assert ids == [queued.id, queued.id]
    await session.aclose()
    await backend.aclose()


# ---------------------------------------------------------------------------
# 6. Park then resume delivers once (Review Focus 1)
# ---------------------------------------------------------------------------


@_NEEDS_GIT
async def test_park_then_resume_delivers_once(tmp_path: Path) -> None:
    world = make_world()
    row = await seed_session(world, sid="s1", turn_status="running")
    queued = await store_pending_steer(
        storage_provider=world.sp, session=row, text="change course",
        workspace_registry=None, by=ALICE,
    )
    pending = world.sp.get_storage(PendingSessionMessage)
    backend, session = await _build_workspace(tmp_path)

    # Turn 1: round 1 delivers the row, round 2 parks on a tool wait. The
    # park stamps the in-progress messages (the delivered row among them)
    # onto the exception; the park boundary settles the source once the
    # parked state carries them (what dispatch does after the park commits).
    llm1 = _RoundsLLM(tool_rounds=2)
    executor1 = _make_executor(session, llm1, _Manager(park_on_call=2))
    source1 = MidTurnSteers(
        storage_provider=world.sp, workspace_id="ws-1", session_id="s1",
        turn_person=ALICE, event_log=_Log(),
    )
    executor1.bind_steer_source(source1)
    try:
        await _drain(executor1.invoke([Message(role="user", parts=[TextPart(text="start")])]))
    except YieldToWorker as park:
        stamped = park.llm_messages
    else:
        raise AssertionError("the turn did not park")
    assert stamped is not None
    assert _user_texts([Message.model_validate(m) for m in stamped]).count("change course") == 1
    await executor1.settle_steers()
    assert (await pending.get(queued.id)) is None, \
        "the park boundary settles once the messages are durable"

    # The resume step. A fresh executor (no source, like the resume
    # coordinator's) persists the stamped messages with the parked call's
    # result.
    executor2 = _make_executor(session, _RoundsLLM(), _Manager())
    resume_msgs = [Message.model_validate(m) for m in stamped]
    resume_msgs.append(Message(role="tool", parts=[ToolResultPart(id="tc2", output="done later")]))
    await executor2.inject_resume_messages(resume_msgs)

    # The resumed turn. A fresh source over the same queue delivers nothing.
    io3 = _FakeWorkspaceIO()
    writer3 = WorkspaceMessageWriter(workspace_io=io3, session_id="s1")
    llm3 = _RoundsLLM()
    executor3 = _make_executor(session, llm3, _Manager())
    source3 = MidTurnSteers(
        storage_provider=world.sp, workspace_id="ws-1", session_id="s1",
        turn_person=ALICE, event_log=writer3,
    )
    executor3.bind_steer_source(source3)
    executor3.bind_event_log(writer3)
    await _drain(executor3.invoke([]))
    await writer3.flush()

    # The message is in the history once, the resumed turn saw it once, and
    # its take wrote no STEER record of its own.
    history = await executor3._read_messages_jsonl()
    assert _user_texts(history).count("change course") == 1
    assert _user_texts(llm3.calls[0]).count("change course") == 1
    assert _io_steer_records(io3) == [], "the resumed turn does not redeliver"
    assert (await pending.get(queued.id)) is None
    await session.aclose()
    await backend.aclose()


# ---------------------------------------------------------------------------
# 7. A graph binding gets no source (Review Focus 5)
# ---------------------------------------------------------------------------


class _RecordingExecutor:
    """A dispatch-level fake that records the steer source bound to it, and
    every settle; yields a scripted turn, or parks."""

    def __init__(self, *, park: Exception | None = None) -> None:
        self.bound: list[Any] = []
        self.settles = 0
        self._park = park

    def bind_steer_source(self, source: Any) -> None:
        self.bound.append(source)

    async def settle_steers(self) -> None:
        self.settles += 1

    async def invoke(self, messages: list[Any], **kwargs: Any):
        yield TextDelta(text="thinking", index=0)
        if self._park is not None:
            raise self._park
        yield Done(stop_reason="stop", raw_reason="stop")


def _lease(session_id: str = "s1") -> Lease:
    now = _now()
    return Lease(
        kind=ClaimKind.SESSION,
        entity_id=session_id,
        claimed_by="worker-1",
        claimed_at=now,
        expires_at=now,
        attempt_count=1,
        last_error=None,
    )


async def _run_dispatch(sp: Any, io: Any, executor: Any, *, session_id: str = "s1") -> Any:
    async def _build(session: WorkspaceSession) -> Any:
        return executor

    deps = SessionDispatchDeps(
        storage_provider=sp,
        workspace_io=io,
        event_bus=None,
        build_executor=_build,
    )
    return await run_one_session_turn(_lease(session_id), deps)


async def test_graph_binding_gets_no_source() -> None:
    world = make_world()
    sp = world.sp
    io = _FakeWorkspaceIO()

    # An agent binding gets the source ...
    await seed_session(world, sid="s1", binding=AgentSessionBinding(agent_id="ag1"),
                       turn_status="running")
    agent_executor = _RecordingExecutor()
    await _run_dispatch(sp, io, agent_executor, session_id="s1")
    assert len(agent_executor.bound) == 1
    assert isinstance(agent_executor.bound[0], MidTurnSteers)

    # ... a graph binding gets none. Its turns take no input.
    await seed_session(world, sid="s2", binding=GraphSessionBinding(graph_id="g1"),
                       turn_status="running")
    graph_executor = _RecordingExecutor()
    await _run_dispatch(sp, io, graph_executor, session_id="s2")
    assert graph_executor.bound == []


class _TakingExecutor(_RecordingExecutor):
    """A dispatch fake that takes what its bound steer source delivers during
    the turn, and settles it the way the real executor does after persist."""

    def __init__(self) -> None:
        super().__init__()
        self.delivered: list[Any] = []

    async def invoke(self, messages: list[Any], **kwargs: Any):
        if self.bound:
            self.delivered = await self.bound[0].take()
        yield TextDelta(text="thinking", index=0)
        yield Done(stop_reason="stop", raw_reason="stop")

    async def settle_steers(self) -> None:
        self.settles += 1
        for source in self.bound:
            await source.settle()


async def test_dispatch_names_the_effective_turn_identity() -> None:
    """A session created with its opening instruction (auto_start) carries no
    ``turn_person`` yet; its first turn runs as the creator, the run
    principal's own rule (``session_run_principal``). A queued row from that
    person reaches the running turn and settles with it; another person's row
    keeps its place (spec 5.2's identity rule, the journey's own case)."""
    world = make_world()
    sp = world.sp
    io = _FakeWorkspaceIO()
    row = await seed_session(world, sid="s1", binding=AgentSessionBinding(agent_id="ag1"),
                             turn_status="running", turn_person=None, initiated_by=ALICE)
    await store_pending_steer(
        storage_provider=sp, session=row, text="mine", workspace_registry=None, by=ALICE,
    )
    await store_pending_steer(
        storage_provider=sp, session=row, text="theirs", workspace_registry=None, by=BOB,
    )
    executor = _TakingExecutor()
    await _run_dispatch(sp, io, executor)

    assert [_text(m) for m in executor.delivered] == ["mine"]
    assert [r["payload"]["text"] for r in _io_steer_records(io)] == ["mine"]
    # The real executor settles after its persist commit; the fake does it here.
    await executor.settle_steers()
    pending = sp.get_storage(PendingSessionMessage)
    page = await pending.find(None, OffsetPage(offset=0, length=10))
    assert [text_of_pending(r) for r in page.items] == ["theirs"], \
        "the delivered row settled; the other person's keeps its place"


# ---------------------------------------------------------------------------
# 8. End to end: a message queued mid-turn through the real steer route
# ---------------------------------------------------------------------------


@_NEEDS_GIT
async def test_end_to_end_turn_in_process(tmp_path: Path) -> None:
    from primer.session.steer_delivery import DELIVERED_QUEUED, deliver_steer

    world = make_world()
    row = await seed_session(world, sid="s1", turn_status="running")
    pending = world.sp.get_storage(PendingSessionMessage)

    # Round 1's tool sends a message to this session through the real steer
    # route: the delivery finds the turn open and queues the row, as every
    # busy-session steer does. The queued row is read back while the turn
    # still runs, before the turn settles it.
    outcomes: list[str] = []
    captured: list[PendingSessionMessage] = []

    async def _steer_mid_turn(call: ToolCallPart) -> None:
        delivery = await deliver_steer(
            session_id="s1",
            text="change course now",
            parallelism="queue",
            human_intent=False,
            storage_provider=world.sp,
            scheduler=world.scheduler,
            claim_engine=world.engine,
            workspace_registry=world.registry,
            event_bus=world.bus,
        )
        outcomes.append(delivery.outcome)
        page = await pending.find(None, OffsetPage(offset=0, length=10))
        captured.extend(page.items)

    io = _FakeWorkspaceIO()
    writer = WorkspaceMessageWriter(workspace_io=io, session_id="s1")
    llm = _RoundsLLM(tool_rounds=1)
    backend, session = await _build_workspace(tmp_path)
    executor = _make_executor(session, llm, _Manager(on_call=_steer_mid_turn))
    source = MidTurnSteers(
        storage_provider=world.sp, workspace_id="ws-1", session_id="s1",
        turn_person=ALICE, event_log=writer,
    )
    executor.bind_steer_source(source)
    executor.bind_event_log(writer)
    await _drain(executor.invoke([Message(role="user", parts=[TextPart(text="start")])]))
    await writer.flush()

    # The route queued it behind the open turn ...
    assert outcomes == [DELIVERED_QUEUED]
    assert len(captured) == 1
    assert text_of_pending(captured[0]) == "change course now"

    # ... the turn delivered it and persisted it, so the row settled.
    assert (await pending.find(None, OffsetPage(offset=0, length=10))).items == []

    # Round 2's prompt carries it after the tool result.
    round2 = llm.calls[1]
    assert _user_texts(round2).count("change course now") == 1
    roles = [m.role for m in round2]
    assert roles[-3:] == ["assistant", "tool", "user"], "the prompt ends tool round, then the steer"

    # Replaying the log yields the prompt the model saw: the persisted
    # history holds the message between the round it followed and the next.
    history = await executor._read_messages_jsonl()
    assert _user_texts(history).count("change course now") == 1
    idx = next(i for i, m in enumerate(history) if m.role == "user" and _text(m) == "change course now")
    assert history[idx - 1].role == "tool"
    assert history[idx + 1].role == "assistant"

    # The STEER record sits in the turn's log with the row's id and text.
    records = _io_steer_records(io)
    assert len(records) == 1
    assert records[0]["payload"]["pending_id"] == captured[0].id
    assert records[0]["payload"]["text"] == "change course now"
    await session.aclose()
    await backend.aclose()


# ---------------------------------------------------------------------------
# 9. The dispatch wiring: the park exit settles the source
# ---------------------------------------------------------------------------


async def test_park_exit_settles_the_source() -> None:
    """The park boundary is a persistence of the turn's messages (the parked
    state carries them), so the delivered rows leave the queue there, after
    the park commits, exactly as they do after a ``_persist_turn`` commit."""
    world = make_world()
    sp = world.sp
    io = _FakeWorkspaceIO()
    await seed_session(world, sid="s1", binding=AgentSessionBinding(agent_id="ag1"),
                       turn_status="running")
    yielded = Yielded(tool_name="wait_tool", event_key="timer:tc1")
    executor = _RecordingExecutor(park=YieldToWorker(yielded, tool_call_id="tc1"))
    outcome = await _run_dispatch(sp, io, executor)
    assert outcome.park is not None
    assert len(executor.bound) == 1
    assert executor.settles == 1


# ---------------------------------------------------------------------------
# 10. A message after the turn's last round waits for the next turn (T3 review pin)
# ---------------------------------------------------------------------------


class _LateArrivalLLM:
    """One answering round whose stream runs ``enqueue`` while it is in
    flight: after the loop already took this round's boundary, so the row
    lands past the turn's last delivery point."""

    def __init__(self, enqueue) -> None:
        self._enqueue = enqueue
        self.calls: list[list[Message]] = []

    def stream(self, *, model, messages, tools=None, **kwargs):
        self.calls.append(list(messages))

        async def _gen() -> AsyncIterator[StreamEvent]:
            yield TextDelta(text="done", index=0)
            await self._enqueue()
            yield Usage(input_tokens=10, output_tokens=5, cumulative=False)
            yield Done(stop_reason="stop", raw_reason="stop")

        return _gen()


@_NEEDS_GIT
async def test_a_message_after_the_last_round_waits_for_the_next_turn(tmp_path: Path) -> None:
    """The loop takes the queue at the top of every round, so a row that
    arrives after the last round's boundary is NOT delivered in that turn.
    It waits in the queue and the next turn delivers it (the drain wakes the
    session with the row, whose boundary then takes it)."""
    world = make_world()
    row = await seed_session(world, sid="s1", turn_status="running")
    pending = world.sp.get_storage(PendingSessionMessage)

    async def _enqueue() -> None:
        await store_pending_steer(
            storage_provider=world.sp, session=row, text="wait for me",
            workspace_registry=None, by=ALICE,
        )

    backend, session = await _build_workspace(tmp_path)

    # Turn 1: one answering round. The message lands while that round
    # streams, past the boundary the loop took for it.
    io1 = _FakeWorkspaceIO()
    writer1 = WorkspaceMessageWriter(workspace_io=io1, session_id="s1")
    executor1 = _make_executor(session, _LateArrivalLLM(_enqueue), _Manager())
    source1 = MidTurnSteers(
        storage_provider=world.sp, workspace_id="ws-1", session_id="s1",
        turn_person=ALICE, event_log=writer1,
    )
    executor1.bind_steer_source(source1)
    executor1.bind_event_log(writer1)
    await _drain(executor1.invoke([Message(role="user", parts=[TextPart(text="start")])]))
    await writer1.flush()

    # Not delivered in that turn: no STEER record, no user message in the
    # persisted history, and the row still queued.
    assert _io_steer_records(io1) == []
    history = await executor1._read_messages_jsonl()
    assert _user_texts(history).count("wait for me") == 0
    queued = await pending.find(None, OffsetPage(offset=0, length=10))
    assert [text_of_pending(r) for r in queued.items] == ["wait for me"]

    # The next turn delivers it: its first boundary takes the row, the turn
    # persists it and the row settles.
    io2 = _FakeWorkspaceIO()
    writer2 = WorkspaceMessageWriter(workspace_io=io2, session_id="s1")
    llm2 = _RoundsLLM(tool_rounds=0)
    executor2 = _make_executor(session, llm2, _Manager())
    source2 = MidTurnSteers(
        storage_provider=world.sp, workspace_id="ws-1", session_id="s1",
        turn_person=ALICE, event_log=writer2,
    )
    executor2.bind_steer_source(source2)
    executor2.bind_event_log(writer2)
    await _drain(executor2.invoke([]))
    await writer2.flush()

    assert len(_io_steer_records(io2)) == 1
    assert _user_texts(llm2.calls[0]).count("wait for me") == 1
    assert _user_texts(await executor2._read_messages_jsonl()).count("wait for me") == 1
    assert (await pending.find(None, OffsetPage(offset=0, length=10))).items == []
    await session.aclose()
    await backend.aclose()