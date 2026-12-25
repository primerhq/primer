"""The create-an-agent and create-and-run-a-graph runbooks, with real approvals, on a private server."""

from __future__ import annotations

import pytest

from primer.model.agent import Agent
from primer.model.graph import Graph
from tests._support.mock_llm import Rule
from tests._support.runbook_instance import gate_policy, page_body, read_records, running_instance

PAGES = ("runbooks/create-an-agent", "runbooks/create-and-run-a-graph")
GATED = ("create_agent", "update_agent", "create_graph", "update_graph", "delete_graph", "delete_agent")
CRUD_GATED = GATED[:4]
OPERATIONS = (*GATED[:2], "invoke_agent", *GATED[2:4], "invoke_graph", *GATED[4:])
ALLOWED = {
    "system__wiki_read", "system__describe_tool", "system__list_model_profile_choices",
    "system__get_agent", "system__find_agents", "system__get_graph", "system__find_graphs",
    *["system__" + name for name in GATED],
    *["crud__" + name for name in CRUD_GATED],
    "workspaces__create_workspace_session", "workspaces__get_workspace_session",
    "workspaces__read_workspace_session_messages", "workspaces__get_workspace",
}


class PromptAnswerRule(Rule):
    """The subject agent answers from the message it was really given."""

    def matches(self, request: dict) -> bool:
        user = next((m for m in reversed(request.get("messages", [])) if m.get("role") == "user"), {})
        text = user.get("content")
        assert isinstance(text, str) and text, user
        self.emit_text = "AGENT-ANSWER:" + text
        return True


def call_arguments(agent_id: str, graph_id: str, subject_profile: str, text: str) -> dict:
    agent = {
        "id": agent_id, "description": "Disposable subject", "model": {"profile_id": subject_profile},
        "tools": ["system__wiki_read"], "system_prompt": ["Answer the supplied message."],
        "max_tool_turns": 8, "max_output_tokens": 1024,
    }
    updated_agent = {**agent, "description": "Subject updated after approval", "max_output_tokens": 1536}
    graph = {
        "id": graph_id, "description": "Disposable graph", "max_iterations": 8,
        "nodes": [
            {"kind": "begin", "id": "begin", "input_schema": {"type": "string", "minLength": 1}},
            {"kind": "agent", "id": "answer", "agent_id": agent_id, "input_template": "{{ nodes.begin.text }}"},
            {"kind": "end", "id": "end", "output_template": "GRAPH-ANSWER:{{ nodes.answer.text }}"},
        ],
        "edges": [
            {"kind": "static", "from_node": "begin", "to_node": "answer"},
            {"kind": "static", "from_node": "answer", "to_node": "end"},
        ],
    }
    updated_graph = {**graph, "description": "Graph updated after approval", "max_iterations": 10}
    return {
        "create_agent": {"entity": agent}, "update_agent": {"id": agent_id, "entity": updated_agent},
        "invoke_agent": {"agent_id": agent_id, "prompt": text},
        "create_graph": {"entity": graph}, "update_graph": {"id": graph_id, "entity": updated_graph},
        "invoke_graph": {"graph_id": graph_id, "input": text},
        "delete_graph": {"id": graph_id}, "delete_agent": {"id": agent_id},
    }


@pytest.mark.asyncio
async def test_user_authors_and_runs_an_agent_and_a_graph_with_approvals(
    mock_llm, unique_suffix, tmp_path, unused_tcp_port,
):
    registry, _ = mock_llm
    builder_model, subject_model = (f"runbook-{kind}-{unique_suffix}" for kind in ("builder", "subject"))
    agent_id, graph_id = f"runbook-agent-{unique_suffix}", f"runbook-graph-{unique_suffix}"
    text = f"Runbook café {unique_suffix}"
    registry.register(subject_model, [PromptAnswerRule()])

    async with running_instance(tmp_path, unused_tcp_port, "agent-and-graph", PAGES, mock_llm) as server:
        await server.add_driver("runbook-author", builder_model, ["system__call_tool", "workspace_ext__invoke_graph"])
        subject_profile = await server.add_profile(subject_model)
        arguments = call_arguments(agent_id, graph_id, subject_profile, text)
        await server.seed()
        await server.gate("system", *GATED)
        await server.gate("crud", *CRUD_GATED)
        person = await server.add_user("runbook-user")
        await server.allow(ALLOWED)
        default_before = await server.default_access(person)
        call = await server.mcp(person.client)

        for page in PAGES:
            served = await call("system__wiki_read", {"path": page})
            assert served["path"] == page and page_body(page) in served["body"]
        choices = await call("system__list_model_profile_choices", {"limit": 200})
        assert subject_profile in {row["id"] for row in choices["items"]}
        policies = {name: await gate_policy(call, "system", name) for name in GATED}
        assert all(policies.values()), policies
        for name in CRUD_GATED:
            await gate_policy(call, "crud", name)

        for name in OPERATIONS:
            kind = "graph" if "graph" in name else "agent"
            target = graph_id if kind == "graph" else agent_id

            async def entity():
                response = await person.client.get(f"/v1/{kind}s/{target}")
                return response.status_code, response.json() if response.status_code == 200 else None

            status, row = await entity()
            if name.startswith("create_"):
                assert status == 404, row
            elif name in GATED:
                assert status == 200 and row["access"]["owners"] == [person.user_id], row
                if name.startswith("update_"):
                    assert row["description"] != arguments[name]["entity"]["description"]

            tool = ("workspace_ext" if name == "invoke_graph" else "system") + "__" + name
            reply = await server.stage(person, name, tool, arguments[name], policy_id=policies.get(name), state=entity)

            if name.startswith(("create_", "update_")):
                stored = await call(f"system__get_{kind}", {"id": target})
                assert stored == reply and stored["access"]["owners"] == [person.user_id]
                sent = arguments[name]["entity"]
                expected = (Graph if kind == "graph" else Agent).model_validate(sent).model_dump(mode="json")
                assert all(stored[key] == expected[key] for key in sent), stored
            elif name == "invoke_agent":
                assert reply == {"output": "AGENT-ANSWER:" + text}, reply
            elif name == "invoke_graph":
                assert reply == {"output": "GRAPH-ANSWER:AGENT-ANSWER:" + text}, reply
                bound = await call("workspaces__create_workspace_session", {
                    "workspace_id": person.workspace, "binding": {"kind": "graph", "graph_id": graph_id},
                    "graph_input": text, "auto_start": True, "autonomous": True,
                })
                await server.completed(person, bound["id"])
                transcript = await call("workspaces__read_workspace_session_messages", {
                    "workspace_id": person.workspace, "session_id": bound["id"], "limit": 200,
                })
                records, _ = read_records(transcript["items"])
                tokens = [r for r in records if r["kind"] == "assistant_token"]
                end = [r for r in tokens if r["payload"].get("end_node_id") == "end"]
                assert end and end[-1]["payload"]["text"] == reply["output"], records
                assert any(r["kind"] == "done" and r["payload"].get("graph_end") for r in records)
                assert not any(r["kind"] in {"error", "cancelled"} for r in records)
            else:
                assert reply == {"deleted": True, "id": target}, reply
                assert (await entity())[0] == 404
                found = await call(f"system__find_{kind}s", {"predicate": {
                    "kind": "predicate", "left": {"kind": "field", "name": "id"}, "op": "=",
                    "right": {"kind": "value", "value": target},
                }})
                assert found["items"] == [], found

        assert await server.default_access(person) == default_before
