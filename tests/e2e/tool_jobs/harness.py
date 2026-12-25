"""The cluster and the reads the tool-job journeys share."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from pathlib import Path

import asyncpg
import httpx
import pytest
import yaml

from tests._support.mock_llm import ScriptRegistry
from tests.distributed.cluster import TestCluster

REPO = Path(__file__).resolve().parents[3]
SLOW_SERVER = Path(__file__).with_name("slow_server.py")


def server_database_url() -> str:
    """The database ``scripts/e2e/bringup.sh`` made; each cluster takes a schema of its own in it."""
    db = yaml.safe_load((REPO / "tests" / ".e2e" / "config.yaml").read_text())["db"]["config"]
    return f"postgresql://{db['username']}:{db['password']}@{db['hostname']}:{db['port']}/{db['database']}"


def new_schema() -> str:
    return f"tool_jobs_{uuid.uuid4().hex[:8]}"


def new_cluster(home: Path, *, schema: str, start_port: int, api_count: int = 1, worker_count: int = 2) -> TestCluster:
    """A primer deployment with tool jobs switched on: an API process and worker processes on Postgres."""
    env = {
        "PRIMER_WORKER__TOOL_CALLS_AS_CLAIMS_ENABLED": "true",
        "PRIMER_WORKER__LEASE_TTL_SECONDS": "10",
        "PRIMER_WORKER__HEARTBEAT_INTERVAL_SECONDS": "3",
        "PRIMER_WORKER__POLL_INTERVAL_SECONDS": "0.5",
        "PRIMER_WORKER__DRAIN_TIMEOUT_SECONDS": "2",
        "PRIMER_HOME_DIR": str(home),
    }
    return TestCluster(
        postgres_url=server_database_url(), api_count=api_count, worker_count=worker_count,
        start_port=start_port, env_overrides=env, schema=schema,
    )


async def add_slow_toolset(client: httpx.AsyncClient, toolset_id: str) -> str:
    """Mount the slow server as a toolset of its own: a toolset is one lane, so two of them never wait for each other."""
    r = await client.post(
        "/v1/toolsets",
        json={"id": toolset_id, "provider": "mcp", "config": {
            "transport": "stdio", "config": {"command": [sys.executable, str(SLOW_SERVER)]},
        }},
    )
    assert r.status_code in (200, 201), r.text
    return toolset_id


async def gate_tool(client: httpx.AsyncClient, toolset_id: str, *, timeout_seconds: float | None = None) -> None:
    """Make ``toolset_id``'s ``slow_write`` wait for an approval."""
    r = await client.post("/v1/tool_approval_policies", json={
        "id": f"pol-{toolset_id}", "toolset_id": toolset_id, "tool_name": "slow_write", "enabled": True,
        "approval": {"type": "required"},
        **({"timeout_seconds": timeout_seconds} if timeout_seconds is not None else {}),
    })
    assert r.status_code in (200, 201), r.text
    assert (await client.post("/v1/tool_approval_policies/invalidate")).status_code == 202


async def session_path(client: httpx.AsyncClient, session_id: str) -> str:
    """The route of the session under its workspace."""
    r = await client.get(f"/v1/sessions/{session_id}")
    assert r.status_code == 200, r.text
    return f"/v1/workspaces/{r.json()['workspace_id']}/sessions/{session_id}"


async def wait_for_requests(
    client: httpx.AsyncClient, session_id: str, count: int, *, timeout_s: float = 90.0,
) -> list[dict]:
    """Wait until exactly ``count`` requests of the session are open, and give them."""
    path = await session_path(client, session_id)
    deadline = time.monotonic() + timeout_s
    items: list[dict] = []
    while time.monotonic() < deadline:
        r = await client.get(f"{path}/yields/pending")
        assert r.status_code == 200, r.text
        items = r.json()["items"]
        if len(items) == count:
            return items
        await asyncio.sleep(0.3)
    pytest.fail(f"session {session_id} never had {count} open requests: {items}")


def approval_of(requests: list[dict], toolset_id: str) -> dict:
    """The open approval of the call to ``toolset_id``'s ``slow_write``."""
    name = f"{toolset_id}__slow_write"
    return next(r for r in requests if (r["resume_metadata"]["original_call"] or {}).get("name") == name)


async def decide(client: httpx.AsyncClient, session_id: str, request: dict, decision: str) -> None:
    r = await client.post(
        f"/v1/sessions/{session_id}/tool_approval/respond",
        json={"tool_call_id": request["tool_call_id"], "gate_id": request["gate_id"], "decision": decision},
    )
    assert r.status_code == 202, r.text


