"""Soft compaction on a live workspace session: the model is warned, deletes a big result, and the log keeps it.

The 32,768 context leaves 24,576 usable, so the 0.3 trigger is 7,372 estimated tokens. Turn one's second call lands
under it and turn two's steer puts its first call over, so only that call carries the warning note. The script deletes
on the result's content plus the note, not on anchor prefixes. The mock's predicates see the whole request, not just the
current turn.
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

# The second call lands about 500 estimated tokens under the line and the steer puts the next about 500 over it, leaving
# room for the prompts to change. Four characters count as a token.
_BLOB = "filler-" + "z" * 7_500
_INSTRUCTIONS = "read big.txt and answer when done"
_STEER = (
    "the file is read, now tell me the exact size of the file you just read, "
    "in characters, and put the number on its own line so it is easy to check "
    "later; the size of that file is the one fact this whole exercise exists "
    "to pin down, so state it plainly and say nothing else " + "y" * 3_640
)
_FINAL = f"the file is {len(_BLOB)} characters"
_CTX_DELETE_ANSWER = "deleted #"  # the guard's delete answer starts with "deleted #<anchors>"
# The soft note's marker line (its first line): it reads as the runtime's.
_NOTE_MARKER = (
    "This note is from the runtime, not the user: it is not a request to reply to."
)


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
    return any(_NOTE_MARKER in _content(m) for m in request.get("messages", []))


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


def _log_line_text(item: dict) -> str:
    # Inputs (instruction, steer) persist as user_input records, the turn's own messages as Message lines.
    if "kind" in item:
        return str(item.get("payload", {}).get("text", ""))
    return "".join(
        part.get("text", "") if part.get("type") == "text" else part.get("output", "")
        for part in (item.get("parts") or [])
        if isinstance(part, dict)
    )


@pytest.mark.asyncio
async def test_the_soft_compaction_journey(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path
) -> None:
    registry, base_url = mock_llm
    workspace_id = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)

    put = await client.put(
        f"/v1/workspaces/{workspace_id}/files",
        params={"path": "big.txt"},
        json={"content": _BLOB, "encoding": "text"},
    )
    assert put.status_code == 204, put.text

    # Order matters, as the predicates see the whole request: without a result, read; with the big result and no note,
    # answer; with the note, delete; after the deleted reply, answer.
    rules = [
        Rule(when_last_tool_result_contains=_CTX_DELETE_ANSWER, emit_text=_FINAL),
        Rule(
            when_last_tool_result_contains='{"path": "big.txt"',
            when_last_user_contains=_NOTE_MARKER,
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
        context_length=32_768,
        soft_compaction={"trigger_ratio": 0.3},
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

    # Call A: under the line, no note; the seeded instruction holds anchor 0.
    assert not _has_note(reqs[0]) and not _has_blob(reqs[0])
    assert _first_user(reqs[0]).startswith("[#0] "), "the instruction is the log's first message"

    # Call B: the turn's own round is already anchored (read at #1, result at #2), still under the line.
    assert _has_blob(reqs[1]) and not _has_note(reqs[1]), (
        "the turn's second call shows its own round and is under the soft line"
    )
    assert any("[#1]" in _content(m) for m in reqs[1]["messages"]), (
        "the read call is anchored in its own turn"
    )
    blob_b = _blob_tool_message(reqs[1])
    assert blob_b is not None and _content(blob_b).startswith("[#2] "), (
        "the big result is anchored in its own turn"
    )

    # Call C: over the line, so the note is the last message and the steer sits at anchor 4 behind it.
    assert _has_blob(reqs[2]) and _has_note(reqs[2]), "call C missed the note"
    last = reqs[2]["messages"][-1]
    assert last.get("role") == "user" and _NOTE_MARKER in _content(last), (
        "call C: the note must be the last message of the request"
    )
    assert _first_user(reqs[2]).startswith("[#0] "), "the instruction is the log's first message"
    assert any(
        _content(m).startswith("[#4] ") and _STEER in _content(m)
        for m in reqs[2]["messages"] if m.get("role") == "user"
    ), "the steer is the log's fifth message, anchor 4"
    blob_c = _blob_tool_message(reqs[2])
    assert blob_c is not None and _content(blob_c).startswith("[#2] ")

    # Call D: the result is gone, there is no note, and the delete's own round sits at #5 and #6.
    assert not _has_blob(reqs[3]) and not _has_note(reqs[3])
    assert _STEER in _last_user(reqs[3])
    assert any("[#5]" in _content(m) for m in reqs[3]["messages"]), (
        "the delete call is anchored at #5 in the same turn"
    )
    assert any(
        _content(m).startswith("[#6] ") and _CTX_DELETE_ANSWER in _content(m)
        for m in reqs[3]["messages"] if m.get("role") == "tool"
    ), "the delete's answer is anchored at #6 in the same turn"
    assert _size(reqs[3]) < _size(reqs[2]), "the delete must shrink the next call's prompt"

    # The deleted messages stay in the log, one history_edit record in the turn's commit names them, and no hard
    # compaction ran.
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

    def _line_index(predicate) -> int:
        return next((i for i, item in enumerate(items) if predicate(item)), -1)

    steer_i = _line_index(lambda item: _STEER in _log_line_text(item))
    record_i = _line_index(lambda item: item.get("kind") == "history_edit")
    ctx_call_i = _line_index(
        lambda item: item.get("role") == "assistant"
        and any(part.get("type") == "tool_call" and part.get("name") == "ctx__delete"
                for part in item.get("parts") or [])
    )
    assert 0 <= steer_i < record_i < ctx_call_i, (
        "the record must sit in the turn's commit: after the steer, before the turn's delete call"
    )
    assert all(_tool_names(r) for r in reqs), (
        "a call with no tools is a compaction summariser's; none may have run"
    )
    assert not [r for r in records if r["kind"] == "compaction_marker"], (
        "the soft delete must not trigger a hard compaction"
    )
