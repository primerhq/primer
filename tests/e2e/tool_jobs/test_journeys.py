"""Tool jobs end to end: a round of calls that runs as separate jobs on two worker processes.

Only the model is scripted. The jobs run in real workers, one of which is killed in the middle of its calls.
"""

from __future__ import annotations

import asyncio
import signal
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests._support.mock_llm import Rule, ToolEmit
from tests._support.runs import make_local_workspace, make_scripted_agent, start_agent_session
from tests.distributed.cluster import TestCluster
from tests.e2e.tool_jobs.harness import (
    add_slow_toolset,
    job_rows,
    move_park_back,
    new_cluster,
    new_schema,
    parked_status,
    tool_results,
    wait_for_starts,
    wait_for_text,
)


@pytest.fixture
def request_times(mock_llm) -> Iterator[dict[str, float]]:
    """When the scripted model was first asked, by model name."""
    registry, _ = mock_llm
    times: dict[str, float] = {}
    resolve = registry.resolve

    def timed(request: dict) -> Rule:
        times.setdefault(request.get("model", ""), time.monotonic())
        return resolve(request)

    registry.resolve = timed
    yield times
    del registry.resolve


async def _start(
    api: httpx.AsyncClient, mock_llm, tmp_path: Path, *, suffix: str, calls: list[ToolEmit], tools: list[str], done: str,
) -> tuple[str, str]:
    """A session whose agent asks for ``calls`` in one message and then says ``done``: its id and its model name."""
    registry, base_url = mock_llm
    model = f"scripted:tool-jobs-{suffix}"
    agent = await make_scripted_agent(
        api, registry, base_url, suffix=suffix, scenario=model, tools=tools,
        rules=[Rule(when_tool_result=True, emit_text=done), Rule(emit_tools=calls)],
    )
    workspace_id = await make_local_workspace(api, suffix=suffix, root=tmp_path / "workspaces")
    session_id = await start_agent_session(api, workspace_id=workspace_id, agent_id=agent["agent_id"])
    return session_id, model


def _slow_round(read_id: str, write_id: str, marker: Path, seconds: float) -> list[ToolEmit]:
    args = {"marker": str(marker), "seconds": seconds}
    return [
        ToolEmit(f"{read_id}__slow_read", args, "call_read"),
        ToolEmit(f"{write_id}__slow_write", args, "call_write"),
    ]


async def test_two_agents_in_one_message_run_at_the_same_time(api, mock_llm, request_times, tmp_path: Path) -> None:
    registry, base_url = mock_llm
    s = uuid.uuid4().hex[:8]
    children = {}
    for name, word in (("a", "alpha"), ("b", "bravo")):
        children[name] = await make_scripted_agent(
            api, registry, base_url, suffix=f"child-{name}-{s}", scenario=f"scripted:tool-jobs-child-{name}-{s}",
            # eight words, half a second apart: each answer streams for at least four seconds
            rules=[Rule(emit_text=" ".join([word] * 8), text_chunk_words=1, chunk_delay_s=0.5)],
        )
    calls = [
        ToolEmit("system__invoke_agent", {"agent_id": child["agent_id"], "prompt": "go"}, f"call_{name}")
        for name, child in children.items()
    ]
    session_id, model = await _start(
        api, mock_llm, tmp_path, suffix=f"agents-{s}", calls=calls, tools=["system__invoke_agent"], done=f"both-back-{s}",
    )
    await wait_for_text(api, session_id, f"both-back-{s}")

    first, second = (request_times[child["model"]] for child in children.values())
    assert abs(first - second) < 3.0, "the second agent only started after the first had answered"
    results = tool_results(registry, model)
    assert "alpha" in results["call_a"] and "bravo" in results["call_b"], results

    log = (await api.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})).json()["items"]
    records = [item for item in log if "kind" in item]
    inner = {r["payload"].get("delegate_tool_call_id") for r in records if r["payload"].get("delegated")}
    assert inner >= {"call_a", "call_b"}, "what an agent did inside its job is not in the session's log"
    ends = Counter(r["payload"]["call_id"] for r in records if r["kind"] == "tool_result" and not r["payload"].get("delegated"))
    assert sorted(ends.values()) == [1, 1], ends


