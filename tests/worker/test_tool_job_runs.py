"""How a claimed tool job runs: what a crash or a shutdown means, when the call is marked as made, and as whom.

The pool, rows and fakes are the executor tests' own (``test_tool_call_executor``); production behaviour applies here, so
human task gates are off.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from primer.int.claim import ClaimKind
from primer.model.except_ import ProviderError
from primer.model.principal import PrincipalRef
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import GraphSessionBinding
from primer.worker.engine_handlers import run_engine_tool_call
from primer.worker.executor_builders import build_job_executor
from tests.worker.test_tool_call_executor import (
    CALL_ID,
    SESSION_ID,
    TASK_ID,
    TOOLSET_ID,
    FakeToolset,
    _build_pool,
    _executor_with,
    _now,
    _until,
)

_UNCLEAR = "The worker stopped while this call was running. It may or may not have taken effect. Check before you repeat it."
_KEY = (ClaimKind.TOOL_CALL, TASK_ID)


class _Manager:
    """Stands where the session's tool manager does: ``act`` is what the call does."""

    def __init__(self, act) -> None:
        self.act = act
        self.calls = 0

    async def execute(self, call, *, principal=None):
        self.calls += 1
        return await self.act(call)


async def _claim(engine):
    [lease] = await engine.claim_due("w-next", max_count=1, kinds=[ClaimKind.TOOL_CALL])
    return lease


def _update_row(task_storage, **changes) -> None:
    task_storage._data[TASK_ID] = task_storage._data[TASK_ID].model_copy(update=changes)  # noqa: SLF001


async def _run_once(*, row: dict | None = None, manager: _Manager | None = None, on_build=None):
    """One claim of the job through the handler. Returns ``(row afterwards, toolset, engine)``."""
    pool, engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    task_storage = provider.get_storage(ToolCallTask)
    if row:
        _update_row(task_storage, **row)
    if manager is not None:
        async def _executor(session, workspace):
            if on_build is not None:
                on_build(session, task_storage)
            return _executor_with(manager)

        pool._build_agent_executor = _executor  # type: ignore[method-assign]
    try:
        await run_engine_tool_call(pool, await _claim(engine))
    finally:
        await scheduler.aclose()
    return task_storage._data[TASK_ID], toolset, engine  # noqa: SLF001


def _died_in_the_call(*, repeatable: bool) -> dict:
    return {"state": ToolCallTaskState.RUNNING, "claim_token": "dead", "started_at": _now(), "repeatable": repeatable}


async def test_a_changing_call_whose_worker_stopped_inside_it_is_answered_as_unclear_and_not_made():
    task, toolset, engine = await _run_once(row=_died_in_the_call(repeatable=False))

    assert toolset.calls == []
    assert task.state is ToolCallTaskState.FAILED
    assert task.result_state == {"id": CALL_ID, "output": _UNCLEAR, "error": True}
    assert _KEY not in engine._leases


async def test_a_read_only_call_whose_worker_stopped_inside_it_runs_again():
    task, toolset, _engine = await _run_once(row=_died_in_the_call(repeatable=True))

    assert toolset.calls == ["do_thing"]
    assert task.state is ToolCallTaskState.DONE


async def test_the_call_is_marked_as_made_directly_before_it_not_when_claimed():
    seen: dict = {}

    def _at_build(session, task_storage):
        seen["at build"] = task_storage._data[TASK_ID].started_at  # noqa: SLF001
        seen["storage"] = task_storage

    async def _act(call):
        seen["at call"] = seen["storage"]._data[TASK_ID].started_at  # noqa: SLF001
        raise ProviderError("stop here")

    await _run_once(manager=_Manager(_act), on_build=_at_build)

    assert seen["at build"] is None
    assert seen["at call"] is not None


async def test_a_call_is_not_made_when_the_claim_moved_before_it():
    async def _act(call):
        raise AssertionError("the call was made under a claim that was no longer held")

    manager = _Manager(_act)

    task, _toolset, engine = await _run_once(
        manager=manager, on_build=lambda _session, task_storage: _update_row(task_storage, claim_token="someone-else"),
    )

    assert manager.calls == 0
    assert (task.state, task.claim_token, task.started_at) == (ToolCallTaskState.RUNNING, "someone-else", None)
    assert _KEY in engine._leases, "the lease goes back, the row is its holder's"


