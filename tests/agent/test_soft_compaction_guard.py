"""The soft-compaction guard, the warning note and the composed guards (compaction controls, task 3).

The guard is the ``PromptGuard`` the executors install for an agent with
``soft_compaction`` on: every call carries the anchors (always), and the
warning note only while the estimate is at or above the soft trigger and
below the hard trigger. It also answers the ``ctx__`` tools through its
``ContextEditHandler`` face.
"""

import pytest

from primer.agent.compaction import CompactionStrategy, effective_budget
from primer.agent.context_edits import (
    AnchoredMessage,
    HistoryEdit,
    apply_edits,
    plan_delete,
    plan_replace,
    render_anchors,
)
from primer.agent.context_tools import CTX_TOOLS
from primer.agent.soft_compaction import (
    SOFT_NOTE_CARRY_ON,
    SOFT_NOTE_MARKER,
    SoftCompactionGuard,
    compose_guards,
    soft_note,
)
from primer.model.agent import Agent, AgentModel
from primer.model.chat import Message, TextPart, ToolCallPart, ToolResultPart
from primer.model.model_profile import ModelProfileConfig
from primer.model_profile import ResolvedModel


def _agent(**overrides) -> Agent:
    base = {
        "id": "a",
        "description": "d",
        "model": AgentModel(profile_id="p"),
        "soft_compaction": {"trigger_ratio": 0.5},
        "compaction_prompt": ["Keep the plan."],
    }
    base.update(overrides)
    return Agent(**base)


def _msg(role: str, chars: int) -> Message:
    return Message(role=role, parts=[TextPart(text="x" * chars)])


def _history(sizes) -> list[AnchoredMessage]:
    roles = ["user", "assistant", "user", "assistant", "user"]
    return [AnchoredMessage(i, _msg(roles[i % 5], n)) for i, n in enumerate(sizes)]


class _GuardKit:
    """A guard over a known history, with a recording persist."""

    def __init__(self, sizes=(400, 400, 400), *, usable=1000, hard_pct=80, agent=None):
        self.history = _history(sizes)
        self.edits: list[HistoryEdit] = []
        self.persisted: list[HistoryEdit] = []

        async def persist(edit: HistoryEdit, tokens_before: int, tokens_after: int, placed_at: int) -> HistoryEdit:
            # The store's face of the guard's ``persist`` (compaction controls): a
            # replace's ``summary_anchor`` is the guard's number at the moment it
            # was made (``placed_at``).
            saved = (
                HistoryEdit(
                    op=edit.op,
                    anchors=edit.anchors,
                    text=edit.text,
                    summary_anchor=placed_at,
                )
                if edit.op == "replace"
                else edit
            )
            self.persisted.append(saved)
            return saved

        self.guard = SoftCompactionGuard(
            agent=agent or _agent(),
            usable_tokens=usable,
            system_count=1,
            history=self.history,
            edits=self.edits,
            persist=persist,
            hard_pct=hard_pct,
            next_anchor=len(self.history),
        )

    def prompt(self, rest=()) -> list[Message]:
        return [Message(role="system", parts=[TextPart(text="sys")])] + [am.message for am in self.history] + list(rest)

    def expected_rendered(self, rest=()) -> list[Message]:
        # The prompt's tail after the history is the current turn: the guard anchors it,
        # continuing the stream from ``next_anchor``.
        view = [
            AnchoredMessage(None, self.prompt()[0]),
            *self.history,
            *[AnchoredMessage(len(self.history) + i, m) for i, m in enumerate(rest)],
        ]
        return render_anchors(apply_edits(view, self.edits))


NOTE_MARKER = SOFT_NOTE_MARKER  # the note's first line: the runtime's marker


def _note_message(messages: list[Message]) -> Message | None:
    last = messages[-1]
    if last.role == "user" and last.parts and isinstance(last.parts[0], TextPart) and NOTE_MARKER in last.parts[0].text:
        return last
    return None


# ---- the note rule -------------------------------------------------------------


@pytest.mark.asyncio
async def test_below_threshold_no_note_anchors_present():
    kit = _GuardKit((400, 400, 400))
    out = await kit.guard.before_call(kit.prompt(), tools=[])
    assert out == kit.expected_rendered()  # anchors rendered, no note
    assert _note_message(out) is None
    # The first history message carries its anchor prefix.
    assert out[1].parts[0].text.startswith("[#0] ")