async def wait_for_job_state(schema: str, session_id: str, name: str, state: str, *, timeout_s: float = 60.0) -> None:
    """Wait until the job that runs the tool ``name`` is ``state``."""
    deadline = time.monotonic() + timeout_s
    seen = None
    conn = await asyncpg.connect(server_database_url())
    try:
        while time.monotonic() < deadline:
            seen = await conn.fetchval(
                f"SELECT data->>'state' FROM \"{schema}\".toolcalltask "
                "WHERE data->>'session_id' = $1 AND data->>'tool_name' = $2",
                session_id, name,
            )
            if seen == state:
                return
            await asyncio.sleep(0.3)
    finally:
        await conn.close()
    pytest.fail(f"the job of {name} is {seen!r}, not {state!r}")


async def wait_for_text(client: httpx.AsyncClient, session_id: str, text: str, *, timeout_s: float = 90.0) -> None:
    deadline = time.monotonic() + timeout_s
    seen = ""
    while time.monotonic() < deadline:
        r = await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
        seen = r.text
        if r.status_code == 200 and text in seen:
            return
        await asyncio.sleep(0.5)
    pytest.fail(f"session {session_id} never said {text!r}; its last messages: {seen[-3000:]}")


async def wait_for_starts(marker: Path, words: set[str], *, timeout_s: float = 60.0) -> None:
    """Wait until the slow server has written down a start of each of ``words``."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if marker.exists() and words <= set(marker.read_text().split()):
            return
        await asyncio.sleep(0.2)
    pytest.fail(f"the calls never started: {marker.read_text() if marker.exists() else 'no marker'}")


def tool_results(registry: ScriptRegistry, model: str) -> dict[str, str]:
    """Every tool result the model ``model`` was handed, by its own call id."""
    return {
        message["tool_call_id"]: str(message["content"])
        for request in registry.requests if request.get("model") == model
        for message in request.get("messages", []) if message.get("role") == "tool"
    }


async def job_rows(schema: str, session_id: str) -> dict[str, tuple[str, list[str]]]:
    """Each job of the session, by tool name: its id and the ids of the jobs it waits for."""
    conn = await asyncpg.connect(server_database_url())
    try:
        rows = await conn.fetch(
            f"SELECT id, data->>'tool_name' AS name, data->'after' AS after FROM \"{schema}\".toolcalltask "
            "WHERE data->>'session_id' = $1",
            session_id,
        )
    finally:
        await conn.close()
    return {row["name"]: (row["id"], json.loads(row["after"] or "[]")) for row in rows}


async def job_states(schema: str, session_id: str) -> dict[str, str]:
    """The state of each job of the session, by tool name."""
    conn = await asyncpg.connect(server_database_url())
    try:
        rows = await conn.fetch(
            f"SELECT data->>'tool_name' AS name, data->>'state' AS state FROM \"{schema}\".toolcalltask "
            "WHERE data->>'session_id' = $1",
            session_id,
        )
    finally:
        await conn.close()
    return {row["name"]: row["state"] for row in rows}


async def move_park_back(schema: str, session_id: str, *, hours: int) -> None:
    """Make the session's park ``hours`` old, as if the clock had moved: every time the park holds goes back.

    The times keep the server's spelling (six digits, ``Z``): its guarded writes compare the text, and Postgres' own
    spelling drops trailing zeros.
    """
    def moved(field: str) -> str:
        time = f"(data->>'{field}')::timestamptz - make_interval(hours => $2)"
        return f"'{field}', to_char(({time}) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')"

    conn = await asyncpg.connect(server_database_url())
    try:
        row = await conn.fetchrow(
            f"UPDATE \"{schema}\".sessions SET data = data || "
            f"jsonb_build_object({moved('parked_at')}, {moved('parked_until')}) "
            "WHERE id = $1 AND data->>'parked_status' = 'parked' RETURNING id",
            session_id, hours,
        )
    finally:
        await conn.close()
    assert row is not None, f"session {session_id} is not parked"


async def parked_status(schema: str, session_id: str) -> str | None:
    conn = await asyncpg.connect(server_database_url())
    try:
        return await conn.fetchval(f"SELECT data->>'parked_status' FROM \"{schema}\".sessions WHERE id = $1", session_id)
    finally:
        await conn.close()
