"""The list of job gates on a session row: rebuilt from the job rows, never edited in place (tool jobs)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from primer.int.claim import ClaimKind, Lease, ParkRequest, ReleaseOutcome
from primer.model.principal import PrincipalRef
from primer.model.scheduler import WorkerConfig
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.model.yield_ import Yielded
from primer.session.pending_gates import enumerate_pending_gates, pending_key_deadlines
from primer.claim.adapters.sessions import SessionClaimAdapter
from primer.claim.adapters.tool_calls import ToolCallClaimAdapter
from primer.claim.tool_wait_reconcile import reconcile_terminal_tool_wait_parks
from primer.session.responder_attribution import classic_gate_responder_decision
from primer.session.task_gates import forward_task_wakes, job_gate_blob, project_task_gates, unused_reply_key
from primer.session.yields import durably_mark_session_resumable, leaf_key_for, tool_wait_event_key
from primer.worker.pool import WorkerPool
from primer.worker.tool_wait_resume_coordinator import resume_engine_tool_wait
from primer.worker.yield_runtime import ParkedState, ToolWaitParkedState
from tests.conftest import _FakeStorageProvider, _InMemoryStorage

SESSION_ID = "sess-gates"
IDS = [f"{SESSION_ID}/x:tool:0:1", f"{SESSION_ID}/x:tool:0:2"]
ROUND_KEY = tool_wait_event_key(SESSION_ID, scoped_task_id=IDS[0])
NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


def _session(**overrides) -> WorkspaceSession:
    state = ToolWaitParkedState(
        outstanding_task_ids=IDS, notifying_task_ids=[], event_key=ROUND_KEY,
        llm_messages=[], turn_no=0, started_at=NOW,
    ).to_jsonable()
    fields = {
        "id": SESSION_ID, "workspace_id": "ws-1", "binding": AgentSessionBinding(agent_id="agent-1"),
        "status": SessionStatus.RUNNING, "created_at": NOW, "turn_no": 0, "parked_status": "parked",
        "parked_state": state, "parked_event_key": ROUND_KEY, "parked_at": NOW,
    }
    return WorkspaceSession(**{**fields, **overrides})


def _gate(task_id: str, *, tool: str = "_approval", due_in: int = 600) -> dict:
    """The blob a job row stores for one gate, keyed as a job's gate is (by its own scope)."""
    call = task_id.split("/", 1)[1]
    parked = ParkedState(
        yielded=Yielded(
            tool_name=tool, event_key=f"tool_approval:{SESSION_ID}:{call}:c1",
            resume_metadata={"gate_id": call.replace(":", "")},
        ),
        llm_messages=[], turn_no=0, started_at=NOW, tool_call_id="c1", scoped_tool_call_id=call,
    )
    return job_gate_blob(parked, parked_at=NOW, deadline=NOW + timedelta(seconds=due_in))


def _task(task_id: str, **overrides) -> ToolCallTask:
    fields = {
        "id": task_id, "session_id": SESSION_ID, "turn_no": 0, "tool_name": "system__invoke_agent",
        "record_seq": 1, "batch_task_ids": IDS, "created_at": NOW, "state": ToolCallTaskState.GATED,
    }
    return ToolCallTask(**{**fields, **overrides})


async def _stores(session: WorkspaceSession, *tasks: ToolCallTask):
    sessions, jobs = _InMemoryStorage(WorkspaceSession), _InMemoryStorage(ToolCallTask)
    await sessions.create(session)
    for task in tasks:
        await jobs.create(task)
    return sessions, jobs


@pytest.mark.parametrize(
    ("turn_status", "state", "phase"),
    [
        ("idle", ToolCallTaskState.RUNNING, "executing"),
        ("idle", ToolCallTaskState.GATED, "waiting"),
        ("running", ToolCallTaskState.RUNNING, None),
    ],
    ids=["jobs run", "one waits for an answer", "a turn holds the session"],
)
async def test_the_phase_says_whether_the_jobs_run_or_wait(turn_status, state, phase):
    gate = _gate(IDS[0]) if state is ToolCallTaskState.GATED else None
    sessions, jobs = await _stores(_session(turn_status=turn_status), _task(IDS[0], state=state, gate=gate))

    await project_task_gates(sessions, jobs, SESSION_ID)

    assert (await sessions.get(SESSION_ID)).agent_phase == phase


