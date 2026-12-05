"""Journey: a soft-compaction edit INSIDE the turn that made it (compaction
anchors task 1, the current-turn half of the e2e coverage).

A scripted agent with ``soft_compaction`` on and a 32,768 context (the 8,192
output reserve is ``min(8192, 32768 // 2)``, so the usable budget is 24,576).
The soft trigger sits at 0.3, i.e. 7,372 estimated tokens; the hard trigger
keeps its default 0.9, i.e. 22,118. The fixed part of the prompt (the
workspace system prompt plus the offered tools) is about 5,000 tokens.

The turn reads a 20,000-character file and, in the SAME turn, deletes its own
read call and its own big result. The seeded instruction took anchor 0, so N
(the stream length at the turn's start) is 1: the first call goes out under
the soft line with no note, and the call AFTER the read shows the read call
at [#1] and the result at [#N+1] = [#2], the two numbers the call showed -
over the soft line now, so the warning note is the trailing user message.
The script keys the delete on the result's content (the only tool message in
the request) and answers with ``ctx__delete`` on those two numbers.

The call after the delete carries neither the read call nor the result (both
hidden in the same turn) and is back under the soft line, so no note; it shows
the delete's own round at [#3] (the call) and [#4] (the answer), and answers.
After the turn the session log holds, in order: the read call, the result,
ONE ``history_edit`` record (op delete, anchors 1 and 2), the delete call,
the delete answer, and the turn's final text - the record rides the turn's
commit, before the first message numbered at or after the moment the delete
was made. The deleted messages are still in the raw log (append-only) and no
compaction marker was written.

A steer starts the second turn at anchor 6 (the record takes no number of its
own). Its first call hides the deleted pair and shows the later messages with
the numbers the first turn showed: the delete round still at [#3] and [#4],
the final text at [#5], the steer at [#6] - and it is under the soft line, so
no note.

The note is a trailing USER message and the mock's predicates see the whole
request, not the current turn, so every rule keys off content the mock can
see (the result's JSON, the delete's "deleted #" answer, the steer) - never
an anchor prefix the change under test moves.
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

# 20,000 chars: about 5,000 tokens as a tool result. With the fixed part (about
# 5,000 tokens) the first call is under the soft line (7,372) and the call
# after the read is over it and far under the hard trigger (22,118), so no
# automatic compaction can run. Sized from a real run against the live e2e
# server (the note's "used" figure is the guard's exact estimate).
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
    # Inputs (the seeded instruction, a steer) persist as user_input RECORDS
    # (the text in the payload); the turn's own messages persist as Message
    # lines (a part's text or the tool result's output).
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

    # Rules in the order they must match (the mock's predicates see the whole
    # request, not the current turn):
    #   the steer's call (turn 2): last tool result is the delete's answer AND
    #       the last user message is the steer                          -> size
    #   the call after the delete (turn 1, same turn): last tool result
    #       is the delete's answer                                      -> answer
    #   the call after the read (turn 1, same turn): last tool result is
    #       the big result                                              -> delete
    #       [1, 2] - the two numbers THAT CALL showed (N = 1)
    #   the first call (no tool result yet)                             -> read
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

    # Call A (turn 1, first call): under the soft line, no note, nothing big
    # yet, and the seeded instruction already carries anchor 0 (N = 1 when
    # the turn starts).
    assert not _has_note(reqs[0]) and not _has_blob(reqs[0])
    assert _first_user(reqs[0]).startswith("[#0] "), "the instruction is the log's first message"

    # Call B (turn 1, the call after the read): the turn's OWN round is
    # anchored from the call it appears in - the read call at [#1] and the
    # result at [#N+1] = [#2] - and the prompt is now over the soft line, so
    # the note is the LAST message of the request.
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

    # Call C (turn 1, the call after the delete, same turn): neither the read
    # call nor the result is carried (both hidden in the same turn), the
    # prompt is back under the soft line, so no note, and the delete's own
    # round shows at [#3] and [#4].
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

    # Call D (turn 2, the steer's first call): the deleted pair is hidden,
    # the later messages keep the numbers the first turn showed (the delete
    # round at [#3] and [#4], the final text at [#5]), the steer is at [#6],
    # and the prompt is under the soft line, so no note.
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

    # The log: in order, the read call, the result, ONE history_edit record,
    # the delete call, the delete answer, the final text, and the steer -
    # the record rides the turn's commit, before the first message numbered
    # at or after the moment the delete was made.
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
