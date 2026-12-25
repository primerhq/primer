"""A private primer server for one runbook journey, and the steps the journeys share.

Only model answers are scripted; MCP, access rules, approvals, workers and storage are the real ones. A missing
runbook page or a server that never answers fails the journey: nothing here skips.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from primer.model.chat import Message, ToolCallPart, ToolResultPart
from primer.model.workspace_session import SessionMessageRecord
from primer.session.terminals import closes_turn, is_delegated
from tests._support.mock_llm import Rule, ScriptRegistry
from tests._support.model_profiles import profile_id_for
from tests._support.runs import enable_gate

REPO = Path(__file__).resolve().parents[2]
LOG_DIR = REPO / "tests/.e2e/runbooks"  # server output, uploaded with a failed e2e job
PASSWORD = "runbook-password-123"
PROVIDER = "runbook-llm"
TEMPLATE = "runbook-template"
META_TOOLS = {"list_tools", "find_tools", "call_tool"}


def page_body(page: str) -> str:
    """A wiki page's text after its front matter."""
    return (REPO / "docs/wiki" / f"{page}.md").read_text().split("---", 2)[2].strip()


def write_wiki(root: Path, pages: tuple[str, ...]) -> Path:
    """A wiki holding just these runbook pages; the loader needs an index in every folder."""
    wiki = root / "wiki"
    (wiki / "runbooks").mkdir(parents=True)
    (wiki / "index.md").write_text(
        "---\ntitle: Runbook journey\nsummary: The pages this journey reads.\n---\n[Runbooks](runbooks)\n"
    )
    (wiki / "runbooks/index.md").write_text(
        "---\ntitle: Runbooks\nsummary: The pages this journey reads.\n---\n"
        + "".join(f"[{page}]({page})\n" for page in pages)
    )
    for page in pages:
        shutil.copyfile(REPO / "docs/wiki" / f"{page}.md", wiki / f"{page}.md")
    return wiki


def isolated_config(root: Path, port: int) -> dict:
    """A server with its own SQLite file under `root`, sign-in required, and nothing bootstrapped."""
    return {
        "host": "127.0.0.1", "port": port,
        "db": {"provider": "sqlite", "config": {"path": str(root / "data.sqlite")}},
        "auto_bootstrap": False, "default_workspace_template": TEMPLATE,
        "auth": {"enabled": True},
        "scheduler": {"provider": "in_memory", "config": {}},
        "worker": {"concurrency": 2, "poll_interval_seconds": 0.1, "drain_timeout_seconds": 3},
        "log_level": "warning",
    }


async def until(probe: Callable[[], Awaitable[Any]], what: str, seconds: float = 60) -> Any:
    """Poll `probe` until it returns something other than None; fail with `what` after `seconds`."""
    deadline = asyncio.get_running_loop().time() + seconds
    while (value := await probe()) is None:
        if asyncio.get_running_loop().time() >= deadline:
            pytest.fail(what)
        await asyncio.sleep(0.1)
    return value


def read_records(items: list[dict]) -> tuple[list[dict], list]:
    """Split a session's messages into its event records and the parts of its model messages."""
    records, parts = [], []
    for row in items:
        if "kind" in row:
            SessionMessageRecord.model_validate(row)
            records.append(row)
        else:
            parts.extend(Message.model_validate(row).parts)
    return records, parts


@dataclass(frozen=True)
class Run:
    """One finished session, as its transcript tells it."""

    calls: list[ToolCallPart]
    results: list[ToolResultPart]
    answer: str

    def reply(self) -> Any:
        """The JSON after "RESULT:" in the final answer."""
        assert self.answer.startswith("RESULT:"), self.answer
        return json.loads(self.answer.removeprefix("RESULT:"))


def read_run(items: list[dict], *, refused_call: str | None = None) -> Run:
    """Read a finished run. Only `refused_call` may end in an error result, exactly once.

    An error or cancel record anywhere, a child run's included, fails; so does a parent with no closing done.
    """
    records, parts = read_records(items)
    results = [part for part in parts if isinstance(part, ToolResultPart)]
    assert [p.id for p in results if p.error] == ([refused_call] if refused_call else []), results
    failed = [r for r in records if r["kind"] == "tool_result" and r["payload"].get("error")]
    assert len(failed) == (1 if refused_call else 0), records
    assert not any(r["kind"] in {"error", "cancelled"} for r in records), records
    parent = [r for r in records if not is_delegated(r) and r.get("node_id") is None]
    assert any(r["kind"] == "done" and closes_turn(r) for r in parent), records
    answer = "".join(r["payload"]["text"] for r in parent if r["kind"] == "assistant_token")
    return Run([p for p in parts if isinstance(p, ToolCallPart)], results, answer)


