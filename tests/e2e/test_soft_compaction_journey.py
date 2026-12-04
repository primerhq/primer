"""Journey: soft compaction on a live workspace session (compaction controls, task 7).

A scripted agent with ``soft_compaction`` on and a 32,768 context (the 8,192 output
reserve is ``min(8192, 32768 // 2)``, so the usable budget is 24,576). The fixed
part of the prompt (the workspace system prompt plus the ten offered tools) is
about 5,000 tokens. The soft trigger sits at 0.3, i.e. 7,372 estimated tokens; the
hard trigger keeps its default 0.9, i.e. 22,118. The agent's first turn reads a
20,000-character file (about 5,000 tokens of tool result): its first call (about
5,000) is under the soft line and goes out with no note; the second (about
10,000) is over it and far under the hard trigger, so it goes out with the warning
note appended at the end and no automatic compaction runs.

The turn's messages persist at the turn's end and take anchors behind the seeded
instruction (anchor 0): the tool call is 1, the big result 2, the final text 3,
and the steer (which starts the second turn) is 4. The steer's first call sees
the big result rendered at its anchor, with the note, and the script calls
``ctx__delete`` on the result's block, anchors 1 and 2 (a tool call and its result
go together). The delete is stored as one ``history_edit`` record; the next
call's prompt no longer carries the big result (about 5,200 tokens, back under the
soft line) and goes out with no note. The session's messages endpoint still
returns the deleted messages (the log is append-only) plus the record, and no
compaction marker was written.

The note is a trailing USER message, so the script keys off the ANCHORED tool
result (``[#2] ...``, which exists only once the result is persisted) rather than
the last user message: on every call that carries the note the last user message
IS the note. The same caveat applies to the tool predicates: the mock's
``when_tool_result`` and ``when_last_tool_result_contains`` see the whole request,
not the current turn.

The e2e suite is CPU-exclusive (AGENTS.md section 5): the lead and CI run it, so
this journey only needs to collect here (``PRIMER_RUN_E2E=1 ... --collect-only``).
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
# 5,000 tokens) that lands just over the soft line (7,372) and far under the hard
# trigger (22,118) of the 24,576 usable budget below, so no automatic compaction
# can run between the two turns.
_BLOB = "filler-" + "z" * 19_993
_INSTRUCTIONS = "read big.txt and answer when done"
_STEER = "the file is read, now tell me the size"
_FINAL = "the file is 20000 characters"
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

    # Rules in the order they must match (see the module docstring: the note is
    # a trailing user message, and the tool predicates see the whole request,
    # not the current turn):
    #   call A (turn 1, no tool result yet)               -> the read
    #   call B (turn 1, the big result still unanchored)  -> the answer
    #   call C (turn 2, the big result rendered at [#2])  -> the delete
    #   call D (turn 2, the delete's "deleted #" answer)  -> the answer
    rules = [
        Rule(when_last_tool_result_contains=_CTX_DELETE_ANSWER, emit_text=_FINAL),
        Rule(
            when_last_tool_result_contains='[#2] {"path": "big.txt"',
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

    # Call A (turn 1, first call): under the soft line, no note, nothing big yet.
    assert not _has_note(reqs[0]) and not _has_blob(reqs[0])
    # Calls B and C (at or above the soft line, under the hard trigger): the big
    # result and the note, and on both the note is the LAST message of the
    # request (the spec appends it at the end of the prompt).
    for i in (1, 2):
        assert _has_blob(reqs[i]) and _has_note(reqs[i]), f"call {i} missed the note"
        last = reqs[i]["messages"][-1]
        assert last.get("role") == "user" and "Your context is about" in _content(last), (
            f"call {i}: the note must be the last message of the request"
        )
    # Call C (turn 2, first call): the seeded instruction is the first user
    # message at anchor 0, the steer sits at anchor 4 (the note occupies the
    # last-user position behind it), and the big result is rendered at its
    # anchor.
    assert _first_user(reqs[2]).startswith("[#0] "), "the instruction is the log's first message"
    assert any(
        _content(m).startswith("[#4] ") and _STEER in _content(m)
        for m in reqs[2]["messages"] if m.get("role") == "user"
    ), "the steer is the run's fifth message, anchor 4"
    blob_message = _blob_tool_message(reqs[2])
    assert blob_message is not None and _content(blob_message).startswith("[#2] ")
    # Call D (turn 2, after the delete): the big result is gone, no note, the
    # steer is the last user message again (no note behind it), and the prompt
    # is smaller than call C's.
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
    assert all(_tool_names(r) for r in reqs), (
        "a call with no tools is a compaction summariser's; none may have run"
    )
    assert not [r for r in records if r["kind"] == "compaction_marker"], (
        "the soft delete must not trigger a hard compaction"
    )
