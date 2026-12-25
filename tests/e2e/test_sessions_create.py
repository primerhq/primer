"""Creating a session: what the row says, what is kept, what is refused, and what ``auto_start`` does."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest

from tests._support.session_rows import (
    SessionEnv,
    a_workspace,
    agent_binding,
    new_session,
    read_session,
    session_env,
    session_url,
)


@pytest.fixture(scope="module")
def env(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[SessionEnv]:
    with session_env(shared_client, tmp_path_factory.mktemp("create")) as made:
        yield made


@pytest.fixture
async def workspace_id(client: httpx.AsyncClient, env: SessionEnv) -> AsyncIterator[str]:
    async with a_workspace(client, env) as made:
        yield made


async def test_a_new_session_reads_the_same_without_its_workspace(
    client: httpx.AsyncClient, env: SessionEnv, workspace_id: str,
) -> None:
    url = f"/v1/workspaces/{workspace_id}/sessions"
    body = {"binding": agent_binding(env.agent_id), "auto_start": False}
    ranked = await client.post(url, json={**body, "priority": 1})
    assert ranked.status_code == 201, ranked.text
    assert ranked.json()["priority"] == 1

    plain = await client.post(url, json=body)
    assert plain.status_code == 201, plain.text
    made = plain.json()
    assert made["workspace_id"] == workspace_id
    top = await read_session(client, made["id"])
    assert (top["id"], top["workspace_id"]) == (made["id"], workspace_id)
    for row in (made, top):
        assert (row["priority"], row["status"], row["turn_status"], row["started_at"]) == (0, "created", "idle", None)
    assert (top["binding"]["kind"], top["binding"]["agent_id"]) == ("agent", env.agent_id)


async def test_reading_an_unknown_session_is_404(client: httpx.AsyncClient, unique_suffix: str) -> None:
    r = await client.get(f"/v1/sessions/missing-{unique_suffix}")
    assert r.status_code == 404, r.text
    assert r.json()["type"] == "/errors/not-found"


def _nested(levels: int) -> dict:
    nested: dict = {"leaf": "deep-marker"}
    for level in range(levels - 1, -1, -1):
        nested = {f"l{level}": nested}
    return nested


@pytest.mark.parametrize("metadata", [
    pytest.param(
        {"owner": "user-1", "tags": ["alpha", "beta"], "nested": {"k1": 42, "k2": True}}, id="mixed-types",
    ),
    pytest.param({"level_1": {"level_2": {"level_3": {"leaf_int": 42, "leaf_list": ["a", "b", "c"]}}}}, id="3-levels"),
    pytest.param(_nested(8), id="8-levels"),
    pytest.param({"big_blob": "X" * (1024 * 1024), "tag": "big"}, id="1-mib-string"),
])
async def test_metadata_is_kept_as_sent(
    client: httpx.AsyncClient, env: SessionEnv, workspace_id: str, metadata: dict,
) -> None:
    created = await client.post(f"/v1/workspaces/{workspace_id}/sessions", json={
        "binding": agent_binding(env.agent_id), "metadata": metadata, "auto_start": False,
    })
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    assert created.json()["metadata"] == metadata
    assert (await read_session(client, sid))["metadata"] == metadata
    listed = await client.get("/v1/sessions", params={"workspace_id": workspace_id, "limit": 50})
    assert listed.status_code == 200, listed.text
    assert [item["metadata"] for item in listed.json()["items"] if item["id"] == sid] == [metadata]

    cancel = await client.post(f"{session_url(workspace_id, sid)}/cancel")
    assert cancel.status_code == 200, cancel.text
    after = await read_session(client, sid)
    assert (after["status"], after["ended_reason"], after["metadata"]) == ("ended", "cancelled", metadata)


@pytest.mark.parametrize("workspace, binding, status, error", [
    pytest.param(
        None, {"kind": "invalid", "agent_id": "{agent}"}, 422, "/errors/validation-error", id="unknown-binding-kind",
    ),
    pytest.param(None, {"agent_id": "{agent}"}, 422, "/errors/validation-error", id="binding-without-a-kind"),
    pytest.param(
        None, {"kind": "graph", "graph_id": "missing-graph"}, 422, "/errors/validation-error", id="missing-graph",
    ),
    pytest.param(
        "missing-ws", {"kind": "agent", "agent_id": "{agent}"}, 404, "/errors/not-found", id="missing-workspace",
    ),
])
async def test_a_refused_session(
    client: httpx.AsyncClient, env: SessionEnv, workspace_id: str, unique_suffix: str,
    workspace: str | None, binding: dict[str, str], status: int, error: str,
) -> None:
    target = f"{workspace}-{unique_suffix}" if workspace else workspace_id
    body = {"binding": {k: v.format(agent=env.agent_id) for k, v in binding.items()}, "auto_start": False}
    r = await client.post(f"/v1/workspaces/{target}/sessions", json=body)
    assert r.status_code == status, r.text
    assert r.json()["type"] == error


async def _leaves_created(client: httpx.AsyncClient, session_id: str, *, polls: int) -> str:
    status = (await read_session(client, session_id))["status"]
    for _ in range(polls):
        if status != "created":
            break
        await asyncio.sleep(0.2)
        status = (await read_session(client, session_id))["status"]
    return status


async def test_auto_start_leaves_created_and_drops_out_of_the_created_filter(
    client: httpx.AsyncClient, env: SessionEnv, workspace_id: str,
) -> None:
    auto = await new_session(client, workspace_id, agent_binding(env.agent_id), auto_start=True)
    manual = await new_session(client, workspace_id, agent_binding(env.agent_id))
    assert await _leaves_created(client, auto, polls=30) != "created"
    listed = await client.get("/v1/sessions", params={"workspace_id": workspace_id, "status": "created"})
    assert listed.status_code == 200, listed.text
    ids = {item["id"] for item in listed.json()["items"]}
    assert manual in ids and auto not in ids, ids


async def test_without_auto_start_a_session_waits_for_resume(
    client: httpx.AsyncClient, env: SessionEnv, workspace_id: str,
) -> None:
    sid = await new_session(client, workspace_id, agent_binding(env.agent_id))
    assert await _leaves_created(client, sid, polls=10) == "created"
    resume = await client.post(f"{session_url(workspace_id, sid)}/resume")
    assert resume.status_code == 200, resume.text
    assert resume.json()["status"] == "running", resume.json()
    assert (await read_session(client, sid))["status"] != "created"
