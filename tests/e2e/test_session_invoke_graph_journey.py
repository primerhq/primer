"""A session agent runs a graph with ``workspace_ext__invoke_graph``.

The call runs a child graph under the session and returns ``{output}``; it yields only on a gate, and this graph
has none. The agent finishes its turn only if the call returned a result, so a clean stop (parked, not ended)
with no ``ended_reason="failed"`` plus the on-disk ``<gsid>__invoke_<tcid>`` directory shows the child ran. The
graph's output itself is only in the transcript, which the live socket does not serve for ended sessions.
"""

from __future__ import annotations

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_graph,
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
    wait_turn_advanced,
)


@pytest.mark.asyncio
async def test_session_invoke_graph_runs_child_graph_to_completion(
    client, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    """The session ends normally, with the child graph's run directory under it."""
    registry, base_url = mock_llm

    graph_marker = f"GRAPH-OUTPUT-{unique_suffix}"
    done_marker = f"SESSION-DONE-{unique_suffix}"

    # begin -> agent -> end; the End node passes the marker on.
    graph_agent = await make_scripted_agent(
        client, registry, base_url,
        suffix=f"ig-node-{unique_suffix}",
        scenario=f"scripted:ig-node-{unique_suffix}",
        rules=[Rule(emit_text=graph_marker)],
    )
    nodes = [
        {"kind": "begin", "id": "start"},
        {
            "kind": "agent", "id": "step",
            "agent_id": graph_agent["agent_id"], "input_template": "go",
        },
        {"kind": "end", "id": "done", "output_template": "{{ nodes.step.text }}"},
    ]
    edges = [
        {"kind": "static", "from_node": "start", "to_node": "step"},
        {"kind": "static", "from_node": "step", "to_node": "done"},
    ]
    gid = await make_graph(
        client, suffix=f"ig-{unique_suffix}", nodes=nodes, edges=edges,
    )

    # The when_tool_result rule is first, or it loops.
    session_agent = await make_scripted_agent(
        client, registry, base_url,
        suffix=f"ig-caller-{unique_suffix}",
        scenario=f"scripted:ig-caller-{unique_suffix}",
        tools=["workspace_ext__invoke_graph"],
        rules=[
            Rule(when_tool_result=True, emit_text=done_marker),
            Rule(
                emit_tool="workspace_ext__invoke_graph",
                emit_args={"graph_id": gid, "input": "go"},
            ),
        ],
    )

    cleanup_urls = [
        f"/v1/agents/{session_agent['agent_id']}",
        f"/v1/llm_providers/{session_agent['provider_id']}",
        f"/v1/graphs/{gid}",
        f"/v1/agents/{graph_agent['agent_id']}",
        f"/v1/llm_providers/{graph_agent['provider_id']}",
    ]
    workspace_id: str | None = None
    session_id: str | None = None
    try:
        workspace_id = await make_local_workspace(
            client, suffix=f"ig-{unique_suffix}", root=tmp_path,
        )
        cleanup_urls.insert(0, f"/v1/workspaces/{workspace_id}")
        session_id = await start_agent_session(
            client, workspace_id=workspace_id,
            agent_id=session_agent["agent_id"], instructions="invoke the graph",
        )

        final = await wait_completed(client, session_id, timeout_s=90)
        assert final.get("session_state") in ("parked", "ended"), (
            f"invoke_graph session did not reach terminal; the child graph "
            f"run + tool_result plumb-back must complete the turn: {final!r}"
        )
        # A failed invoke_graph ends with ended_reason=failed; a clean stop rests parked. Reject only the failure.
        assert final.get("ended_reason") != "failed", (
            f"invoke_graph session ended in failure -- the child graph or the "
            f"tool plumb-back errored: {final!r}"
        )
        # turn_no is bumped just after the status write, so re-poll until it settles.
        settled = await wait_turn_advanced(client, session_id, min_turn_no=0)
        assert settled.get("turn_no", 0) > 0, (
            f"invoke_graph session ran zero turns: {settled!r}"
        )
        # A tool error returns a result without running a child, so the run directory is the proof a child ran.
        invoke_subtrees = [
            p for p in tmp_path.rglob("*__invoke_*") if p.is_dir()
        ]
        assert invoke_subtrees, (
            f"no '__invoke_' child-graph state subtree found under {tmp_path}; "
            f"invoke_graph did not run a namespaced child graph"
        )
    finally:
        if session_id is not None and workspace_id is not None:
            await client.post(
                f"/v1/workspaces/{workspace_id}/sessions/{session_id}/cancel",
            )
        for url in cleanup_urls:
            try:
                await client.delete(url)
            except Exception:  # noqa: BLE001
                pass
