"""A soft-compaction edit inside the turn that made it. A 32,768 context gives a usable budget of 24,576: soft trigger
(0.3) 7,372 estimated tokens, hard (0.9) 22,118, fixed prompt about 5,000. The agent reads a 20,000-character file and
deletes its own read call and result ([#1], [#2]; the instruction has anchor 0), so the warning note goes and the
delete's round shows at [#3], [#4]. The log keeps them, with one ``history_edit`` record. The note is a trailing user
message, so every mock rule keys on content, never an anchor prefix."""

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

# 20,000 chars is about 5,000 tokens: the call after the read is over the soft line (7,372) and far under the
# hard one (22,118), so no automatic compaction runs. Sized from a real run.
_BLOB = "filler-" + "z" * 19_993
_INSTRUCTIONS = "read big.txt and answer when done"
_STEER = (
    "the file is read and gone from your context, now tell me the exact size "
    "of the file you read, in characters, and put the number on its own line "
    "so it is easy to check later; the size is the one fact this whole "
    "exercise exists to pin down, so state it plainly and say nothing else"
)
_FINAL = f"the file is {len(_BLOB)} characters"
_STEER_FINAL = f"{len(_BLOB)} characters"
_CTX_DELETE_ANSWER = "deleted #"  # the delete answers "deleted #<anchors>"
# The note's first line marks it as the runtime's.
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


def _has_read_call(request: dict) -> bool:
    for m in request.get("messages", []):
        for tc in m.get("tool_calls") or []:
            if tc.get("function", {}).get("name") == "workspaces__read_workspace_file":
                return True
    return False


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


def _tool_message(request: dict, needle: str) -> dict | None:
    for m in request.get("messages", []):
        if m.get("role") == "tool" and needle in _content(m):
            return m
    return None


def _log_line_text(item: dict) -> str:
    # Instructions and steers persist as user_input records, the turn's own messages as Message lines.
    if "kind" in item:
        return str(item.get("payload", {}).get("text", ""))
    return "".join(
        part.get("text", "") if part.get("type") == "text" else part.get("output", "")
        for part in (item.get("parts") or [])
        if isinstance(part, dict)
    )


