"""REST tests for POST /v1/workspaces/{wid}/sessions/{sid}/rewind.

S1 P2 Task 11. Follows test_session_messages_route.py: a fake workspace
supplies read_file + state_path plus the WorkspaceIO append surface the
marker writer needs.

The status split is the point. Amendment C2's compaction case is a 409,
a state conflict the operator resolves by choosing a later target; a
malformed target is a 422.
"""

from __future__ import annotations

import httpx
import pytest
from tests._support.clock import august_instant as _now
from tests._support.fake_workspaces import AppendingFilesWorkspace as _FakeWorkspace
from tests._support.log_rows import message_line


def _rec(seq, kind, **payload):
    import json

    return json.dumps({"seq": seq, "kind": kind, "payload": payload,
                       "created_at": "2026-08-16T00:00:00+00:00"})


_LOG = "\n".join([
    _rec(1, "user_input", text="first"),
    _rec(2, "assistant_token", text="ok"),
    _rec(3, "done"),
    _rec(4, "user_input", text="second"),
    _rec(5, "done"),
]) + "\n"


async def _seed(fake_storage_provider, sid, **over):
    from primer.model.workspace_session import (
        AgentSessionBinding,
        SessionStatus,
        WorkspaceSession,
    )

    fields = {
        "id": sid, "workspace_id": "ws-1",
        "binding": AgentSessionBinding(agent_id="ag1"),
        "status": SessionStatus.WAITING, "created_at": _now(),
        "turn_status": "idle", "last_seq": 5,
    }
    fields.update(over)
    await fake_storage_provider.get_storage(WorkspaceSession).create(
        WorkspaceSession(**fields)
    )


async def _stored(fake_storage_provider, sid):
    from primer.model.workspace_session import WorkspaceSession

    return await fake_storage_provider.get_storage(WorkspaceSession).get(sid)


def _wire(app, ws):
    async def _get(wid):
        return ws if wid == "ws-1" else None

    app.state.workspace_registry.get_workspace = _get  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_rewind_appends_a_marker(
    client: httpx.AsyncClient, app, fake_storage_provider,
):
    await _seed(fake_storage_provider, "s-1")
    ws = _FakeWorkspace()
    ws.write(".state/sessions/s-1/messages.jsonl", _LOG)
    _wire(app, ws)

    r = await client.post(
        "/v1/workspaces/ws-1/sessions/s-1/rewind", json={"to_seq": 1},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["to_seq"] == 1
    assert body["marker_seq"] == 6
    # Appended, never rewritten: the original rows are all still there.
    written = ws.read(".state/sessions/s-1/messages.jsonl")
    assert written.startswith(_LOG)
    assert "rewind_marker" in written[len(_LOG):]
    assert (await _stored(fake_storage_provider, "s-1")).last_seq == 6


@pytest.mark.asyncio
async def test_rewound_history_is_what_the_next_turn_would_rebuild(
    client, app, fake_storage_provider,
):
    """The marker the route writes has to change the reconstructed prompt."""
    from primer.workspace.session import reconstruct_compacted_history

    await _seed(fake_storage_provider, "s-5", last_seq=4)
    ws = _FakeWorkspace()
    ws.write(".state/sessions/s-5/messages.jsonl", "\n".join([
        _rec(1, "user_input", text="keep"), message_line("user", "keep"), _rec(2, "done"),
        _rec(3, "user_input", text="drop"), message_line("user", "drop"), _rec(4, "done"),
    ]) + "\n")
    _wire(app, ws)

    r = await client.post(
        "/v1/workspaces/ws-1/sessions/s-5/rewind", json={"to_seq": 1},
    )
    assert r.status_code == 200, r.text

    lines = ws.read(".state/sessions/s-5/messages.jsonl").splitlines()
    assert [p.text for m in reconstruct_compacted_history(lines) for p in m.parts] == ["keep"]


@pytest.mark.asyncio
async def test_rewind_into_a_compacted_span_is_409(
    client, app, fake_storage_provider,
):
    await _seed(fake_storage_provider, "s-2", last_seq=7)
    ws = _FakeWorkspace()
    ws.write(
        ".state/sessions/s-2/messages.jsonl",
        _LOG
        + _rec(6, "compaction_marker", summary="so far", replaced_to_seq=5)
        + "\n"
        + _rec(7, "user_input", text="after")
        + "\n"
        + _rec(8, "done")
        + "\n",
    )
    _wire(app, ws)
    before = ws.read(".state/sessions/s-2/messages.jsonl")

    r = await client.post(
        "/v1/workspaces/ws-1/sessions/s-2/rewind", json={"to_seq": 1},
    )
    assert r.status_code == 409, r.text
    assert ws.read(".state/sessions/s-2/messages.jsonl") == before

    # A target after the fold is still legal.
    ok = await client.post(
        "/v1/workspaces/ws-1/sessions/s-2/rewind", json={"to_seq": 7},
    )
    assert ok.status_code == 200, ok.text


@pytest.mark.asyncio
async def test_non_user_input_target_is_422(client, app, fake_storage_provider):
    await _seed(fake_storage_provider, "s-3")
    ws = _FakeWorkspace()
    ws.write(".state/sessions/s-3/messages.jsonl", _LOG)
    _wire(app, ws)

    r = await client.post(
        "/v1/workspaces/ws-1/sessions/s-3/rewind", json={"to_seq": 3},
    )
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_busy_session_is_409(client, app, fake_storage_provider):
    """Rewinding under a live turn would race the writer it is using."""
    await _seed(fake_storage_provider, "s-4", turn_status="running")
    ws = _FakeWorkspace()
    ws.write(".state/sessions/s-4/messages.jsonl", _LOG)
    _wire(app, ws)

    r = await client.post(
        "/v1/workspaces/ws-1/sessions/s-4/rewind", json={"to_seq": 1},
    )
    assert r.status_code == 409, r.text
    assert ws.read(".state/sessions/s-4/messages.jsonl") == _LOG


@pytest.mark.asyncio
async def test_unknown_session_is_404(client, app, fake_storage_provider):
    ws = _FakeWorkspace()
    _wire(app, ws)
    r = await client.post(
        "/v1/workspaces/ws-1/sessions/nope/rewind", json={"to_seq": 1},
    )
    assert r.status_code == 404, r.text
