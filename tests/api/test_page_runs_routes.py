"""A page runs agents and graphs: as its viewer, where it may, and only that page and that viewer reach the run."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, NamedTuple

import httpx
import pytest
from fastapi import FastAPI

from primer.api._app_middleware import _GZipExceptMcp
from primer.model.access import Access
from primer.model.agent import Agent, AgentModel
from primer.model.except_ import NotFoundError
from primer.model.graph import Graph, _BeginNode, _EndNode, _StaticEdge, _ToolCallNode
from primer.model.page_artifact import NeedAgent, PageArtifact
from primer.model.principal import PrincipalRef
from primer.model.user import User
from primer.model.workspace import Workspace
from primer.model.workspace_session import (
    AgentSessionBinding,
    GraphSessionBinding,
    LastTurnError,
    SessionStatus,
    WorkspaceSession,
)
from primer.tap.router import WorkspaceTapRouter
from tests._support.page_runs import RunRegistry, let_sessions_start
from tests._support.segmented_io import ListsFiles
from tests.api.test_artifact_gate import (  # noqa: F401  (two are fixtures, used by name)
    People,
    _allowed_pass,
    _call,
    _refusal,
    app,
    people,
)
from tests.api.test_workspace_tap_sse import _SSEConnection

RUNS = "/v1/page/runs"
REPORT = {"run": {"kind": "agent", "id": "report"}, "input": "last week, please"}
GATE = "1" * 32
#: What runs one tool for a page.
ONE_TOOL = Graph(
    id="page-tool-1", description="One call.",
    nodes=[_BeginNode(id="begin"), _ToolCallNode(id="call", tool_id="system__ask_user"), _EndNode(id="end")],
    edges=[_StaticEdge(from_node="begin", to_node="call"), _StaticEdge(from_node="call", to_node="end")],
)


class World(NamedTuple):
    """Bob looks at Ann's page, which may run the agent "report". He owns the workspace "ws-bob" and reads Ann's "ws-1"."""

    app: FastAPI
    registry: RunRegistry
    page: PageArtifact
    token: str

    async def call(self, method: str, path: str, **more: Any) -> httpx.Response:
        return await _call(self.app, self.token, method, f"{RUNS}{path}", **more)

    @property
    def sessions(self) -> Any:
        return self.app.state.storage_provider.get_storage(WorkspaceSession)

    async def seed(self, **fields: Any) -> WorkspaceSession:
        """A run of the page as it stands at some moment."""
        row = {
            "id": "ses-1", "workspace_id": "ws-bob", "binding": AgentSessionBinding(agent_id="report"), "status": SessionStatus.WAITING,
            "created_at": datetime.now(UTC), "turn_no": 1, "initiated_by": _by("bob", self.page.id), **fields,
        }
        return await self.sessions.create(WorkspaceSession(**row))

    def says(self, *records: tuple[str, dict[str, Any]]) -> None:
        """What stands in the log of the run."""
        self.registry.workspace("ws-bob").lines["ses-1"] = [
            json.dumps({"seq": seq, "kind": kind, "payload": payload, "created_at": "2026-01-01T00:00:00Z"}).encode()
            for seq, (kind, payload) in enumerate(records, start=1)
        ]


def _by(name: str, page: str | None) -> PrincipalRef:
    return PrincipalRef(type="user", id=name, display=name, role="user", source="internal", user_id=name, artifact_id=page)


def _asks(tool: str, **more: Any) -> dict[str, Any]:
    """The run waits for a person."""
    key = f"{'tool_approval' if tool == '_approval' else 'ask_user'}:ses-1:call-1"
    metadata = {"gate_id": GATE, "prompt": "Which week?", "original_call": {"id": "call-1", "name": "send", "arguments": {}}, **more}
    return {
        "status": SessionStatus.RUNNING, "parked_status": "parked", "parked_at": datetime.now(UTC), "parked_event_key": key,
        "parked_state": {"tool_call_id": "call-1", "yielded": {"tool_name": tool, "event_key": key, "resume_metadata": metadata}},
    }


@pytest.fixture
async def world(app: FastAPI, people: People) -> World:  # noqa: F811
    registry = let_sessions_start(app)
    sp = app.state.storage_provider
    for name in ("report", "other"):
        await sp.get_storage(Agent).create(Agent(
            id=name, description=name, model=AgentModel(profile_id="p--m"), access=Access(owners=["ann"], public=True),
        ))
    first = await sp.get_storage(Workspace).get("ws-1")
    await sp.get_storage(Workspace).create(first.model_copy(update={"id": "ws-bob", "access": Access(owners=["bob"])}))
    users = sp.get_storage(User)
    await users.update((await users.get("bob")).model_copy(update={"default_workspace_id": "ws-bob"}))
    page, token = await _allowed_pass(app, people.bob, NeedAgent(id="report"))
    return World(app, registry, page, token)


async def test_a_run_works_in_the_viewers_own_workspace_as_the_viewer(world: World) -> None:
    got = await world.call("POST", "", json=REPORT)

    assert got.status_code == 201, got.text
    row = await world.sessions.get(got.json()["session_id"])
    assert (row.workspace_id, row.name, row.binding.agent_id, row.turn_status) == ("ws-bob", "Sales", "report", "claimable")
    assert (row.initiated_by.user_id, row.initiated_by.artifact_id) == ("bob", world.page.id)
    assert b"last week, please" in b"".join(world.registry.workspace("ws-bob").lines[row.id])
    assert (await world.call("GET", f"/{row.id}")).json()["status"] == "running"


async def test_a_run_works_in_the_pages_workspace_when_the_viewer_may(world: World) -> None:
    there = {**REPORT, "workspace": "artifact"}
    assert (await world.call("POST", "", json=there)).status_code == 403, "Bob only reads it"
    assert await world.sessions.find_ids(None) == []

    workspaces = world.app.state.storage_provider.get_storage(Workspace)
    first = await workspaces.get("ws-1")
    await workspaces.update(first.model_copy(update={"access": Access(owners=["ann"], grants={"bob": "full"})}))
    got = await world.call("POST", "", json=there)

    assert got.status_code == 201, got.text
    assert (await world.sessions.get(got.json()["session_id"])).workspace_id == "ws-1"


@pytest.mark.parametrize("run", [{"kind": "agent", "id": "other"}, {"kind": "graph", "id": "report"}])
async def test_a_page_runs_only_what_it_asked_for(world: World, run: dict[str, str]) -> None:
    got = await world.call("POST", "", json={"run": run, "input": "go"})

    assert _refusal(got) == (403, "missing-item")
    assert got.json()["extensions"]["missing"] == [run]
    assert await world.sessions.find_ids(None) == []


async def test_an_agent_needs_a_message(world: World) -> None:
    for nothing in (None, "  ", {"week": 1}):
        assert (await world.call("POST", "", json={**REPORT, "input": nothing})).status_code == 422


@pytest.mark.parametrize("whose", [
    {"initiated_by": _by("bob", None)},
    {"initiated_by": _by("bob", "page-x")},
    {"initiated_by": _by("ann", None)},
    {"parent_session_id": "ses-0"},
    {"workspace_id": "ws-1", "initiated_by": _by("ann", None)},
])
async def test_a_page_reaches_its_own_runs_only(world: World, whose: dict[str, Any]) -> None:
    """Not what its viewer started, not what another page did, and not what a run started in turn."""
    await world.seed(**whose, **_asks("ask_user"))

    answers = [
        await world.call("GET", "/ses-1"), await world.call("GET", "/events?run=ses-1:0"),
        await world.call("POST", "/ses-1/messages", json={"text": "go on"}), await world.call("POST", "/ses-1/stop"),
        await world.call("POST", "/ses-1/answer", json={"value": "this one"}),
    ]

    # Reading Ann's workspace is all Bob may do there, and a write says so before it says whose run it is.
    assert {got.status_code for got in answers} <= {404, 403}
    assert (answers[0].status_code, answers[1].status_code) == (404, 404)
    row = await world.sessions.get("ses-1")
    assert (row.parked_status, row.cancel_requested) == ("parked", False)


async def test_the_same_page_reaches_no_run_of_another_viewer(world: World) -> None:
    await world.seed(initiated_by=_by("ann", world.page.id))
    assert (await world.call("GET", "/ses-1")).status_code == 404


_SAID = "Sales went up."
_ANSWER = (("user_input", {"text": "go"}), ("assistant_token", {"text": _SAID}), ("done", {"stop_reason": "end_turn"}))


def _failed(code: str) -> LastTurnError:
    return LastTurnError(code=code, at=datetime(2026, 1, 1, tzinfo=UTC))


@pytest.mark.parametrize(("fields", "state"), [
    ({"status": SessionStatus.RUNNING, "turn_status": "running"}, ("running", None, None)),
    ({"turn_status": "claimable"}, ("running", None, None)),
    ({"status": SessionStatus.PAUSED}, ("running", None, None)),
    ({}, ("done", _SAID, None)),
    ({"status": SessionStatus.ENDED, "ended_reason": "completed"}, ("done", _SAID, None)),
    ({"status": SessionStatus.ENDED, "ended_reason": "cancelled"}, ("stopped", _SAID, None)),
    ({"last_turn_error": _failed("rate_limit")}, ("failed", _SAID, "rate_limit")),
    # The viewer may not use the agent's model: the turn is refused, and a park it had stays.
    ({"status": SessionStatus.PAUSED, "last_turn_error": _failed("model_profile_unusable")}, ("failed", _SAID, "model_profile_unusable")),
    (
        {"status": SessionStatus.PAUSED, "parked_status": "resumable", "last_turn_error": _failed("model_profile_unusable")},
        ("failed", _SAID, "model_profile_unusable"),
    ),
    # Told more, it is about to run again.
    (
        {"status": SessionStatus.PAUSED, "turn_status": "claimable", "last_turn_error": _failed("model_profile_unusable")},
        ("running", None, None),
    ),
    ({"status": SessionStatus.ENDED, "ended_reason": "failed", "ended_detail": "graph_failed"}, ("failed", _SAID, "graph_failed")),
])
async def test_how_far_a_run_is(world: World, fields: dict[str, Any], state: tuple[str, str | None, str | None]) -> None:
    await world.seed(**fields)
    world.says(*_ANSWER)

    got = (await world.call("GET", "/ses-1")).json()

    assert (got["status"], got["text"], got["problem"]) == state
    assert got["waiting_for"] == []


async def test_a_page_answers_what_its_run_asks(world: World) -> None:
    await world.seed(**_asks("ask_user"))
    asks = (await world.call("GET", "/ses-1")).json()
    assert asks["status"] == "waiting"
    assert [(ask["kind"], ask["prompt"], ask["gate_id"]) for ask in asks["waiting_for"]] == [("ask_user", "Which week?", GATE)]

    assert (await world.call("POST", "/ses-1/answer", json={"value": "this one", "question": "2" * 32})).status_code == 409
    assert (await world.call("POST", "/ses-1/answer", json={"value": "this one", "question": GATE})).status_code == 202

    row = await world.sessions.get("ses-1")
    assert (row.parked_status, row.turn_person.artifact_id) == ("resumable", world.page.id)
    assert (await world.call("POST", "/ses-1/answer", json={"value": "the next one"})).status_code == 409


@pytest.mark.parametrize(("binding", "item"), [
    (AgentSessionBinding(agent_id="other"), {"kind": "agent", "id": "other"}),
    (GraphSessionBinding(graph_id=ONE_TOOL.id, graph_snapshot=ONE_TOOL), {"kind": "tool", "id": "system__ask_user"}),
])
async def test_a_page_answers_only_what_it_may_run(world: World, binding: Any, item: dict[str, str]) -> None:
    """The session can have been given another agent since, and a new version of the page can ask for less."""
    await world.seed(**_asks("ask_user"), binding=binding)

    got = await world.call("POST", "/ses-1/answer", json={"value": "this one", "question": GATE})

    assert _refusal(got) == (403, "missing-item")
    assert got.json()["extensions"]["missing"] == [item]
    assert (await world.sessions.get("ses-1")).parked_status == "parked"


async def test_the_shell_learns_what_is_called_with_what_and_where(world: World) -> None:
    """The tool with its toolset, and a long number with all of its digits."""
    call = {"id": "call-1", "name": "send", "arguments": {"to": 12345678901234567890, "note": "\u00e9"}}
    await world.seed(**_asks("_approval", original_call=call, via_call_tool={"toolset_id": "mail", "tool_name": "send"}))

    got = await world.call("GET", "/ses-1")

    ask = got.json()["waiting_for"][0]
    assert (ask["prompt"], ask["workspace"]) == ("mail__send", "ws-bob")
    assert ask["arguments"] == '{\n  "to": 12345678901234567890,\n  "note": "\u00e9"\n}'
    assert "event_key" not in ask


async def test_a_page_never_approves_what_its_run_asks_for(world: World) -> None:
    await world.seed(**_asks("_approval"))
    asks = (await world.call("GET", "/ses-1")).json()
    assert (asks["status"], [a["kind"] for a in asks["waiting_for"]]) == ("waiting", ["approval"])

    assert (await world.call("POST", "/ses-1/answer", json={"value": "yes", "question": GATE})).status_code == 409
    approve = await _call(world.app, world.token, "POST", "/v1/sessions/ses-1/tool_approval/respond", json={
        "tool_call_id": "call-1", "gate_id": GATE, "decision": "approved",
    })

    assert _refusal(approve) == (403, "not-allowed")
    assert asks["waiting_for"][0]["may_decide"] is True
    assert (await world.sessions.get("ses-1")).parked_status == "parked"


async def test_the_shell_learns_that_somebody_else_has_to_approve(world: World) -> None:
    await world.seed(**_asks("_approval", approvers={"kind": "users", "users": ["ann"], "roles": []}, gate_reason="It sends mail."))
    ask = (await world.call("GET", "/ses-1")).json()["waiting_for"][0]
    assert (ask["may_decide"], ask["approvers"]["users"], ask["reason"]) == (False, ["ann"], "It sends mail.")


async def test_a_page_writes_to_its_run(world: World) -> None:
    await world.seed()
    assert (await world.call("POST", "/ses-1/messages", json={"text": "and the week before?"})).status_code == 202

    row = await world.sessions.get("ses-1")
    assert (row.turn_status, row.turn_person.artifact_id) == ("claimable", world.page.id)
    assert world.registry.workspace("ws-bob").slot("ses-1").appended == ["and the week before?"]


async def test_a_page_stops_its_run(world: World) -> None:
    await world.seed(status=SessionStatus.RUNNING, turn_status="running")
    assert (await world.call("POST", "/ses-1/stop")).status_code == 202
    assert (await world.sessions.get("ses-1")).interrupt_requested


async def test_a_run_that_waits_for_a_person_ends_when_it_is_stopped(world: World) -> None:
    await world.seed(**_asks("_approval"))
    assert (await world.call("POST", "/ses-1/stop")).status_code == 202
    assert (await world.sessions.get("ses-1")).cancel_requested


async def test_stopping_what_is_over_is_no_error(world: World) -> None:
    await world.seed(status=SessionStatus.ENDED, ended_reason="completed")
    assert (await world.call("POST", "/ses-1/stop")).status_code == 202
    assert (await world.sessions.get("ses-1")).ended_reason == "completed"


class _Log(ListsFiles):
    """The workspace as the stream reads it."""

    state_path = ".state"

    def __init__(self, lines: dict[str, list[bytes]]) -> None:
        self._lines = lines

    def _log_files(self) -> dict[str, bytes]:
        return {f".state/sessions/{sid}/messages.jsonl": b"".join(line + b"\n" for line in lines) for sid, lines in self._lines.items()}

    async def read_file(self, path: str) -> bytes:
        files = self._log_files()
        if path not in files:
            raise NotFoundError(path)
        return files[path]


@pytest.fixture
async def stream(world: World, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """The stream's reader, over what the test wrote into the log."""
    router = WorkspaceTapRouter(world.app.state.event_bus, world.sessions)
    await router.start()
    world.app.state.workspace_tap_router = router
    log = _Log(world.registry.workspace("ws-bob").lines)

    async def get_workspace(_: str) -> _Log:
        return log

    monkeypatch.setattr(world.registry, "get_workspace", get_workspace)
    yield
    await router.aclose()


