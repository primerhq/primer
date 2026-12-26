"""A long session's log rotates into segments, and the messages route, the SSE tap, usage and turn timelines agree.

The e2e bringup makes segments small, and each scripted answer is about 24 KB. Two steers sent back to back around a
rotation land in one turn, through a slow tool round. Every answer compacts the history, so usage is compared with a
single-file fold of the joined segments, not one turn per input.
"""

from __future__ import annotations

import asyncio
import contextlib

import httpx
import pytest

from primer.api.routers.tap import usage_frame
from primer.session.timeline import build_turn_timeline_from, parse_sources
from primer.session.usage import session_usage
from primer.workspace.segments import ordered
from tests._support.mock_llm import AfterTool, Rule
from tests._support.runs import make_local_workspace, make_scripted_agent, start_agent_session, wait_completed
from tests._support.session_records import assistant_answers, record_seqs, user_inputs
from tests._support.e2e_sessions import follow_tap as _follow_tap

TURNS = 10  # ten messages (turn-00..turn-09), ten answers, NINE turns: the back-to-back pair shares turn 8
_FILLER = " ".join(["segment"] * 4000)          # ~28 KB: with the log's own records a turn is ~60 KB, past a 64 KiB threshold every turn or two
_ANSWER_WAIT_S = 45.0
#: The slow tool round that steer 9 rides in on.
_SLOW_CALL = "long-session-slow-call"
_SLOW_TOOL_S = 8


def _answer(n: int) -> str:
    return f"ANSWER-{n:02d} {_FILLER}"


async def _records(client: httpx.AsyncClient, session_id: str) -> list[dict]:
    items: list[dict] = []
    offset = 0
    while True:
        page = (await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500, "offset": offset})).json()["items"]
        items += page
        if len(page) < 500:
            return items
        offset += 500


async def _wait_for_answer(client: httpx.AsyncClient, session_id: str, n: int) -> None:
    marker = f"ANSWER-{n:02d}"
    for _ in range(int(_ANSWER_WAIT_S / 0.5)):
        if any(marker in str(r.get("payload", {}).get("text", "")) for r in await _records(client, session_id) if r.get("kind") == "assistant_token"):
            return
        await asyncio.sleep(0.5)
    raise AssertionError(f"session {session_id} never gave {marker}")


async def _segments(client: httpx.AsyncClient, workspace_id: str, session_id: str) -> list[str]:
    listing = (await client.get(f"/v1/workspaces/{workspace_id}/files", params={"path": f".state/sessions/{session_id}"})).json()
    return sorted(str(item["path"]).rsplit("/", 1)[-1] for item in listing["items"] if str(item["path"]).rsplit("/", 1)[-1].startswith("messages"))


async def _read_text(client: httpx.AsyncClient, workspace_id: str, path: str) -> str | None:
    resp = await client.get(f"/v1/workspaces/{workspace_id}/files/read", params={"path": path})
    return resp.json()["content"] if resp.status_code == 200 else None


async def _joined_lines(client: httpx.AsyncClient, workspace_id: str, session_id: str) -> tuple[list[str], list[str]]:
    """The message log as the single file would hold it (the segment files joined in order, through the admin's raw file view), and the turn log."""
    names = [name for _, name in ordered(await _segments(client, workspace_id, session_id))]
    slot = f".state/sessions/{session_id}"
    log = "".join([await _read_text(client, workspace_id, f"{slot}/{name}") or "" for name in names])
    turn_log = await _read_text(client, workspace_id, f"{slot}/turns.jsonl") or ""
    return log.splitlines(), turn_log.splitlines()


async def _steer(client: httpx.AsyncClient, workspace_id: str, session_id: str, text: str) -> None:
    resp = await client.post(f"/v1/workspaces/{workspace_id}/sessions/{session_id}/steer", json={"instruction": text})
    assert resp.status_code in (200, 201, 202), resp.text


def _scenario_calls(registry, scenario: str) -> list[dict]:
    return [r for r in registry.requests if r.get("model") == scenario]