@pytest.mark.asyncio
async def test_at_threshold_note_appended_last_and_start_unchanged():
    # Two 500-char messages plus the two ctx__ tool definitions: the estimate
    # (577) lands at or above the soft threshold (500) and far enough under
    # the hard one (800) that the note - now 145 tokens - still fits: the
    # guard omits the note when the note itself would reach the hard trigger.
    # The turn's own input rides the prompt after the history: the guard
    # anchors it (#2), and the note's "Largest messages" covers it too.
    turn = [Message(role="user", parts=[TextPart(text="y" * 250)])]
    kit = _GuardKit((500, 500))
    out = await kit.guard.before_call(kit.prompt(turn), tools=list(CTX_TOOLS))
    note = _note_message(out)
    assert note is not None  # at or above the soft threshold
    # The start of the prompt is exactly the anchor-rendered view: the note
    # appends one message and touches nothing before it.
    assert out[:-1] == kit.expected_rendered(turn)
    text = note.parts[0].text
    assert "Largest messages:" in text
    assert "#2 71 tokens (text)" in text  # the current turn's input, anchored, in the list
    assert "Keep the plan." in text  # the agent's compaction_prompt, when set
    assert "at 80%." in text  # the automatic-compaction sentence (hard_pct)
    assert "ctx__delete" in text and "ctx__replace" in text
    # The note reads as the runtime's, never as the user's request: it opens
    # with the marker and ends by carrying the model on with the task.
    assert text.startswith(SOFT_NOTE_MARKER)
    assert text.endswith(SOFT_NOTE_CARRY_ON)
    # The user's request is untouched: the turn's input holds its text
    # verbatim (under its anchor) and the note is the only message after the
    # last real one (the prefix assertion above pins the rest).
    assert out[-2].parts[0].text == "[#2] " + "y" * 250


@pytest.mark.asyncio
async def test_note_reaching_hard_is_treated_as_hard():
    # Three 1000-char messages: the estimate is below the hard trigger (800)
    # but adding the note would reach it, so the call goes out without the note.
    kit = _GuardKit((1000, 1000, 1000))
    out = await kit.guard.before_call(kit.prompt(), tools=[])
    assert _note_message(out) is None
    assert out == kit.expected_rendered()


@pytest.mark.asyncio
async def test_the_hard_sentence_is_left_out_without_a_hard_trigger():
    kit = _GuardKit((1000, 1000, 150), hard_pct=None)
    out = await kit.guard.before_call(kit.prompt(), tools=[])
    note = _note_message(out)
    assert note is not None  # with no hard trigger the note never reaches "hard"
    assert "Automatic compaction" not in note.parts[0].text


# ---- the tools through the guard ------------------------------------------------


@pytest.mark.asyncio
async def test_handler_answers_and_persists_once():
    import re

    # Four messages (user, assistant, user, assistant): none of them is the
    # unanswered input, so every edit below is reachable.
    kit = _GuardKit((400, 400, 400, 400))
    await kit.guard.before_call(kit.prompt(), tools=[])
    answer = await kit.guard.delete([0, 2])
    assert kit.persisted and len(kit.persisted) == 1  # persisted exactly once
    saved = kit.persisted[0]
    assert saved.op == "delete" and saved.anchors == (0, 2)
    assert kit.edits == [saved]  # the guard appended the persisted edit
    match = re.fullmatch(r"deleted #0, #2; ~(\d+) -> ~(\d+) tokens", answer)
    assert match, answer
    assert int(match.group(2)) < int(match.group(1))  # the edit freed tokens

    kit2 = _GuardKit((400, 400, 400, 400))
    await kit2.guard.before_call(kit2.prompt(), tools=[])
    answer = await kit2.guard.replace(0, 2, "the short version")
    saved = kit2.persisted[0]
    # Four history messages, no turn message numbered yet: the summary takes
    # the stream's next number, 4.
    assert saved.op == "replace" and saved.summary_anchor == 4 and saved.text == "the short version"
    match = re.fullmatch(r"replaced #0..#2 with #4; ~(\d+) -> ~(\d+) tokens", answer)
    assert match, answer
    assert int(match.group(2)) < int(match.group(1))


