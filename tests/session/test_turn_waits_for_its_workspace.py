"""A turn that loses its workspace waits where it is and goes on: nothing is done twice, nothing is added."""

from __future__ import annotations

import asyncio
import json

import pytest

import primer.coordinator.outage as outage_module
from primer.model.chat import Done, TextDelta
from primer.model.except_ import StorageUnreachableError, WorkspaceUnreachableError
from primer.model.workspace_session import SessionMessageKind, SessionStatus, WorkspaceSession
from primer.model.yield_ import Yielded, YieldToWorker
from primer.session import dispatch as dispatch_module
from primer.session import persistence
from primer.session.dispatch import SessionDispatchDeps, run_one_session_turn
from tests.session.test_dispatch import FakeWorkspaceIO, _make_lease, seeded_session  # noqa: F401  (fixtures are used by name)
from tests.session.test_dispatch import _seed_session
from tests.session.test_dispatch_interrupt import _request_stop, _StopAwareExecutor


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(outage_module, "outage_wait", lambda failures: 0.0)


class _Away(FakeWorkspaceIO):
    """A workspace that raises its queued failures on every append: the answer is not written, until ``lands_anyway``
    says it landed despite the loss."""

    def __init__(self) -> None:
        super().__init__()
        self.failures: list[Exception] = []
        self.lands_anyway = False
        self.tries = 0

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        self.tries += 1
        if self.failures:
            if self.lands_anyway:
                await super().append_message_line(session_id, line)
            raise self.failures.pop(0)
        await super().append_message_line(session_id, line)

    async def log_holds(self, session_id: str, lines) -> bool:
        return lines in self._data[session_id, "messages.jsonl"]


def _deps(storage, io, bus, build) -> SessionDispatchDeps:
    return SessionDispatchDeps(storage_provider=storage, workspace_io=io, event_bus=bus, build_executor=build)


async def _run(session_id, deps):
    async with asyncio.timeout(20):
        return await run_one_session_turn(_make_lease(session_id), deps)


def _kinds(io, session_id) -> list[str]:
    return [json.loads(line)["kind"] for line in io.read_lines(session_id)]


REPLY = [TextDelta(text="hello", index=0), Done(stop_reason="stop", raw_reason="stop")]


async def _row(storage, session_id) -> WorkspaceSession:
    return await storage.get_storage(WorkspaceSession).get(session_id)


@pytest.mark.parametrize("lands", [False, True], ids=["not-written", "written-without-an-answer"])
async def test_the_turn_goes_on_when_the_workspace_is_back(
    seeded_session, fake_event_bus, fake_storage_provider, lands,
) -> None:
    sid = seeded_session.id
    io = _Away()
    io.failures = [WorkspaceUnreachableError("away"), WorkspaceUnreachableError("away")]
    io.lands_anyway = lands

    builds = 0

    async def build(_session: WorkspaceSession):
        nonlocal builds
        builds += 1
        return _StopAwareExecutor(REPLY)

    outcome = await _run(sid, _deps(fake_storage_provider, io, fake_event_bus, build))
    assert outcome.success and builds == 1

    # The same turn on a session the workspace never refused leaves the SAME log.
    other = _Away()
    other_sid = (await _seed_session(fake_storage_provider, "s2")).id

    async def build_other(_session: WorkspaceSession):
        return _StopAwareExecutor(REPLY)

    plain = await _run(
        other_sid, _deps(fake_storage_provider, other, fake_event_bus, build_other),
    )
    assert plain.success
    assert _kinds(io, sid) == _kinds(other, other_sid)


