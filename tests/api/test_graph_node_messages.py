"""REST tests for the node-thread route.

* GET /v1/graphs/{gid}/runs/{rid}/nodes/{nid}/messages

The route serves workspace runs only. It reads the
node's model-facing thread (``messages.jsonl``) and its soft-compaction
edits (``context_edits.json``) from the run workspace's state. A node id
reaches a file path, so anything outside the node-id grammar (plus an
optional fan-out instance suffix) is refused before a path is built
(Review Focus 2).
"""

from __future__ import annotations

import json

import httpx
import pytest
from httpx import ASGITransport
from pydantic import SecretStr

from primer.model.access import Access
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from tests._support.clock import june_instant as _now
from tests._support.fake_workspaces import FilesWorkspace as _FakeWorkspace


def _msg(role: str, text: str) -> dict:
    return {"role": role, "parts": [{"type": "text", "text": text}]}


def _thread_lines() -> list[str]:
    return [
        json.dumps(_msg("user", "write the report")),
        json.dumps(_msg("assistant", "on it")),
        json.dumps(_msg("tool", "the report is written")),
    ]


async def _seed_run(app, fake_storage_provider, *, graph_id: str, session_id: str,
                    workspace_id: str, ws: _FakeWorkspace | None = None) -> None:
    """A workspace-backed run of ``graph_id`` plus its workspace behind the registry."""
    from primer.model.graph import Graph
    from primer.model.workspace_session import (
        GraphSessionBinding,
        SessionStatus,
        WorkspaceSession,
    )

    await fake_storage_provider.get_storage(Graph).create(
        Graph(id=graph_id, description="d"),
    )
    await fake_storage_provider.get_storage(WorkspaceSession).create(
        WorkspaceSession(
            id=session_id,
            workspace_id=workspace_id,
            binding=GraphSessionBinding(graph_id=graph_id),
            status=SessionStatus.RUNNING,
            created_at=_now(),
            turn_status="running",
        ),
    )
    if ws is None:
        ws = _FakeWorkspace()
    registry = app.state.workspace_registry

    async def _get(workspace_id: str):
        return ws if workspace_id == workspace_id else None

    registry.get_workspace = _get  # type: ignore[assignment]


@pytest.fixture
async def node_thread_setup(app, fake_storage_provider):
    """A workspace run whose writer node thread holds three Message lines."""
    sess_id = "sess-node-thread-1"
    ws = _FakeWorkspace()
    ws.write(
        f".state/graphs/{sess_id}/nodes/writer/messages.jsonl",
        "\n".join(_thread_lines()) + "\n",
    )
    await _seed_run(
        app, fake_storage_provider,
        graph_id="g-1", session_id=sess_id, workspace_id="ws-node", ws=ws,
    )
    return sess_id, ws


@pytest.mark.asyncio
async def test_reads_a_node_thread_in_order(client, node_thread_setup):
    sess_id, _ws = node_thread_setup
    r = await client.get(f"/v1/graphs/g-1/runs/{sess_id}/nodes/writer/messages")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 3
    assert body["offset"] == 0
    assert body["limit"] == 200
    assert [i["index"] for i in body["items"]] == [0, 1, 2]
    assert [i["message"] for i in body["items"]] == [json.loads(line) for line in _thread_lines()]
    assert body["context_edits"] == []


@pytest.mark.asyncio
async def test_a_tool_round_trip_reads_back_behind_the_input_message(client, app, fake_storage_provider):
    """Tool call and result lines are Messages too: none of them is skipped, and the node's input stays first."""
    call = {"type": "tool_call", "id": "n-call-1", "name": "audit_probe", "arguments": {"target": "audit"}}
    result = {"type": "tool_result", "id": "n-call-1", "output": "ok", "error": False}
    lines = [
        _msg("user", "the node's input message"),
        {"role": "assistant", "parts": [call]},
        {"role": "tool", "parts": [result]},
        _msg("assistant", "the node's answer"),
    ]
    ws = _FakeWorkspace()
    ws.write(
        ".state/graphs/sess-tools/nodes/writer/messages.jsonl",
        "\n".join(json.dumps(line) for line in lines) + "\n",
    )
    await _seed_run(
        app, fake_storage_provider,
        graph_id="g-tools", session_id="sess-tools", workspace_id="ws-node", ws=ws,
    )

    r = await client.get("/v1/graphs/g-tools/runs/sess-tools/nodes/writer/messages")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 4
    first, second = body["items"][0], body["items"][1]
    assert (first["index"], first["message"]["role"]) == (0, "user")
    assert first["message"]["parts"] == [{"type": "text", "text": "the node's input message"}]
    assert second["index"] == 1
    assert second["message"]["parts"][0]["name"] == "audit_probe"