@pytest.mark.asyncio
async def test_edit_applies_to_the_next_call_in_the_same_turn():
    kit = _GuardKit((400, 1200, 400))
    await kit.guard.before_call(kit.prompt(), tools=[])
    await kit.guard.delete([1])
    # The next call of the same turn: the prompt grew with the tool round.
    tool_round = [
        Message(
            role="assistant",
            parts=[TextPart(text="trimming"), ToolCallPart(id="tc1", name="ctx__delete", arguments={"ids": [1]})],
        ),
        Message(role="tool", parts=[ToolResultPart(id="tc1", output="deleted", error=False)]),
    ]
    out = await kit.guard.before_call(kit.prompt(tool_round), tools=[])
    rendered = "\n".join(p.text for m in out for p in m.parts if isinstance(p, TextPart))
    assert "[#0] " in rendered and "[#2] " in rendered
    assert "[#1] " not in rendered  # the deleted anchor is gone from the next call


@pytest.mark.asyncio
async def test_after_edit_back_under_threshold_note_gone():
    kit = _GuardKit((1000, 1000, 150))
    out = await kit.guard.before_call(kit.prompt(), tools=[])
    assert _note_message(out) is not None  # over the soft threshold
    await kit.guard.delete([0, 1])  # drop the two large messages
    out = await kit.guard.before_call(kit.prompt(), tools=[])
    assert _note_message(out) is None  # back under: the note goes


# ---- guards composition ---------------------------------------------------------


class _RecordingGuard:
    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.before: list[int] = []
        self.after: list = []

    async def before_call(self, prompt: list[Message], *, tools: list) -> list[Message]:
        self.before.append(len(prompt))
        return [Message(role="user", parts=[TextPart(text=self.tag)])] + prompt

    def after_call(self, usage) -> None:
        self.after.append(usage)


@pytest.mark.asyncio
async def test_compose_guards_order():
    g1, g2 = _RecordingGuard("one"), _RecordingGuard("two")
    composed = compose_guards(g1, g2)
    out = await composed.before_call([_msg("user", 8)], tools=[])
    assert g1.before == [1] and g2.before == [2]  # in order, each seeing the previous output
    assert [m.parts[0].text for m in out[:2]] == ["two", "one"]
    composed.after_call("usage")
    assert g1.after == ["usage"] and g2.after == ["usage"]


# ---- the shared budget and note helpers ------------------------------------------


def test_effective_budget_is_the_hard_triggers_budget_math():
    model = ResolvedModel(
        profile_id="p", provider_id="prov", model_name="m", context_length=4096,
        config=ModelProfileConfig(),
    )
    strategy = CompactionStrategy()
    assert effective_budget(model.context_length, strategy.reserved_output_tokens) == strategy._effective_budget(model)
    # The reserved allowance clamps to at most half the context (behaviour unchanged).
    assert effective_budget(8192, 8192) == 4096
    assert effective_budget(2000, 8192) == 1000


def test_soft_note_leaves_the_hard_sentence_out_for_runs():
    with_hard = soft_note(pct=70, used=700, usable=1000, hard_pct=80, largest=[(1, 300, "result web_search")], compaction_prompt=None)
    without = soft_note(pct=70, used=700, usable=1000, hard_pct=None, largest=[(1, 300, "result web_search")], compaction_prompt=None)
    assert "Automatic compaction will summarise your older history at 80%." in with_hard
    assert "Automatic compaction" not in without
    assert "#1 300 tokens" in without
    assert "result web_search" in without
    # Both shapes read as the runtime's: the marker opens, the carry-on closes.
    for note in (with_hard, without):
        assert note.startswith(SOFT_NOTE_MARKER) and note.endswith(SOFT_NOTE_CARRY_ON)


def test_soft_note_opens_with_the_marker_and_ends_with_the_carry_on():
    # Every shape the builder emits - the hard sentence, the largest list and
    # the compaction_prompt in and out - opens with the marker line and ends
    # with the carry-on line; the compaction_prompt sits BEFORE the carry-on,
    # so the note still ends telling the model to carry on with the task.
    for hard_pct in (80, None):
        for largest in (((1, 300, "result web_search"),), ()):
            for prompt in ("Keep the plan.", None):
                note = soft_note(pct=70, used=700, usable=1000, hard_pct=hard_pct, largest=list(largest), compaction_prompt=prompt)
                assert note.startswith(SOFT_NOTE_MARKER), note
                assert note.endswith(SOFT_NOTE_CARRY_ON), note
                if prompt is not None:
                    assert note.index(prompt) < note.rindex(SOFT_NOTE_CARRY_ON)
