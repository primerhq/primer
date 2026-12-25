"""Gates of jobs under concurrency: two answers at once, two jobs with one inner call id, and jobs that move while
their session resumes. Each in both orders of events, on the in-memory storage and on Postgres, on a round's park and
on a graph's park that holds a gate of its own beside the round."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio

from primer.claim.adapters.sessions import SessionClaimAdapter
from primer.claim.adapters.tool_calls import ToolCallClaimAdapter
from primer.int.claim import ClaimKind, ParkRequest, ReleaseOutcome
from primer.model.principal import PrincipalRef
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import AgentSessionBinding, GraphSessionBinding, SessionStatus, WorkspaceSession
from primer.model.yield_ import Yielded, gate_scoped, wait_key
from primer.session.pending_gates import enumerate_pending_gates
from primer.session.responder_attribution import classic_gate_responder_decision
from primer.session.task_gates import forward_task_wakes, job_gate_blob, park_again, project_task_gates
from primer.session.yields import durably_mark_session_resumable, leaf_key_for, tool_wait_event_key
from primer.storage.postgres import PostgresStorageProvider
from primer.worker.job_gates import job_scope
from primer.worker.yield_runtime import ParkedState, ToolWaitParkedState
from tests.conftest import _FakeStorageProvider
from tests.pg_gate import postgres_marks, require_postgres_url
from tests.storage.test_system_state import _parse_postgres_url

_WHAT = "the job gate answer tests"
_OWN_SECONDS = 3600  # the graph's own gate: due after the jobs' gates
NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
PERSON = PrincipalRef(type="user", id="u1", display="u1", source="local", user_id="u1")


@dataclass
class _Engine:
    """Records the leases it is asked to wake."""

    woken: list[tuple[ClaimKind, str]] = field(default_factory=list)

    async def mark_resumable(self, kind: ClaimKind, entity_id: str) -> None:
        self.woken.append((kind, entity_id))


@dataclass
class _Round:
    """A session parked on a round of two jobs."""

    sessions: Any
    jobs: Any
    session_id: str
    job_ids: list[str]
    own_gate: bool  # a graph's park: node y asks an approval of its own beside the round of node x

    @property
    def round_key(self) -> str:
        return tool_wait_event_key(self.session_id, scoped_task_id=self.job_ids[0])

    @property
    def classic_key(self) -> str:
        return f"tool_approval:{self.session_id}:y:c1"

    @property
    def park_keys(self) -> list[str]:
        """The keys the park waits on by itself, without any job's gate."""
        return [self.classic_key, self.round_key] if self.own_gate else [self.round_key]

    async def park(self) -> None:
        """Write the session parked: on the round, or on node y's approval with the round beside it."""
        if not self.own_gate:
            state = ToolWaitParkedState(
                outstanding_task_ids=self.job_ids, notifying_task_ids=[], event_key=self.round_key,
                llm_messages=[], turn_no=0, started_at=NOW,
            ).to_jsonable()
            binding: Any = AgentSessionBinding(agent_id="agent-1")
            key, keys, until = self.round_key, None, None
        else:
            due = (NOW + timedelta(seconds=_OWN_SECONDS)).isoformat()
            checkpoint = {
                "pending_toolcalls": [{
                    "node_id": "y", "tool_call_id": "c1", "tool_name": "_approval", "deadline": due,
                    "parked_event_key": self.classic_key, "resume_metadata": {"gate_id": "gy"},
                }],
                "pending_agent_yields": [],
                "pending_tool_waits": [{"node_id": "x", "outstanding_task_ids": self.job_ids, "notifying_results": []}],
            }
            state = ParkedState(
                yielded=Yielded(tool_name="_approval", event_key=self.classic_key, event_keys=[self.classic_key]),
                llm_messages=[], turn_no=0, started_at=NOW, tool_call_id="c1", graph_checkpoint=checkpoint,
            ).to_jsonable()
            binding = GraphSessionBinding(graph_id="g-1")
            key, keys, until = self.classic_key, self.park_keys, NOW + timedelta(seconds=_OWN_SECONDS)
        await self.sessions.create(WorkspaceSession(
            id=self.session_id, workspace_id="ws-answers", binding=binding, status=SessionStatus.RUNNING,
            created_at=NOW, turn_no=0, parked_status="parked", parked_state=state, parked_event_key=key,
            parked_event_keys=keys, parked_until=until, parked_at=NOW,
        ))

    async def listed_jobs(self) -> list[str]:
        """The jobs whose gate the session lists; the park's own gate is listed beside them."""
        entries = enumerate_pending_gates((await self.row()).parked_state)
        assert [entry["event_key"] for entry in entries if "task_id" not in entry] == (
            [self.classic_key] if self.own_gate else []
        )
        return [entry["task_id"] for entry in entries if "task_id" in entry]

    async def row(self) -> WorkspaceSession:
        return await self.sessions.get(self.session_id)

    def gate(self, number: int, *, token: str = "w:1:aaaa") -> dict[str, Any]:
        """The blob job ``number`` stores: both agents call their tool ``c1``, the job's scope keeps the keys apart."""
        task = self.task(number)
        with gate_scoped(job_scope(task, token)):
            key = wait_key("tool_approval", self.session_id, None, "c1")
        parked = ParkedState(
            yielded=Yielded(tool_name="_approval", event_key=key, resume_metadata={"gate_id": f"g{number}"}),
            llm_messages=[], turn_no=0, started_at=NOW, tool_call_id="c1", scoped_tool_call_id=task.scoped_call_id,
        )
        return job_gate_blob(parked, parked_at=NOW, deadline=NOW + timedelta(seconds=600))

    def key(self, number: int) -> str:
        return self.gate(number)["yielded"]["event_key"]

    def task(self, number: int, **overrides: Any) -> ToolCallTask:
        fields = {
            "id": self.job_ids[number], "session_id": self.session_id, "turn_no": 0,
            "tool_name": "system__invoke_agent", "record_seq": 1, "batch_task_ids": self.job_ids, "created_at": NOW,
        }
        return ToolCallTask(**{**fields, **overrides})

    async def gate_job(self, number: int) -> None:
        await self.jobs.create(self.task(number, state=ToolCallTaskState.GATED, gate=self.gate(number)))

    async def answer(self, read: WorkspaceSession, number: int) -> None:
        """A person approves job ``number``'s gate, having read the row as ``read``."""
        payload = {"decision": "approved"}
        decision = classic_gate_responder_decision(
            read, domain="tool_approval", event_key=self.key(number), gate_id=f"g{number}", payload=payload,
            person=PERSON,
        )
        assert await durably_mark_session_resumable(
            read, event_key=self.key(number), payload=payload, session_storage=self.sessions, engine=None,
            responder_decision=decision,
        )

    async def finish(self) -> None:
        """The last job of the round finished: the round's own key wakes the session."""
        assert await durably_mark_session_resumable(
            await self.row(), event_key=self.round_key, payload={}, session_storage=self.sessions, engine=None,
        )

    async def park_again(self, read: WorkspaceSession, handed: frozenset[str]) -> None:
        """The resume that read ``read`` found jobs still open and releases."""
        await SessionClaimAdapter(session_storage=self.sessions, task_storage=self.jobs).on_release(
            None, self.session_id, outcome=park_again(read, handed=handed),
        )


