"""The summariser's closing instruction must never become a user goal.

The incident: the compaction's closing instruction was sent as a plain trailing user message,
and the compaction prompt tells the summariser to preserve the user's goals verbatim - so a small
model summarised the instruction as the user's newest goal, and the agent's next turn obeyed it.

The fix, applied at the one construction site so every summariser path gets it: the request must
still END with a user-role message (a request ending in an assistant message is a prefill on
Anthropic and confuses some local chat templates), but that message is marked unmistakably as
the runtime's - the conversation has ended, the message is the runtime's request and not the
user's, and it must never be quoted or treated as a goal - and the summariser's system prompt
states the same boundary. The marked request carries none of the instruction's wording (the
format clause stands in the system message), so even a summariser that parrots the last
user-role message it was given cannot echo the instruction into the stored summary.

The scrub, applied at the one funnel every summariser path's text passes through before it is
stored: the stored summary is stripped of the marker's and the boundary's text. A summariser
that echoes nothing but the runtime's request leaves nothing to store, and the turn takes the
existing empty-summary path (the marker is never stored as the summary).

The scripted summarisers here do the worst cases: one answers a summary call by echoing the
LAST user-role message it was sent (the pure echo), one answers with that echo followed by the
real summary it wrote.
"""
from __future__ import annotations

import pytest

from primer.agent.compaction import (
    CompactionStrategy,
    SUMMARY_REQUEST_MARKER,
)
from primer.agent.prompts import DEFAULT_COMPACTION_PROMPT
from primer.model.chat import Done, Message, TextDelta, TextPart
from primer.model.except_ import BadRequestError, ServerError
from tests._support.off_golden import (
    append_messages, assistant_message, open_session, user_message,
)
from tests.agent.test_summariser_overflow_recovery import (
    OVERFLOW, _Window, _markers, _turn, _with_session,
)

# The user's concrete request the head ends with: the turn's real job.
MARKER_REQUEST = "Redraw the canvas and then reply with the revision number"

# The instruction's wording: what must not stand in the stored summary as a goal or constraint.
OLD_INSTRUCTION = "Now produce the summary as instructed. One dense paragraph; no headers, no lists."
INSTRUCTION_PHRASES = ("Now produce the summary", "One dense paragraph", "no headers, no lists")

# The boundary the lead's ruling requires both the system prompt and the trailing message to carry.
BOUNDARY_PHRASES = ("has ended", "the runtime's request, not the user's", "never be quoted")


def _head() -> list[Message]:
    return [
        Message(role="user", parts=[TextPart(text="Draw something on the canvas")]),
        Message(role="assistant", parts=[TextPart(text="I drew a circle.")]),
        Message(role="user", parts=[TextPart(text=MARKER_REQUEST)]),
    ]


def test_the_summary_request_marks_the_trailing_request_as_the_runtimes_and_the_system_carries_the_boundary():
    request = CompactionStrategy._summary_request(DEFAULT_COMPACTION_PROMPT, _head())
    system = request[0]
    trailing = request[-1]
    assert system.role == "system"
    assert trailing.role == "user", "the request must still end with a user-role message (prefill)"
    assert trailing.parts[0].text != OLD_INSTRUCTION, "the plain trailing instruction is the incident"
    # the old instruction's wording stands only in the system message: a summariser that parrots
    # the last user message cannot echo it (test 2 relies on this)
    for phrase in INSTRUCTION_PHRASES:
        assert phrase not in trailing.parts[0].text
        assert phrase in system.parts[0].text
    # the same boundary in both: the conversation has ended, the message is the runtime's
    for phrase in BOUNDARY_PHRASES:
        assert phrase in trailing.parts[0].text
        assert phrase in system.parts[0].text


async def _seed_marked(workspace, session) -> None:
    """A history under the trigger, ending in the user's concrete request: only a forced compaction touches it."""
    for i in range(6):
        await append_messages(
            workspace, session, user_message(f"filler {i}: " + "f" * 20_000), assistant_message(f"reply {i}"),
        )
    await append_messages(workspace, session, user_message(MARKER_REQUEST))


def _echo_window() -> _Window:
    """The worst-case summariser: it answers a summary call by echoing the LAST user-role message it was sent,
    and overflows the turn's first call (the provider's word) so the compaction is forced."""
    llm = _Window()

    def script(call):
        if call.is_summary:
            last = [
                part.text for m in call.messages for part in m.parts
                if m.role == "user" and isinstance(part, TextPart)
            ][-1]
            return [TextDelta(text=last, index=0), Done(stop_reason="stop", raw_reason="stop")]
        return BadRequestError(OVERFLOW) if not llm.summaries else None

    llm.script = script
    return llm


# What the echo carries behind the marker: the summary the summariser really wrote of the
# head. The scrub keeps exactly this.
REAL_TEXT = (
    "The user asked to draw on the canvas and then to redraw it, "
    "replying with the revision number."
)


def _marker_echo_window() -> _Window:
    """The echo with real work behind it: the summariser answers with the runtime's
    request marker followed by its actual summary of the head, and overflows the turn's
    first call (the provider's word) so the compaction is forced."""
    llm = _Window()

    def script(call):
        if call.is_summary:
            return [
                TextDelta(text=SUMMARY_REQUEST_MARKER + "\n\n" + REAL_TEXT, index=0),
                Done(stop_reason="stop", raw_reason="stop"),
            ]
        return BadRequestError(OVERFLOW) if not llm.summaries else None

    llm.script = script
    return llm


async def test_a_hard_compaction_summary_carries_no_instruction_wording(tmp_path):
    async def body(workspace, session):
        await _seed_marked(workspace, session)
        llm = _echo_window()
        # A pure echo of the runtime's request leaves nothing to store: the turn takes the
        # existing empty-summary path (the same ServerError the text-only and tool paths
        # raise for an empty final text), so no summary is stored at all - the marker never
        # becomes the summary, and no stored summary can carry the instruction's wording.
        with pytest.raises(ServerError, match="compaction produced empty summary text"):
            await _turn(session, llm)
        assert _markers(workspace, session) == [], "nothing was stored: the marker is never the summary"

    await _with_session(tmp_path, body)


async def test_a_summary_that_echoes_the_markers_request_keeps_only_the_real_text(tmp_path):
    async def body(workspace, session):
        await _seed_marked(workspace, session)
        await _turn(session, _marker_echo_window())
        (marker,) = _markers(workspace, session)
        summary = marker["payload"]["summary"]
        # The scrub removed the marker (and any boundary echo): the stored summary is the
        # compaction's header over the real text alone, and none of the instruction's
        # wording stands in it.
        assert summary.split("\n\n", 1)[1] == REAL_TEXT, "the marker stands in the stored summary"
        assert SUMMARY_REQUEST_MARKER not in summary
        for phrase in INSTRUCTION_PHRASES:
            assert phrase not in summary, f"the instruction's wording stands in the stored summary: {phrase!r}"

    await _with_session(tmp_path, body)


async def test_the_next_turn_input_ends_with_the_users_request_verbatim(tmp_path):
    async def body(workspace, session):
        await _seed_marked(workspace, session)
        # A pure echo now takes the empty-summary path (test 2), so the echo that completes
        # the turn is the marker behind real text: the next turn's input still ends with the
        # user's request verbatim.
        llm = _marker_echo_window()
        await _turn(session, llm)
        last = llm.turns[-1].messages[-1]
        assert last.role == "user" and last.parts[0].text == MARKER_REQUEST

    await _with_session(tmp_path, body)