async def test_the_gated_jobs_of_the_turn_are_listed_on_the_session_row():
    sessions, jobs = await _stores(
        _session(),
        _task(IDS[0], gate=_gate(IDS[0], due_in=900)),
        _task(IDS[1], gate=_gate(IDS[1], tool="ask_user", due_in=300)),
    )

    await project_task_gates(sessions, jobs, SESSION_ID)

    row = await sessions.get(SESSION_ID)
    entries = enumerate_pending_gates(row.parked_state)
    assert [(e["kind"], e["task_id"], e["tool_call_id"]) for e in entries] == [
        ("_approval", IDS[0], "c1"), ("ask_user", IDS[1], "c1"),
    ]
    keys = [e["event_key"] for e in entries]
    assert row.parked_event_keys == [ROUND_KEY, *keys]
    assert row.parked_event_key == ROUND_KEY, "the round's own wake key stays the primary one"
    assert row.parked_until == NOW + timedelta(seconds=300), "the earliest gate deadline"
    assert pending_key_deadlines(row) == {
        keys[0]: NOW + timedelta(seconds=900), keys[1]: NOW + timedelta(seconds=300),
    }, "each gate is due at its own deadline, and the round's own key never is"


async def test_a_gate_of_a_graph_nodes_job_is_listed_under_that_node():
    task_id = f"{SESSION_ID}/writer[2]:tool:0:1"
    sessions, jobs = await _stores(_session(), _task(task_id, gate=_gate(task_id)))

    await project_task_gates(sessions, jobs, SESSION_ID)

    assert [e["node_id"] for e in enumerate_pending_gates((await sessions.get(SESSION_ID)).parked_state)] == ["writer[2]"]


async def test_a_job_that_is_no_longer_gated_leaves_the_list():
    sessions, jobs = await _stores(_session(), _task(IDS[0], gate=_gate(IDS[0])))
    await project_task_gates(sessions, jobs, SESSION_ID)

    gate = _gate(IDS[0])
    await jobs.patch_if(
        IDS[0], {"state": "queued"}, set_paths={("wakes", leaf_key_for(_key(gate))): _reply(_key(gate))},
        where={"state": ["gated"]},
    )
    await project_task_gates(sessions, jobs, SESSION_ID)

    row = await sessions.get(SESSION_ID)
    assert enumerate_pending_gates(row.parked_state) == []
    assert row.parked_event_keys == [ROUND_KEY], "still a list: a wake that lands while the row is resumable is taken"
    assert row.parked_until is None
    assert pending_key_deadlines(row) == {}


@pytest.mark.parametrize(
    "overrides",
    [
        {"parked_status": None, "parked_state": None, "parked_event_key": None, "parked_at": None},
        {"status": SessionStatus.ENDED},
    ],
    ids=["not parked", "ended"],
)
async def test_a_session_that_does_not_wait_on_a_round_is_left_alone(overrides):
    sessions, jobs = await _stores(_session(**overrides), _task(IDS[0], gate=_gate(IDS[0])))
    before = (await sessions.get(SESSION_ID)).model_dump(mode="json")

    await project_task_gates(sessions, jobs, SESSION_ID)

    assert (await sessions.get(SESSION_ID)).model_dump(mode="json") == before


async def test_a_gate_of_an_earlier_turn_is_not_listed():
    sessions, jobs = await _stores(_session(turn_no=1), _task(IDS[0], gate=_gate(IDS[0])))

    await project_task_gates(sessions, jobs, SESSION_ID)

    assert enumerate_pending_gates((await sessions.get(SESSION_ID)).parked_state) == []


async def test_the_periodic_check_repairs_a_list_that_is_out_of_date():
    provider = _FakeStorageProvider()
    sessions, jobs = provider.get_storage(WorkspaceSession), provider.get_storage(ToolCallTask)
    await sessions.create(_session(parked_tool_batches=True))
    await jobs.create(_task(IDS[0], gate=_gate(IDS[0])))
    await jobs.create(_task(IDS[1], state=ToolCallTaskState.QUEUED))

    await reconcile_terminal_tool_wait_parks(provider, _Engine(), source="periodic")
    row = await sessions.get(SESSION_ID)
    assert [e["task_id"] for e in enumerate_pending_gates(row.parked_state)] == [IDS[0]]

    await reconcile_terminal_tool_wait_parks(provider, _Engine(), source="periodic")
    assert await sessions.get(SESSION_ID) == row, "a list that is right is not written again"