async def test_the_session_shows_that_it_is_waiting_and_then_that_it_goes_on(
    seeded_session, fake_event_bus, fake_storage_provider, monkeypatch,
) -> None:
    phases: list[str] = []
    real = dispatch_module._write_agent_phase

    async def record_phase(session_storage, session_id, turn_no, phase, *args, **kwargs):
        phases.append(phase)
        return await real(session_storage, session_id, turn_no, phase, *args, **kwargs)

    monkeypatch.setattr(dispatch_module, "_write_agent_phase", record_phase)
    sid = seeded_session.id
    io = _Away()
    io.failures = [WorkspaceUnreachableError("away")]

    builds = 0

    async def build(_session: WorkspaceSession):
        nonlocal builds
        builds += 1
        return _StopAwareExecutor(REPLY)

    outcome = await _run(sid, _deps(fake_storage_provider, io, fake_event_bus, build))
    assert outcome.success and builds == 1
    assert "retrying" in phases and phases[-1] != "retrying"


async def test_a_stop_ends_the_wait(
    seeded_session, fake_event_bus, fake_storage_provider,
) -> None:
    sid = seeded_session.id
    io = _Away()
    io.failures = [WorkspaceUnreachableError("away") for _ in range(10000)]

    async def build(_session: WorkspaceSession):
        return _StopAwareExecutor(REPLY)

    async def wait_then_stop() -> None:
        while io.tries < 2:
            await asyncio.sleep(0.01)
        await _request_stop(fake_storage_provider, fake_event_bus, sid)

    async with asyncio.timeout(20):
        task = asyncio.create_task(_run(sid, _deps(fake_storage_provider, io, fake_event_bus, build)))
        try:
            await wait_then_stop()
            outcome = await task
        except BaseException:
            task.cancel()
            raise
    assert outcome.success and outcome.drop_lease
    row = await _row(fake_storage_provider, sid)
    assert row.status == SessionStatus.WAITING
    assert row.ended_reason is None
    assert row.interrupt_requested is False


async def test_a_pause_lets_the_turn_save_what_it_did_first(
    seeded_session, fake_event_bus, fake_storage_provider, monkeypatch,
) -> None:
    monkeypatch.setattr(dispatch_module, "_INTERRUPT_POLL_S", 0.01)
    monkeypatch.setattr(outage_module, "outage_wait", lambda failures: 0.05)
    sid = seeded_session.id
    io = _Away()
    io.failures = [WorkspaceUnreachableError("away") for _ in range(10000)]

    async def build(_session: WorkspaceSession):
        executor = _StopAwareExecutor(REPLY)
        executor.last_done_reason = "stop"
        return executor

    sessions = fake_storage_provider.get_storage(WorkspaceSession)
    async with asyncio.timeout(20):
        task = asyncio.create_task(_run(sid, _deps(fake_storage_provider, io, fake_event_bus, build)))
        while (await sessions.get(sid)).agent_phase != "retrying":
            await asyncio.sleep(0.01)
        await sessions.patch_if(sid, {"pause_requested": True}, where={"turn_status": ["running"]})
        tries = io.tries
        while io.tries < tries + 5:         # the row was read many times by then
            await asyncio.sleep(0.01)
        assert not task.done()
        io.failures = []
        outcome = await task
    assert outcome.success
    assert (await _row(fake_storage_provider, sid)).status == SessionStatus.PAUSED
    assert SessionMessageKind.DONE in _kinds(io, sid)


async def test_a_turn_waits_for_its_workspace_before_it_begins(
    seeded_session, fake_event_bus, fake_storage_provider,
) -> None:
    sid = seeded_session.id
    io = _Away()
    builds = 0

    async def build(_session: WorkspaceSession):
        nonlocal builds
        builds += 1
        if builds <= 2:
            raise WorkspaceUnreachableError("away")
        return _StopAwareExecutor(REPLY)

    outcome = await _run(sid, _deps(fake_storage_provider, io, fake_event_bus, build))
    assert outcome.success and builds == 3
    assert SessionMessageKind.DONE in _kinds(io, sid)