@pytest.mark.parametrize(
    ("error", "output"),
    [
        (ProviderError("upstream said no"), "upstream said no"),
        (RuntimeError("secret detail"), f"tool {TOOLSET_ID}__do_thing failed with an internal error; see the server logs"),
    ],
)
async def test_a_call_that_raises_is_answered_with_an_error_and_made_once(error, output):
    async def _act(call):
        raise error

    manager = _Manager(_act)

    task, _toolset, engine = await _run_once(manager=manager)

    assert manager.calls == 1
    assert task.state is ToolCallTaskState.DONE
    assert task.result_state is not None
    assert (task.result_state["id"], task.result_state["output"], task.result_state["error"]) == (CALL_ID, output, True)
    assert _KEY not in engine._leases


async def test_the_job_runs_as_the_person_it_was_made_for():
    maker = PrincipalRef(type="user", id="maker", display="Maker", source="local")
    later = PrincipalRef(type="user", id="later", display="Later", source="local")
    pool, engine, provider, _toolset, sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    _update_row(provider.get_storage(ToolCallTask), run_as=maker)
    session_storage = provider.get_storage(type(sessions[SESSION_ID]))
    session_storage._data[SESSION_ID] = sessions[SESSION_ID].model_copy(update={"turn_person": later})  # noqa: SLF001
    ran_as: list = []

    async def _executor(session, workspace):
        ran_as.append(session.turn_person)

        async def _act(call):
            raise ProviderError("stop here")

        return _executor_with(_Manager(_act))

    pool._build_agent_executor = _executor  # type: ignore[method-assign]
    try:
        await run_engine_tool_call(pool, await _claim(engine))
    finally:
        await scheduler.aclose()

    assert ran_as == [maker]


class _StuckToolset(FakeToolset):
    """``do_thing`` is made and never returns, so a shutdown lands in the middle of it."""

    async def call(self, *, tool_name, arguments, principal=None, ctx=None):
        self.calls.append(tool_name)
        await asyncio.Event().wait()


async def test_a_shutdown_during_a_changing_call_does_not_make_it_twice():
    pool, engine, provider, _toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    stuck = _StuckToolset()
    pool._provider_registry.add_toolset(TOOLSET_ID, stuck)
    task_storage = provider.get_storage(ToolCallTask)
    try:
        await pool.start()
        await _until(lambda: stuck.calls == ["do_thing"], "the call was never made")

        await pool.drain_and_stop(timeout=0.2)

        row = task_storage._data[TASK_ID]  # noqa: SLF001
        assert row.state is ToolCallTaskState.RUNNING and row.started_at is not None
        engine._leases[_KEY].expires_at = _now() - timedelta(seconds=1)
        await run_engine_tool_call(pool, await _claim(engine))
    finally:
        await scheduler.aclose()

    assert stuck.calls == ["do_thing"]
    assert task_storage._data[TASK_ID].result_state["output"] == _UNCLEAR  # noqa: SLF001


async def test_a_graph_nodes_job_takes_the_manager_of_the_node_its_id_names():
    """A fan-out copy's job asks for that copy: the node is in the job's id, so nothing else says which it is."""
    asked: list[str] = []

    async def tool_manager_for_node(node_id):
        asked.append(node_id)
        return "its manager"

    async def build_graph_executor(session, workspace):
        return SimpleNamespace(_executor=SimpleNamespace(tool_manager_for_node=tool_manager_for_node))

    pool = SimpleNamespace(_build_graph_executor=build_graph_executor)
    session = SimpleNamespace(id="s-1", binding=GraphSessionBinding(graph_id="g-1"))
    task = SimpleNamespace(id="s-1/writer[1]:tool:0:1")

    base, node_id = await build_job_executor(pool, session, None, task)

    assert (base._tool_manager, node_id, asked) == ("its manager", "writer[1]", ["writer[1]"])
