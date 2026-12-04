"""Journey: soft compaction on a live workspace session (compaction controls, task 7).

A scripted agent with ``soft_compaction`` on and a small context (16,384: the 8,192 output
reserve clamps to half the context, so the usable budget is 8,192). The soft trigger sits at
0.4, i.e. 3,277 estimated tokens; the hard trigger keeps its default 0.9, i.e. 7,372. The
agent's first turn reads a 14,000-character file (about 3,500 tokens of tool result), so its
second call is over the soft line and goes out with the warning note appended at the end.

The turn's messages persist at the turn's end and take anchors behind the seeded instruction
(anchor 0): the tool call is 1, the big result 2, the final text 3. A steer starts the second
turn: its first call sees the big result again (rendered at its anchor, with the note) and the
script calls ``ctx__delete`` on the result's block, anchors 1 and 2 (a tool call and its
result go together). The delete is stored as one ``history_edit`` record; the next call's
prompt no longer carries the big result and sits back under the soft line, so it goes out
with no note. The session's messages endpoint still returns the deleted messages (the log is
append-only) plus the record, and no compaction marker was written.

The e2e suite is CPU-exclusive (AGENTS.md section 5): the lead and CI run it, so this journey
only needs to collect here (``PRIMER_RUN_E2E=1 ... --collect-only``).
"""

from __future__ import annotations

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)

# 14,000 chars: about 3,500 tokens as a tool result, which with the fixed part lands between
# the soft line (3,277) and the hard trigger (7,372) of the 8,192 usable budget below.
_BLOB = "filler-" + "z" * 13_995
_INSTRUCTIONS = "read big.txt and answer when done"
_STEER = "the file is read, now tell me the size"
_FINAL = "the file is 14000 characters"
_CTX_DELETE_ANSWER = "deleted #"  # the guard's delete answer starts with "deleted #<anchors>"


def _tool_names(request: dict) -> list[str]:
    return [t.get("function", {}).get("name") or "" for t in request.get("tools") or []]


