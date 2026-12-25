"""``watch_files`` and MCP task parks are found where they live, in session storage, on every scheduler (core review finding 1).

The lookups read ``InMemoryScheduler._sessions``, which production never fills, so on the zero-config single-process install no watcher was ever
started, a file written over REST woke nothing and an MCP task-style tool was never polled: each park ended only at its deadline.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from primer.bus.mcp_tasks import _find_parked_mcp_task_keys
from primer.bus.watch_notify import wake_watch_files_on_write
from primer.bus.watcher import _find_active_watch_parks
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.scheduler.in_memory import InMemoryScheduler
from primer.session.task_gates import gate_entries
from tests.conftest import _FakeStorageProvider


def _parked(sid: str, key: str, tool: str, meta: dict, *, status: str = "parked", workspace: str = "ws-1") -> WorkspaceSession:
    now = datetime.now(UTC)
    row = WorkspaceSession(
        id=sid, workspace_id=workspace, binding=AgentSessionBinding(kind="agent", agent_id="ag-x"), status=SessionStatus.RUNNING, created_at=now,
    )
    row.parked_status = status
    row.parked_event_key = key
    row.parked_until = now + timedelta(seconds=600)
    row.parked_at = now
    row.parked_state = {
        "schema_version": 1, "tool_call_id": "tc1",
        "yielded": {"tool_name": tool, "event_key": key, "timeout": 600.0, "resume_metadata": {"workspace_id": workspace, **meta}},
    }
    return row


async def _world():
    sp = _FakeStorageProvider()
    sched = InMemoryScheduler(storage_provider=sp)
    await sched.initialize()
    store = sp.get_storage(WorkspaceSession)
    await store.create(_parked("s-watch", "watch:s-watch:tc1", "watch_files", {"paths": ["a.txt"], "batch_window_ms": 30}))
    await store.create(_parked("s-mcp", "mcp_task:s-mcp:tc1", "mcp_task", {"toolset_id": "ts", "task_id": "t1"}))
    await store.create(_parked("s-other", "evwait:s-other:tc1", "wait_for_event", {}))
    await store.create(_parked("s-done", "watch:s-done:tc1", "watch_files", {"paths": ["b.txt"]}, status="resumable"))
    return sp, sched


def _job(seq: int, node: str, key: str, tool: str, meta: dict, *, child_graph: bool) -> ToolCallTask:
    """A node's gated job: waiting itself, or (``child_graph``) through the graph its call runs."""
    gate = {"tool_call_id": "tc1", "yielded": {"tool_name": tool, "event_key": key, "resume_metadata": meta}}
    if child_graph:
        entry = {"node_id": "c", "tool_call_id": "tc1", "tool_name": tool, "event_key": key, "resume_metadata": meta}
        gate = {"yielded": {"tool_name": "_approval", "event_key": key}, "graph_checkpoint": {"pending_agent_yields": [entry]}}
    return ToolCallTask(
        id=f"s-jobs/{node}:tool:0:1", session_id="s-jobs", turn_no=0, tool_name=tool, record_seq=seq,
        created_at=datetime.now(UTC), state=ToolCallTaskState.GATED, gate=gate,
    )