async def test_a_write_that_lost_to_a_new_park_is_repeated_from_it():
    """A re-park writes a blob with no revision and its own round key; a projection that read the old park must not land on it."""
    sessions, jobs = await _stores(_session(), _task(IDS[0], gate=_gate(IDS[0])))
    await project_task_gates(sessions, jobs, SESSION_ID)
    new_key = tool_wait_event_key(SESSION_ID, scoped_task_id=IDS[1])
    real = sessions.patch_if
    raced = []

    async def _patch_if(*args, **kwargs):
        if not raced:
            raced.append(True)
            state = dict(_session().parked_state)
            await real(
                SESSION_ID, {"parked_state": {**state, "event_key": new_key}, "parked_event_key": new_key,
                             "parked_event_keys": None},
                where={"parked_status": ["parked"]},
            )
        return await real(*args, **kwargs)

    sessions.patch_if = _patch_if

    await project_task_gates(sessions, jobs, SESSION_ID)

    row = await sessions.get(SESSION_ID)
    assert row.parked_event_keys[0] == new_key, "the new park's round key, not the one the stale read saw"


async def test_a_write_that_lost_to_another_writer_is_repeated_from_fresh_rows():
    sessions, jobs = await _stores(
        _session(), _task(IDS[0], gate=_gate(IDS[0])), _task(IDS[1], state=ToolCallTaskState.RUNNING),
    )
    real = sessions.patch_if
    raced = []

    async def _patch_if(*args, **kwargs):
        if not raced:
            raced.append(True)
            # Another job's release commits between this projection's read and its write.
            await jobs.patch_if(IDS[1], {"state": "gated", "gate": _gate(IDS[1])}, where={"state": ["running"]})
            await project_task_gates(sessions, jobs, SESSION_ID)
        return await real(*args, **kwargs)

    sessions.patch_if = _patch_if

    await project_task_gates(sessions, jobs, SESSION_ID)

    row = await sessions.get(SESSION_ID)
    assert [e["task_id"] for e in enumerate_pending_gates(row.parked_state)] == IDS


class _Engine:
    """Records the leases it is asked to wake."""

    def __init__(self) -> None:
        self.woken: list[tuple[ClaimKind, str]] = []

    async def mark_resumable(self, kind: ClaimKind, entity_id: str) -> None:
        self.woken.append((kind, entity_id))

    async def lease_exists(self, kind: ClaimKind, entity_ids: list[str]) -> set[str]:
        return set(entity_ids)


def _reply(key: str, decision: str = "approved") -> dict:
    return {"event_key": key, "payload": {"decision": decision}}


def _key(gate: dict) -> str:
    return gate["yielded"]["event_key"]


def _answered(*keys: str) -> WorkspaceSession:
    """A round's park that holds one reply per key, not yet read."""
    session = _session(parked_status="resumable", parked_event_keys=[ROUND_KEY, *keys])
    replies = {leaf_key_for(key): _reply(key) for key in keys}
    return session.model_copy(update={"parked_state": {**session.parked_state, "resume_event_payloads": replies}})


async def test_each_stored_reply_goes_to_the_job_that_asked_and_queues_it():
    gates = [_gate(task_id) for task_id in IDS]
    session = _answered(*[_key(g) for g in gates])
    _, jobs = await _stores(session, *[_task(i, gate=g) for i, g in zip(IDS, gates)])
    engine = _Engine()

    handed = await forward_task_wakes(session, jobs, engine=engine)

    assert handed == {leaf_key_for(_key(g)) for g in gates}
    for task_id, gate in zip(IDS, gates):
        job = await jobs.get(task_id)
        assert job.state is ToolCallTaskState.QUEUED
        assert job.wakes == {leaf_key_for(_key(gate)): _reply(_key(gate))}
    assert engine.woken == [(ClaimKind.TOOL_CALL, task_id) for task_id in IDS]


async def test_a_reply_nobody_asked_for_counts_as_handed_over():
    stray = f"tool_approval:{SESSION_ID}:gone:c9"
    session = _answered(stray)
    _, jobs = await _stores(session, _task(IDS[0], gate=_gate(IDS[0])), _task(IDS[1], state=ToolCallTaskState.RUNNING))

    assert await forward_task_wakes(session, jobs) == {leaf_key_for(stray)}

    job = await jobs.get(IDS[0])
    assert (job.state, job.wakes) == (ToolCallTaskState.GATED, {})


async def test_a_reply_a_job_already_holds_is_not_handed_over_again():
    gate = _gate(IDS[0])
    first = {leaf_key_for(_key(gate)): _reply(_key(gate), "rejected")}
    session = _answered(_key(gate))
    _, jobs = await _stores(
        session, _task(IDS[0], gate=gate, wakes=first), _task(IDS[1], state=ToolCallTaskState.RUNNING),
    )
    engine = _Engine()

    await forward_task_wakes(session, jobs, engine=engine)

    job = await jobs.get(IDS[0])
    assert (job.state, job.wakes, engine.woken) == (ToolCallTaskState.GATED, first, [])


