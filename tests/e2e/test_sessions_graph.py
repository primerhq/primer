"""Graph-bound sessions: how they end, what both views say, and what a later graph edit leaves alone."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest

from tests._support.graph_rows import begin, end, graph, graph_node, stored
from tests._support.session_rows import (
    SessionEnv,
    a_graph,
    a_workspace,
    ended_session,
    graph_binding,
    graph_body,
    new_session,
    read_session,
    session_env,
    session_url,
)


@pytest.fixture(scope="module")
def env(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory, mock_llm) -> Iterator[SessionEnv]:
    with session_env(shared_client, tmp_path_factory.mktemp("graphs"), answers=mock_llm[1]) as made:
        yield made


@pytest.fixture
async def made(client: httpx.AsyncClient, env: SessionEnv) -> AsyncIterator[tuple[str, str]]:
    """``(graph_id, workspace_id)``; the workspace and its sessions go before the graph."""
    async with a_graph(client, env.agent_id) as graph_id, a_workspace(client, env) as workspace_id:
        yield graph_id, workspace_id


async def _graph_session(client: httpx.AsyncClient, made: tuple[str, str], **fields: object) -> tuple[str, str]:
    graph_id, workspace_id = made
    sid = await new_session(client, workspace_id, graph_binding(graph_id), **fields)
    return session_url(workspace_id, sid), sid


async def test_a_graph_whose_node_fails_ends_failed(
    client: httpx.AsyncClient, env: SessionEnv, unique_suffix: str,
) -> None:
    graph_id = f"graph-{uuid.uuid4().hex[:12]}"
    body = graph(graph_id, begin(), graph_node("subnode", f"missing-{unique_suffix}"), end())
    async with stored(client, "/v1/graphs", body), a_workspace(client, env) as ws:
        sid = await new_session(client, ws, graph_binding(graph_id))
        url = session_url(ws, sid)
        assert (await read_session(client, sid))["binding"]["kind"] == "graph"
        resume = await client.post(f"{url}/resume")
        assert resume.status_code == 200, resume.text
        row = await ended_session(client, sid)
        # The middle node runs a sub graph that does not exist, so the node fails: "completed" here would be a silent success.
        assert (row["status"], row["ended_reason"]) == ("ended", "failed"), row


@pytest.mark.requires_llm
async def test_a_completed_graph_reads_the_same_in_both_views(
    client: httpx.AsyncClient, made: tuple[str, str],
) -> None:
    url, sid = await _graph_session(client, made)
    resume = await client.post(f"{url}/resume")
    assert resume.status_code == 200, resume.text
    row = await ended_session(client, sid)
    assert (row["status"], row["ended_reason"]) == ("ended", "completed"), row
    assert row["ended_at"] is not None, row
    assert (row["binding"]["kind"], row["binding"]["graph_id"]) == ("graph", made[0]), row
    nested = await client.get(url)
    assert nested.status_code == 200, nested.text
    assert (nested.json()["status"], nested.json()["info"]["ended_reason"]) == ("ended", "completed"), nested.json()


async def test_a_graph_steered_before_its_first_turn_still_ends(
    client: httpx.AsyncClient, made: tuple[str, str],
) -> None:
    url, sid = await _graph_session(client, made)
    steer = await client.post(f"{url}/steer", json={"instruction": "queued, then discarded"})
    assert steer.status_code == 200, steer.text
    resume = await client.post(f"{url}/resume")
    assert resume.status_code == 200, resume.text
    row = await ended_session(client, sid)
    assert row["status"] == "ended", row
    assert row["ended_reason"] in ("completed", "failed", "cancelled"), row


async def test_a_graph_session_reads_in_both_views_while_it_is_signalled(
    client: httpx.AsyncClient, made: tuple[str, str],
) -> None:
    url, sid = await _graph_session(client, made)
    try:
        for verb, status in ((None, 200), ("pause", 204), ("resume", 200)):
            if verb is not None:
                r = await client.post(f"{url}/{verb}")
                assert r.status_code == status, f"{verb}: {r.text}"
            await read_session(client, sid)
            nested = await client.get(url)
            assert nested.status_code == 200, f"after {verb}: {nested.text}"
    finally:
        await client.post(f"{url}/cancel")


async def test_editing_a_graph_does_not_change_an_ended_session(
    client: httpx.AsyncClient, env: SessionEnv, made: tuple[str, str],
) -> None:
    graph_id = made[0]
    _, sid = await _graph_session(client, made, auto_start=True)
    assert (await ended_session(client, sid, timeout_s=15.0))["status"] == "ended"
    renamed = graph_body(graph_id, env.agent_id)
    renamed["nodes"] = [
        {"kind": "begin", "id": "begin"},
        {"kind": "agent", "id": "n1_renamed", "agent_id": env.agent_id},
        {"kind": "agent", "id": "n2", "agent_id": env.agent_id},
        {"kind": "end", "id": "end"},
    ]
    renamed["edges"] = [
        {"kind": "static", "from_node": a, "to_node": b}
        for a, b in (("begin", "n1_renamed"), ("n1_renamed", "n2"), ("n2", "end"))
    ]
    put = await client.put(f"/v1/graphs/{graph_id}", json=renamed)
    assert put.status_code == 200, put.text
    row = await read_session(client, sid)
    assert (row["status"], row["binding"]["kind"], row["binding"]["graph_id"]) == ("ended", "graph", graph_id), row


async def test_two_graph_sessions_end_and_leave_the_workspace_usable(
    client: httpx.AsyncClient, made: tuple[str, str],
) -> None:
    workspace_url = f"/v1/workspaces/{made[1]}"
    first, second = await asyncio.gather(
        _graph_session(client, made, auto_start=True), _graph_session(client, made, auto_start=True),
    )
    assert first[1] != second[1]
    for _, sid in (first, second):
        assert (await ended_session(client, sid, timeout_s=20.0))["status"] == "ended"
    files = await client.get(f"{workspace_url}/files", params={"path": "."})
    assert files.status_code == 200, files.text
    log = await client.get(f"{workspace_url}/log", params={"limit": 50})
    assert log.status_code == 200, log.text
    put = await client.put(
        f"{workspace_url}/files", params={"path": "post-graph.txt"},
        json={"content": "still works", "encoding": "text"},
    )
    assert put.status_code == 204, put.text
