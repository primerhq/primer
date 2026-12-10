"""The shared history split: the pending tail a runtime step must answer."""

from __future__ import annotations

import pytest

from primer.llm.agent_runtime.history import split_tail
from primer.llm.claude_code.history import plan_replay
from primer.model.chat import Message, TextPart, ToolCallPart, ToolResultPart
from primer.model.except_ import BadRequestError


def _msg(role: str, *parts) -> Message:
    return Message(role=role, parts=list(parts))


def test_split_tail_user_and_tool_round():
    u1 = _msg("user", TextPart(text="U1"))
    a1 = _msg("assistant", ToolCallPart(id="c1", name="read", arguments={}))
    t1 = _msg("tool", ToolResultPart(id="c1", output="contents"))
    u2 = _msg("user", TextPart(text="U2"))
    older, tail = split_tail([_msg("system", TextPart(text="S")), u1, a1, t1, u2])
    assert tail == [u2]
    assert older == [u1, a1, t1]
    # a history ending in tool results: the pending round IS the tail
    older, tail = split_tail([u1, a1, t1])
    assert tail == [a1, t1]
    assert older == [u1]


def test_split_tail_refuses_assistant_tail():
    u1 = _msg("user", TextPart(text="U1"))
    a1 = _msg("assistant", TextPart(text="A1"))
    with pytest.raises(BadRequestError, match="history must end with a user or tool message"):
        split_tail([u1, a1])
    with pytest.raises(BadRequestError):
        split_tail([_msg("system", TextPart(text="S"))])


def test_claude_replay_planner_leaves_terminal_validation_to_the_adapter():
    system = _msg("system", TextPart(text="instructions"))
    assistant = _msg("assistant", TextPart(text="last reply"))

    assert plan_replay([], name_of=str).tail == []
    system_only = plan_replay([system], name_of=str)
    assert (system_only.system_text, system_only.tail) == ("instructions", [])
    assistant_last = plan_replay([system, assistant], name_of=str)
    assert (assistant_last.system_text, assistant_last.tail) == ("instructions", [assistant])


def test_the_finish_check_round_replays_on_the_cli_runtimes():
    # The turn-continuation round re-sends the turn with the model's final answer
    # last; the loop closes the outgoing prompt with ONE user message carrying the
    # check (outgoing only), so the CLI runtimes, which refuse a history that ends
    # on an assistant message, accept the call. When the soft-compaction note was
    # appended first, the check joins that same user message: the call never ends
    # on two user messages in a row.
    from primer.agent.loop import TURN_CONTINUATION_NOTICE
    from primer.agent.tool_listing import with_closing_user_notice, with_trailing_notice

    system = _msg("system", TextPart(text="instructions"))
    u1 = _msg("user", TextPart(text="U1"))
    a1 = _msg("assistant", ToolCallPart(id="c1", name="read", arguments={}))
    t1 = _msg("tool", ToolResultPart(id="c1", output="contents"))
    final = _msg("assistant", TextPart(text="done"))
    turn = [system, u1, a1, t1, final]

    plain = with_closing_user_notice(turn, TURN_CONTINUATION_NOTICE)
    with_soft = with_closing_user_notice(with_trailing_notice(turn, "soft note"), TURN_CONTINUATION_NOTICE)
    assert [p.text for p in plain[-1].parts] == [TURN_CONTINUATION_NOTICE]
    assert [p.text for p in with_soft[-1].parts] == ["soft note", TURN_CONTINUATION_NOTICE]
    for prompt in (plain, with_soft):
        assert prompt[-1].role == "user" and prompt[-2] is final
        older, tail = split_tail(prompt)
        assert tail == [prompt[-1]]
        assert final in older
        plan = plan_replay(prompt, name_of=str)
        assert plan.tail[-1].role == "user"
        assert plan.tail[-1].parts[-1].text == TURN_CONTINUATION_NOTICE
    # The given messages are never touched.
    assert turn == [system, u1, a1, t1, final]