async def test_a_write_then_a_command_run_in_that_order_on_two_workers(
    cluster: TestCluster, api, mock_llm, tmp_path: Path,
) -> None:
    registry, _ = mock_llm
    s = uuid.uuid4().hex[:8]
    # A third call in another lane makes the round worth running as jobs.
    side = await add_slow_toolset(api, f"side-{s}")
    calls = [
        ToolEmit("workspace__write", {"path": "order.txt", "content": "WRITTEN-FIRST"}, "call_write"),
        ToolEmit("workspace__exec", {"command": "cat order.txt", "description": "read the file back"}, "call_exec"),
        ToolEmit(f"{side}__slow_write", {"marker": str(tmp_path / "side.txt"), "seconds": 0}, "call_side"),
    ]
    session_id, model = await _start(
        api, mock_llm, tmp_path, suffix=f"order-{s}", calls=calls, tools=[f"{side}__slow_write"], done=f"ordered-{s}",
    )
    await wait_for_text(api, session_id, f"ordered-{s}")

    assert "WRITTEN-FIRST" in tool_results(registry, model)["call_exec"]
    rows = await job_rows(cluster.schema, session_id)
    assert set(rows) == {"workspace__write", "workspace__exec", f"{side}__slow_write"}, "the round did not run as jobs"
    assert rows["workspace__exec"][1] == [rows["workspace__write"][0]]
    assert rows["workspace__write"][1] == [] and rows[f"{side}__slow_write"][1] == []


async def test_a_dead_worker_runs_a_read_again_and_answers_a_write_as_unclear(mock_llm, tmp_path: Path) -> None:
    registry, _ = mock_llm
    s = uuid.uuid4().hex[:8]
    schema = new_schema()
    dying = new_cluster(tmp_path / "home", schema=schema, start_port=8330, worker_count=1)
    replacement = new_cluster(tmp_path / "home", schema=schema, start_port=8340, api_count=0, worker_count=1)
    marker = tmp_path / "starts.txt"
    try:
        await dying.start()
        await dying.authenticate()
        async with dying.client(0) as api:
            api.timeout = httpx.Timeout(30.0)
            read = await add_slow_toolset(api, f"read-{s}")
            write = await add_slow_toolset(api, f"write-{s}")
            session_id, model = await _start(
                api, mock_llm, tmp_path, suffix=f"died-{s}", calls=_slow_round(read, write, marker, 8),
                tools=[f"{read}__slow_read", f"{write}__slow_write"], done=f"recovered-{s}",
            )
            await wait_for_starts(marker, {"read", "write"})
            await dying.kill("worker-0", signal.SIGKILL)
            await replacement.start()
            await wait_for_text(api, session_id, f"recovered-{s}")
    finally:
        await replacement.stop()
        await dying.stop()

    assert Counter(marker.read_text().split()) == {"read": 2, "write": 1}
    results = tool_results(registry, model)
    assert "read finished" in results["call_read"], results
    assert "may or may not have taken effect" in results["call_write"], results


async def test_a_round_still_goes_on_after_more_than_an_hour(
    cluster: TestCluster, api, mock_llm, tmp_path: Path,
) -> None:
    registry, _ = mock_llm
    s = uuid.uuid4().hex[:8]
    read = await add_slow_toolset(api, f"long-read-{s}")
    write = await add_slow_toolset(api, f"long-write-{s}")
    marker = tmp_path / "starts.txt"
    session_id, model = await _start(
        api, mock_llm, tmp_path, suffix=f"long-{s}", calls=_slow_round(read, write, marker, 45),
        tools=[f"{read}__slow_read", f"{write}__slow_write"], done=f"still-there-{s}",
    )
    await wait_for_starts(marker, {"read", "write"})  # the jobs start only once the round has parked

    await move_park_back(cluster.schema, session_id, hours=2)
    await asyncio.sleep(35)  # longer than one pass of the 30 s sweepers
    assert await parked_status(cluster.schema, session_id) == "parked"

    await wait_for_text(api, session_id, f"still-there-{s}")
    results = tool_results(registry, model)
    assert "read finished" in results["call_read"] and "write finished" in results["call_write"], results
