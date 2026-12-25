"""A running tool job stops: on the session's cancel message, or when its row stops carrying its claim.

The pool and rows are the executor tests' own (``test_tool_call_executor``).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import pytest

from primer.bus.in_memory import InMemoryEventBus
from primer.int.claim import ClaimKind
from primer.model.chat import ToolResultPart
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import WorkspaceSession
from primer.model.yield_ import Yielded
from primer.session.dispatch import _watch_bus_for_cancel
from primer.session.end_jobs import end_open_jobs
from primer.session.task_gates import job_gate_blob
from primer.session.yields import leaf_key_for
from primer.worker import job_stop
from primer.worker.engine_handlers import run_engine_tool_call
from primer.worker.yield_runtime import ParkedState
from tests.worker.test_tool_call_executor import (
    CALL_ID,
    SESSION_ID,
    TASK_ID,
    TOOLSET_ID,
    _build_pool,
    _executor_with,
    _now,
)

_INTERRUPTED = "interrupted: stopped by user (the call may have run, and its result was not recorded)"
_KEY = (ClaimKind.TOOL_CALL, TASK_ID)


class _Slow:
    """The session's tool manager: a call runs until it is cancelled or ``release`` is set."""

    def __init__(self, *, interruptible: bool = True) -> None:
        self.interruptible = interruptible
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    def is_interruptible_call(self, call) -> bool:
        return self.interruptible

    async def execute(self, call, **_kwargs):
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return ToolResultPart(id=call.id, output="finished", error=False)


async def _claimed(manager: _Slow, *, row: dict | None = None):
    pool, engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    pool._event_bus = InMemoryEventBus()  # noqa: SLF001
    if row:
        storage = provider.get_storage(ToolCallTask)
        storage._data[TASK_ID] = storage._data[TASK_ID].model_copy(update=row)  # noqa: SLF001

    async def _executor(session, workspace):
        return _executor_with(manager)

    pool._build_agent_executor = _executor  # type: ignore[method-assign]
    [lease] = await engine.claim_due("w-next", max_count=1, kinds=[ClaimKind.TOOL_CALL])
    return pool, engine, provider, scheduler, lease


async def _running(manager: _Slow, **kwargs):
    pool, engine, provider, scheduler, lease = await _claimed(manager, **kwargs)
    run = asyncio.create_task(run_engine_tool_call(pool, lease))
    await asyncio.wait_for(manager.started.wait(), 5)
    return pool, engine, provider, scheduler, run


async def _finish(run, scheduler) -> None:
    try:
        await asyncio.wait_for(run, 5)
    finally:
        await scheduler.aclose()


async def _row(provider) -> ToolCallTask:
    return await provider.get_storage(ToolCallTask).get(TASK_ID)


async def test_the_cancel_message_of_the_session_stops_a_running_call():
    manager = _Slow()
    pool, engine, provider, scheduler, run = await _running(manager)

    await pool._event_bus.publish(f"session:{SESSION_ID}:cancel", {})  # noqa: SLF001
    await _finish(run, scheduler)

    row = await _row(provider)
    assert manager.cancelled
    assert row.state is ToolCallTaskState.FAILED
    assert row.result_state == {"id": CALL_ID, "output": _INTERRUPTED, "error": True}
    assert _KEY not in engine._leases  # noqa: SLF001


async def test_a_call_whose_job_was_ended_is_stopped_and_its_late_answer_refused(monkeypatch, caplog):
    monkeypatch.setattr(job_stop, "ROW_POLL_SECONDS", 0.02)
    manager = _Slow()
    _pool, engine, provider, scheduler, run = await _running(manager)

    assert await end_open_jobs(provider, SESSION_ID, not_started="never", started="ended under it") == 1
    await _finish(run, scheduler)

    row = await _row(provider)
    assert manager.cancelled
    assert (row.state, row.result_state["output"]) == (ToolCallTaskState.FAILED, "ended under it")
    assert _KEY not in engine._leases  # noqa: SLF001
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_a_call_that_may_not_be_cut_is_waited_for_and_keeps_its_own_answer():
    manager = _Slow(interruptible=False)
    pool, _engine, provider, scheduler, run = await _running(manager)

    await pool._event_bus.publish(f"session:{SESSION_ID}:cancel", {})  # noqa: SLF001
    await asyncio.sleep(0.05)
    assert not run.done() and not manager.cancelled
    manager.release.set()
    await _finish(run, scheduler)

    row = await _row(provider)
    assert (row.state, row.result_state["output"]) == (ToolCallTaskState.DONE, "finished")


async def test_no_call_is_started_after_a_stop_of_the_session():
    manager = _Slow()
    pool, engine, provider, scheduler, lease = await _claimed(manager)
    sessions = provider.get_storage(WorkspaceSession)
    await sessions.patch_if(SESSION_ID, {"interrupt_requested": True}, where={"turn_no": [0]})

    await run_engine_tool_call(pool, lease)
    await scheduler.aclose()

    row = await _row(provider)
    assert not manager.started.is_set()
    assert (row.state, row.claim_token) == (ToolCallTaskState.QUEUED, None)
    assert _KEY in engine._leases, "the resume of the round ends the job; until then it only waits"  # noqa: SLF001


class _Unready:
    """A bus whose one subscription never gets ready: ``ready`` raises, or never answers."""

    def __init__(self, *, fails: bool) -> None:
        self.fails = fails
        self.closed = False

    def subscribe(self, **_kwargs):
        return self

    async def ready(self) -> None:
        if self.fails:
            raise RuntimeError("the bus is gone")
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize("fails", [True, False], ids=["ready fails", "cancelled while it waits"])
async def test_the_cancel_watch_closes_a_subscription_that_never_got_ready(fails):
    bus = _Unready(fails=fails)
    watcher = asyncio.create_task(_watch_bus_for_cancel(bus, SESSION_ID, asyncio.Event()))
    await asyncio.sleep(0)  # as far as ready()

    watcher.cancel()
    await asyncio.gather(watcher, return_exceptions=True)

    assert bus.closed


def _approval_gate() -> dict:
    parked = ParkedState(
        yielded=Yielded(
            tool_name="_approval", event_key=f"tool_approval:{SESSION_ID}:x:tool:0:1:c1",
            resume_metadata={"gate_id": "g1", "original_call": {"id": CALL_ID, "name": f"{TOOLSET_ID}__do_thing"}},
        ),
        llm_messages=[], turn_no=0, started_at=_now(), tool_call_id=CALL_ID, scoped_tool_call_id="x:tool:0:1",
    )
    return job_gate_blob(parked, parked_at=_now(), deadline=_now() + timedelta(seconds=600))


async def test_an_approved_call_is_stopped_the_same_way():
    gate = _approval_gate()
    key = gate["yielded"]["event_key"]
    manager = _Slow()
    pool, engine, provider, scheduler, run = await _running(
        manager, row={"gate": gate, "wakes": {leaf_key_for(key): {"payload": {"decision": "approved", "gate_id": "g1"}}}},
    )

    await pool._event_bus.publish(f"session:{SESSION_ID}:cancel", {})  # noqa: SLF001
    await _finish(run, scheduler)

    row = await _row(provider)
    assert manager.cancelled
    assert (row.state, row.gate, row.result_state["output"]) == (ToolCallTaskState.FAILED, None, _INTERRUPTED)
    assert _KEY not in engine._leases  # noqa: SLF001
