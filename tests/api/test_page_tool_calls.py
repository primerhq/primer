"""A page calls a tool: as its viewer, only what they allowed, and what needs approval only once they said yes."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from primer.model.access import Access
from primer.model.collection import Collection
from primer.model.graph import Graph
from primer.model.page_artifact import NeedEverything, NeedTool, PageArtifact
from primer.model.tool_approval import ApproverSpec, RequiredApprovalConfig, ToolApprovalPolicy, ToolApprovalRecord
from primer.model.user import User
from primer.model.workspace import Workspace
from primer.model.workspace_session import WorkspaceSession
from tests._support.page_runs import let_sessions_start
from tests.api.test_artifact_gate import (  # noqa: F401  (two are fixtures, used by name)
    People,
    _allowed_pass,
    _call,
    _json,
    _refusal,
    app,
    people,
)

CREATE = "system__create_collection"
SLEEP = "workspace_ext__sleep"
MADE = {"entity": {"id": "made", "description": "Made by a page"}}


async def _tool(app: FastAPI, token: str, tool: str, arguments: dict[str, Any], **more: Any) -> httpx.Response:  # noqa: F811
    return await _call(app, token, "POST", "/v1/page/tool", json={"tool": tool, "arguments": arguments, **more})


async def _made(app: FastAPI) -> Collection | None:  # noqa: F811
    return await app.state.storage_provider.get_storage(Collection).get("made")


async def _approval_needed(app: FastAPI, approvers: ApproverSpec | None = None) -> None:  # noqa: F811
    await app.state.storage_provider.get_storage(ToolApprovalPolicy).create(ToolApprovalPolicy(
        id="ask-first", toolset_id="system", tool_name="create_collection", approval=RequiredApprovalConfig(), approvers=approvers,
    ))


async def _asked(app: FastAPI, client: httpx.AsyncClient) -> tuple[PageArtifact, str, dict[str, Any]]:  # noqa: F811
    """A page whose call waits for its viewer's yes."""
    await _approval_needed(app)
    page, token = await _allowed_pass(app, client, NeedTool(id=CREATE))
    got = await _tool(app, token, CREATE, MADE)
    assert got.status_code == 202, got.text
    return page, token, got.json()


async def _say(client: httpx.AsyncClient, page_id: str, asked: dict[str, Any], *, approved: bool, **other: Any) -> httpx.Response:
    answer = {"challenge": asked["challenge"], "arguments": asked["arguments"], "approved": approved, **other}
    return await client.post(f"/a/_approve/{page_id}", json=answer)


async def _give_bob_a_workspace(app: FastAPI) -> None:  # noqa: F811
    sp = app.state.storage_provider
    first = await sp.get_storage(Workspace).get("ws-1")
    await sp.get_storage(Workspace).create(first.model_copy(update={"id": "ws-bob", "access": Access(owners=["bob"])}))
    users = sp.get_storage(User)
    await users.update((await users.get("bob")).model_copy(update={"default_workspace_id": "ws-bob"}))


async def _session(app: FastAPI, session_id: str) -> WorkspaceSession:  # noqa: F811
    row = await app.state.storage_provider.get_storage(WorkspaceSession).get(session_id)
    assert row is not None
    return row


async def test_a_tool_runs_as_the_viewer_and_its_answer_comes_back(app: FastAPI, people: People) -> None:  # noqa: F811
    _, token = await _allowed_pass(app, people.bob, NeedTool(id=CREATE))

    got = await _tool(app, token, CREATE, MADE)

    assert (got.status_code, got.json()["is_error"]) == (200, False), got.text
    assert "made" in got.json()["output"]
    made = await _made(app)
    assert made is not None and made.access.owners == ["bob"]


async def test_the_old_name_of_a_toolset_is_the_same_tool(app: FastAPI, people: People) -> None:  # noqa: F811
    _, token = await _allowed_pass(app, people.bob, NeedTool(id=f"_{CREATE}"))
    assert (await _tool(app, token, CREATE, MADE)).status_code == 200
    assert (await _tool(app, token, f"_{CREATE}", MADE)).status_code == 200


async def test_a_tool_the_viewer_may_not_use_fails_and_says_so(app: FastAPI, people: People) -> None:  # noqa: F811
    _, token = await _allowed_pass(app, people.bob, NeedTool(id="system__list_llm_providers"))

    got = await _tool(app, token, "system__list_llm_providers", {})

    assert (got.status_code, got.json()["is_error"]) == (200, True), got.text
    assert "admin" in got.json()["output"]


async def test_a_tool_the_page_did_not_ask_for_does_not_run(app: FastAPI, people: People) -> None:  # noqa: F811
    _, token = await _allowed_pass(app, people.bob, NeedTool(id="misc__calculate"))

    got = await _tool(app, token, CREATE, MADE)

    assert _refusal(got) == (403, "missing-item")
    assert got.json()["extensions"]["missing"] == _json([NeedTool(id=CREATE)])
    assert await _made(app) is None


@pytest.mark.parametrize("name", ["system__call_tool", "_system__call_tool"])
async def test_a_page_names_the_tool_itself(app: FastAPI, people: People, name: str) -> None:  # noqa: F811
    """A tool that calls another one would hide from the viewer what runs. Its toolset has an old name too."""
    _, token = await _allowed_pass(app, people.bob, NeedEverything())

    got = await _tool(app, token, name, {"tool": CREATE, "arguments": MADE})

    assert _refusal(got) == (403, "not-allowed")
    assert await _made(app) is None


async def test_only_a_page_calls_tools_this_way(app: FastAPI, people: People) -> None:  # noqa: F811
    got = await people.ann.post("/v1/page/tool", json={"tool": CREATE, "arguments": MADE})

    assert got.status_code == 403, got.text
    assert await _made(app) is None


