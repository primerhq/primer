"""GET /v1/sessions/{id}/turns: one execution summary per turn window.

The summary list sizes the turn list before any timeline is fetched: the
counts, token totals and waits are the same derivation ``timeline`` uses,
over the same cached sources. The route is console-facing
(``include_in_schema=False``), so the frozen route-tool manifest stays
untouched.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest


class _FakeWorkspace:
    state_path = ".state"

    def __init__(self) -> None:
        self._files: dict[str, bytes] = {}

    def write(self, path: str, content: str) -> None:
        self._files[path] = content.encode("utf-8")

    async def read_file(self, path: str) -> bytes:
        if path not in self._files:
            from primer.model.except_ import NotFoundError
            raise NotFoundError(f"{path!r} not found")
        return self._files[path]


@pytest.fixture
async def turns_setup(app, fake_storage_provider):
    from primer.model.workspace_session import (
        AgentSessionBinding,
        SessionStatus,
        WorkspaceSession,
    )

    sess = WorkspaceSession(
        id="sess-turns-1",
        workspace_id="ws-1",
        binding=AgentSessionBinding(agent_id="ag-1"),
        status=SessionStatus.RUNNING,
        created_at=datetime(2026, 8, 16, tzinfo=timezone.utc),
    )
    await fake_storage_provider.get_storage(WorkspaceSession).create(sess)

    ws = _FakeWorkspace()
    ws.write(
        ".state/sessions/sess-turns-1/messages.jsonl",
        "\n".join([
            '{"seq":1,"kind":"user_input","payload":{"text":"hi"},'
            '"created_at":"2026-08-16T10:00:00+00:00"}',
            '{"seq":2,"kind":"llm_call","payload":{"profile_id":"prof-1",'
            '"provider_id":"prov-1","model":"m-1","input_tokens":11,'
            '"output_tokens":7,"duration_ms":900,"status":"ok"},'
            '"created_at":"2026-08-16T10:00:01+00:00"}',
            '{"seq":3,"kind":"tool_call","payload":{"id":"tc-1","name":"run_shell"},'
            '"created_at":"2026-08-16T10:00:02+00:00"}',
            '{"seq":4,"kind":"tool_result","payload":{"call_id":"tc-1","error":true},'
            '"created_at":"2026-08-16T10:00:03+00:00"}',
            '{"seq":5,"kind":"tool_call","payload":{"id":"tc-2","name":"read_file"},'
            '"created_at":"2026-08-16T10:00:04+00:00"}',
            '{"seq":6,"kind":"tool_result","payload":{"call_id":"tc-2"},'
            '"created_at":"2026-08-16T10:00:05+00:00"}',
            '{"seq":7,"kind":"llm_call","payload":{"profile_id":"prof-1",'
            '"provider_id":"prov-1","model":"m-1","input_tokens":5,'
            '"output_tokens":3,"duration_ms":300,"status":"ok"},'
            '"created_at":"2026-08-16T10:00:06+00:00"}',
            '{"seq":8,"kind":"done","payload":{"stop_reason":"stop"},'
            '"created_at":"2026-08-16T10:00:07+00:00"}',
            '{"seq":9,"kind":"user_input","payload":{"text":"again"},'
            '"created_at":"2026-08-16T10:00:08+00:00"}',
            '{"seq":10,"kind":"done","payload":{"stop_reason":"stop"},'
            '"created_at":"2026-08-16T10:00:09+00:00"}',
        ]) + "\n",
    )
    # Turn 0 parked once (a yielded envelope, resumed two seconds later under
    # the bumped turn_no the park/resume model writes), so its summary carries
    # a wait segment; turn 1 has none.
    ws.write(
        ".state/sessions/sess-turns-1/turns.jsonl",
        '{"seq":1,"kind":"started","ts":"2026-08-16T10:00:00+00:00","turn_no":0}\n'
        '{"seq":2,"kind":"yielded","ts":"2026-08-16T10:00:01+00:00","turn_no":0,'
        '"event_key":"approval:tc-1"}\n'
        '{"seq":3,"kind":"resumed","ts":"2026-08-16T10:00:03+00:00","turn_no":1}\n'
        '{"seq":4,"kind":"completed","ts":"2026-08-16T10:00:07+00:00","turn_no":1,'
        '"duration_ms":7000,"finish_reason":"stop"}\n',
    )

    async def _get(workspace_id: str):
        return ws if workspace_id == "ws-1" else None

    app.state.workspace_registry.get_workspace = _get  # type: ignore[assignment]
    return sess, ws


@pytest.mark.asyncio
async def test_turns_lists_every_window_with_accurate_counts(
    client: httpx.AsyncClient, turns_setup,
):
    r = await client.get("/v1/sessions/sess-turns-1/turns")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["session_id"] == "sess-turns-1"
    assert body["total_turns"] == 2
    assert [t["turn_no"] for t in body["turns"]] == [0, 1]

    first = body["turns"][0]
    assert first["status"] == "completed"
    assert first["duration_ms"] == 7000
    assert first["llm_calls"] == 2
    assert first["tool_calls"] == 2
    assert first["error_count"] == 1  # the failed tool_call
    assert first["input_tokens"] == 16
    assert first["output_tokens"] == 10
    assert first["wait_ms"] == 2000  # the yielded-to-resumed gap
    assert first["terminal_seq"] is not None

    second = body["turns"][1]
    assert second["llm_calls"] == 0
    assert second["tool_calls"] == 0
    assert second["error_count"] == 0
    assert second["input_tokens"] == 0
    assert second["output_tokens"] == 0
    assert second["wait_ms"] == 0


@pytest.mark.asyncio
async def test_timeline_carries_total_turns(
    client: httpx.AsyncClient, turns_setup,
):
    r = await client.get("/v1/sessions/sess-turns-1/turns/0/timeline")
    assert r.status_code == 200, r.text
    assert r.json()["total_turns"] == 2


@pytest.mark.asyncio
async def test_turns_unknown_session_is_404(client: httpx.AsyncClient):
    r = await client.get("/v1/sessions/sess-missing/turns")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_turns_missing_workspace_is_404(
    client: httpx.AsyncClient, turns_setup, app,
):
    async def _none(workspace_id: str):
        return None

    app.state.workspace_registry.get_workspace = _none  # type: ignore[assignment]
    r = await client.get("/v1/sessions/sess-turns-1/turns")
    assert r.status_code == 404