"""Tool jobs end to end: a round of calls that runs as separate jobs on two worker processes.

Only the model is scripted. The jobs run in real workers, one of which is killed in the middle of its calls, and the
requests they wait on are answered through the same routes the console uses.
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
from tests._support.runs import (
    make_graph,
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    start_graph_session,
    wait_for_status,
    wait_terminal,
)
from tests.distributed.cluster import TestCluster
from tests.e2e.tool_jobs.harness import (
    add_slow_toolset,
    approval_of,
    decide,
    gate_tool,
    job_rows,
    job_states,
    move_park_back,
    new_cluster,
    new_schema,
    parked_status,
    session_path,
    tool_results,
    wait_for_job_state,
    wait_for_requests,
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


async def test_an_approval_waits_while_the_call_beside_it_finishes(
    cluster: TestCluster, api, mock_llm, tmp_path: Path,
) -> None:
    registry, _ = mock_llm
    s = uuid.uuid4().hex[:8]
    read = await add_slow_toolset(api, f"open-read-{s}")
    write = await add_slow_toolset(api, f"gated-write-{s}")
    await gate_tool(api, write)
    marker = tmp_path / "starts.txt"
    session_id, model = await _start(
        api, mock_llm, tmp_path, suffix=f"gate-{s}", calls=_slow_round(read, write, marker, 0),
        tools=[f"{read}__slow_read", f"{write}__slow_write"], done=f"approved-{s}",
    )
    requests = await wait_for_requests(api, session_id, 1)
    await wait_for_job_state(cluster.schema, session_id, f"{read}__slow_read", "done")
    assert marker.read_text().split() == ["read"], "the gated call ran before it was approved"

    await decide(api, session_id, approval_of(requests, write), "approved")
    await wait_for_text(api, session_id, f"approved-{s}")
    results = tool_results(registry, model)
    assert "read finished" in results["call_read"] and "write finished" in results["call_write"], results


async def test_three_approvals_answered_in_reverse_order_and_one_refused(api, mock_llm, tmp_path: Path) -> None:
    registry, _ = mock_llm
    s = uuid.uuid4().hex[:8]
    toolsets = [await add_slow_toolset(api, f"three-{n}-{s}") for n in range(3)]
    for toolset in toolsets:
        await gate_tool(api, toolset)
    marker = tmp_path / "starts.txt"
    calls = [
        ToolEmit(f"{toolset}__slow_write", {"marker": str(marker), "seconds": 0}, f"call_{n}")
        for n, toolset in enumerate(toolsets)
    ]
    session_id, model = await _start(
        api, mock_llm, tmp_path, suffix=f"three-{s}", calls=calls,
        tools=[f"{toolset}__slow_write" for toolset in toolsets], done=f"all-three-{s}",
    )
    requests = await wait_for_requests(api, session_id, 3)
    assert not marker.exists(), "a gated call ran before it was approved"
    assert len({r["event_key"] for r in requests}) == len({r["gate_id"] for r in requests}) == 3, requests

    for toolset, decision in zip(reversed(toolsets), ["approved", "rejected", "approved"]):
        await decide(api, session_id, approval_of(requests, toolset), decision)
    await wait_for_text(api, session_id, f"all-three-{s}")
    results = tool_results(registry, model)
    assert "write finished" in results["call_0"] and "write finished" in results["call_2"], results
    assert "rejected" in results["call_1"] and "write finished" not in results["call_1"], results
    assert marker.read_text().split() == ["write", "write"]


async def test_an_approval_inside_an_agent_that_runs_as_a_job(api, mock_llm, tmp_path: Path) -> None:
    registry, base_url = mock_llm
    s = uuid.uuid4().hex[:8]
    inner = await add_slow_toolset(api, f"inner-{s}")
    await gate_tool(api, inner)
    side = await add_slow_toolset(api, f"beside-{s}")
    marker = tmp_path / "inner.txt"
    child = await make_scripted_agent(
        api, registry, base_url, suffix=f"gated-child-{s}", scenario=f"scripted:tool-jobs-gated-child-{s}",
        tools=[f"{inner}__slow_write"],
        rules=[
            Rule(when_tool_result=True, emit_text=f"child-wrote-{s}"),
            Rule(emit_tools=[ToolEmit(f"{inner}__slow_write", {"marker": str(marker), "seconds": 0}, "child_write")]),
        ],
    )
    calls = [
        ToolEmit("system__invoke_agent", {"agent_id": child["agent_id"], "prompt": "go"}, "call_agent"),
        ToolEmit(f"{side}__slow_read", {"marker": str(tmp_path / "side.txt"), "seconds": 0}, "call_side"),
    ]
    session_id, model = await _start(
        api, mock_llm, tmp_path, suffix=f"inside-{s}", calls=calls,
        tools=["system__invoke_agent", f"{side}__slow_read"], done=f"agent-back-{s}",
    )
    requests = await wait_for_requests(api, session_id, 1)
    assert not marker.exists(), "the gated call ran before it was approved"

    await decide(api, session_id, approval_of(requests, inner), "approved")
    await wait_for_text(api, session_id, f"agent-back-{s}")
    assert f"child-wrote-{s}" in tool_results(registry, model)["call_agent"]
    assert marker.read_text().split() == ["write"]


async def test_a_question_is_answered_by_a_message_once_it_is_the_only_request(
    api, mock_llm, tmp_path: Path,
) -> None:
    registry, _ = mock_llm
    s = uuid.uuid4().hex[:8]
    write = await add_slow_toolset(api, f"asked-write-{s}")
    await gate_tool(api, write)
    calls = [
        ToolEmit("system__ask_user", {"prompt": "Which colour?"}, "call_ask"),
        ToolEmit(f"{write}__slow_write", {"marker": str(tmp_path / "starts.txt"), "seconds": 0}, "call_write"),
    ]
    session_id, model = await _start(
        api, mock_llm, tmp_path, suffix=f"ask-{s}", calls=calls,
        tools=["system__ask_user", f"{write}__slow_write"], done=f"both-answered-{s}",
    )
    requests = await wait_for_requests(api, session_id, 2)
    await decide(api, session_id, approval_of(requests, write), "approved")
    [question] = await wait_for_requests(api, session_id, 1)
    assert question["kind"] == "ask_user", question

    path = await session_path(api, session_id)
    r = await api.post(f"{path}/steer", json={"instruction": f"teal-{s}"})
    assert r.status_code == 200, r.text
    await wait_for_text(api, session_id, f"both-answered-{s}")
    results = tool_results(registry, model)
    assert f"teal-{s}" in results["call_ask"], "the message did not answer the question"
    assert "write finished" in results["call_write"], results


async def test_a_gate_that_times_out_leaves_the_other_job_its_result(api, mock_llm, tmp_path: Path) -> None:
    registry, _ = mock_llm
    s = uuid.uuid4().hex[:8]
    gated = await add_slow_toolset(api, f"slow-to-answer-{s}")
    await gate_tool(api, gated, timeout_seconds=5)
    free = await add_slow_toolset(api, f"not-gated-{s}")
    marker = tmp_path / "starts.txt"
    args = {"marker": str(marker), "seconds": 0}
    calls = [
        ToolEmit(f"{gated}__slow_write", args, "call_gated"),
        ToolEmit(f"{free}__slow_write", args, "call_free"),
    ]
    session_id, model = await _start(
        api, mock_llm, tmp_path, suffix=f"timeout-{s}", calls=calls,
        tools=[f"{gated}__slow_write", f"{free}__slow_write"], done=f"timed-{s}",
    )
    await wait_for_text(api, session_id, f"timed-{s}", timeout_s=120)  # the deadline sweeper passes every 30 s
    results = tool_results(registry, model)
    assert "timed-out" in results["call_gated"] and "write finished" in results["call_free"], results
    assert marker.read_text().split() == ["write"], "the gated call ran without an approval"


async def _open_round(
    cluster: TestCluster, api: httpx.AsyncClient, mock_llm, tmp_path: Path, *, suffix: str, done: str,
) -> tuple[str, str, Path]:
    """A round with one job running, one not started behind it and one waiting for an approval."""
    busy = await add_slow_toolset(api, f"busy-{suffix}")
    held = await add_slow_toolset(api, f"held-{suffix}")
    await gate_tool(api, held)
    marker = tmp_path / f"starts-{suffix}.txt"
    long, short = {"marker": str(marker), "seconds": 60}, {"marker": str(marker), "seconds": 0}
    calls = [
        ToolEmit(f"{busy}__slow_read", long, "call_running"),
        ToolEmit(f"{busy}__slow_write", short, "call_next"),  # one lane: it waits for the read
        ToolEmit(f"{held}__slow_write", short, "call_held"),
    ]
    session_id, model = await _start(
        api, mock_llm, tmp_path, suffix=suffix, calls=calls,
        tools=[f"{busy}__slow_read", f"{busy}__slow_write", f"{held}__slow_write"], done=done,
    )
    await wait_for_requests(api, session_id, 1)
    await wait_for_starts(marker, {"read"})
    assert await job_states(cluster.schema, session_id) == {
        f"{busy}__slow_read": "running", f"{busy}__slow_write": "queued", f"{held}__slow_write": "gated",
    }
    return session_id, model, marker


async def test_a_stop_ends_every_job_of_a_round_and_the_session_goes_on(
    cluster: TestCluster, api, mock_llm, tmp_path: Path,
) -> None:
    registry, _ = mock_llm
    s = uuid.uuid4().hex[:8]
    session_id, model, marker = await _open_round(
        cluster, api, mock_llm, tmp_path, suffix=f"stop-{s}", done=f"went-on-{s}",
    )
    path = await session_path(api, session_id)

    r = await api.post(f"{path}/interrupt")
    assert r.status_code == 200, r.text
    assert (await wait_for_status(api, session_id, "waiting", timeout_s=60))["status"] == "waiting"
    assert await wait_for_requests(api, session_id, 0) == []
    assert set((await job_states(cluster.schema, session_id)).values()) == {"failed"}

    r = await api.post(f"{path}/steer", json={"instruction": "go on"})
    assert r.status_code == 200, r.text
    await wait_for_text(api, session_id, f"went-on-{s}")
    results = tool_results(registry, model)
    assert "interrupted: stopped by user" in results["call_running"], results
    assert "not run: stopped by user" in results["call_next"], results
    assert "not run: stopped by user" in results["call_held"], results
    log = (await api.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})).json()["items"]
    ends = Counter(item["payload"]["call_id"] for item in log if item.get("kind") == "tool_result")
    assert sorted(ends.values()) == [1, 1, 1], ends
    assert marker.read_text().split() == ["read"], "a call ran after the Stop"


async def test_no_job_runs_after_a_cancel_or_a_delete(cluster: TestCluster, api, mock_llm, tmp_path: Path) -> None:
    s = uuid.uuid4().hex[:8]
    cancelled, _, cancelled_marker = await _open_round(
        cluster, api, mock_llm, tmp_path, suffix=f"cancel-{s}", done=f"never-{s}",
    )
    deleted, _, deleted_marker = await _open_round(
        cluster, api, mock_llm, tmp_path, suffix=f"delete-{s}", done=f"never-{s}",
    )

    r = await api.post(f"{await session_path(api, cancelled)}/cancel")
    assert r.status_code == 200, r.text
    assert (await wait_for_status(api, cancelled, "ended", timeout_s=60))["status"] == "ended"
    path = await session_path(api, deleted)
    r = await api.delete(path, params={"force": "true"})
    assert r.status_code == 204, r.text

    await asyncio.sleep(5)  # several claim polls: a job left claimable would have started by now
    assert set((await job_states(cluster.schema, cancelled)).values()) == {"failed"}
    assert await job_states(cluster.schema, deleted) == {}, "a deleted session keeps no job rows"
    assert cancelled_marker.read_text().split() == ["read"]
    assert deleted_marker.read_text().split() == ["read"]


async def _start_two_nodes(
    api: httpx.AsyncClient, mock_llm, tmp_path: Path, *, suffix: str, rounds: dict[str, list[ToolEmit]],
) -> tuple[str, dict[str, str]]:
    """A graph whose agent nodes run side by side, each asking for its own round and then saying ``<node>-done``."""
    registry, base_url = mock_llm
    models: dict[str, str] = {}
    agents = []
    for node, calls in rounds.items():
        models[node] = f"scripted:tool-jobs-{node}-{suffix}"
        agent = await make_scripted_agent(
            api, registry, base_url, suffix=f"{node}-{suffix}", scenario=models[node], tools=[c.name for c in calls],
            rules=[Rule(when_tool_result=True, emit_text=f"{node}-done-{suffix}"), Rule(emit_tools=calls)],
        )
        agents.append({"kind": "agent", "id": node, "agent_id": agent["agent_id"], "input_template": "go"})
    graph_id = await make_graph(
        api, suffix=suffix,
        nodes=[
            {"kind": "begin", "id": "start"},
            {"kind": "fan_out", "id": "split", "specs": [{"kind": "tee", "target_node_ids": list(rounds)}]},
            *agents,
            {"kind": "fan_in", "id": "join", "aggregate_template": " ".join(f"{{{{ nodes.{n}[0].text }}}}" for n in rounds)},
            {"kind": "end", "id": "done", "output_template": "{{ nodes.join.text }}"},
        ],
        edges=[
            {"kind": "static", "from_node": "start", "to_node": "split"},
            *({"kind": "static", "from_node": node, "to_node": "join"} for node in rounds),
            {"kind": "static", "from_node": "join", "to_node": "done"},
        ],
    )
    workspace_id = await make_local_workspace(api, suffix=suffix, root=tmp_path / "workspaces")
    return await start_graph_session(api, workspace_id=workspace_id, graph_id=graph_id), models


async def test_a_graph_node_goes_to_its_end_while_the_other_waits_for_an_approval(
    cluster: TestCluster, api, mock_llm, tmp_path: Path,
) -> None:
    registry, _ = mock_llm
    s = uuid.uuid4().hex[:8]
    first_read, first_write, second_read, second_write = [
        await add_slow_toolset(api, f"{name}-{s}") for name in ("one-read", "one-write", "two-read", "two-write")
    ]
    await gate_tool(api, first_write)
    markers = {node: tmp_path / f"{node}.txt" for node in ("first", "second")}
    session_id, models = await _start_two_nodes(api, mock_llm, tmp_path, suffix=s, rounds={
        "first": _slow_round(first_read, first_write, markers["first"], 0),
        "second": _slow_round(second_read, second_write, markers["second"], 0),
    })
    [request] = await wait_for_requests(api, session_id, 1)
    await wait_for_text(api, session_id, f"second-done-{s}")
    await wait_for_job_state(cluster.schema, session_id, f"{first_read}__slow_read", "done")
    assert markers["first"].read_text().split() == ["read"], "the gated call ran before it was approved"
    [still_open] = await wait_for_requests(api, session_id, 1)
    assert still_open["gate_id"] == request["gate_id"], still_open

    await decide(api, session_id, still_open, "approved")
    final = await wait_terminal(api, session_id, timeout_s=120)
    assert (final["status"], final["ended_reason"]) == ("ended", "completed"), final
    for node, marker in markers.items():
        results = tool_results(registry, models[node])
        assert "read finished" in results["call_read"] and "write finished" in results["call_write"], results
        assert sorted(marker.read_text().split()) == ["read", "write"]
    log = (await api.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})).json()["items"]
    ends = Counter(item["payload"]["call_id"] for item in log if item.get("kind") == "tool_result")
    assert sorted(ends.values()) == [1, 1, 1, 1], ends


@pytest.mark.parametrize(
    "order", [("first", "second"), ("second", "first")], ids=["the-graph's-gate-first", "the-job's-gate-first"],
)
async def test_a_graph_gate_and_a_job_gate_open_together_are_answered_in_either_order(
    cluster: TestCluster, api, mock_llm, tmp_path: Path, order: tuple[str, str],
) -> None:
    registry, _ = mock_llm
    s = uuid.uuid4().hex[:8]
    alone, read, write = [await add_slow_toolset(api, f"{name}-{s}") for name in ("alone", "beside", "gated")]
    gated = {"first": alone, "second": write}
    for toolset in gated.values():
        await gate_tool(api, toolset)
    markers = {node: tmp_path / f"{node}.txt" for node in gated}
    session_id, models = await _start_two_nodes(api, mock_llm, tmp_path, suffix=s, rounds={
        # One call stays in its node's turn, so its gate is the graph's own; two run as jobs.
        "first": [ToolEmit(f"{alone}__slow_write", {"marker": str(markers["first"]), "seconds": 0}, "call_write")],
        "second": _slow_round(read, write, markers["second"], 0),
    })
    requests = await wait_for_requests(api, session_id, 2)
    assert len({r["gate_id"] for r in requests}) == 2, requests
    await wait_for_job_state(cluster.schema, session_id, f"{read}__slow_read", "done")
    assert set(await job_states(cluster.schema, session_id)) == {f"{read}__slow_read", f"{write}__slow_write"}
    assert not markers["first"].exists() and markers["second"].read_text().split() == ["read"]

    earlier, later = order
    await decide(api, session_id, approval_of(requests, gated[earlier]), "approved")
    await wait_for_text(api, session_id, f"{earlier}-done-{s}")
    [still_open] = await wait_for_requests(api, session_id, 1)
    assert still_open["gate_id"] == approval_of(requests, gated[later])["gate_id"], still_open

    await decide(api, session_id, still_open, "approved")
    final = await wait_terminal(api, session_id, timeout_s=120)
    assert (final["status"], final["ended_reason"]) == ("ended", "completed"), final
    for node in gated:
        assert "write finished" in tool_results(registry, models[node])["call_write"]
    assert markers["first"].read_text().split() == ["write"]
    assert sorted(markers["second"].read_text().split()) == ["read", "write"]
