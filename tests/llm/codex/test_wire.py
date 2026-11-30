"""The codex wire builders: aliases, dynamic tools and the conversation encoding.

``alias_for``/``call_id_for`` keep a scoped tool id inside codex's tool
namespace (and a call correlated with its output); ``build_dynamic_tools``
builds the ``dynamicTools`` specs plus the developer instruction ``tool_choice``
needs; ``encode_conversation`` splits the history into the app-server's three
surfaces (base instructions, inject items, turn input).
"""

from __future__ import annotations

import base64
import hashlib
import re

import pytest

from primer.llm.codex.wire import (
    alias_for,
    build_dynamic_tools,
    call_id_for,
    encode_conversation,
)
from primer.model.chat import (
    ImagePart,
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
        args_schema={"type": "object", "properties": {}},
    )


# ---- alias_for / call_id_for --------------------------------------------------


def test_alias_for_passes_through_safe_ids():
    assert alias_for("weather__get_weather") == "weather__get_weather"
    assert alias_for("a") == "a"


def test_alias_for_hashes_ids_longer_than_sixty_four():
    long_id = "weather__" + "x" * 100
    a = alias_for(long_id)
    assert len(a) == 64
    assert a.endswith("_" + hashlib.sha256(long_id.encode("utf-8")).hexdigest()[:8])
    # two ids sharing the 55-char prefix still get distinct aliases
    other = alias_for("weather__" + "y" * 100)
    assert other != a


def test_alias_for_sanitizes_exotic_characters():
    exotic = "tool with spaces! and /slashes"
    a = alias_for(exotic)
    assert re.fullmatch(r"[A-Za-z0-9_-]+", a)
    assert a.endswith("_" + hashlib.sha256(exotic.encode("utf-8")).hexdigest()[:8])


def test_call_id_for_uses_the_same_rule():
    assert call_id_for("call-1") == "call-1"
    long_raw = "c" * 100
    assert call_id_for(long_raw) == alias_for(long_raw)
    assert len(call_id_for(long_raw)) == 64


# ---- build_dynamic_tools ------------------------------------------------------


def test_build_dynamic_tools_none():
    assert build_dynamic_tools(None, None) == ([], {}, "")


def test_build_dynamic_tools_auto_lists_every_tool():
    tools = [_tool("a__x"), _tool("b__y")]
    specs, aliases, dev = build_dynamic_tools(tools, "auto")
    assert [s["name"] for s in specs] == ["a__x", "b__y"]
    assert specs[0] == {
        "type": "function",
        "name": "a__x",
        "description": "a__x does the thing.",
        "inputSchema": {"type": "object", "properties": {}},
    }
    assert aliases == {"a__x": "a__x", "b__y": "b__y"}
    assert dev == ""
    # "auto" and no choice list the same
    assert build_dynamic_tools(tools, None) == build_dynamic_tools(tools, "auto")


def test_build_dynamic_tools_none_choice_lists_nothing_but_keeps_the_aliases():
    specs, aliases, dev = build_dynamic_tools([_tool("a__x")], "none")
    assert specs == []
    assert aliases == {"a__x": "a__x"}
    assert dev == ""


def test_build_dynamic_tools_required_forces_a_call():
    specs, aliases, dev = build_dynamic_tools([_tool("a__x"), _tool("b__y")], "required")
    assert [s["name"] for s in specs] == ["a__x", "b__y"]
    assert dev == (
        "You must call at least one of the provided tools in this turn "
        "before giving a final answer."
    )


def test_build_dynamic_tools_forced_named_tool_lists_only_that_tool():
    specs, aliases, dev = build_dynamic_tools([_tool("a__x"), _tool("b__y")], "b__y")
    assert [s["name"] for s in specs] == ["b__y"]
    assert aliases == {"a__x": "a__x", "b__y": "b__y"}
    assert dev == "You must call the tool `b__y` in this turn."