async def test_a_stop_before_the_turn_begins_lands(
    seeded_session, fake_event_bus, fake_storage_provider,
) -> None:
    sid = seeded_session.id
    builds = 0

    async def build(_session: WorkspaceSession):
        nonlocal builds
        builds += 1
        raise WorkspaceUnreachableError("away")

    async def wait_then_stop() -> None:
        while builds < 2:
            await asyncio.sleep(0.01)
        await _request_stop(fake_storage_provider, fake_event_bus, sid)

    async with asyncio.timeout(20):
        task = asyncio.create_task(_run(sid, _deps(fake_storage_provider, _Away(), fake_event_bus, build)))
        try:
            await wait_then_stop()
            outcome = await task
        except BaseException:
            task.cancel()
            raise
    assert outcome.success
    row = await _row(fake_storage_provider, sid)
    assert row.status == SessionStatus.WAITING
    assert row.interrupt_requested is False
    assert row.turn_status == "idle"


async def test_a_statement_the_database_cut_off_leaves_the_session_as_it_was(
    seeded_session, fake_event_bus, fake_storage_provider,
) -> None:
    sid = seeded_session.id
    io = _Away()

    async def lost() -> None:
        raise StorageUnreachableError("cut off")

    async def build(_session: WorkspaceSession):
        return _StopAwareExecutor([TextDelta(text="hello", index=0), lost])

    with pytest.raises(StorageUnreachableError):
        await _run(sid, _deps(fake_storage_provider, io, fake_event_bus, build))
    row = await _row(fake_storage_provider, sid)
    assert row.status == SessionStatus.RUNNING
    assert row.ended_reason is None
    assert row.last_turn_error is None
    assert SessionMessageKind.ERROR not in _kinds(io, sid)


@pytest.mark.parametrize("answers", [True, False], ids=["refused", "unanswered"])
async def test_a_stop_ends_a_wait_to_park(
    seeded_session, fake_event_bus, fake_storage_provider, monkeypatch, answers,
) -> None:
    """The turn has not parked yet, so the Stop ends it as any other: no park is left behind."""
    monkeypatch.setattr(persistence, "_WRITE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(dispatch_module, "_BEST_EFFORT_IO_TIMEOUT_S", 0.2)
    sid = seeded_session.id
    io = _Away()
    tried = asyncio.Event()

    async def append(_session_id: str, _line: bytes) -> None:
        tried.set()
        if answers:
            raise WorkspaceUnreachableError("away")
        await asyncio.Event().wait()

    async def park() -> None:
        io.append_message_line = append
        raise YieldToWorker(
            Yielded(tool_name="ask_user", event_key=f"ask_user:{sid}:tc1", resume_metadata={"prompt": "which?"}), tool_call_id="tc1",
        )

    async def build(_session: WorkspaceSession):
        return _StopAwareExecutor([park])

    async with asyncio.timeout(20):
        turn = asyncio.create_task(_run(sid, _deps(fake_storage_provider, io, fake_event_bus, build)))
        await tried.wait()
        await _request_stop(fake_storage_provider, fake_event_bus, sid)
        outcome = await turn
    assert outcome.success and outcome.park is None
    row = await _row(fake_storage_provider, sid)
    assert (row.status, row.interrupt_requested, row.parked_status) == (SessionStatus.WAITING, False, None)


async def test_a_stop_ends_the_wait_for_a_write_that_gets_no_answer(
    seeded_session, fake_event_bus, fake_storage_provider, monkeypatch,
) -> None:
    monkeypatch.setattr(persistence, "_WRITE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(dispatch_module, "_BEST_EFFORT_IO_TIMEOUT_S", 0.2)
    sid = seeded_session.id
    io = _Away()
    tried = asyncio.Event()

    async def append(_session_id: str, _line: bytes) -> None:
        tried.set()
        await asyncio.Event().wait()

    io.append_message_line = append

    async def build(_session: WorkspaceSession):
        return _StopAwareExecutor(REPLY)

    async with asyncio.timeout(20):
        turn = asyncio.create_task(_run(sid, _deps(fake_storage_provider, io, fake_event_bus, build)))
        await tried.wait()
        await _request_stop(fake_storage_provider, fake_event_bus, sid)
        outcome = await turn
    assert outcome.success
    row = await _row(fake_storage_provider, sid)
    assert (row.status, row.ended_reason, row.interrupt_requested) == (SessionStatus.WAITING, None, False)