async def _first_frames(world: World, count: int, runs: str) -> list[dict[str, Any]]:
    headers = {"Authorization": f"Bearer {world.token}"}
    async with _SSEConnection(world.app, f"{RUNS}/events?{runs}", cookie="", headers=headers) as stream:
        assert stream.status_code == 200
        return [frame.data for frame in await stream.read_frames(count=count)]


@pytest.mark.usefixtures("stream")
async def test_one_stream_has_what_the_page_misses_of_its_runs_and_nothing_else(world: World) -> None:
    await world.seed(last_seq=3)
    await world.seed(id="ses-2", last_seq=3)
    await world.seed(id="ses-3", initiated_by=_by("bob", None), last_seq=3)
    world.says(*_ANSWER)
    lines = world.registry.workspace("ws-bob").lines
    lines["ses-2"] = lines["ses-3"] = lines["ses-1"]

    async def seen(count: int, runs: str) -> list[tuple[str, int]]:
        return [(frame["session_id"], frame["seq"]) for frame in await _first_frames(world, count, runs)]

    assert await seen(3, "run=ses-1:0") == [("ses-1", 1), ("ses-1", 2), ("ses-1", 3)]
    assert sorted(await seen(3, "run=ses-1:2&run=ses-2:1")) == [("ses-1", 3), ("ses-2", 2), ("ses-2", 3)]


