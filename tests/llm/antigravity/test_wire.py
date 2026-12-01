"""The agy wire builders: the argv and the replayed-tail stdin encoding.

``build_argv`` is the stripped flag set (the step's agent, the model, the
stream-json in/out contract, print mode; ``--effort`` and ``--json-schema``
only when given); ``encode_step`` builds the step's agent markdown (system
text, the older history rendered by the replay plan, the
``<primer_tools>`` listing or the no-tools directive, the json_schema
directive) and the one stdin line that carries the structured tail (the
last user message, or the one pending tool round rendered as completed
calls and results).
"""

from __future__ import annotations

import json

import pytest

from primer.llm.antigravity.wire import build_argv, encode_step
from primer.model.chat import (
    Message,
    TextPart,
    Tool,
    ToolCallPart,
    ToolResultPart,
)
from primer.model.except_ import BadRequestError


def _tool(tool_id: str) -> Tool:
    return Tool(
        id=tool_id,
        description=f"{tool_id} does the thing.",
        toolset_id="test",
        args_schema={"type": "object", "properties": {tool_id: {"type": "string"}}},
    )


def _user(text: str) -> Message:
    return Message(role="user", parts=[TextPart(text=text)])


# ---- build_argv ---------------------------------------------------------------


def test_build_argv_carries_the_stripped_flag_set():
    argv = build_argv("/usr/bin/agy", model="gemini-4-neon-high")
    assert argv == [
        "/usr/bin/agy",
        "--agent", "primer-step",
        "--model", "gemini-4-neon-high",
        "--disable-slash-commands",
        "--dangerously-skip-permissions",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "-p=",
    ]
    assert "--effort" not in argv, "no effort given, no flag sent"
    assert "--json-schema" not in argv, "no schema given, no flag sent"


def test_build_argv_adds_effort_and_json_schema_only_when_given():
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    argv = build_argv("agy", model="m", effort="high", json_schema=schema)
    assert argv[-4:] == ["--effort", "high", "--json-schema", json.dumps(schema)]
    # an empty effort is "not given" (the CLI's default applies)
    assert "--effort" not in build_argv("agy", model="m", effort="")
    assert "--json-schema" not in build_argv("agy", model="m", json_schema=None)


# ---- encode_step ----------------------------------------------------------------


def test_encode_step_user_tail_is_the_stdin_prompt():
    agent_md, user_line, selected, aliases = encode_step(
        [_user("hi")], tools=[],
    )
    assert user_line == {"event": "user", "message": {"content": "hi"}}
    assert selected == [] and aliases == {}
    assert "<primer_tools>" not in agent_md
    assert "Do not call any tools in this turn" in agent_md


def test_encode_step_system_prompt_rides_the_agent_markdown():
    agent_md, user_line, _selected, _aliases = encode_step(
        [Message(role="system", parts=[TextPart(text="be terse")]), _user("hi")],
    )
    assert agent_md.startswith("be terse")
    assert user_line["message"]["content"] == "hi"


def test_encode_step_replays_the_older_history_into_the_system_text():
    agent_md, user_line, _selected, _aliases = encode_step(
        [_user("first"), Message(role="assistant", parts=[TextPart(text="checking")]), _user("second")],
    )
    assert "<conversation_history>" in agent_md
    assert "[user] first" in agent_md
    assert "[assistant] checking" in agent_md
    assert "second" not in agent_md, "the tail is not part of the replayed history"
    assert user_line["message"]["content"] == "second"


def test_encode_step_replays_tool_rounds_in_the_older_history():
    agent_md, user_line, _selected, _aliases = encode_step(
        [
            _user("read it"),
            Message(role="assistant", parts=[
                ToolCallPart(id="c1", name="fs__read", arguments={"path": "x"}),
            ]),
            Message(role="tool", parts=[ToolResultPart(id="c1", output="contents")]),
            _user("and now what"),
        ],
    )
    assert "[assistant -> tool call] fs__read" in agent_md
    assert json.dumps({"path": "x"}, ensure_ascii=False) in agent_md, "the history renderer's own args dump"
    assert "[tool result fs__read] contents" in agent_md
    assert user_line["message"]["content"] == "and now what"


def test_encode_step_lists_the_tools_with_their_schemas():
    tools = [_tool("a__x"), _tool("b__y")]
    agent_md, _user_line, selected, aliases = encode_step([_user("hi")], tools=tools)
    assert [t.id for t in selected] == ["a__x", "b__y"]
    assert aliases == {"a__x": "a__x", "b__y": "b__y"}
    assert "<primer_tools>" in agent_md
    assert "ServerName=\"p\"" in agent_md
    assert "- a__x: a__x does the thing." in agent_md
    assert json.dumps(
        {"type": "object", "properties": {"a__x": {"type": "string"}}},
        ensure_ascii=False, separators=(",", ":"),
    ) in agent_md
    assert "Never call manage_task, list_resources, read_resource" in agent_md
    assert "MUST call" not in agent_md, "an auto choice names no forced call"