@pytest.fixture(params=[False, True], ids=["round park", "graph park with its own gate"])
def own_gate(request: pytest.FixtureRequest) -> bool:
    return request.param


@pytest_asyncio.fixture(params=["memory", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def parked(request: pytest.FixtureRequest, own_gate: bool) -> AsyncIterator[_Round]:
    provider: Any = _FakeStorageProvider()
    if request.param == "postgres":
        provider = PostgresStorageProvider(_parse_postgres_url(require_postgres_url(_WHAT)))
        await provider.initialize()
    session_id = f"sess-answers-{uuid4().hex[:12]}"
    world = _Round(
        sessions=provider.get_storage(WorkspaceSession), jobs=provider.get_storage(ToolCallTask),
        session_id=session_id, job_ids=[f"{session_id}/x:tool:0:1", f"{session_id}/x:tool:0:2"], own_gate=own_gate,
    )
    await world.park()
    try:
        yield world
    finally:
        if request.param == "postgres":
            for job_id in world.job_ids:
                if await world.jobs.get(job_id) is not None:
                    await world.jobs.delete(job_id)
            await world.sessions.delete(session_id)
            await provider.aclose()


@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["first then second", "second then first"])
async def test_two_answers_from_one_read_are_both_applied_once(parked: _Round, order: tuple[int, int]) -> None:
    for number in (0, 1):
        await parked.gate_job(number)
    await project_task_gates(parked.sessions, parked.jobs, parked.session_id)
    read = await parked.row()

    for number in order:
        await parked.answer(read, number)

    row, engine = await parked.row(), _Engine()
    assert row.parked_status == "resumable"
    replies = row.parked_state["resume_event_payloads"].values()
    assert sorted(reply["event_key"] for reply in replies) == sorted(parked.key(n) for n in (0, 1))
    handed = await forward_task_wakes(row, parked.jobs, engine=engine)
    await forward_task_wakes(row, parked.jobs, engine=engine)  # a second resume of the same row

    for number, job_id in enumerate(parked.job_ids):
        job = await parked.jobs.get(job_id)
        assert (job.state, list(job.wakes)) == (ToolCallTaskState.QUEUED, [leaf_key_for(parked.key(number))])
    assert sorted(engine.woken) == [(ClaimKind.TOOL_CALL, job_id) for job_id in parked.job_ids]
    await parked.park_again(row, handed)
    row = await parked.row()
    assert row.parked_status == "parked" and "resume_event_payloads" not in row.parked_state
    assert await parked.listed_jobs() == []


@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["first job first", "second job first"])
async def test_each_answer_reaches_its_own_job_although_both_calls_have_one_id(
    parked: _Round, order: tuple[int, int],
) -> None:
    for number in (0, 1):
        await parked.gate_job(number)
    await project_task_gates(parked.sessions, parked.jobs, parked.session_id)
    assert parked.key(0) != parked.key(1)

    answered, waiting = order
    for number, other in ((answered, waiting), (waiting, None)):
        await parked.answer(await parked.row(), number)
        row = await parked.row()
        await parked.park_again(row, await forward_task_wakes(row, parked.jobs))

        job = await parked.jobs.get(parked.job_ids[number])
        assert (job.state, list(job.wakes)) == (ToolCallTaskState.QUEUED, [leaf_key_for(parked.key(number))])
        if other is not None:
            assert (await parked.jobs.get(parked.job_ids[other])).state is ToolCallTaskState.GATED
            assert await parked.listed_jobs() == [parked.job_ids[other]]


