"""End-to-end: a session bound to a graph, while the graph is edited, deleted or run."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator

import httpx
import pytest

from tests._support.graph_rows import agent_node, begin, end, graph, graph_node, stored
from tests._support.session_rows import (
    SessionEnv,
    a_graph,
    a_workspace,
    ended_session,
    graph_binding,
    new_session,
    read_session,
    session_env,
    session_url,
)

RUN_ENDS = ("completed", "failed")


@pytest.fixture(scope="module")
def env(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory, mock_llm) -> Iterator[SessionEnv]:
    with session_env(shared_client, tmp_path_factory.mktemp("graph-sessions"), answers=mock_llm[1]) as made:
        yield made


def _id() -> str:
    return f"graph-{uuid.uuid4().hex[:12]}"


async def test_a_session_binds_a_graph_that_has_a_sub_graph(client: httpx.AsyncClient, env: SessionEnv) -> None:
    top = _id()
    async with a_graph(client, env.agent_id) as sub:
        body = graph(top, begin(), graph_node("sub_node", sub), end())
        async with stored(client, "/v1/graphs", body), a_workspace(client, env) as ws:
            sid = await new_session(client, ws, graph_binding(top))
            binding = (await read_session(client, sid))["binding"]
            assert (binding["kind"], binding["graph_id"]) == ("graph", top)


@pytest.mark.parametrize("paused", [False, True], ids=["not_started", "paused"])
async def test_the_graph_of_a_live_session_can_be_replaced(
    client: httpx.AsyncClient, env: SessionEnv, paused: bool,
) -> None:
    async with a_graph(client, env.agent_id) as graph_id, a_workspace(client, env) as ws:
        sid = await new_session(client, ws, graph_binding(graph_id))
        if paused:
            r = await client.post(f"{session_url(ws, sid)}/pause")
            assert r.status_code == 204, r.text
            assert (await read_session(client, sid))["status"] == "paused"
        nodes = [begin(), agent_node("n1", env.agent_id), agent_node("n2", env.agent_id), end()]
        r = await client.put(f"/v1/graphs/{graph_id}", json=graph(graph_id, *nodes))
        assert r.status_code == 200, r.text
        row = await read_session(client, sid)
        assert (row["binding"]["kind"], row["binding"]["graph_id"]) == ("graph", graph_id)


@pytest.mark.parametrize("ends_by", ["cancel", "resume"])
async def test_a_graph_cannot_be_deleted_until_its_session_has_ended(
    client: httpx.AsyncClient, env: SessionEnv, ends_by: str,
) -> None:
    async with a_graph(client, env.agent_id) as graph_id, a_workspace(client, env) as ws:
        sid = await new_session(client, ws, graph_binding(graph_id))
        refused = await client.delete(f"/v1/graphs/{graph_id}")
        assert refused.status_code == 409, refused.text
        assert "in_use_by" in refused.text and sid in refused.text, refused.text
        assert (await client.get(f"/v1/graphs/{graph_id}")).status_code == 200
        assert (await read_session(client, sid))["binding"]["graph_id"] == graph_id

        r = await client.post(f"{session_url(ws, sid)}/{ends_by}")
        assert r.status_code == 200, r.text
        row = await ended_session(client, sid)
        assert row["status"] == "ended", row
        assert row["ended_reason"] in (("cancelled",) if ends_by == "cancel" else RUN_ENDS), row
        deleted = await client.delete(f"/v1/graphs/{graph_id}")
        assert deleted.status_code == 204, deleted.text
        row = await read_session(client, sid)
        assert (row["id"], row["binding"]["kind"], row["binding"]["graph_id"]) == (sid, "graph", graph_id)


async def test_a_run_that_enters_a_missing_sub_graph_ends(client: httpx.AsyncClient, env: SessionEnv) -> None:
    graph_id = _id()
    body = graph(graph_id, begin(), graph_node("subnode", f"missing-{graph_id}"), end())
    async with stored(client, "/v1/graphs", body), a_workspace(client, env) as ws:
        got = await client.get(f"/v1/graphs/{graph_id}")
        assert "graph" in [n["kind"] for n in got.json()["nodes"]], got.text
        sid = await new_session(client, ws, graph_binding(graph_id))
        r = await client.post(f"{session_url(ws, sid)}/resume")
        assert r.status_code == 200, r.text
        row = await ended_session(client, sid)
        assert row["status"] == "ended" and row["ended_reason"] in RUN_ENDS, row


async def test_steer_cancel_and_resume_leave_a_graph_session_ended(
    client: httpx.AsyncClient, env: SessionEnv,
) -> None:
    async with a_graph(client, env.agent_id) as graph_id, a_workspace(client, env) as ws:
        sid = await new_session(client, ws, graph_binding(graph_id))
        r = await client.post(f"{session_url(ws, sid)}/steer", json={"instruction": "before the cancel"})
        assert r.status_code == 200, r.text
        r = await client.post(f"{session_url(ws, sid)}/cancel")
        assert r.status_code == 200, r.text
        # The turn the steer armed may still be running, so the resume meets a live session or an ended one.
        r = await client.post(f"{session_url(ws, sid)}/resume")
        assert r.status_code in (200, 409), r.text
        row = await ended_session(client, sid)
        assert row["status"] == "ended" and row["ended_reason"] in ("cancelled", "failed"), row


async def test_two_sessions_on_one_graph_end_each_on_its_own(client: httpx.AsyncClient, env: SessionEnv) -> None:
    async with a_graph(client, env.agent_id) as graph_id, a_workspace(client, env) as ws:
        sids = [await new_session(client, ws, graph_binding(graph_id)) for _ in range(2)]
        assert len(set(sids)) == 2
        for sid in sids:
            r = await client.post(f"{session_url(ws, sid)}/resume")
            assert r.status_code == 200, r.text
        rows = await asyncio.gather(*(ended_session(client, sid) for sid in sids))
        for sid, row in zip(sids, rows, strict=True):
            assert (row["id"], row["status"]) == (sid, "ended"), row
            assert row["ended_reason"] in RUN_ENDS, row


@pytest.mark.parametrize("edit_first", [False, True], ids=["edited_while_running", "edited_before_resume"])
async def test_a_session_ends_when_its_graph_gets_new_node_ids(
    client: httpx.AsyncClient, env: SessionEnv, edit_first: bool,
) -> None:
    async with a_graph(client, env.agent_id) as graph_id, a_workspace(client, env) as ws:
        sid = await new_session(client, ws, graph_binding(graph_id))
        renamed = graph(graph_id, begin("start_new"), agent_node("n_new", env.agent_id), end("end_new"))

        async def edit() -> None:
            r = await client.put(f"/v1/graphs/{graph_id}", json=renamed)
            assert r.status_code == 200, r.text

        async def resume() -> None:
            r = await client.post(f"{session_url(ws, sid)}/resume")
            assert r.status_code == 200, r.text

        for step in (edit, resume) if edit_first else (resume, edit):
            await step()
        row = await ended_session(client, sid)
        assert row["status"] == "ended", row


async def test_cancelling_a_graph_session_that_never_ran(client: httpx.AsyncClient, env: SessionEnv) -> None:
    async with a_graph(client, env.agent_id) as graph_id, a_workspace(client, env) as ws:
        sid = await new_session(client, ws, graph_binding(graph_id))
        r = await client.post(f"{session_url(ws, sid)}/cancel")
        assert r.status_code == 200, r.text
        assert (r.json()["status"], r.json()["ended_reason"]) == ("ended", "cancelled"), r.text
        row = await read_session(client, sid)
        assert (row["status"], row["ended_reason"], row.get("last_error")) == ("ended", "cancelled", None), row
