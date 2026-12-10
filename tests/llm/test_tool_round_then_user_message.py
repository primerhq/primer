"""``[assistant tool_use, tool result, user]`` is what a failed turn leaves in the history and a new user message follows.

The overflow recovery persists the completed tool rounds of a turn that ended in failure (so the next turn does
not run them again), and the user's next message then lands right after them. The adapters must turn that
shape into a request the provider accepts: the tool_use answered by the very next message, the result carrying
the call's id (and, for Gemini, its name), and the user's text after it, not between them.

The lower half pins the mid-turn steering shape from the same file: a ``system`` message first and the
steering text as the user message AFTER the completed tool round. Every wire format carries the result and
then the user text, in that order, with no merge and no loss (spec 5.5).
"""

from __future__ import annotations

from primer.llm import openchat, openrouter
from primer.llm.agent_runtime.history import plan_replay
from primer.llm.anthropic import _messages_to_anthropic
from primer.llm.codex.wire import alias_for, call_id_for, encode_conversation
from primer.llm.gemini import _messages_to_gemini
from primer.llm.ollama import _messages_to_ollama
from primer.llm.openresponses import _messages_to_input_items
from primer.model.chat import Message, TextPart, ToolCallPart, ToolResultPart

SYSTEM_TEXT = "you are the test system"
FIRST_USER_TEXT = "read the files"
USER_TEXT = "try again, but smaller"
RESULT_TEXT = "[... 5000 chars omitted; this call ALREADY RAN, do NOT call it again ...]"


def _history() -> list[Message]:
    return [
        Message(role="system", parts=[TextPart(text=SYSTEM_TEXT)]),
        Message(role="user", parts=[TextPart(text=FIRST_USER_TEXT)]),
        Message(role="assistant", parts=[ToolCallPart(id="call_1", name="workspace__read", arguments={"path": "a.txt"})]),
        Message(role="tool", parts=[ToolResultPart(id="call_1", output=RESULT_TEXT)]),
        Message(role="user", parts=[TextPart(text=USER_TEXT)]),
    ]


def test_anthropic_answers_the_tool_use_in_the_next_message_and_puts_the_user_text_after_it() -> None:
    _, messages = _messages_to_anthropic(_history())
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "user"]
    assert messages[1]["content"][0]["type"] == "tool_use" and messages[1]["content"][0]["id"] == "call_1"
    answer = messages[2]["content"]
    assert answer[0]["type"] == "tool_result" and answer[0]["tool_use_id"] == "call_1", "the very next message answers it"
    assert messages[3]["content"][0]["type"] == "text", "the user's text comes after the result, not between call and result"


def test_gemini_answers_the_function_call_in_the_next_content_with_the_calls_name_and_id() -> None:
    _, contents = _messages_to_gemini(_history())
    assert [c.role for c in contents] == ["user", "model", "user", "user"]
    call = contents[1].parts[0].function_call
    response = contents[2].parts[0].function_response
    assert call.name == "workspace__read"
    assert response is not None and response.name == "workspace__read", "the result names the call it answers"
    assert response.id == "call_1" == call.id
    assert contents[3].parts[0].text == USER_TEXT


def test_openchat_and_openrouter_carry_the_result_then_the_user_text_in_order() -> None:
    for mod in (openchat, openrouter):
        rows = mod._messages_to_chat(_history())
        assert [row["role"] for row in rows] == ["system", "user", "assistant", "tool", "user"]
        assert rows[0]["content"] == SYSTEM_TEXT, "the system message is not lost"
        assert rows[1]["content"] == FIRST_USER_TEXT
        call = rows[2]["tool_calls"][0]
        assert call["id"] == "call_1" and call["function"]["name"] == "workspace__read"
        assert rows[3]["tool_call_id"] == "call_1" and rows[3]["content"] == RESULT_TEXT
        assert rows[4] == {"role": "user", "content": USER_TEXT}, "the user text is its own row after the result, not merged into it"


def test_openresponses_carries_the_result_then_the_user_text_in_order() -> None:
    items = _messages_to_input_items(_history())
    assert [item.get("type", "message") for item in items] == [
        "message", "message", "function_call", "function_call_output", "message",
    ]
    assert items[0]["role"] == "system" and items[0]["content"] == [{"type": "input_text", "text": SYSTEM_TEXT}]
    assert items[1]["role"] == "user" and items[1]["content"] == [{"type": "input_text", "text": FIRST_USER_TEXT}]
    call = items[2]
    out = items[3]
    assert call["call_id"] == "call_1" and call["name"] == "workspace__read"
    assert out["call_id"] == "call_1" and out["output"] == RESULT_TEXT
    user = items[4]
    assert user["role"] == "user"
    assert user["content"] == [{"type": "input_text", "text": USER_TEXT}], "the user text is its own item after the result, not merged into it"


def test_ollama_carries_the_result_then_the_user_text_in_order() -> None:
    rows = _messages_to_ollama(_history())
    assert [row["role"] for row in rows] == ["system", "user", "assistant", "tool", "user"]
    assert rows[0]["content"] == SYSTEM_TEXT, "the system message is not lost"
    assert rows[1]["content"] == FIRST_USER_TEXT
    function = rows[2]["tool_calls"][0]["function"]
    assert function["name"] == "workspace__read" and function["arguments"] == {"path": "a.txt"}
    assert rows[3]["content"] == RESULT_TEXT and rows[3]["tool_name"] == "workspace__read"
    assert rows[4] == {"role": "user", "content": USER_TEXT}, "the user text is its own row after the result, not merged into it"


def test_agent_runtime_history_sends_the_user_text_as_the_tail_and_keeps_the_round_in_the_system() -> None:
    # Claude Code and Antigravity both replay through this module: the tail is
    # the next call's input, the older history renders into the system text.
    plan = plan_replay(_history(), name_of=lambda name: name)
    assert len(plan.tail) == 1 and plan.tail[0].role == "user"
    assert len(plan.tail[0].parts) == 1 and plan.tail[0].parts[0].text == USER_TEXT, "the user text is the next call's input"
    assert plan.system_text.startswith(SYSTEM_TEXT)
    i_user = plan.system_text.index(f"[user] {FIRST_USER_TEXT}")
    i_call = plan.system_text.index('[assistant -> tool call] workspace__read {"path": "a.txt"}')
    i_result = plan.system_text.index(f"[tool result workspace__read] {RESULT_TEXT}")
    assert i_user < i_call < i_result, "the rendered history keeps the round's order"
    assert f"[user] {USER_TEXT}" not in plan.system_text, "the steering text is not double-rendered into the history"


def test_codex_carries_the_result_in_the_injects_and_the_user_text_in_the_turn_input() -> None:
    base, inject, turn = encode_conversation(_history())
    assert base == SYSTEM_TEXT
    assert turn == [{"type": "text", "text": USER_TEXT}], "the user text is the next call's turn input"
    assert [item["type"] for item in inject] == ["message", "function_call", "function_call_output"]
    assert inject[0]["content"] == [{"type": "input_text", "text": FIRST_USER_TEXT}]
    assert inject[1]["call_id"] == call_id_for("call_1") and inject[1]["name"] == alias_for("workspace__read")
    assert inject[2]["call_id"] == call_id_for("call_1") and inject[2]["output"] == RESULT_TEXT