@pytest.mark.parametrize("job_first", [True, False], ids=["asks before the park", "asks after the park"])
async def test_a_job_that_asks_while_the_session_resumes_is_listed(parked: _Round, job_first: bool) -> None:
    await parked.gate_job(0)
    await parked.jobs.create(parked.task(1, state=ToolCallTaskState.RUNNING, claim_token="w:1:bbbb"))
    await project_task_gates(parked.sessions, parked.jobs, parked.session_id)
    await parked.answer(await parked.row(), 0)
    read = await parked.row()
    handed = await forward_task_wakes(read, parked.jobs)
    adapter = ToolCallClaimAdapter(task_storage=parked.jobs, session_storage=parked.sessions)

    async def ask() -> None:
        gate = parked.gate(1)
        await adapter.on_release(None, parked.job_ids[1], outcome=ReleaseOutcome(
            success=True, drop_lease=False, claim_token="w:1:bbbb",
            park=ParkRequest(
                parked_state=gate, parked_event_key=gate["yielded"]["event_key"],
                parked_until=NOW + timedelta(seconds=600), parked_at=NOW,
            ),
        ))

    if job_first:
        await ask()
        await parked.park_again(read, handed)
    else:
        await parked.park_again(read, handed)
        await ask()

    row = await parked.row()
    assert row.parked_status == "parked"
    assert await parked.listed_jobs() == [parked.job_ids[1]]
    assert row.parked_event_keys == [*parked.park_keys, parked.key(1)]


@pytest.mark.parametrize("before_park", [True, False], ids=["finishes before the park", "finishes after the park"])
async def test_a_job_that_finishes_while_the_session_resumes_wakes_it_again(parked: _Round, before_park: bool) -> None:
    await parked.gate_job(0)
    await parked.jobs.create(parked.task(1, state=ToolCallTaskState.RUNNING))
    await project_task_gates(parked.sessions, parked.jobs, parked.session_id)
    await parked.answer(await parked.row(), 0)
    read = await parked.row()
    handed = await forward_task_wakes(read, parked.jobs)

    if before_park:
        await parked.finish()
        await parked.park_again(read, handed)
    else:
        await parked.park_again(read, handed)
        await parked.finish()

    row = await parked.row()
    assert row.parked_status == "resumable"
    assert parked.round_key in row.parked_state["resume_event_payloads"]


@pytest.mark.parametrize("own_gate", [True], ids=["graph park with its own gate"])
async def test_the_parks_own_reply_stays_for_its_resume_and_a_jobs_goes_to_the_job(parked: _Round) -> None:
    await parked.gate_job(0)
    await project_task_gates(parked.sessions, parked.jobs, parked.session_id)
    row = await parked.row()
    assert row.parked_until == NOW + timedelta(seconds=600)  # the earliest open gate: the job's
    assert row.parked_event_keys == [*parked.park_keys, parked.key(0)]

    assert await durably_mark_session_resumable(
        row, event_key=parked.classic_key, payload={"decision": "approved"}, session_storage=parked.sessions, engine=None,
    )
    await parked.answer(await parked.row(), 0)
    read = await parked.row()
    handed = await forward_task_wakes(read, parked.jobs)
    assert [read.parked_state["resume_event_payloads"][leaf]["event_key"] for leaf in handed] == [parked.key(0)]
    await parked.park_again(read, handed)

    row = await parked.row()
    assert row.parked_status == "resumable"
    assert [r["event_key"] for r in row.parked_state["resume_event_payloads"].values()] == [parked.classic_key]
    assert row.parked_until == NOW + timedelta(seconds=_OWN_SECONDS)


@pytest.mark.parametrize("own_gate", [True], ids=["graph park with its own gate"])
async def test_a_pause_of_a_graph_park_with_jobs_keeps_the_turn(parked: _Round) -> None:
    """A job belongs to its turn by ``turn_no``: a pause that moved it on would leave every job of the round stale."""
    await SessionClaimAdapter(session_storage=parked.sessions, task_storage=parked.jobs).on_release(
        None, parked.session_id, outcome=ReleaseOutcome(success=True, drop_lease=True, preserve_park=True),
    )
    assert (await parked.row()).turn_no == 0
