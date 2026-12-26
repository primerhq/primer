"""A live tap client gets how a turn ended (its last ``assistant_token`` and ``done``) with nothing else sent.

The writer buffers records, so a turn's last ones are announced while still buffered and must be published by the
final flush. A fast local disk writes before the tap looks, so this guards the user's flow, not the ordering:
``tests/session/test_tap_sees_the_final_flush.py`` does that with injected latency.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import make_local_workspace, make_scripted_agent, start_agent_session
from tests._support.e2e_sessions import follow_tap as _follow_tap

_FRAME_WAIT_S = 20.0


async def _wait_for(frames: list[dict], session_id: str, frame_class: str) -> dict | None:
    """The first durable ``frame_class`` frame, or None within ``_FRAME_WAIT_S``."""
    try:
        async with asyncio.timeout(_FRAME_WAIT_S):
            while True:
                for frame in frames:
                    if frame.get("session_id") == session_id and frame.get("class") == frame_class and frame.get("seq") is not None:
                        return frame
                await asyncio.sleep(0.1)
    except TimeoutError:
        return None


@pytest.mark.asyncio
async def test_the_tap_delivers_a_clean_turns_answer_and_done_without_a_later_message(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, base_url = mock_llm
    scenario = f"scripted:tap-end-{unique_suffix}"
    agent = await make_scripted_agent(
        client, registry, base_url, suffix=unique_suffix, scenario=scenario,
        rules=[Rule(emit_text="Everything is done and nothing else needs saying.", chunk_delay_s=0.1, text_chunk_words=2)],
    )
    workspace_id = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)

    frames: list[dict] = []
    follower = asyncio.create_task(_follow_tap(client, workspace_id, frames))
    try:
        # Headers arrive with the first frame, so there is no "connected" to await. Ticks before the route subscribes
        # are dropped: give it a moment and check the stream is alive.
        await asyncio.sleep(1.5)
        assert not follower.done(), follower.exception() if not follower.cancelled() else "cancelled"
        session_id = await start_agent_session(client, workspace_id=workspace_id, agent_id=agent["agent_id"], instructions="hello")

        answer = await _wait_for(frames, session_id, "assistant_token")
        done = await _wait_for(frames, session_id, "done")
        assert answer is not None and done is not None, (
            f"the tap delivered {[(f.get('session_id'), f.get('class'), f.get('seq')) for f in frames]} for {session_id}"
        )
        assert answer["seq"] < done["seq"], "the answer precedes the done record"
        assert "Everything is done" in json.dumps(answer.get("payload")), answer
    finally:
        follower.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await follower