def test_encode_step_no_tools_directive_for_an_empty_list_and_none_choice():
    tools = [_tool("a__x")]
    for kwargs in ({"tools": []}, {"tools": tools, "tool_choice": "none"}):
        agent_md, _user_line, selected, aliases = encode_step([_user("hi")], **kwargs)
        assert selected == [] and aliases == {}
        assert "<primer_tools>" not in agent_md
        assert "Do not call any tools in this turn" in agent_md


def test_encode_step_required_choice_forces_a_call():
    tools = [_tool("a__x"), _tool("b__y")]
    agent_md, _user_line, selected, _aliases = encode_step(
        [_user("hi")], tools=tools, tool_choice="required",
    )
    assert [t.id for t in selected] == ["a__x", "b__y"]
    assert (
        'You MUST call at least one tool on MCP server "p" via '
        "call_mcp_tool in this turn."
    ) in agent_md


def test_encode_step_named_tool_choice_lists_only_that_tool():
    tools = [_tool("a__x"), _tool("b__y")]
    agent_md, _user_line, selected, aliases = encode_step(
        [_user("hi")], tools=tools, tool_choice="b__y",
    )
    assert [t.id for t in selected] == ["b__y"]
    assert aliases == {"b__y": "b__y"}
    assert "- b__y: b__y does the thing." in agent_md
    assert "- a__x:" not in agent_md
    assert (
        'You MUST call ToolName="b__y" on '
        'ServerName="p" via call_mcp_tool in this turn.'
    ) in agent_md


def test_encode_step_unknown_named_tool_choice_raises():
    with pytest.raises(BadRequestError, match="unknown tool"):
        encode_step([_user("hi")], tools=[_tool("a__x")], tool_choice="nope__z")


def test_encode_step_unsupported_tool_choice_raises():
    with pytest.raises(BadRequestError, match="unsupported tool_choice"):
        encode_step([_user("hi")], tools=[_tool("a__x")], tool_choice=42)  # type: ignore[arg-type]


def test_encode_step_pending_tool_round_is_the_stdin_tail():
    agent_md, user_line, _selected, _aliases = encode_step(
        [
            _user("read a and write b"),
            Message(role="assistant", parts=[
                TextPart(text="let me check"),
                ToolCallPart(id="c1", name="a__x", arguments={"path": "a.txt"}),
                ToolCallPart(id="c2", name="b__y", arguments={"path": "b.txt", "body": "x"}),
            ]),
            Message(role="tool", parts=[
                ToolResultPart(id="c1", output="a contents"),
                ToolResultPart(id="c2", output="written", error=True),
            ]),
        ],
        tools=[_tool("a__x"), _tool("b__y")],
    )
    prompt = user_line["message"]["content"]
    assert "[assistant -> tool call] a__x {\"path\":\"a.txt\"}" in prompt
    assert "[assistant -> tool call] b__y {\"path\":\"b.txt\",\"body\":\"x\"}" in prompt
    assert "[tool result a__x] a contents" in prompt
    assert "[tool result b__y error] written" in prompt
    assert "The tool results above are complete. Continue from them." in prompt
    # the pending round itself rides the stdin tail, not the replayed
    # history: the history block carries only the earlier user message
    assert "[user] read a and write b" in agent_md
    assert "[assistant -> tool call]" not in agent_md
    assert "[tool result" not in agent_md


def test_encode_step_must_end_with_user_or_tool():
    with pytest.raises(BadRequestError, match="user or tool"):
        encode_step([
            _user("hi"),
            Message(role="assistant", parts=[TextPart(text="done")]),
        ])


def test_encode_step_json_schema_is_a_raw_json_instruction():
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
    agent_md, _user_line, _selected, _aliases = encode_step(
        [_user("hi")], json_schema=schema,
    )
    assert "Respond ONLY with raw valid JSON matching this schema" in agent_md
    assert json.dumps(schema, ensure_ascii=False) in agent_md
    assert "no markdown code fences or backticks" in agent_md


def test_encode_step_media_parts_render_as_placeholders():
    from primer.model.chat import ImagePart

    agent_md, user_line, _selected, _aliases = encode_step(
        [Message(role="user", parts=[
            TextPart(text="what is this"),
            ImagePart(data=b"\x89PNG", mime_type="image/png"),
        ])],
    )
    assert user_line["message"]["content"] == "what is this\n[image: image/png]"