class ToolCallRule(Rule):
    """In the session asked for `label`, make one call, then answer with exactly what came back."""

    def __init__(self, label: str, tool: str, arguments: dict):
        super().__init__()
        self.label, self.tool, self.arguments = label, tool, arguments

    def matches(self, request: dict) -> bool:
        messages = request.get("messages", [])
        if not any(m.get("role") == "user" and m.get("content") == self.label for m in messages):
            return False
        last = next((m for m in reversed(messages) if m.get("role") == "tool"), {})
        if last.get("tool_call_id") == self.label:
            self.emit_tool, self.emit_text = None, "RESULT:" + last["content"]
        else:
            self.emit_text, self.emit_tool, self.emit_tool_call_id = None, "system__call_tool", self.label
            self.emit_args = {"tool": self.tool, "arguments": self.arguments}
        return True


@dataclass(frozen=True)
class Person:
    user_id: str
    workspace: str  # their default workspace
    client: httpx.AsyncClient


class Mcp:
    """One signed-in MCP client of the public `/v1/mcp` endpoint."""

    def __init__(self, session: ClientSession):
        self._session = session

    async def __call__(self, scoped: str, arguments: dict, *, error: str | None = None) -> Any:
        """The call's output, or the error message when `error` names the code it must be refused with."""
        result = await self._session.call_tool("call_tool", arguments={"scoped_id": scoped, "arguments": arguments})
        envelope = json.loads("".join(part.text for part in result.content if hasattr(part, "text")))
        if error is not None:
            assert result.is_error and envelope["ok"] is False and envelope["error"]["code"] == error, envelope
            return envelope["error"]["message"]
        assert not result.is_error and envelope["ok"] is True, envelope
        return json.loads(envelope["output"])

    async def catalogue(self) -> set[str]:
        """Every tool this person can discover."""
        result = await self._session.call_tool("list_tools", arguments={"limit": 100, "include_schema": True})
        assert not result.is_error, result
        listed = json.loads("".join(part.text for part in result.content if hasattr(part, "text")))
        return {entry["scoped_id"] for entry in listed["items"]}


