"""Journey: the session audit's raw read (session audit view, task 5).

The audit view is the messages route's RAW read: the whole file, every
record and every history line, in file order. A hard compaction and an
agent switch both APPEND their marker and never delete the span the
marker folds, so the audit still shows the folded rows, the tool turn,
and both markers. The contrast is the same log through the ``visible``
walk, where the folded span collapses to its marker: a raw read that
folds is a transcript, not an audit.

The second half is the node thread route: a graph run's agent node
thread reads back through
``GET /v1/graphs/{gid}/runs/{rid}/nodes/{nid}/messages`` exactly as the
executor recorded it, the node's input message first, with the node's
context edits beside it.

In-process app with fake storage; no live server. PRIMER_RUN_E2E=1
lifts the default skip.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from primer.api.app import create_test_app
from primer.model.agent import Agent, AgentModel
from primer.model.chat import Done, TextDelta
from primer.model.graph import Graph
from primer.model.workspace_session import (
    AgentSessionBinding,
    GraphSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from tests.api.conftest import fake_provider_registry  # noqa: F401
from tests.conftest import _FakeStorageProvider  # noqa: F401

WID = "ws-audit"
AGENT_A = "ag-audit-a"
AGENT_B = "ag-audit-b"
GID = "g-audit"
RUN = "run-audit"
NODE = "step"
TOOL = "audit_probe"
NODE_INPUT = "the node's input message"
SUMMARY = "the story so far"


class _FakeWorkspace:
    state_path = ".state"

    def __init__(self) -> None:
        self._files: dict[str, bytes] = {}

    def write(self, path: str, content: str) -> None:
        self._files[path] = content.encode("utf-8")

    def read(self, path: str) -> str:
        return self._files.get(path, b"").decode("utf-8")

    async def read_file(self, path: str) -> bytes:
        if path not in self._files:
            from primer.model.except_ import NotFoundError

            raise NotFoundError(f"{path!r} not found")
        return self._files[path]

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        path = f"{self.state_path}/sessions/{session_id}/messages.jsonl"
        self._files[path] = self._files.get(path, b"") + line


class _StubLLM:
    """Enough LLM for force_compact: a token count and a scripted summary."""

    def __init__(self, summary: str = SUMMARY) -> None:
        self._summary = summary

    async def count_tokens(self, *args, **kwargs) -> int:
        return 10_000

    def stream(self, *, model, messages, **kwargs):
        return self._stream_impl()

    async def _stream_impl(self):
        yield TextDelta(index=0, text=self._summary)
        yield Done(stop_reason="stop", raw_reason="stop")

    async def aclose(self) -> None:
        return None


def _rec(seq: int, kind: str, **payload: Any) -> str:
    return json.dumps({"seq": seq, "kind": kind, "payload": payload,
                       "created_at": "2026-12-09T00:00:00+00:00"})


def _msg(role: str, part: dict) -> str:
    return json.dumps({"role": role, "parts": [part]})


# A turn in which the session ran a tool, dual-written the way the
# executor writes it: every modern record with its history counterpart.
_TOOL_TURN = [
    _rec(1, "user_input", text="run the probe"),
    _msg("user", {"type": "text", "text": "run the probe"}),
    _rec(2, "tool_call", id="call-audit-1", name=TOOL,
         arguments={"target": "audit"}),
    _msg("assistant", {"type": "tool_call", "id": "call-audit-1",
                       "name": TOOL, "arguments": {"target": "audit"}}),
    _rec(3, "tool_result", call_id="call-audit-1", output="ok", error=False),
    _msg("tool", {"type": "tool_result", "id": "call-audit-1",
                  "output": "ok", "error": False}),
    _rec(4, "assistant_token", text="the probe says ok"),
    _msg("assistant", {"type": "text", "text": "the probe says ok"}),
    _rec(5, "done"),
]


@pytest.fixture
def app(fake_storage_provider, fake_provider_registry) -> FastAPI:
    return create_test_app(
        storage_provider=fake_storage_provider,
        provider_registry=fake_provider_registry,
        start_chat_worker=False,
    )


@pytest_asyncio.fixture
async def client(app: FastAPI):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://t",
    ) as c:
        try:
            await c.post(
                "/v1/auth/register",
                json={"username": "testuser", "password": "testpassword"},
            )
        except Exception:  # noqa: BLE001
            pass
        yield c


async def _seed(app: FastAPI, sid: str) -> _FakeWorkspace:
    """The session row, its agents, and its tool-turn log."""
    sp = app.state.storage_provider
    for aid in (AGENT_A, AGENT_B):
        if await sp.get_storage(Agent).get(aid) is None:
            await sp.get_storage(Agent).create(
                Agent(id=aid, description=aid,
                      model=AgentModel(profile_id="p--m"), tools=[],
                      system_prompt=[]),
            )
    if await sp.get_storage(WorkspaceSession).get(sid) is None:
        await sp.get_storage(WorkspaceSession).create(
            WorkspaceSession(
                id=sid, workspace_id=WID,
                binding=AgentSessionBinding(agent_id=AGENT_A),
                status=SessionStatus.WAITING,
                created_at=datetime.now(UTC),
                turn_status="idle",
                last_seq=5,
            ),
        )
    ws = _FakeWorkspace()
    ws.write(f".state/sessions/{sid}/messages.jsonl",
             "\n".join(_TOOL_TURN) + "\n")

    async def _get(wid):
        return ws if wid == WID else None

    app.state.workspace_registry.get_workspace = _get  # type: ignore[assignment]
    return ws


def _scripted_summariser(app: FastAPI, monkeypatch) -> None:
    """Point the compaction's model resolution at the scripted stub."""
    from primer.model_profile.resolver import ResolvedModel

    stub = _StubLLM()

    async def _get_llm(_provider_id):
        return stub

    app.state.provider_registry.get_llm = _get_llm  # type: ignore[assignment]

    async def _resolve(*_a, **_k):
        return ResolvedModel(
            profile_id="p--m", provider_id="prov", model_name="m",
            context_length=128_000, config={},
        )

    monkeypatch.setattr(
        "primer.model_profile.resolve_model", _resolve, raising=False,
    )