def test_build_dynamic_tools_unknown_named_tool_raises():
    with pytest.raises(BadRequestError, match="unknown tool"):
        build_dynamic_tools([_tool("a__x")], "nope__z")


# ---- encode_conversation ------------------------------------------------------


def test_encode_conversation_single_user_message_is_the_turn_input():
    base, inject, turn = encode_conversation(
        [Message(role="user", parts=[TextPart(text="hi")])]
    )
    assert base == ""
    assert inject == []
    assert turn == [{"type": "text", "text": "hi"}]


def test_encode_conversation_joins_system_prompts_in_order():
    base, inject, turn = encode_conversation([
        Message(role="system", parts=[TextPart(text="sys one")]),
        Message(role="system", parts=[TextPart(text="sys two")]),
        Message(role="user", parts=[TextPart(text="hi")]),
    ])
    assert base == "sys one\n\nsys two"
    assert inject == []
    assert turn == [{"type": "text", "text": "hi"}]


def test_encode_conversation_tool_tail_starts_an_inputless_turn():
    """A history ending in a tool round: the results ride in the inject items and the turn input is empty."""
    base, inject, turn = encode_conversation([
        Message(role="user", parts=[TextPart(text="first")]),
        Message(role="assistant", parts=[
            TextPart(text="let me check"),
            ToolCallPart(id="c1", name="fs__read", arguments={"path": "x"}),
        ]),
        Message(role="tool", parts=[ToolResultPart(id="c1", output="contents")]),
    ])
    assert base == ""
    assert turn == []
    assert inject == [
        {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "first"}]},
        {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "let me check"}]},
        {"type": "function_call", "call_id": "c1", "name": "fs__read",
         "arguments": "{\"path\": \"x\"}"},
        {"type": "function_call_output", "call_id": "c1", "output": "contents"},
    ]


def test_encode_conversation_user_tail_injects_the_prior_history():
    base, inject, turn = encode_conversation([
        Message(role="user", parts=[TextPart(text="first")]),
        Message(role="assistant", parts=[TextPart(text="answer")]),
        Message(role="user", parts=[TextPart(text="second")]),
    ])
    assert turn == [{"type": "text", "text": "second"}]
    assert inject == [
        {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "first"}]},
        {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "answer"}]},
    ]


def test_encode_conversation_error_tool_result_carries_the_error_prefix():
    _, inject, turn = encode_conversation([
        Message(role="assistant", parts=[
            ToolCallPart(id="c9", name="fs__read", arguments={}),
        ]),
        Message(role="tool", parts=[ToolResultPart(id="c9", output="no such file", error=True)]),
    ])
    assert turn == []
    assert inject[-1] == {
        "type": "function_call_output", "call_id": "c9", "output": "[error] no such file",
    }


def test_encode_conversation_image_data_becomes_a_base64_data_uri():
    raw = b"\x89PNG fake bytes"
    encoded = base64.b64encode(raw).decode("ascii")
    _, _, turn = encode_conversation([
        Message(role="user", parts=[ImagePart(data=raw, mime_type="image/png")]),
    ])
    assert turn == [{"type": "image", "url": f"data:image/png;base64,{encoded}"}]


def test_encode_conversation_image_url_rides_as_is():
    _, _, turn = encode_conversation([
        Message(role="user", parts=[ImagePart(url="https://img.example/a.png")]),
    ])
    assert turn == [{"type": "image", "url": "https://img.example/a.png"}]


def test_encode_conversation_must_end_with_user_or_tool():
    with pytest.raises(BadRequestError, match="user or tool"):
        encode_conversation([
            Message(role="user", parts=[TextPart(text="hi")]),
            Message(role="assistant", parts=[TextPart(text="done")]),
        ])


def test_encode_conversation_rejects_an_empty_history():
    with pytest.raises(BadRequestError):
        encode_conversation([])
    with pytest.raises(BadRequestError):
        encode_conversation([Message(role="system", parts=[TextPart(text="s")])])
