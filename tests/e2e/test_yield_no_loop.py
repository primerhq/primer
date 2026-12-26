"""A parked session is never re-claimed: its turn_no stays put."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tests._support.yield_journeys import drive_park_on_tool


@pytest.mark.asyncio
async def test_parked_session_turn_no_does_not_climb(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    """Park on ask_user, watch for a few seconds that turn_no does not climb and the session stays parked, then cancel
    it.
    """
    registry, base_url = mock_llm

    sid, _scenario, parked = await drive_park_on_tool(
        client, registry, base_url,
        suffix=unique_suffix,
        tool="system__ask_user",
        tool_args={"prompt": "no-loop probe: please wait"},
        root=tmp_path,
    )
    turn_at_park = parked["turn_no"]

    # A re-claim loop would raise turn_no within this window.
    poll_results: list[dict] = []
    for _ in range(7):
        await asyncio.sleep(0.5)
        r = await client.get(f"/v1/sessions/{sid}")
        if r.status_code == 200:
            poll_results.append(r.json())

    for body in poll_results:
        current_turn = body.get("turn_no", turn_at_park)
        assert current_turn <= turn_at_park + 1, (
            f"turn_no climbed while parked (no-loop regression!): "
            f"turn_at_park={turn_at_park}, current_turn_no={current_turn}, "
            f"body={body!r}"
        )
        assert body.get("status") != "ended", (
            f"parked session unexpectedly ended during observation: body={body!r}"
        )
        assert body.get("parked_status") == "parked", (
            f"parked_status changed unexpectedly during observation window: "
            f"body={body!r}"
        )

    # Cancel so no parked row is left for other tests.
    r = await client.get(f"/v1/sessions/{sid}/ask_user/pending")
    if r.status_code == 200:
        tool_call_id = r.json().get("tool_call_id")
        if tool_call_id:
            await client.post(
                f"/v1/sessions/{sid}/yields/{tool_call_id}/cancel",
                json={"reason": "no-loop test cleanup"},
            )