@pytest.mark.asyncio
async def test_pages_by_offset(client, node_thread_setup):
    sess_id, _ws = node_thread_setup
    r = await client.get(
        f"/v1/graphs/g-1/runs/{sess_id}/nodes/writer/messages",
        params={"offset": 1, "limit": 1},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 3
    assert len(body["items"]) == 1
    assert body["items"][0]["index"] == 1
    assert body["items"][0]["message"] == json.loads(_thread_lines()[1])


@pytest.mark.asyncio
async def test_context_edits_ride_along(client, node_thread_setup):
    sess_id, ws = node_thread_setup
    edits = [
        {
            "op": "replace",
            "anchors": [0, 1],
            "text": "the report was written",
            "summary_anchor": 1,
            "after_messages": None,
        },
    ]
    ws.write(
        f".state/graphs/{sess_id}/nodes/writer/context_edits.json",
        json.dumps(edits),
    )
    r = await client.get(f"/v1/graphs/g-1/runs/{sess_id}/nodes/writer/messages")
    assert r.status_code == 200, r.text
    assert r.json()["context_edits"] == edits

    # A node whose thread has no edits file answers an empty list.
    ws.write(f".state/graphs/{sess_id}/nodes/reader/messages.jsonl", _thread_lines()[0] + "\n")
    r2 = await client.get(f"/v1/graphs/g-1/runs/{sess_id}/nodes/reader/messages")
    assert r2.status_code == 200, r2.text
    assert r2.json()["context_edits"] == []


@pytest.mark.asyncio
async def test_corrupt_context_edits_is_an_error_not_empty(client, node_thread_setup):
    """A context_edits.json that does not parse answers 500, not an empty
    list. The audit hides nothing, so a corrupt file must not read as
    'this node had no edits' (the node_states rule for its state file)."""
    sess_id, ws = node_thread_setup
    ws.write(
        f".state/graphs/{sess_id}/nodes/writer/context_edits.json",
        "{not json",
    )
    r = await client.get(f"/v1/graphs/g-1/runs/{sess_id}/nodes/writer/messages")
    assert r.status_code == 500, r.text
    assert "corrupt" in r.json()["detail"]


@pytest.mark.asyncio
async def test_context_edits_not_a_list_is_an_error_not_empty(client, node_thread_setup):
    """A context_edits.json that parses but is not a list is corrupt too.
    The writer only writes a list, so any other shape is a broken file
    that must not read as 'no edits' and hide the node's compaction
    history from the audit."""
    sess_id, ws = node_thread_setup
    ws.write(
        f".state/graphs/{sess_id}/nodes/writer/context_edits.json",
        json.dumps({"op": "replace"}),
    )
    r = await client.get(f"/v1/graphs/g-1/runs/{sess_id}/nodes/writer/messages")
    assert r.status_code == 500, r.text
    assert "corrupt" in r.json()["detail"]


@pytest.mark.asyncio
async def test_missing_thread_is_empty(client, app, fake_storage_provider):
    sess_id = "sess-no-thread"
    await _seed_run(
        app, fake_storage_provider,
        graph_id="g-1", session_id=sess_id, workspace_id="ws-no-thread",
    )
    r = await client.get(f"/v1/graphs/g-1/runs/{sess_id}/nodes/writer/messages")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {
        "items": [],
        "total": 0,
        "offset": 0,
        "limit": 200,
        "context_edits": [],
    }


@pytest.mark.asyncio
async def test_fanout_node_id(client, app, fake_storage_provider):
    """A fan-out copy has its own node id, so worker[2] reads nodes/worker[2]."""
    sess_id = "sess-fanout"
    ws = _FakeWorkspace()
    ws.write(
        f".state/graphs/{sess_id}/nodes/worker[2]/messages.jsonl",
        _thread_lines()[0] + "\n",
    )
    await _seed_run(
        app, fake_storage_provider,
        graph_id="g-1", session_id=sess_id, workspace_id="ws-fanout", ws=ws,
    )
    r = await client.get(f"/v1/graphs/g-1/runs/{sess_id}/nodes/worker%5B2%5D/messages")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 1
    assert body["items"][0]["message"] == json.loads(_thread_lines()[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "node_id",
    ["..%2Fx", "a%2Fb", ".", "%2E", "", "x" * 300, "worker[2]%0A"],
)
async def test_hostile_node_id_is_refused(client, node_thread_setup, node_id):
    """Anything outside the node-id grammar is refused before a path is built.

    A canary file sits where a traversal would land; the refusal must not
    read it.
    """
    sess_id, ws = node_thread_setup
    ws.write(
        f".state/graphs/{sess_id}/secret.json",
        json.dumps({"secret": "canary-leak"}),
    )
    r = await client.get(f"/v1/graphs/g-1/runs/{sess_id}/nodes/{node_id}/messages")
    assert r.status_code in (404, 422), r.text
    assert "canary-leak" not in r.text


@pytest.mark.asyncio
async def test_other_graphs_run_is_not_found(client, app, fake_storage_provider):
    """A run of graph B under graph A's path answers the missing-run 404."""
    sess_id = "sess-other-graph"
    await _seed_run(
        app, fake_storage_provider,
        graph_id="g-2", session_id=sess_id, workspace_id="ws-other",
    )
    r = await client.get(f"/v1/graphs/g-1/runs/{sess_id}/nodes/writer/messages")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_storage_run_is_not_found(client, app, fake_storage_provider):
    """A GraphThread run answers a 404 saying only workspace runs are served."""
    from primer.model.graph import Graph, GraphThread

    await fake_storage_provider.get_storage(Graph).create(Graph(id="g-1", description="d"))
    await fake_storage_provider.get_storage(GraphThread).create(
        GraphThread(
            id="gt-1",
            graph_id="g-1",
            title="t",
            created_at=_now(),
            last_activity_at=_now(),
        ),
    )
    r = await client.get("/v1/graphs/g-1/runs/gt-1/nodes/writer/messages")
    assert r.status_code == 404, r.text
    assert "only workspace runs are served" in r.text.lower()


@pytest.mark.asyncio
async def test_reader_without_workspace_access(client, app, fake_storage_provider):
    """A person with graph read but no workspace read gets the missing-run 404."""
    from primer.model.graph import Graph
    from primer.model.workspace_session import (
        GraphSessionBinding,
        SessionStatus,
        WorkspaceSession,
    )

    # A second user, not the admin the client fixture carries.
    pw = "readerpw123"
    created = await client.post("/v1/admin/users", json={"username": "reader", "password": pw})
    assert created.status_code == 201, created.text
    reader = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    login = await reader.post("/v1/auth/login", json={"username": "reader", "password": pw})
    assert login.status_code == 200, login.text

    # The graph is public (read for every full user); the workspace is not.
    await fake_storage_provider.get_storage(Graph).create(
        Graph(id="g-1", description="d", access=Access(public=True)),
    )
    await fake_storage_provider.get_storage(Workspace).create(
        Workspace(
            id="ws-locked",
            template_id="tpl-1",
            provider_id="local-1",
            created_at=_now(),
            runtime_meta=WorkspaceRuntimeMeta(
                url="ws://127.0.0.1:5959", token=SecretStr("stub-token"),
            ),
            access=Access(),
        ),
    )
    sess_id = "sess-locked-run"
    await fake_storage_provider.get_storage(WorkspaceSession).create(
        WorkspaceSession(
            id=sess_id,
            workspace_id="ws-locked",
            binding=GraphSessionBinding(graph_id="g-1"),
            status=SessionStatus.RUNNING,
            created_at=_now(),
            turn_status="running",
        ),
    )
    ws = _FakeWorkspace()
    ws.write(f".state/graphs/{sess_id}/nodes/writer/messages.jsonl", _thread_lines()[0] + "\n")
    ws.write(f".state/graphs/{sess_id}/secret.json", json.dumps({"secret": "canary-leak"}))
    registry = app.state.workspace_registry

    async def _get(workspace_id: str):
        return ws if workspace_id == "ws-locked" else None

    registry.get_workspace = _get  # type: ignore[assignment]

    r = await reader.get(f"/v1/graphs/g-1/runs/{sess_id}/nodes/writer/messages")
    await reader.aclose()
    assert r.status_code == 404, r.text
    assert "canary" not in r.text