async def _wait_for_turn_request(registry, scenario: str, needle: str, calls_before: int, timeout_s: float = 60.0) -> None:
    """Wait until a new request carries ``needle`` in any user message.

    That is the turn's first call, after it took its steers, so a later steer lands mid-turn. Any message, not the last,
    since a soft-compaction note can be appended.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        for r in _scenario_calls(registry, scenario)[calls_before:]:
            texts = [str(m.get("content", "")) for m in r.get("messages", []) if m.get("role") == "user"]
            if any(needle in t for t in texts):
                return
        await asyncio.sleep(0.2)
    pytest.fail(f"the turn's first model call never reached the mock LLM (no new {scenario} request carrying {needle!r})")


@pytest.mark.asyncio
async def test_a_long_session_rotates_and_every_reader_agrees(client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path) -> None:
    registry, base_url = mock_llm
    scenario = f"scripted:long-session-{unique_suffix}"
    agent = await make_scripted_agent(
        client, registry, base_url, suffix=unique_suffix, scenario=scenario,
        context_length=11_000,  # the 8,192 default's budget (4,096) sat under the ~4,370-token fixed part, so every turn skipped as fixed_over_budget
        rules=[
            # Turn 8's first round runs the slow tool; its post-tool round keys on the call id and answers 8 and 9.
            *[Rule(when_last_user_contains=f"turn-{n:02d}", emit_text=_answer(n)) for n in range(8)],
            Rule(
                when_last_user_contains="turn-08",
                when_tool_result=False,
                emit_tool="workspace__exec",
                emit_args={"command": f"sleep {_SLOW_TOOL_S} && echo done", "description": "a deliberately slow command"},
                emit_tool_call_id=_SLOW_CALL,
            ),
            AfterTool(_SLOW_CALL, emit_text=f"{_answer(8)} {_answer(9)}"),
        ],
    )
    workspace_id = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)
    frames: list[dict] = []
    follower = asyncio.create_task(_follow_tap(client, workspace_id, frames))
    try:
        await asyncio.sleep(1.5)      # the live tap holds its headers until the first frame; subscribe before the session writes anything
        session_id = await start_agent_session(
            client, workspace_id=workspace_id, agent_id=agent["agent_id"], instructions="turn-00 begin",
        )
        await _wait_for_answer(client, session_id, 0)
        await wait_completed(client, session_id)

        # Turns 1 to 7 go one at a time. Then 9 is sent only once turn 8's first model call is in flight, so it arrives
        # in the tool round and is answered with 8.
        for n in range(1, 8):
            await _steer(client, workspace_id, session_id, f"turn-{n:02d} please")
            await _wait_for_answer(client, session_id, n)
        calls_before = len(_scenario_calls(registry, scenario))
        await _steer(client, workspace_id, session_id, "turn-08 please")
        await _wait_for_turn_request(registry, scenario, "turn-08 please", calls_before)
        await _steer(client, workspace_id, session_id, "turn-09 please")
        await _wait_for_answer(client, session_id, 9)
        await _wait_for_answer(client, session_id, 8)

        names = await _segments(client, workspace_id, session_id)
        assert "messages.jsonl" in names and len(names) >= 3, f"the log never rotated: {names}"

        await wait_completed(client, session_id)
        records = await _records(client, session_id)
        seqs = record_seqs(records)
        assert seqs == sorted(seqs) and len(seqs) == len(set(seqs)), "every record once, in seq order, across the segments"
        # A wake steer is a user_input record, the mid-turn steer a steer record and never a user_input.
        assert sorted(user_inputs(records)) == sorted(["turn-00 begin", *(f"turn-{n:02d} please" for n in range(1, TURNS - 1))]), f"each wake steer exactly once: {user_inputs(records)}"
        steers = [r for r in records if r.get("kind") == "steer"]
        assert [r["payload"]["text"] for r in steers] == ["turn-09 please"], f"the mid-turn steer is not exactly one steer record: {[r.get('kind') for r in records]}"
        answers = assistant_answers(records)
        for n in range(TURNS):
            assert sum(f"ANSWER-{n:02d}" in text for text in answers) == 1, f"answer {n} not exactly once"

        # the live tap saw the same records as the messages route, none twice (give its last frames a moment to arrive)
        def _tapped() -> list[int]:
            return [f["seq"] for f in frames if f.get("session_id") == session_id and isinstance(f.get("seq"), int)]

        # The tap never surfaces compaction markers, the only record kind left out of the comparison.
        kind_of = {r["seq"]: r["kind"] for r in records if isinstance(r.get("seq"), int)}
        assert "compaction_marker" in kind_of.values(), f"no compaction happened: {sorted(set(kind_of.values()))} (the journey covers compaction under rotation)"
        shown = {s for s, k in kind_of.items() if k != "compaction_marker"}
        for _ in range(60):
            if shown <= set(_tapped()):
                break
            await asyncio.sleep(0.5)
        tapped = _tapped()
        assert len(tapped) == len(set(tapped)), "the tap repeated a record across a rotation"
        class_of = {f["seq"]: f.get("class") for f in frames if f.get("session_id") == session_id and isinstance(f.get("seq"), int)}
        assert set(tapped) == shown, (
            f"the tap and the messages route disagree: only in tap {sorted(set(tapped) - shown)}, "
            f"only in route (seq: kind) { {s: kind_of[s] for s in sorted(shown - set(tapped))} }; "
            f"tap delivered (seq: class) {class_of}; route kinds {kind_of}"
        )

        # Usage and timelines equal a single-file read of the joined segments; a compaction marker restarts the usage
        # fold.
        lines, turn_lines = await _joined_lines(client, workspace_id, session_id)
        want = usage_frame(session_usage(lines))
        for _ in range(40):
            row = (await client.get(f"/v1/sessions/{session_id}")).json()
            if row["usage"] == want:
                break
            await asyncio.sleep(0.5)
            lines, turn_lines = await _joined_lines(client, workspace_id, session_id)
            want = usage_frame(session_usage(lines))
        assert row["usage"] == want, f"the row's usage is not the fold of the joined log: {row['usage']} vs {want}"
        sources = parse_sources(lines, turn_lines)
        # the turns that ran: 0 to 8 (the back-to-back pair shares turn 8, so the last message's turn never ran)
        for n in (0, TURNS // 2, TURNS - 2):
            timeline = await client.get(f"/v1/sessions/{session_id}/turns/{n}/timeline")
            assert timeline.status_code == 200, (n, timeline.text)
            assert timeline.json() == {"session_id": session_id, **build_turn_timeline_from(sources, n)}, f"turn {n}'s timeline is not the single-file one"
    finally:
        follower.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await follower