@pytest.mark.asyncio
class TestSessionAuditJourney:
    async def test_compacted_and_switched_session_stays_raw_in_the_audit_read(
        self, client: AsyncClient, app: FastAPI, monkeypatch,
    ) -> None:
        """The audit lists every record the session ever wrote: the tool
        turn, the compaction marker, the agent marker, and the rows the
        marker folds away are still fetchable behind them."""
        ws = await _seed(app, "au-1")
        _scripted_summariser(app, monkeypatch)

        r = await client.post(f"/v1/workspaces/{WID}/sessions/au-1/compact")
        assert r.status_code == 200, r.text
        marker = r.json()
        assert SUMMARY in marker["summary"]
        marker_seq = marker["compaction_marker_seq"]

        r = await client.post(
            f"/v1/workspaces/{WID}/sessions/au-1/binding",
            json={"kind": "agent", "agent_id": AGENT_B},
        )
        assert r.status_code == 200, r.text

        # The audit read: raw, the whole file, in file order.
        r = await client.get("/v1/sessions/au-1/messages")
        assert r.status_code == 200, r.text
        raw = r.json()
        # Nine seeded lines + the two appended markers; the reader
        # reconciles the dual-written opening user line into one row, so
        # the file's ten live lines come back as ten items.
        assert raw["total"] == 10, raw
        kinds = [i["kind"] for i in raw["items"] if "kind" in i]
        assert kinds == [
            "user_input", "tool_call", "tool_result", "assistant_token",
            "done", "compaction_marker", "agent_marker",
        ], kinds
        # The folded span is still there, record for record: the tool turn
        # the marker now stands in for is exactly what the audit shows.
        folded = [i for i in raw["items"]
                  if i.get("kind") in ("user_input", "tool_call", "tool_result")]
        assert [i["seq"] for i in folded] == [1, 2, 3]
        assert next(i["payload"]["name"] for i in folded
                    if i["kind"] == "tool_call") == TOOL
        cm = next(i for i in raw["items"]
                  if i.get("kind") == "compaction_marker")
        assert cm["seq"] == marker_seq
        assert SUMMARY in cm["payload"]["summary"]
        assert cm["payload"]["replaced_to_seq"] == 5
        am = next(i for i in raw["items"] if i.get("kind") == "agent_marker")
        assert am["seq"] == marker_seq + 1
        assert am["payload"]["from_binding"]["agent_id"] == AGENT_A
        assert am["payload"]["to_binding"]["agent_id"] == AGENT_B
        assert am["payload"]["binding_epoch"] == 1
        # The history lines ride along too: the raw read serves the file.
        assert sum(1 for i in raw["items"] if "role" in i) == 3
        # The file on disk agrees: append-only, nothing deleted.
        file_lines = [json.loads(line) for line in
                      ws.read(".state/sessions/au-1/messages.jsonl").splitlines()]
        assert len(file_lines) == 11

        # The contrast: the same log through the visible walk folds the
        # span to its marker, so a raw read that folded would not be an
        # audit at all.
        r = await client.get("/v1/sessions/au-1/messages",
                             params={"visible": "true"})
        assert r.status_code == 200, r.text
        visible = r.json()
        assert visible["total"] == 2, visible
        assert [i["kind"] for i in visible["items"]] == [
            "compaction_marker", "agent_marker",
        ]

    async def test_the_node_thread_reads_back_with_the_input_message_first(
        self, client: AsyncClient, app: FastAPI,
    ) -> None:
        """A graph run's agent node thread comes back through the node
        route exactly as the executor recorded it: the node's input
        message first, the tool round-trip in order, the node's context
        edits beside it."""
        sp = app.state.storage_provider
        if await sp.get_storage(Graph).get(GID) is None:
            await sp.get_storage(Graph).create(
                Graph(id=GID, description="audit journey graph"),
            )
        if await sp.get_storage(WorkspaceSession).get(RUN) is None:
            await sp.get_storage(WorkspaceSession).create(
                WorkspaceSession(
                    id=RUN, workspace_id=WID,
                    binding=GraphSessionBinding(graph_id=GID),
                    status=SessionStatus.WAITING,
                    created_at=datetime.now(UTC),
                    turn_status="idle",
                    last_seq=0,
                ),
            )
        ws = _FakeWorkspace()
        node_lines = [
            _msg("user", {"type": "text", "text": NODE_INPUT}),
            _msg("assistant", {"type": "tool_call", "id": "n-call-1",
                               "name": TOOL, "arguments": {"target": "audit"}}),
            _msg("tool", {"type": "tool_result", "id": "n-call-1",
                          "output": "ok", "error": False}),
            _msg("assistant", {"type": "text", "text": "the node's answer"}),
        ]
        ws.write(f".state/graphs/{RUN}/nodes/{NODE}/messages.jsonl",
                 "\n".join(node_lines) + "\n")
        edits = [{
            "kind": "soft_compaction",
            "summary": "the node's head folded",
            "replaced_from_seq": 1,
            "replaced_to_seq": 2,
        }]
        ws.write(f".state/graphs/{RUN}/nodes/{NODE}/context_edits.json",
                 json.dumps(edits))

        async def _get(wid):
            return ws if wid == WID else None

        app.state.workspace_registry.get_workspace = _get  # type: ignore[assignment]

        r = await client.get(f"/v1/graphs/{GID}/runs/{RUN}/nodes/{NODE}/messages")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["total"] == 4
        assert body["context_edits"] == edits
        first = body["items"][0]
        assert first["index"] == 0
        assert first["message"]["role"] == "user"
        assert first["message"]["parts"] == [
            {"type": "text", "text": NODE_INPUT},
        ]
        second = body["items"][1]
        assert second["index"] == 1
        assert second["message"]["parts"][0]["name"] == TOOL
