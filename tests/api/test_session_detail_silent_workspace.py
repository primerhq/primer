"""GET /v1/sessions/{id} must not hang while a workspace does not answer.

A remote machine that is asleep answers no listing of the session's log. The row is the answer and the usage is extra, so
the route gives up on the usage after ``_USAGE_TIMEOUT_SECONDS`` and serves what it serves when it cannot be computed.

Reuses the fake-workspace fixtures of test_session_usage_and_context_length.py.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from tests.api.test_session_usage_and_context_length import (
    _FakeWorkspace, _seed_agent_and_profile, _seed_session,
)


class _HangingListWorkspace(_FakeWorkspace):
    """A workspace whose directory listing never returns: the machine behind it is silent."""

    async def list_files(self, dir_rel: str):
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_a_workspace_that_never_answers_does_not_hold_up_the_session_page(
    client: httpx.AsyncClient, app, fake_storage_provider, monkeypatch,
):
    """The detail answers 200 with usage null (the value the route already gives when usage cannot be computed), inside the patched bound."""
    import primer.api.routers.sessions as sessions_module

    monkeypatch.setattr(sessions_module, "_USAGE_TIMEOUT_SECONDS", 0.05, raising=False)
    await _seed_session(fake_storage_provider, "s-silent")
    await _seed_agent_and_profile(fake_storage_provider)
    ws = _HangingListWorkspace()

    async def _get(wid):
        return ws if wid == "ws-1" else None
    app.state.workspace_registry.get_workspace = _get  # type: ignore[assignment]

    # Wrapped so that a regression fails this test and does not hang the run.
    response = await asyncio.wait_for(client.get("/v1/sessions/s-silent"), timeout=5.0)
    assert response.status_code == 200, response.text
    assert response.json()["usage"] is None


@pytest.mark.asyncio
async def test_a_cancelled_detail_request_stays_cancelled(
    client: httpx.AsyncClient, app, fake_storage_provider,
):
    """A client that went away must not get an answer: CancelledError passes through the usage bound."""
    await _seed_session(fake_storage_provider, "s-cancel")
    await _seed_agent_and_profile(fake_storage_provider)
    ws = _HangingListWorkspace()

    async def _get(wid):
        return ws if wid == "ws-1" else None
    app.state.workspace_registry.get_workspace = _get  # type: ignore[assignment]

    task = asyncio.create_task(client.get("/v1/sessions/s-cancel"))
    await asyncio.sleep(0.05)  # let the request reach the hanging listing
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