def _content(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "".join(
        part.get("text", "") for part in (content or []) if isinstance(part, dict)
    )


def _scenario_requests(registry, scenario: str) -> list[dict]:
    return [r for r in registry.requests if r.get("model") == scenario]


def _has_note(request: dict) -> bool:
    return any("Your context is about" in _content(m) for m in request.get("messages", []))


def _has_blob(request: dict) -> bool:
    return any("filler-" in _content(m) for m in request.get("messages", []))


def _size(request: dict) -> int:
    return sum(len(_content(m)) for m in request.get("messages", []))


def _first_user(request: dict) -> str:
    for m in request.get("messages", []):
        if m.get("role") == "user":
            return _content(m)
    return ""


def _last_user(request: dict) -> str:
    last = ""
    for m in request.get("messages", []):
        if m.get("role") == "user":
            last = _content(m)
    return last


def _blob_tool_message(request: dict) -> dict | None:
    for m in request.get("messages", []):
        if m.get("role") == "tool" and "filler-" in _content(m):
            return m
    return None


@pytest.mark.asyncio
async def test_the_soft_compaction_journey(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path
) -> None:
    registry, base_url = mock_llm
    workspace_id = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)

    # The big file the agent will read into its context.
    put = await client.put(
        f"/v1/workspaces/{workspace_id}/files",
        params={"path": "big.txt"},
        json={"content": _BLOB, "encoding": "text"},
    )
    assert put.status_code == 204, put.text

    # Turn 1: read the big file, then answer (its own messages cannot be edited yet, so the
    # delete waits for the next turn, when they are persisted and anchored). Turn 2: the steer's
    # first call sees the big result at its anchor with the note; the script deletes the block;
    # the following call is under the soft line again and carries no note.
    rules = [
        Rule(when_last_tool_result_contains=_CTX_DELETE_ANSWER, emit_text=_FINAL),
        Rule(
            when_last_user_contains=_STEER,
            emit_tool="ctx__delete",
            emit_args={"ids": [1, 2]},
        ),
        Rule(
            when_tool_result=False,
            emit_tool="workspaces__read_workspace_file",
            emit_args={"workspace_id": workspace_id, "path": "big.txt", "encoding": "text"},
        ),
        Rule(emit_text=_FINAL),
    ]
    agent = await make_scripted_agent(
        client,
        registry,
        base_url,
        suffix=unique_suffix,
        scenario=f"scripted:soft-compaction-{unique_suffix}",
        rules=rules,
        tools=["workspaces__read_workspace_file"],
        context_length=16_384,
        soft_compaction={"trigger_ratio": 0.4},
    )
    scenario = agent["model"]
    session_id = await start_agent_session(
        client, workspace_id=workspace_id, agent_id=agent["agent_id"], instructions=_INSTRUCTIONS,
    )

    row = await wait_completed(client, session_id)
    assert row.get("last_turn_error") is None, row
    steer = await client.post(
        f"/v1/workspaces/{workspace_id}/sessions/{session_id}/steer",
        json={"instruction": _STEER},
    )
    assert steer.status_code in (200, 201, 202), steer.text
    row = await wait_completed(client, session_id)
    assert row.get("last_turn_error") is None, row

    reqs = _scenario_requests(registry, scenario)
    assert len(reqs) == 4, f"exactly four model calls are expected (two per turn), got {len(reqs)}"

    # Every call of a soft-compaction agent carries the two runtime tools.
    for i, request in enumerate(reqs):
        assert {"ctx__delete", "ctx__replace"} <= set(_tool_names(request)), (
            f"call {i} is missing the ctx__ tools: {_tool_names(request)}"
        )

    # Call 1 (turn 1): below the soft line, no note, nothing big yet.
    assert not _has_note(reqs[0]) and not _has_blob(reqs[0])
    # Call 2 (turn 1, after the big result): at or above the soft line, carries the note.
    assert _has_blob(reqs[1]) and _has_note(reqs[1]), "the big result did not reach the soft line"
    # Call 3 (turn 2, first call): the steer's turn, the note again, the result rendered at its
    # anchor, and the seeded instruction at anchor 0.
    assert _has_blob(reqs[2]) and _has_note(reqs[2])
    assert _STEER in _last_user(reqs[2])
    assert _first_user(reqs[2]).startswith("[#0] "), "the instruction is the log's first message"
    blob_message = _blob_tool_message(reqs[2])
    assert blob_message is not None and _content(blob_message).startswith("[#2] ")
    # Call 4 (turn 2, after the delete): the big result is gone, the prompt is smaller, and it
    # is back under the soft line, so no note.
    assert not _has_blob(reqs[3]) and not _has_note(reqs[3])
    assert _STEER in _last_user(reqs[3])
    assert _size(reqs[3]) < _size(reqs[2]), "the delete must shrink the next call's prompt"

    # The log: the deleted messages are still there (append-only), one history_edit record
    # names what it removed, and no hard compaction fired.
    items = (await client.get(
        f"/v1/sessions/{session_id}/messages", params={"limit": 1000},
    )).json()["items"]
    records = [item for item in items if "kind" in item]
    message_lines = [item for item in items if "role" in item]
    edits = [r for r in records if r["kind"] == "history_edit"]
    assert len(edits) == 1, f"exactly one history_edit record is expected: {[r['kind'] for r in records]}"
    payload = edits[0]["payload"]
    assert payload["op"] == "delete" and payload["anchors"] == [1, 2] and payload["count"] == 2, payload
    assert payload["tokens_before"] > payload["tokens_after"] > 0, payload
    deleted_call = [
        m for m in message_lines
        if m["role"] == "assistant"
        and any(
            part.get("type") == "tool_call"
            and part.get("name") == "workspaces__read_workspace_file"
            for part in m["parts"]
        )
    ]
    deleted_result = [
        m for m in message_lines
        if m["role"] == "tool"
        and any(
            part.get("type") == "tool_result" and "filler-" in part.get("output", "")
            for part in m["parts"]
        )
    ]
    assert deleted_call, "the deleted tool call line is gone from the log"
    assert deleted_result, "the deleted big tool result is gone from the log"
    assert not [r for r in records if r["kind"] == "compaction_marker"], (
        "the soft delete must not trigger a hard compaction"
    )