@pytest.mark.parametrize(
    ("find", "prefix", "tool", "metas", "field"),
    [
        (_find_active_watch_parks, "watch", "watch_files", [{"paths": [p]} for p in ("own", "node", "child")], "paths"),
        (
            _find_parked_mcp_task_keys, "mcp_task", "mcp_task",
            [{"toolset_id": "ts", "task_id": t} for t in ("own", "node", "child")], "task_id",
        ),
    ],
)
async def test_each_open_wait_of_a_park_with_jobs_is_found_under_its_own_key(find, prefix, tool, metas, field):
    """A graph's own wait, one of a node's job and one of a child graph a job runs: each is read, once, with its own metadata."""
    sp, sched = await _world()
    keys = [f"{prefix}:s-jobs:{who}:tc1" for who in ("own", "node", "child")]
    row = _parked("s-jobs", keys[0], tool, metas[0])
    jobs = [
        _job(1, "planner", keys[1], tool, metas[1], child_graph=False),
        _job(2, "writer", keys[2], tool, metas[2], child_graph=True),
    ]
    own = {"node_id": "y", "tool_call_id": "tc1", "tool_name": tool, "event_key": keys[0], "resume_metadata": metas[0]}
    row.parked_tool_batches = True
    row.parked_state = {
        "graph_checkpoint": {"pending_agent_yields": [own]},
        "pending_task_gates": [entry for job in jobs for entry in gate_entries(job)],
    }
    await sp.get_storage(WorkspaceSession).create(row)

    found = {p["event_key"]: p[field] for p in await find(sched) if p["event_key"].startswith(f"{prefix}:s-jobs:")}

    assert found == {key: meta[field] for key, meta in zip(keys, metas)}
    assert sum(p["event_key"] == keys[0] for p in await find(sched)) == 1, "the graph's own wait is read once"


async def test_a_file_write_wakes_only_the_wait_of_the_job_that_watches_it():
    sp, sched = await _world()
    keys = ["watch:s-jobs:node:tc1", "watch:s-jobs:child:tc1"]
    jobs = [
        _job(1, "planner", keys[0], "watch_files", {"paths": ["n.txt"]}, child_graph=False),
        _job(2, "writer", keys[1], "watch_files", {"paths": ["c.txt"]}, child_graph=True),
    ]
    row = _parked("s-jobs", "tool_wait:s-jobs:0:planner", "watch_files", {})
    row.parked_tool_batches = True
    row.parked_state = {"kind": "tool_wait", "pending_task_gates": [e for job in jobs for e in gate_entries(job)]}
    await sp.get_storage(WorkspaceSession).create(row)
    published: list[str] = []

    class _Bus:
        async def publish(self, key, payload=None):
            published.append(key)

    await wake_watch_files_on_write(workspace_id="ws-1", path="c.txt", scheduler=sched, event_bus=_Bus())

    assert published == [keys[1]]


async def test_the_in_memory_scheduler_finds_watch_and_mcp_parks_in_storage():
    _, sched = await _world()
    watch = await _find_active_watch_parks(sched)
    mcp = await _find_parked_mcp_task_keys(sched)
    assert [(p["event_key"], p["workspace_id"], p["paths"]) for p in watch] == [("watch:s-watch:tc1", "ws-1", ["a.txt"])]
    assert [(p["event_key"], p["toolset_id"], p["task_id"]) for p in mcp] == [("mcp_task:s-mcp:tc1", "ts", "t1")]


async def test_a_file_write_wakes_the_parked_watch_on_the_in_memory_scheduler():
    _, sched = await _world()

    class _Bus:
        published: list = []

        async def publish(self, key, payload=None):
            self.published.append((key, payload))

    bus = _Bus()
    bus.published = []
    woken = await wake_watch_files_on_write(workspace_id="ws-1", path="a.txt", scheduler=sched, event_bus=bus)
    assert woken == 1 and [k for k, _ in bus.published] == ["watch:s-watch:tc1"]
    assert await wake_watch_files_on_write(workspace_id="ws-1", path="zzz.txt", scheduler=sched, event_bus=bus) == 0
    assert await wake_watch_files_on_write(workspace_id="ws-2", path="a.txt", scheduler=sched, event_bus=bus) == 0


async def test_more_than_200_parks_are_all_found():
    sp = _FakeStorageProvider()
    sched = InMemoryScheduler(storage_provider=sp)
    await sched.initialize()
    store = sp.get_storage(WorkspaceSession)
    for i in range(230):
        await store.create(_parked(f"s{i:03d}", f"watch:s{i:03d}:tc1", "watch_files", {"paths": ["a.txt"]}))
    assert len(await _find_active_watch_parks(sched)) == 230


async def test_a_scheduler_without_storage_finds_nothing_and_does_not_raise():
    sched = InMemoryScheduler()
    await sched.initialize()
    assert await _find_active_watch_parks(sched) == [] and await _find_parked_mcp_task_keys(sched) == []