async def test_a_reply_for_a_running_job_is_kept_for_its_next_wait():
    gate = _gate(IDS[0])
    session = _answered(_key(gate))
    _, jobs = await _stores(
        session, _task(IDS[0], gate=gate, state=ToolCallTaskState.RUNNING), _task(IDS[1], state=ToolCallTaskState.RUNNING),
    )
    engine = _Engine()

    await forward_task_wakes(session, jobs, engine=engine)

    job = await jobs.get(IDS[0])
    assert (job.state, list(job.wakes), engine.woken) == (ToolCallTaskState.RUNNING, [leaf_key_for(_key(gate))], [])


async def test_a_hand_over_that_lost_to_the_jobs_release_is_repeated():
    gate = _gate(IDS[0])
    session = _answered(_key(gate))
    _, jobs = await _stores(
        session, _task(IDS[0], gate=gate, state=ToolCallTaskState.RUNNING), _task(IDS[1], state=ToolCallTaskState.RUNNING),
    )
    real = jobs.patch_if
    raced = []

    async def _patch_if(*args, **kwargs):
        if not raced:
            raced.append(True)
            await real(IDS[0], {"state": "gated"}, where={"state": ["running"]})
        return await real(*args, **kwargs)

    jobs.patch_if = _patch_if

    await forward_task_wakes(session, jobs)

    job = await jobs.get(IDS[0])
    assert (job.state, list(job.wakes)) == (ToolCallTaskState.QUEUED, [leaf_key_for(_key(gate))])


def _lease() -> Lease:
    return Lease(
        kind=ClaimKind.SESSION, entity_id=SESSION_ID, claimed_by="w", claimed_at=NOW, expires_at=NOW,
        attempt_count=1, last_error=None,
    )


async def test_a_round_with_open_jobs_parks_again_without_the_replies_it_handed_over():
    gate = _gate(IDS[0])
    session = _answered(_key(gate))
    provider = _FakeStorageProvider()
    sessions, jobs = provider.get_storage(WorkspaceSession), provider.get_storage(ToolCallTask)
    await sessions.create(session)
    await jobs.create(_task(IDS[0], gate=gate))
    await jobs.create(_task(IDS[1], state=ToolCallTaskState.RUNNING))
    pool = WorkerPool(
        config=WorkerConfig(concurrency=1), scheduler=None, storage=provider,  # type: ignore[arg-type]
        workspace_registry=None, provider_registry=None, engine=_Engine(), event_bus=None,  # type: ignore[arg-type]
    )

    outcome = await resume_engine_tool_wait(pool, _lease(), session)

    assert (outcome.success, outcome.drop_lease) == (True, True)
    assert outcome.park.parked_at == session.parked_at
    assert outcome.park.drained_reply_keys == {leaf_key_for(_key(gate))}
    await SessionClaimAdapter(session_storage=sessions, task_storage=jobs).on_release(
        None, SESSION_ID, outcome=outcome,
    )
    row = await sessions.get(SESSION_ID)
    assert (row.parked_status, row.parked_event_keys, row.parked_at) == ("parked", [ROUND_KEY], NOW)
    assert "resume_event_payloads" not in row.parked_state
    assert enumerate_pending_gates(row.parked_state) == []
    assert (await jobs.get(IDS[0])).state is ToolCallTaskState.QUEUED


async def test_a_reply_that_lands_while_the_round_parks_again_is_kept():
    """Its key is not one the new park names: the gates are listed only after the park is written."""
    first, second = _gate(IDS[0]), _gate(IDS[1])
    session = _answered(_key(first), _key(second))
    sessions, jobs = await _stores(session, _task(IDS[0], gate=first), _task(IDS[1], gate=second))
    state = {k: v for k, v in session.parked_state.items() if not k.startswith("resume_")}
    park = ParkRequest(
        parked_state=state, parked_event_key=ROUND_KEY, parked_event_keys=[ROUND_KEY], parked_until=None,
        parked_at=NOW, drained_reply_keys=frozenset({leaf_key_for(_key(first))}),
    )

    await SessionClaimAdapter(session_storage=sessions, task_storage=jobs).on_release(
        None, SESSION_ID, outcome=ReleaseOutcome(success=True, drop_lease=True, park=park),
    )

    row = await sessions.get(SESSION_ID)
    assert row.parked_status == "resumable"
    assert list(row.parked_state["resume_event_payloads"]) == [leaf_key_for(_key(second))]


