"""Cancelling a turn blocked in a slow model call reaches the workspace tap as a ``cancelled`` record.

Such a turn never reaches the cooperative cancel check, so the pool hard-cancels the task, and the tap and transcript
must still record the end. A real server and LLM client, a slow scripted mock.
"""

from __future__ import annotations

import asyncio
import contextlib

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import make_local_workspace, make_scripted_agent, start_agent_session
from tests._support.e2e_sessions import follow_tap as _follow_tap

_FRAME_WAIT_S = 20.0
_LONG_ANSWER = ("A deliberately long answer, so the model call is still streaming when the Cancel arrives. " * 12).strip()


async def _wait_for_frame(frames: list[dict], session_id: str, frame_class: str) -> dict | None:
    try:
        async with asyncio.timeout(_FRAME_WAIT_S):
            while True:
                for frame in frames:
                    if frame.get("session_id") == session_id and frame.get("class") == frame_class:
                        return frame
                await asyncio.sleep(0.1)
    except TimeoutError:
        return None


@pytest.mark.asyncio
async def test_ending_a_session_whose_model_call_is_streaming_tells_the_tap_and_the_log(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, base_url = mock_llm
    scenario = f"scripted:slow-cancel-{unique_suffix}"
    agent = await make_scripted_agent(
        client, registry, base_url, suffix=unique_suffix, scenario=scenario,
        rules=[Rule(emit_text=_LONG_ANSWER, chunk_delay_s=0.4, text_chunk_words=3)],
    )
    workspace_id = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)

    frames: list[dict] = []
    follower = asyncio.create_task(_follow_tap(client, workspace_id, frames))
    try:
        # The server sends no headers until the first frame, so there is no connected event, and an early tick is
        # dropped.
        await asyncio.sleep(1.5)
        assert not follower.done(), follower.exception() if not follower.cancelled() else "cancelled"
        session_id = await start_agent_session(
            client, workspace_id=workspace_id, agent_id=agent["agent_id"], instructions="go on at length",
        )

        streaming = await _wait_for_frame(frames, session_id, "text_delta")
        assert streaming is not None, "the model call never started streaming"
        ended = await client.post(f"/v1/workspaces/{workspace_id}/sessions/{session_id}/cancel")
        assert ended.status_code == 200, ended.text

        cancelled = await _wait_for_frame(frames, session_id, "cancelled")
        assert cancelled is not None, (
            f"the tap never heard the session end; it delivered "
            f"{[(f.get('class'), f.get('seq')) for f in frames if f.get('session_id') == session_id and f.get('seq') is not None]}"
        )
        assert cancelled["payload"]["reason"] == "operator_cancel", cancelled

        row = (await client.get(f"/v1/sessions/{session_id}")).json()
        assert row["status"] == "ended" and row["ended_reason"] == "cancelled", row
        records = (await client.get(f"/v1/sessions/{session_id}/messages")).json()["items"]
        kinds = [r["kind"] for r in records]
        assert kinds[-1] == "cancelled", f"the transcript must end in the cancelled marker, got {kinds}"
    finally:
        follower.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await follower
