"""Park a scripted agent session on a question or a gated write, and read what the row and the model hold."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from tests._support.mock_llm import Rule, ScriptRegistry
from tests._support.runs import enable_gate, make_local_workspace, make_scripted_agent, start_agent_session

ASK = "system__ask_user"
WRITE = "workspaces__write_workspace_file"


@dataclass(frozen=True)
class Scripted:
    id: str
    workspace_id: str
    model: str


def call_then_done(tool: str, args: dict, call_id: str) -> list[Rule]:
    """The model calls ``tool`` once, under ``call_id``, and says "done" once it has a result."""
    return [
        Rule(when_tool_result=False, emit_tool=tool, emit_args=args, emit_tool_call_id=call_id),
        Rule(when_tool_result=True, emit_text="done"),
    ]


def write_args(workspace_id: str, path: str = "gated.txt", content: str = "written") -> dict:
    return {"workspace_id": workspace_id, "path": path, "content": content}


async def start_scripted(
    client: httpx.AsyncClient, mock: tuple[ScriptRegistry, str], *, suffix: str, root: Path, tools: list[str],
    rules: Callable[[str], list[Rule]],
) -> Scripted:
    """Start an agent session whose scripted rules may name its own workspace id."""
    registry, base_url = mock
    workspace_id = await make_local_workspace(client, suffix=suffix, root=root)
    model = f"scripted:{suffix}"
    agent = await make_scripted_agent(
        client, registry, base_url, suffix=suffix, scenario=model, tools=tools, rules=rules(workspace_id),
    )
    session_id = await start_agent_session(client, workspace_id=workspace_id, agent_id=agent["agent_id"])
    return Scripted(session_id, workspace_id, model)


async def wait_row(
    client: httpx.AsyncClient, session_id: str, done: Callable[[dict], bool], *, timeout_s: float = 60.0,
) -> dict:
    """Poll the session row until ``done(row)``; fail with the last row read."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        response = await client.get(f"/v1/sessions/{session_id}")
        assert response.status_code == 200, response.text
        row = response.json()
        if done(row):
            return row
        assert loop.time() < deadline, f"session {session_id} never got there: {row}"
        await asyncio.sleep(0.3)


async def wait_parked(client: httpx.AsyncClient, session_id: str) -> dict:
    return await wait_row(client, session_id, lambda row: row["parked_status"] == "parked")


async def gate_writes(client: httpx.AsyncClient, *, timeout_s: float | None = None):
    """Require an approval for ``WRITE``; return the async restore."""
    restore = await enable_gate(client, "workspaces", "write_workspace_file")
    if timeout_s is not None:
        listed = await client.get("/v1/tool_approval_policies", params={"limit": 200})
        row = next(r for r in listed.json()["items"] if r["tool_name"] == "write_workspace_file" and r["enabled"])
        updated = await client.put(
            f"/v1/tool_approval_policies/{row['id']}", json={**row, "timeout_seconds": timeout_s},
        )
        assert updated.status_code == 200, updated.text
        invalidated = await client.post("/v1/tool_approval_policies/invalidate")
        assert invalidated.status_code == 202, invalidated.text
    return restore


def tool_result(registry: ScriptRegistry, model: str, call_id: str) -> dict:
    """The JSON the model was last handed as the result of ``call_id``."""
    found = [
        message["content"]
        for request in registry.requests
        if request.get("model") == model
        for message in request.get("messages", [])
        if message.get("role") == "tool" and message.get("tool_call_id") == call_id
    ]
    assert found, f"the model was never handed a result for {call_id}"
    return json.loads(found[-1])


async def read_file(client: httpx.AsyncClient, workspace_id: str, path: str) -> httpx.Response:
    return await client.get(f"/v1/workspaces/{workspace_id}/files/read", params={"path": path})