class Instance:
    """The running server, with its administrator signed in."""

    def __init__(self, base: str, root: Path, admin: httpx.AsyncClient, admin_id: str, llm: tuple[ScriptRegistry, str],
                 stack: contextlib.AsyncExitStack):
        self.base, self.root, self.admin, self.admin_id, self._stack = base, root, admin, admin_id, stack
        self.registry, self.llm_url = llm
        self.driver_id, self.driver_model = "", ""
        self._gate_ids: set[str] = set()

    async def share(self, plural: str, entity_id: str) -> None:
        """Make a row public, keeping its owners."""
        response = await self.admin.get(f"/v1/{plural}/{entity_id}/access")
        assert response.status_code == 200, response.text
        view = response.json()
        response = await self.admin.put(f"/v1/{plural}/{entity_id}/access", json={
            "owners": [owner["id"] for owner in view["owners"]], "grants": {}, "public": True, "rev": view["rev"],
        })
        assert response.status_code == 200, response.text

    async def create(self, plural: str, body: dict) -> None:
        response = await self.admin.post(f"/v1/{plural}", json=body)
        assert response.status_code == 201, response.text
        await self.share(plural, body["id"])

    async def add_profile(self, model: str) -> str:
        profile = profile_id_for(PROVIDER, model)
        await self.create("model_profiles", {
            "id": profile, "description": "Scripted model", "provider_id": PROVIDER, "model_name": model,
            "context_length": 32000,
        })
        return profile

    async def add_agent(self, agent_id: str, model: str, tools: list[str], prompt: str) -> str:
        """An agent on its own scripted model; returns the model profile id."""
        profile = await self.add_profile(model)
        await self.create("agents", {
            "id": agent_id, "description": "Runbook journey agent", "model": {"profile_id": profile},
            "tools": tools, "system_prompt": [prompt], "max_tool_turns": 8,
        })
        return profile

    async def add_driver(self, agent_id: str, model: str, tools: list[str] | None = None) -> None:
        """The agent whose sessions `stage` starts."""
        self.driver_id, self.driver_model = agent_id, model
        await self.add_agent(agent_id, model, tools or ["system__call_tool"], "Make the one requested call.")

    async def seed(self) -> None:
        response = await self.admin.post("/v1/setup/seed")
        assert response.status_code == 200, response.text

    async def gate(self, toolset: str, *names: str) -> None:
        """Turn approval on: no tool is gated by default, and this instance's rows need no restoring."""
        for name in names:
            await enable_gate(self.admin, toolset, name)

    async def add_user(self, name: str) -> Person:
        account = {"username": name, "password": PASSWORD, "role": "user"}
        response = await self.admin.post("/v1/admin/users", json=account)
        assert response.status_code == 201, response.text
        user_id = response.json()["id"]
        client = await self._stack.enter_async_context(httpx.AsyncClient(base_url=self.base, timeout=10))
        response = await client.post("/v1/auth/login", json={"username": name, "password": PASSWORD})
        assert response.status_code == 200, response.text
        status = (await client.get("/v1/auth/status")).json()
        assert status["role"] == "user" and status["principal"]["user_id"] == user_id, status
        assert status["default_workspace_id"], status
        return Person(user_id, status["default_workspace_id"], client)

    async def allow(self, tools: set[str]) -> None:
        """Expose exactly these tools over MCP."""
        exposure = {"enabled": True, "mode": "allowlist", "allowed_tools": sorted(tools)}
        response = await self.admin.put("/v1/mcp_exposure", json=exposure)
        assert response.status_code in (200, 204), response.text

    async def mcp(self, client: httpx.AsyncClient) -> Mcp:
        cookie = "; ".join(f"{item.name}={item.value}" for item in client.cookies.jar)
        # The SDK transport is httpx2: an httpx.Timeout is taken for a number and fails before the first connection.
        http = await self._stack.enter_async_context(
            create_mcp_http_client(headers={"Cookie": cookie}, timeout=httpx2.Timeout(15))
        )
        transport = streamable_http_client(f"{self.base}/v1/mcp/", http_client=http)
        read, write = await self._stack.enter_async_context(transport)
        session = await self._stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        assert {tool.name for tool in (await session.list_tools()).tools} == META_TOOLS
        return Mcp(session)

    async def default_access(self, person: Person) -> dict:
        """The access block of the person's default workspace, which must exist on disk."""
        response = await person.client.get(f"/v1/workspaces/{person.workspace}")
        assert response.status_code == 200 and response.json()["is_default"] is True, response.text
        assert (self.root / "workspaces" / person.workspace).is_dir()
        return response.json()["access"]

    async def start(self, person: Person, agent_id: str, instructions: str, workspace: str | None = None) -> str:
        response = await person.client.post(f"/v1/workspaces/{workspace or person.workspace}/sessions", json={
            "binding": {"kind": "agent", "agent_id": agent_id}, "initial_instructions": instructions,
            "auto_start": True, "autonomous": True,
        })
        assert response.status_code == 201, response.text
        return response.json()["id"]

    async def completed(self, person: Person, session_id: str) -> dict:
        """The session row once it is done; it must run as `person`, a plain user."""

        async def finished() -> dict | None:
            response = await person.client.get(f"/v1/sessions/{session_id}")
            assert response.status_code == 200, response.text
            row = response.json()
            assert row["initiated_by"]["user_id"] == person.user_id and row["initiated_by"]["role"] == "user", row
            assert row["ended_reason"] not in {"failed", "cancelled"}, row
            return row if row["turn_status"] == "idle" and row["ended_reason"] == "completed" else None

        return await until(finished, f"session {session_id} never completed")

    async def messages(self, client: httpx.AsyncClient, session_id: str) -> list[dict]:
        response = await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 200})
        assert response.status_code == 200, response.text
        return response.json()["items"]

    async def stage(
        self, person: Person, label: str, tool: str, arguments: dict, *, policy_id: str | None = None,
        decision: str = "approved", refused: bool = False, state: Callable[[], Awaitable[Any]] | None = None,
    ) -> Any:
        """Have the driver make one call in a session `person` starts; returns what the call answered.

        With `policy_id` the call must park with exactly this card and change nothing until the administrator
        decides. With `refused` it must end in an error result and change nothing at all.
        """
        self.registry.register(self.driver_model, [ToolCallRule(label, tool, arguments)])
        before = await state() if state else None
        session_id = await self.start(person, self.driver_id, label)
        if policy_id is not None:
            await self._decide(person, session_id, label, tool, arguments, policy_id, decision, before, state)
        await self.completed(person, session_id)
        run = read_run(await self.messages(self.admin, session_id), refused_call=label if refused else None)
        assert [(c.id, c.name, c.arguments) for c in run.calls] == [
            (label, "system__call_tool", {"tool": tool, "arguments": arguments})
        ]
        reply = run.reply()
        assert [json.loads(r.output) for r in run.results if r.id == label] == [reply], run.results
        if refused and state:
            assert await state() == before, f"{label}: a refused call changed something"
        return reply

    async def _decide(self, person, session_id, label, tool, arguments, policy_id, decision, before, state) -> None:
        async def pending() -> dict | None:
            response = await self.admin.get(f"/v1/sessions/{session_id}/tool_approval/pending")
            if response.status_code == 404:
                return None
            assert response.status_code == 200, response.text
            return response.json()

        card = await until(pending, f"{label}: the call never parked for its approval")
        assert card["tool_name"] == tool.split("__", 1)[1] and card["approval_type"] == "required", card
        assert card["policy_id"] == policy_id and card["arguments"] == arguments, card
        assert card["gate_id"] and card["gate_id"] not in self._gate_ids, card
        self._gate_ids.add(card["gate_id"])
        assert person.user_id != self.admin_id  # nobody approves their own call here
        if state:
            assert await state() == before, f"{label}: something changed before the approval"
        response = await self.admin.post(f"/v1/sessions/{session_id}/tool_approval/respond", json={
            "tool_call_id": card["tool_call_id"], "gate_id": card["gate_id"], "decision": decision,
            "reason": f"{decision} for {label}",
        })
        assert response.status_code == 202 and response.json() == {"status": "accepted"}, response.text