@pytest.mark.asyncio
async def test_the_soft_compaction_same_turn_journey(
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

    # Rule order matters, since the predicates see the whole request:
    #   turn 2: the delete's answer, and the steer is the last user message -> size
    #   after the delete: the delete's answer                               -> answer
    #   after the read: the big result                                      -> delete [1, 2]
    #   first call: no tool result                                          -> read
    rules = [
        Rule(
            when_last_tool_result_contains=_CTX_DELETE_ANSWER,
            when_last_user_contains=_STEER,
            emit_text=_STEER_FINAL,
        ),
        Rule(when_last_tool_result_contains=_CTX_DELETE_ANSWER, emit_text=_FINAL),
        Rule(
            when_last_tool_result_contains='{"path": "big.txt"',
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
        scenario=f"scripted:soft-compaction-same-turn-{unique_suffix}",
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
    assert len(reqs) == 4, (
        f"exactly four model calls are expected (three in turn one, one in turn two), "
        f"got {len(reqs)}"
    )

    # Every call of a soft-compaction agent carries the two runtime tools.
    for i, request in enumerate(reqs):
        assert {"ctx__delete", "ctx__replace"} <= set(_tool_names(request)), (
            f"call {i} is missing the ctx__ tools: {_tool_names(request)}"
        )

    # Call A, turn 1: under the soft line, no note; the instruction has anchor 0.
    assert not _has_note(reqs[0]) and not _has_blob(reqs[0])
    assert _first_user(reqs[0]).startswith("[#0] "), "the instruction is the log's first message"

    # Call B, after the read: the round shows at [#1] and [#2], and the note is last (over the soft line).
    assert _has_blob(reqs[1]), "the big result is in the turn's own prompt"
    last = reqs[1]["messages"][-1]
    assert last.get("role") == "user" and _NOTE_MARKER in _content(last), (
        "the call after the read must carry the note as its last message"
    )
    assert any("[#1]" in _content(m) for m in reqs[1]["messages"]), (
        "the read call is anchored in its own turn"
    )
    blob_b = _tool_message(reqs[1], "filler-")
    assert blob_b is not None and _content(blob_b).startswith("[#2] "), (
        "the result is anchored at [#N+1] in its own turn"
    )

    # Call C, after the delete: both are hidden, no note, the delete's round at [#3] and [#4].
    assert not _has_blob(reqs[2]) and not _has_read_call(reqs[2]), (
        "the delete's own round replaced the deleted pair in the prompt"
    )
    assert not _has_note(reqs[2]), "the call after the delete is under the soft line"
    assert any("[#3]" in _content(m) for m in reqs[2]["messages"]), (
        "the delete call is anchored at #3 in its own turn"
    )
    answer_c = _tool_message(reqs[2], _CTX_DELETE_ANSWER)
    assert answer_c is not None and _content(answer_c).startswith("[#4] "), (
        "the delete's answer is anchored at #4 in its own turn"
    )

    # Call D, the steer's turn: the pair stays hidden, numbers unchanged, steer at [#6], no note.
    assert not _has_blob(reqs[3]) and not _has_note(reqs[3])
    answer_d = _tool_message(reqs[3], _CTX_DELETE_ANSWER)
    assert answer_d is not None and _content(answer_d).startswith("[#4] "), (
        "the delete's answer keeps the number the first turn showed"
    )
    assert any(
        _content(m).startswith("[#5] ") and _FINAL in _content(m)
        for m in reqs[3]["messages"] if m.get("role") == "assistant"
    ), "the turn's final text keeps its stream number"
    assert any(
        _content(m).startswith("[#6] ") and _STEER in _content(m)
        for m in reqs[3]["messages"] if m.get("role") == "user"
    ), "the steer is the next stream number, the record takes none"

    # The log, in order: read call, result, one history_edit record, delete call, its answer, final text, steer.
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
    assert len(deleted_call) == 1, "the deleted tool call line is still in the log"
    assert len(deleted_result) == 1, "the deleted big tool result is still in the log"

    def _line_index(predicate) -> int:
        return next((i for i, item in enumerate(items) if predicate(item)), -1)

    read_call_i = _line_index(
        lambda item: item.get("role") == "assistant"
        and any(part.get("type") == "tool_call" and part.get("name") == "workspaces__read_workspace_file"
                for part in item.get("parts") or [])
    )
    result_i = _line_index(
        lambda item: item.get("role") == "tool"
        and any(part.get("type") == "tool_result" and "filler-" in part.get("output", "")
                for part in item.get("parts") or [])
    )
    record_i = _line_index(lambda item: item.get("kind") == "history_edit")
    ctx_call_i = _line_index(
        lambda item: item.get("role") == "assistant"
        and any(part.get("type") == "tool_call" and part.get("name") == "ctx__delete"
                for part in item.get("parts") or [])
    )
    ctx_answer_i = _line_index(
        lambda item: item.get("role") == "tool" and _CTX_DELETE_ANSWER in _log_line_text(item)
    )
    final_i = _line_index(
        lambda item: item.get("role") == "assistant" and _FINAL in _log_line_text(item)
    )
    steer_i = _line_index(lambda item: _STEER in _log_line_text(item))
    assert (
        0 <= read_call_i < result_i < record_i < ctx_call_i < ctx_answer_i < final_i < steer_i
    ), (
        "the log must hold the two messages, then the record, then the turn's "
        f"later messages, in that order: {read_call_i} {result_i} {record_i} "
        f"{ctx_call_i} {ctx_answer_i} {final_i} {steer_i}"
    )
    assert all(_tool_names(r) for r in reqs), (
        "a call with no tools is a compaction summariser's; none may have run"
    )
    assert not [r for r in records if r["kind"] == "compaction_marker"], (
        "the same-turn delete must not trigger a hard compaction"
    )