async def test_a_reply_is_taken_although_a_job_moved_the_park_under_the_read():
    """A running job writes records (``last_seq``) and another one's gate moves ``parked_until``."""
    gate = _gate(IDS[0])
    sessions, jobs = await _stores(_session(), _task(IDS[0], gate=gate))
    await project_task_gates(sessions, jobs, SESSION_ID)
    read = await sessions.get(SESSION_ID)
    await sessions.patch_if(
        SESSION_ID, {"last_seq": 7, "parked_until": (NOW + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")},
        where={"parked_status": ["parked"]},
    )
    decision = classic_gate_responder_decision(
        read, domain="tool_approval", event_key=_key(gate), gate_id="xtool01",
        payload={"decision": "approved"},
        person=PrincipalRef(type="user", id="u1", display="u1", source="local", user_id="u1"),
    )

    assert await durably_mark_session_resumable(
        read, event_key=_key(gate), payload={"decision": "approved"}, session_storage=sessions, engine=None,
        responder_decision=decision,
    )


def _two_gates(task_id: str) -> tuple[dict, dict[str, str]]:
    """The gate of a job that runs a graph with two approvals, ``a`` and ``b``."""
    call = task_id.split("/", 1)[1]
    keys = {name: f"tool_approval:{SESSION_ID}:{call}:{name}" for name in ("a", "b")}
    blob = _gate(task_id)
    blob["yielded"].update(event_key=keys["a"], event_keys=list(keys.values()))
    blob["graph_checkpoint"] = {
        "pending_toolcalls": [
            {
                "tool_name": "_approval", "node_id": name, "tool_call_id": f"c-{name}", "parked_event_key": key,
                "resume_metadata": {"gate_id": name},
            }
            for name, key in keys.items()
        ],
    }
    return blob, keys


async def _listed(sessions) -> list[str]:
    row = await sessions.get(SESSION_ID)
    return [entry["node_id"] for entry in enumerate_pending_gates(row.parked_state)]


@pytest.mark.parametrize(("first", "second"), [("a", "b"), ("b", "a")])
async def test_a_job_with_two_gates_keeps_the_other_open_while_it_goes_on_with_one(first, second):
    """A job that runs a graph can ask twice. The answer to one must not take the other off the list, and a second
    answer that comes while the job runs with the first is kept and used once."""
    blob, keys = _two_gates(IDS[0])
    sessions, jobs = await _stores(
        _session(), _task(IDS[0], gate=blob), _task(IDS[1], state=ToolCallTaskState.DONE),
    )
    await project_task_gates(sessions, jobs, SESSION_ID)
    assert await _listed(sessions) == ["a", "b"]

    await forward_task_wakes(_answered(keys[first]), jobs, engine=_Engine())
    await project_task_gates(sessions, jobs, SESSION_ID)

    assert await _listed(sessions) == [second]
    row = await sessions.get(SESSION_ID)
    assert keys[second] in row.parked_event_keys and keys[first] not in row.parked_event_keys

    await jobs.patch_if(IDS[0], {"state": "running", "claim_token": "t"}, where={"state": ["queued"]})
    await forward_task_wakes(_answered(keys[second]), jobs, engine=_Engine())
    await project_task_gates(sessions, jobs, SESSION_ID)

    job = await jobs.get(IDS[0])
    assert job.state is ToolCallTaskState.RUNNING
    assert set(job.wakes) == {leaf_key_for(key) for key in keys.values()}
    assert await _listed(sessions) == []

    # The job waits again, now on the second request only: the answer it holds queues it at once.
    waits_on = keys[second]
    parked = _gate(IDS[0])
    parked["yielded"].update(event_key=waits_on, event_keys=[waits_on])
    parked["graph_checkpoint"] = {
        "pending_toolcalls": [e for e in blob["graph_checkpoint"]["pending_toolcalls"] if e["node_id"] == second],
    }
    parked["answered_keys"] = [keys[first]]
    await ToolCallClaimAdapter(task_storage=jobs, session_storage=sessions).on_release(
        None, IDS[0],
        outcome=ReleaseOutcome(
            success=True, drop_lease=False, claim_token="t",
            park=ParkRequest(parked_state=parked, parked_event_key=waits_on, parked_until=NOW, parked_at=NOW),
        ),
    )

    job = await jobs.get(IDS[0])
    assert job.state is ToolCallTaskState.QUEUED
    assert unused_reply_key(job.gate, job.wakes) == waits_on
    assert unused_reply_key({**job.gate, "answered_keys": list(keys.values())}, job.wakes) is None
    assert await _listed(sessions) == []
