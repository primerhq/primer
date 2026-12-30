"""A turn that waits to retry says when it tries again and why, and tries at once when somebody asks: a resume, a
person's message, or its machine that is back (``primer.session.retry_now``).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from primer.coordinator.wait_signal import retry_now, wait_to_retry
from primer.model.chat import ExtendedEvent, _ModelRetry
from primer.model.except_ import WorkspaceUnreachableError
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session import dispatch
from primer.session.enqueue import SessionWakeDeps, SessionWakeReceipt, wake_session
from primer.workspace.remote.resume import resume_workspace_after_outage
from primer.workspace.session_factory import resume_session
from tests._support.fake_engines import SilentEngine, SilentScheduler
from tests._support.fake_workspaces import OneWorkspaceRegistry
from tests.session.test_dispatch import _seed_session
from tests.session.test_dispatch_interrupt import _StopAwareExecutor
from tests.session.test_enqueue import _FakeSlot, _FakeWorkspace
from tests.session.test_turn_waits_for_its_workspace import REPLY, _Away, _deps, _kinds, _run

#: A turn that waits an hour for its model before it answers.
MODEL_AWAY = [
    ExtendedEvent(extended=_ModelRetry(attempt=1, wait_seconds=3600, code="rate_limit")), lambda: wait_to_retry(3600), *REPLY,
]


class _World:
    """Runs one turn of ``s1``, whose workspace refuses its first ``away`` writes."""

    def __init__(self, storage, bus) -> None:
        self.storage, self.bus, self.io = storage, bus, _Away()

    async def run(self, script, away: int = 0):
        self.io.failures = [WorkspaceUnreachableError("away") for _ in range(away)]

        async def build(_session: WorkspaceSession):
            executor = _StopAwareExecutor(script)
            executor.last_done_reason = "stop"
            return executor

        return await _run("s1", _deps(self.storage, self.io, self.bus, build))

    def kinds(self) -> list[str]:
        return _kinds(self.io, "s1")


@pytest.fixture
async def world(fake_storage_provider, fake_event_bus, monkeypatch) -> _World:
    monkeypatch.setattr("primer.coordinator.outage.outage_wait", lambda failures: 3600.0)
    monkeypatch.setattr(dispatch, "_INTERRUPT_POLL_S", 0.01)
    await _seed_session(fake_storage_provider)
    return _World(fake_storage_provider, fake_event_bus)


async def _resume(storage) -> None:
    await resume_session(
        workspace_id="w1", session_id="s1", sessions=storage.get_storage(WorkspaceSession), scheduler=SilentScheduler(),
        claim_engine=SilentEngine(),
    )


def _wake_deps(storage, workspace=None) -> SessionWakeDeps:
    return SessionWakeDeps(
        storage_provider=storage, scheduler=SilentScheduler(), claim_engine=SilentEngine(),
        workspace_registry=OneWorkspaceRegistry(workspace),
    )


async def _message(storage, *, by_a_person: bool = True) -> None:
    receipt = SessionWakeReceipt()
    await wake_session(
        workspace_id="w1", session_id="s1", instruction="go on", human_intent=by_a_person, receipt=receipt, deps=_wake_deps(storage),
    )
    assert receipt.outcome == "queued"


async def _reconnect(storage) -> None:
    await resume_workspace_after_outage(
        "w1", storage_provider=storage, scheduler=SilentScheduler(), claim_engine=SilentEngine(),
    )


async def _until_it_waits(sessions) -> WorkspaceSession:
    async with asyncio.timeout(10):
        while (row := await sessions.get("s1")).agent_phase != "retrying":
            await asyncio.sleep(0.01)
    return row


MODEL = ((MODEL_AWAY,), "rate_limit")
WORKSPACE = ((REPLY, 1), "workspace_unreachable")


@pytest.mark.parametrize(("script", "reason", "ask"), [
    (*MODEL, _resume), (*MODEL, _message), (*WORKSPACE, _resume), (*WORKSPACE, _message), (*WORKSPACE, _reconnect),
], ids=["model-resume", "model-message", "workspace-resume", "workspace-message", "workspace-reconnect"])
async def test_a_turn_that_waits_tries_again_when_somebody_asks(world, fake_storage_provider, script, reason, ask):
    sessions = fake_storage_provider.get_storage(WorkspaceSession)
    turn = asyncio.create_task(world.run(*script))
    row = await _until_it_waits(sessions)
    assert row.retry_reason == reason
    assert 3000 < (row.retry_at - datetime.now(UTC)).total_seconds() <= 3600
    await ask(fake_storage_provider)
    outcome = await asyncio.wait_for(turn, 10)
    assert outcome.success is True
    row = await sessions.get("s1")
    assert (row.status, row.turn_status, row.last_turn_error) == (SessionStatus.WAITING, "idle", None)
    assert world.kinds() == ["assistant_token", "done"]


@pytest.mark.parametrize("ask", [_reconnect, lambda storage: _message(storage, by_a_person=False)], ids=["reconnect", "trigger"])
async def test_what_does_not_end_the_wait_for_a_model(world, fake_storage_provider, ask):
    sessions = fake_storage_provider.get_storage(WorkspaceSession)
    turn = asyncio.create_task(world.run(*MODEL[0]))
    before = await _until_it_waits(sessions)
    await ask(fake_storage_provider)
    assert (await sessions.get("s1")).retry_at == before.retry_at
    await _resume(fake_storage_provider)
    await asyncio.wait_for(turn, 10)


async def test_a_message_that_goes_straight_into_the_log_ends_the_wait_too(world, fake_storage_provider):
    """One with a file does: it is not queued, and makes the row of the running turn claimable. The turn's next wait is
    shown there as well, and can be ended.
    """
    sessions = fake_storage_provider.get_storage(WorkspaceSession)
    turn = asyncio.create_task(world.run([*MODEL_AWAY[:2], *MODEL_AWAY]))
    first = await _until_it_waits(sessions)
    await wake_session(
        workspace_id="w1", session_id="s1", instruction="go on", human_intent=True,
        deps=_wake_deps(fake_storage_provider, _FakeWorkspace(_FakeSlot())),
    )
    async with asyncio.timeout(10):
        while (row := await sessions.get("s1")).retry_at in (None, first.retry_at):
            await asyncio.sleep(0.01)
    assert (row.turn_status, row.agent_phase) == ("claimable", "retrying")
    await _resume(fake_storage_provider)
    assert (await asyncio.wait_for(turn, 10)).success is True


@pytest.mark.parametrize("outage_waits", [True, False], ids=["outage", "model"])
async def test_a_request_ends_only_the_wait_that_is_shown(world, fake_storage_provider, outage_waits):
    """A graph's node or a delegated agent may wait for its model, which is not shown, while the turn waits for its
    workspace.
    """
    sessions = fake_storage_provider.get_storage(WorkspaceSession)
    row = await sessions.get("s1")
    await sessions.update(row.model_copy(update={"turn_status": "running", "agent_phase": "retrying", "retry_at": None}))
    model, outage = asyncio.Event(), asyncio.Event()
    token = retry_now.set(model)
    poll = asyncio.create_task(dispatch._poll_row_for_interrupt(
        sessions, "s1", asyncio.Event(), SimpleNamespace(waiting=outage_waits, try_now=outage.set),
    ))
    retry_now.reset(token)
    try:
        await asyncio.wait_for((outage if outage_waits else model).wait(), 10)
    finally:
        poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)
    assert (outage.is_set(), model.is_set()) == (outage_waits, not outage_waits)


async def test_the_live_view_is_told_when_the_next_try_is(world, fake_storage_provider, fake_event_bus):
    frames: list[dict] = []
    publish = fake_event_bus.publish

    async def _publish(key, payload=None, **kwargs):
        if key == "session:s1:delta" and payload.get("class") == "phase":
            frames.append(payload)
        return await publish(key, payload, **kwargs)

    fake_event_bus.publish = _publish
    turn = asyncio.create_task(world.run(*MODEL[0]))
    row = await _until_it_waits(fake_storage_provider.get_storage(WorkspaceSession))
    await _resume(fake_storage_provider)
    await asyncio.wait_for(turn, 10)
    told = [f for f in frames if f["phase"] == "retrying"]
    assert [(datetime.fromisoformat(f["retry_at"]), f["retry_reason"]) for f in told] == [(row.retry_at, "rate_limit")]
    assert all(f["retry_at"] is None for f in frames if f["phase"] != "retrying")


async def test_a_turn_that_works_is_left_alone(world, fake_storage_provider):
    sessions = fake_storage_provider.get_storage(WorkspaceSession)
    row = await sessions.get("s1")
    before = await sessions.update(row.model_copy(update={"turn_status": "running", "agent_phase": "thinking"}))
    await _resume(fake_storage_provider)
    assert await sessions.get("s1") == before


async def test_a_request_from_before_the_wait_does_not_end_it():
    asked = asyncio.Event()
    token = retry_now.set(asked)
    try:
        asked.set()
        waiting = asyncio.create_task(wait_to_retry(3600))
        await asyncio.sleep(0.05)
        assert not waiting.done()
        asked.set()
        await asyncio.wait_for(waiting, 10)
    finally:
        retry_now.reset(token)


async def test_each_wait_for_the_model_is_told(world, fake_storage_provider):
    sessions = fake_storage_provider.get_storage(WorkspaceSession)
    first = ExtendedEvent(extended=_ModelRetry(attempt=1, wait_seconds=5, code="server_error"))
    turn = asyncio.create_task(world.run([first, *MODEL_AWAY]))
    async with asyncio.timeout(10):
        while (row := await sessions.get("s1")).retry_reason != "rate_limit":
            await asyncio.sleep(0.01)
    assert (row.retry_at - datetime.now(UTC)).total_seconds() > 3000
    await _resume(fake_storage_provider)
    await asyncio.wait_for(turn, 10)


async def test_a_resume_does_not_show_the_wait_of_one_that_was_cut(world, fake_storage_provider, fake_event_bus):
    sessions = fake_storage_provider.get_storage(WorkspaceSession)
    row = await sessions.get("s1")
    row = await sessions.update(row.model_copy(update={"turn_status": "idle", "agent_phase": "retrying", "retry_at": datetime.now(UTC)}))
    async with dispatch.resume_stop(_deps(fake_storage_provider, world.io, fake_event_bus, None), row):
        row = await sessions.get("s1")
        assert (row.agent_phase, row.retry_at) == ("thinking", None)