@pytest.mark.parametrize(("runs", "status"), [
    ("", 422), ("run=ses-1", 422), ("run=ses-1:x", 422), ("run=ses-1:0&run=ses-2:0", 409), ("run=ses-1:0&run=ses-9:0", 404),
])
async def test_a_stream_that_cannot_be_followed_says_so(world: World, runs: str, status: int) -> None:
    workspaces = world.app.state.storage_provider.get_storage(Workspace)
    await workspaces.create((await workspaces.get("ws-bob")).model_copy(update={"id": "ws-more"}))
    await world.seed()
    await world.seed(id="ses-2", workspace_id="ws-more")

    assert (await world.call("GET", f"/events?{runs}")).status_code == status


async def test_the_head_of_the_stream_goes_out_before_anything_happens() -> None:
    """The shell gives up its old stream a moment after the new one is open, and a browser has only a few connections."""
    sent: list[str] = []

    async def quiet(_scope: Any, _receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        assert sent == ["http.response.start"]

    async def send(message: Any) -> None:
        sent.append(message["type"])

    scope = {"type": "http", "path": f"{RUNS}/events", "headers": [(b"accept-encoding", b"gzip")]}
    await _GZipExceptMcp(quiet)(scope, None, send)
    assert sent == ["http.response.start"]