async def test_what_needs_approval_runs_once_the_viewer_said_yes_and_only_once(app: FastAPI, people: People) -> None:  # noqa: F811
    page, _, asked = await _asked(app, people.bob)
    assert (asked["tool"], asked["arguments"]) == (CREATE, MADE)
    assert await _made(app) is None

    yes = await _say(people.bob, page.id, asked, approved=True)

    assert (yes.status_code, yes.json()["is_error"]) == (200, False), yes.text
    made = await _made(app)
    assert made is not None and made.access.owners == ["bob"]
    for answer in (True, False):
        assert (await _say(people.bob, page.id, asked, approved=answer)).status_code == 409
    records = app.state.storage_provider.get_storage(ToolApprovalRecord)
    kept = [await records.get(record_id) for record_id, _ in await records.find_ids(None)]
    assert [(r.decision, r.decided_by, r.tool_name, r.arguments) for r in kept if r] == [("approved", "bob", "create_collection", MADE)]


async def test_a_no_is_final(app: FastAPI, people: People) -> None:  # noqa: F811
    page, _, asked = await _asked(app, people.bob)

    assert (await _say(people.bob, page.id, asked, approved=False)).status_code == 204

    assert (await _say(people.bob, page.id, asked, approved=True)).status_code == 409
    assert await _made(app) is None


async def test_a_no_counts_after_everything_was_taken_back(app: FastAPI, people: People) -> None:  # noqa: F811
    """The shell sends both at once when the viewer rejects all and stops the page, and either can be first."""
    page, _, asked = await _asked(app, people.bob)
    assert (await people.bob.delete(f"/a/_permission/{page.id}")).status_code == 204

    assert (await _say(people.bob, page.id, asked, approved=False)).status_code == 204

    records = app.state.storage_provider.get_storage(ToolApprovalRecord)
    kept = [await records.get(record_id) for record_id, _ in await records.find_ids(None)]
    assert [(record.decision, record.decided_by) for record in kept if record] == [("rejected", "bob")]


@pytest.mark.parametrize("what", ["other arguments", "another viewer", "another page", "not a question", "taken back"])
async def test_a_yes_counts_for_what_was_shown_to_whom_it_was_shown(app: FastAPI, people: People, what: str) -> None:  # noqa: F811
    page, _, asked = await _asked(app, people.bob)
    client, page_id, other = people.bob, page.id, {}
    if what == "other arguments":
        other = {"arguments": {"entity": {"id": "made", "description": "Something else"}}}
    elif what == "another viewer":
        client = people.ann
    elif what == "another page":
        page_id = "page-x"
    elif what == "not a question":
        other = {"challenge": asked["challenge"][:-2]}
    else:
        assert (await people.bob.delete(f"/a/_permission/{page.id}")).status_code == 204

    got = await _say(client, page_id, asked, approved=True, **other)

    assert got.status_code == 409, got.text
    assert await _made(app) is None


async def test_a_page_cannot_say_yes_itself(app: FastAPI, people: People) -> None:  # noqa: F811
    page, token, asked = await _asked(app, people.bob)

    got = await _call(app, token, "POST", f"/a/_approve/{page.id}", json={**asked, "approved": True})

    assert _refusal(got) == (403, "not-allowed")
    elsewhere = await people.bob.post(
        f"/a/_approve/{page.id}", headers={"Sec-Fetch-Site": "cross-site"}, json={**asked, "approved": True},
    )
    assert elsewhere.status_code == 403, "another site is not the shell"
    assert await _made(app) is None


async def test_what_somebody_else_approves_waits_in_a_session(app: FastAPI, people: People) -> None:  # noqa: F811
    let_sessions_start(app)
    await _give_bob_a_workspace(app)
    await _approval_needed(app, ApproverSpec(kind="users", users=["ann"]))
    page, token = await _allowed_pass(app, people.bob, NeedTool(id=CREATE))

    got = await _tool(app, token, CREATE, MADE)

    assert (got.status_code, list(got.json())) == (202, ["session_id", "workspace_id"]), got.text
    row = await _session(app, got.json()["session_id"])
    assert (row.workspace_id, row.name, row.metadata["graph_input"]) == ("ws-bob", page.title, MADE)
    assert row.initiated_by is not None
    assert (row.initiated_by.user_id, row.initiated_by.artifact_id) == ("bob", page.id)
    assert await _made(app) is None


async def test_a_tool_that_waits_runs_in_a_session_whose_graph_is_kept_nowhere_else(app: FastAPI, people: People) -> None:  # noqa: F811
    let_sessions_start(app)
    await _give_bob_a_workspace(app)
    _, token = await _allowed_pass(app, people.bob, NeedTool(id=SLEEP))

    got = await _tool(app, token, SLEEP, {"seconds": 5})

    assert got.status_code == 202, got.text
    row = await _session(app, got.json()["session_id"])
    assert row.binding.kind == "graph" and row.binding.graph_snapshot is not None
    assert [node.tool_id for node in row.binding.graph_snapshot.nodes if node.kind == "tool_call"] == [SLEEP]
    assert await app.state.storage_provider.get_storage(Graph).find_ids(None) == []


async def test_a_reader_of_the_pages_workspace_runs_no_tool_there(app: FastAPI, people: People) -> None:  # noqa: F811
    let_sessions_start(app)
    _, token = await _allowed_pass(app, people.bob, NeedTool(id=SLEEP))

    got = await _tool(app, token, SLEEP, {"seconds": 5}, workspace="artifact")

    assert got.status_code == 403, got.text
    assert await app.state.storage_provider.get_storage(WorkspaceSession).find_ids(None) == []
