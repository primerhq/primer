"""A Stop, a pause and a resume of a session parked on a round of jobs, on the in-memory storage and on Postgres."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic_core import to_jsonable_python

from primer.claim.adapters.sessions import SessionClaimAdapter
from primer.claim.tool_wait_reconcile import verify_and_mark_batch_resumable
from primer.int.claim import ClaimKind, ParkRequest, ReleaseOutcome
from primer.model.tool_call_task import ToolCallTaskState
from primer.model.workspace_session import SessionStatus
from primer.session.task_gates import park_again
from primer.storage import raw_generation
from primer.workspace.session_factory import SessionInterruptDeps, interrupt_session, resume_session
from tests.claim.test_job_gate_answers import NOW, _Engine, _Round, parked  # noqa: F401  (the fixture is used by name)


@pytest.fixture
def own_gate() -> bool:
    """The shared ``parked`` fixture's park is a round here: a Stop of a graph park with its own gate is refused."""
    return False


class _Leases:
    """Records the session claims it is asked to arm."""

    def __init__(self) -> None:
        self.woken: list[tuple[ClaimKind, str]] = []

    async def mark_resumable(self, kind: ClaimKind, entity_id: str) -> None:
        self.woken.append((kind, entity_id))

    async def upsert(self, kind: ClaimKind, entity_id: str) -> None:
        self.woken.append((kind, entity_id))

    async def has_lease(self, kind: ClaimKind, entity_id: str) -> bool:
        return False

    async def enqueue(self, session_id: str) -> None:
        return None


async def _set(world: _Round, **fields) -> None:
    row = await world.row()
    where = {name: [raw_generation(row, name)] for name in fields}
    assert await world.sessions.patch_if(world.session_id, to_jsonable_python(fields), where=where) is not None


@pytest.mark.parametrize("first", [True, False], ids=["first park", "parked again"])
@pytest.mark.parametrize("stopped", [True, False], ids=["stopped", "not stopped"])
async def test_a_round_that_holds_a_stop_is_parked_resumable(parked: _Round, first: bool, stopped: bool) -> None:  # noqa: F811
    read = await parked.row()
    if first:
        outcome = ReleaseOutcome(success=True, park=ParkRequest(
            parked_state=read.parked_state, parked_event_key=read.parked_event_key, parked_until=None, parked_at=NOW,
        ))
    else:
        outcome = park_again(read, handed=frozenset())
    if stopped:
        await _set(parked, interrupt_requested=True)

    await SessionClaimAdapter(session_storage=parked.sessions, task_storage=parked.jobs).on_release(
        None, parked.session_id, outcome=outcome,
    )

    row = await parked.row()
    assert row.parked_status == ("resumable" if stopped else "parked")
    assert row.interrupt_requested is stopped


async def test_a_pause_keeps_the_turn_number_of_a_round(parked: _Round) -> None:  # noqa: F811
    await SessionClaimAdapter(session_storage=parked.sessions).on_release(
        None, parked.session_id, outcome=ReleaseOutcome(success=True, drop_lease=True, preserve_park=True),
    )
    assert (await parked.row()).turn_no == 0


@pytest.mark.parametrize("own_gate", [False, True], ids=["round park", "graph park with its own gate"])
@pytest.mark.parametrize("paused", [False, True], ids=["released", "paused"])
async def test_the_release_that_takes_a_park_with_jobs_takes_its_phase(parked: _Round, paused: bool) -> None:  # noqa: F811
    await _set(parked, agent_phase="executing")  # as a job leaves it, after a Stop cleared it

    await SessionClaimAdapter(session_storage=parked.sessions).on_release(
        None, parked.session_id, outcome=ReleaseOutcome(success=True, drop_lease=True, preserve_park=paused),
    )

    row = await parked.row()
    assert (row.parked_state is None, row.agent_phase) == ((False, "executing") if paused else (True, None))


@pytest.mark.parametrize("status", [SessionStatus.RUNNING, SessionStatus.PAUSED], ids=["running", "paused"])
async def test_a_stop_of_a_round_is_recorded_and_wakes_it(parked: _Round, status: SessionStatus) -> None:  # noqa: F811
    await _set(parked, status=status)
    engine = _Leases()

    answered = await interrupt_session(
        workspace_id="ws-answers", session_id=parked.session_id,
        deps=SessionInterruptDeps(
            storage_provider=SimpleNamespace(get_storage=lambda _model: parked.sessions), claim_engine=engine,
        ),
    )

    assert answered.interrupt_requested is True
    row = await parked.row()
    assert (row.interrupt_requested, row.parked_status, row.status) == (True, "resumable", status)
    assert engine.woken == [(ClaimKind.SESSION, parked.session_id)]


@pytest.mark.parametrize("own_gate", [False, True], ids=["round park", "graph park with its own gate"])
async def test_a_resume_wakes_a_round_the_pause_kept_parked(parked: _Round, own_gate: bool) -> None:  # noqa: F811
    for number in (0, 1):
        await parked.jobs.create(parked.task(number, state=ToolCallTaskState.DONE))
    await _set(parked, status=SessionStatus.PAUSED, parked_tool_batches=True)
    engine = _Leases()
    refused = await verify_and_mark_batch_resumable(
        session_id=parked.session_id, session_storage=parked.sessions, task_storage=parked.jobs,
        engine=_Engine(), source="hook",
    )
    assert refused == "lifecycle"  # the last job ended while paused: nothing woke the round then

    await resume_session(
        workspace_id="ws-answers", session_id=parked.session_id, sessions=parked.sessions, scheduler=engine,
        claim_engine=engine,
    )

    row = await parked.row()
    assert (row.status, row.parked_status) == (SessionStatus.RUNNING, "resumable")
    assert row.parked_state["resume_event_key"] == parked.round_key


@pytest.mark.parametrize(
    ("fields", "state", "expected"),
    [
        ({"interrupt_requested": True}, ToolCallTaskState.QUEUED, "advanced"),
        ({"pause_requested": True}, ToolCallTaskState.DONE, "advanced"),
        # The Stop came while a worker held the claim, and that worker paused the session and dropped the lease.
        (
            {"interrupt_requested": True, "status": SessionStatus.PAUSED, "parked_status": "resumable",
             "resumable_at": NOW},
            ToolCallTaskState.QUEUED,
            "lease_rearmed",
        ),
    ],
    ids=["a stop, jobs still open", "a pause, jobs done", "a stop of a paused round left without a claim"],
)
async def test_the_repair_wakes_a_stopped_round_and_one_whose_pause_is_pending(
    parked: _Round, fields: dict, state: ToolCallTaskState, expected: str,  # noqa: F811
) -> None:
    for number in (0, 1):
        await parked.jobs.create(parked.task(number, state=state))
    await _set(parked, parked_tool_batches=True, **fields)
    engine = _Leases()

    detail = await verify_and_mark_batch_resumable(
        session_id=parked.session_id, session_storage=parked.sessions, task_storage=parked.jobs,
        engine=engine, source="periodic",
    )

    assert (detail, engine.woken) == (expected, [(ClaimKind.SESSION, parked.session_id)])
    assert (await parked.row()).parked_status == "resumable"
