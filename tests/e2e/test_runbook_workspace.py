"""The manage-a-workspace runbook, followed by a plain user through the MCP tools on a private server."""

from __future__ import annotations

import json

import pytest

from tests._support.mock_llm import Rule
from tests._support.runbook_instance import page_body, read_run, running_instance

PAGE = "runbooks/manage-a-workspace"
WRITES = ("create_workspace", "write_workspace_file", "create_workspace_session", "delete_workspace")
ALLOWED = {
    "system__wiki_read", "system__describe_tool", "system__get_agent", "system__list_model_profile_choices",
    *["workspaces__" + name for name in (
        *WRITES, "list_workspace_templates", "get_workspace_template", "list_workspaces", "get_workspace",
        "list_workspace_files", "read_workspace_file", "get_workspace_log", "get_workspace_session",
        "read_workspace_session_messages",
    )],
}


class FileAnswerRule(Rule):
    """The answer is built from the real file read; the bytes are never in the prompt or in this rule."""

    def matches(self, request: dict) -> bool:
        last = next((m for m in reversed(request.get("messages", [])) if m.get("role") == "tool"), {})
        if last.get("tool_call_id") != "file_read":
            return False
        value = json.loads(last["content"])
        assert value["path"] == "notes/welcome.txt" and value["encoding"] == "text", value
        assert isinstance(value["content"], str) and value["content"], value
        assert value["size_bytes"] == len(value["content"].encode()), value
        self.emit_text = "FILE-ANSWER:" + value["content"]
        return True


class AfterWikiRule(Rule):
    def matches(self, request: dict) -> bool:
        last = next((m for m in reversed(request.get("messages", [])) if m.get("role") == "tool"), {})
        return last.get("tool_call_id") == "wiki_read" and super().matches(request)


@pytest.mark.asyncio
async def test_user_follows_the_workspace_runbook_through_mcp_tools(mock_llm, unique_suffix, tmp_path, unused_tcp_port):
    registry, _ = mock_llm
    target = f"runbook-workspace-{unique_suffix}"
    model = f"runbook-reader-{unique_suffix}"
    payload = f"Runbook café {unique_suffix}\n"
    registry.register(model, [
        FileAnswerRule(),
        AfterWikiRule(emit_tool="system__call_tool", emit_args={
            "toolset_id": "workspaces", "tool_name": "read_workspace_file",
            "arguments": {"workspace_id": target, "path": "notes/welcome.txt", "encoding": "text"},
        }, emit_tool_call_id="file_read"),
        Rule(when_tool_result=False, emit_tool="system__wiki_read", emit_args={"path": PAGE},
             emit_tool_call_id="wiki_read"),
    ])

    async with running_instance(tmp_path, unused_tcp_port, "workspace", (PAGE,), mock_llm) as server:
        profile = await server.add_agent(
            "runbook-reader", model,
            ["system__wiki_read", "system__call_tool", "workspaces__read_workspace_file"],
            "Read the workspace runbook, then the requested file. Answer from the actual read result.",
        )
        await server.seed()
        person = await server.add_user("runbook-user")
        await server.allow(ALLOWED)
        default_before = await server.default_access(person)
        call = await server.mcp(person.client)
        assert await call.catalogue() == ALLOWED

        wiki = await call("system__wiki_read", {"path": PAGE})
        assert wiki["path"] == PAGE and page_body(PAGE) in wiki["body"], wiki
        templates = await call("workspaces__list_workspace_templates", {"limit": 200})
        assert "runbook-template" in {row["id"] for row in templates["items"]}
        template = await call("workspaces__get_workspace_template", {"id": "runbook-template"})
        assert template["provider_id"] == "runbook-local"
        assert (await call("system__get_agent", {"id": "runbook-reader"}))["model"]["profile_id"] == profile
        choices = await call("system__list_model_profile_choices", {"limit": 200})
        assert profile in {row["id"] for row in choices["items"]}, choices
        listed = await call("workspaces__list_workspaces", {"limit": 200})
        assert target not in {row["id"] for row in listed["items"]}
        for name in WRITES:
            gate = await call("system__describe_tool", {"toolset_id": "workspaces", "tool_name": name})
            assert gate["scoped_id"] == "workspaces__" + name and gate["approval"] == {"gated": False}, gate

        created = await call("workspaces__create_workspace", {"id": target, "template_id": "runbook-template"})
        assert created["id"] == target and created["access"]["owners"] == [person.user_id], created
        stored = await person.client.get(f"/v1/workspaces/{target}")
        assert stored.status_code == 200 and stored.json()["access"]["owners"] == [person.user_id], stored.text
        readback = await call("workspaces__get_workspace", {"id": target})
        assert readback["template_snapshot"]["id"] == "runbook-template"
        assert readback["access"]["owners"] == [person.user_id]
        files = await call("workspaces__list_workspace_files", {
            "workspace_id": target, "path": ".", "recursive": False, "limit": 20,
        })
        assert "items" in files and not files.get("truncated", False)
        written = await call("workspaces__write_workspace_file", {
            "workspace_id": target, "path": "notes/welcome.txt", "content": payload, "encoding": "text",
        })
        assert written["size_bytes"] == len(payload.encode())
        read = await call("workspaces__read_workspace_file", {
            "workspace_id": target, "path": "notes/welcome.txt", "encoding": "text",
        })
        assert read["content"] == payload and read["size_bytes"] == len(payload.encode())
        assert (tmp_path / "workspaces" / target / "notes/welcome.txt").read_bytes() == payload.encode()
        history = await call("workspaces__get_workspace_log", {"workspace_id": target, "limit": 10})
        assert isinstance(history["commits"], list)  # the state repository's history, not a commit per file write

        started = await call("workspaces__create_workspace_session", {
            "workspace_id": target, "binding": {"kind": "agent", "agent_id": "runbook-reader"},
            "initial_instructions": "Read notes/welcome.txt and report its contents. Do not write files.",
            "auto_start": True, "autonomous": True,
        })
        session_id = started["id"]
        await server.completed(person, session_id)
        session = await call("workspaces__get_workspace_session", {"workspace_id": target, "session_id": session_id})
        assert session["info"]["binding"]["agent_id"] == "runbook-reader"
        messages = await call("workspaces__read_workspace_session_messages", {
            "workspace_id": target, "session_id": session_id, "limit": 200,
        })
        assert read_run(messages["items"]).answer == "FILE-ANSWER:" + payload
        results = {
            message["tool_call_id"]: json.loads(message["content"])
            for request in registry.requests if request.get("model") == model
            for message in request.get("messages", []) if message.get("role") == "tool"
        }
        assert results["wiki_read"]["path"] == PAGE and page_body(PAGE) in results["wiki_read"]["body"]
        assert results["file_read"]["content"] == payload

        # The request explicitly asks to destroy this disposable workspace and no other.
        assert await call("workspaces__delete_workspace", {"id": target}) == {"deleted": True, "id": target}
        gone = await call("workspaces__get_workspace", {"id": target}, error="tool_failed")
        assert json.loads(gone)["type"] == "not-found", gone
        assert (await person.client.get(f"/v1/workspaces/{target}")).status_code == 404
        assert not (tmp_path / "workspaces" / target).exists()
        assert (await person.client.get(f"/v1/sessions/{session_id}")).status_code == 404
        after = await call("workspaces__list_workspaces", {"limit": 200})
        assert after["total"] == len(after["items"]), after
        assert target not in {row["id"] for row in after["items"]}
        default_row = next(row for row in after["items"] if row["id"] == person.workspace)
        assert default_row["is_default"] is True and default_row["access"] == default_before
        assert await server.default_access(person) == default_before