async def gate_policy(call: Mcp, toolset: str, name: str) -> str:
    """What `system__describe_tool` tells a user about a gated tool; returns the policy id."""
    detail = await call("system__describe_tool", {"toolset_id": toolset, "tool_name": name})
    approval = detail["approval"]
    assert detail["required_role"] == "user" and approval["gated"] and approval["type"] == "required", detail
    return approval.get("policy_id")


async def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        await asyncio.to_thread(process.wait, timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        await asyncio.to_thread(process.wait, timeout=5)


@contextlib.asynccontextmanager
async def running_instance(
    root: Path, port: int, name: str, pages: tuple[str, ...], llm: tuple[ScriptRegistry, str], *,
    command: tuple[str, ...] = ("primer", "api"),
) -> AsyncIterator[Instance]:
    """Start a private server, sign its administrator in, and create the workspace and model providers.

    The child gets no `PRIMER_*` setting of the parent; its output goes to `tests/.e2e/runbooks/<name>.log`.
    """
    wiki = write_wiki(root, pages)
    config = root / "config.json"
    config.write_text(json.dumps(isolated_config(root, port)))
    env = {key: value for key, value in os.environ.items() if not key.startswith("PRIMER_")}
    env["PRIMER_WIKI_DIR"] = str(wiki)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = LOG_DIR / f"{name}.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", *command, "--config", str(config)],
            cwd=REPO, env=env, stdout=output, stderr=subprocess.STDOUT,
        )
        try:
            async with contextlib.AsyncExitStack() as stack:
                base = f"http://127.0.0.1:{port}"
                admin = await stack.enter_async_context(httpx.AsyncClient(base_url=base, timeout=10))

                async def healthy() -> bool | None:
                    assert process.poll() is None, log.read_text(errors="replace")[-6000:]
                    with contextlib.suppress(httpx.HTTPError):
                        if (await admin.get("/v1/health")).status_code == 200:
                            return True
                    return None

                await until(healthy, f"the private server never answered, see {log}", 45)
                account = {"username": "runbook-admin", "password": PASSWORD}
                for route in ("register", "login"):
                    response = await admin.post(f"/v1/auth/{route}", json=account)
                    assert response.status_code in (200, 201), response.text
                status = (await admin.get("/v1/auth/status")).json()
                assert status["role"] == "admin", status
                instance = Instance(base, root, admin, status["principal"]["user_id"], llm, stack)
                await instance.create("workspace_providers", {
                    "id": "runbook-local", "provider": "local",
                    "config": {"kind": "local", "root_path": str(root / "workspaces")},
                })
                await instance.create("workspace_templates", {
                    "id": TEMPLATE, "description": "Runbook journey template", "provider_id": "runbook-local",
                    "backend": {"kind": "local"},
                })
                await instance.create("llm_providers", {
                    "id": PROVIDER, "provider": "openchat", "config": {"url": llm[1], "flavor": "lmstudio"},
                    "limits": {"max_concurrency": 2},
                })
                yield instance
        finally:
            await _stop(process)
