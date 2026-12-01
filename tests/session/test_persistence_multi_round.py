"""Multi-round part_ids: every text/reasoning round of a turn streams under its own part id.

A turn makes one stream round per tool round, and the coalesce buffers flush into a durable
record at every round's end (``ToolCallEnd``) and at ``Done``. The frontend keeps live parts
alive for the whole session, and a durable record finalizes its part (ui/foundation/
session-store.js): round 2's deltas and record landing on round 1's already-final part id
would be dropped by the client, and the round-2 answer would vanish from the transcript
(production finding: "dropped Round 2+ deltas" + the part id reused across rounds).

The first round keeps the legacy, round-less part_id (``part_id(node_id, kind, turn_no)``),
so single-round turns are byte-identical to before; every later round appends the node's
1-based round number (``x:text:1:2`` for the second round of node ``x``'s text in turn 1).
"""

from __future__ import annotations

from primer.model.chat import (
    Done,
    ReasoningDelta,
    TextDelta,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallStart,
)
from primer.model.workspace_session import SessionMessageKind
from primer.session.persistence import _CoalesceState, flush_partial_output, translate_stream_event
from primer.tap.delta import KIND_REASONING, KIND_TEXT, part_id


class _Sink:
    def __init__(self) -> None:
        self.delta_calls: list[tuple[str, str, str]] = []
        self.close_calls: list[str] = []

    def on_delta(self, pid: str, kind: str, delta: str) -> None:
        self.delta_calls.append((pid, kind, delta))

    def close(self, pid: str) -> None:
        self.close_calls.append(pid)


def _round(
    state: _CoalesceState,
    sink: _Sink,
    turn_no: int,
    node_id: str | None = None,
    text: str = "",
    reasoning: str = "",
    call_id: str = "call_0",
) -> list:
    """One stream round: optional text/reasoning, then a tool call (which flushes the round)."""
    if reasoning:
        translate_stream_event(
            ReasoningDelta(text=reasoning, index=0), state, node_id=node_id, delta_sink=sink, turn_no=turn_no
        )
    if text:
        translate_stream_event(
            TextDelta(text=text, index=0), state, node_id=node_id, delta_sink=sink, turn_no=turn_no
        )
    translate_stream_event(
        ToolCallStart(id=call_id, name="read_file", index=0),
        state, node_id=node_id, delta_sink=sink, turn_no=turn_no,
    )
    translate_stream_event(
        ToolCallDelta(id=call_id, arguments_delta='{"path":', index=0),
        state, node_id=node_id, delta_sink=sink, turn_no=turn_no,
    )
    out = translate_stream_event(
        ToolCallEnd(id=call_id, arguments={"path": "x"}, index=0),
        state, node_id=node_id, delta_sink=sink, turn_no=turn_no,
    )
    return out if isinstance(out, list) else [out]


def _text_pids(records: list) -> list[str]:
    return [r.payload["part_id"] for r in records if r.kind == SessionMessageKind.ASSISTANT_TOKEN]


def test_first_round_keeps_the_legacy_part_id_and_later_rounds_append_the_round() -> None:
    """Round 1 is byte-identical to before (``n1:text:1``); round 2+ gets ``:n`` (1-based round number)."""
    state = _CoalesceState()
    sink = _Sink()
    turn = 1

    round_1 = _round(state, sink, turn, node_id="n1", text="round one", call_id="c1")
    round_2 = _round(state, sink, turn, node_id="n1", text="round two", call_id="c2")
    # Round 3: the model's final answer, flushed by the Done.
    translate_stream_event(
        TextDelta(text="round three", index=0), state, node_id="n1", delta_sink=sink, turn_no=turn
    )
    last = translate_stream_event(
        Done(stop_reason="stop", raw_reason="stop"), state, node_id="n1", delta_sink=sink, turn_no=turn
    )
    round_3 = last if isinstance(last, list) else [last]

    base = part_id("n1", KIND_TEXT, turn)
    assert base == "n1:text:1"
    # Round 1: deltas and record on the legacy id, closed under it.
    assert _text_pids(round_1) == ["n1:text:1"]
    assert ("n1:text:1", KIND_TEXT, "round one") in sink.delta_calls
    assert "n1:text:1" in sink.close_calls
    # Round 2: its OWN id, not the already-finalized round-1 id.
    assert _text_pids(round_2) == ["n1:text:1:2"]
    assert ("n1:text:1:2", KIND_TEXT, "round two") in sink.delta_calls
    assert "n1:text:1:2" in sink.close_calls
    # Round 3 (the Done flush): the next id again - the Done's own round.
    assert _text_pids(round_3) == ["n1:text:1:3"]
    assert "n1:text:1:3" in sink.close_calls
    # The tool rounds' own part ids are scoped call ids, untouched by the round counter.
    assert "n1:tool:1:1" in sink.close_calls
    assert "n1:tool:1:2" in sink.close_calls


def test_reasoning_rounds_get_their_own_part_ids_too() -> None:
    state = _CoalesceState()
    sink = _Sink()

    _round(state, sink, 0, reasoning="thinking one", call_id="c1")
    round_2 = _round(state, sink, 0, reasoning="thinking two", call_id="c2")

    base = part_id(None, KIND_REASONING, 0)
    assert ("x:reasoning:0", KIND_REASONING, "thinking one") in sink.delta_calls
    assert ("x:reasoning:0:2", KIND_REASONING, "thinking two") in sink.delta_calls
    pids = [r.payload["part_id"] for r in round_2 if r.kind == SessionMessageKind.REASONING]
    assert pids == [base + ":2"], pids
    assert "x:reasoning:0:2" in sink.close_calls


def test_a_flush_without_content_still_consumes_the_round() -> None:
    """A round that produced no text (tools only) must still advance the node's counter: the
    next round's text lands on a fresh id, never on the base id round 1 already finalized."""
    state = _CoalesceState()
    sink = _Sink()

    _round(state, sink, 0, text="answer", call_id="c1")   # round 1: text, finalized at c1's end
    _round(state, sink, 0, call_id="c2")                  # round 2: tools only
    round_3 = _round(state, sink, 0, text="again", call_id="c3")  # round 3: text again

    assert _text_pids(round_3) == ["x:text:0:3"]
    assert ("x:text:0:3", KIND_TEXT, "again") in sink.delta_calls


def test_flush_partial_output_advances_the_round_per_node() -> None:
    """A turn cut short mid-round: the partial flush uses the CURRENT round's id (round 1: the
    legacy id), and the counter advances so a later round of the same state is fresh."""
    state = _CoalesceState()
    sink = _Sink()

    translate_stream_event(TextDelta(text="par", index=0), state, delta_sink=sink, turn_no=3)
    first = flush_partial_output(state, delta_sink=sink, turn_no=3)
    assert [r.payload["part_id"] for r in first] == [part_id(None, KIND_TEXT, 3)]
    assert "x:text:3" in sink.close_calls

    # The next round (if the turn continued) streams under the round-2 id.
    translate_stream_event(TextDelta(text="more", index=0), state, delta_sink=sink, turn_no=3)
    round_2 = _round(state, sink, 3, call_id="c1")
    assert _text_pids(round_2) == ["x:text:3:2"]


def test_independent_nodes_count_rounds_independently() -> None:
    """The counter is per node: a sibling node's flushes never consume this node's rounds."""
    state = _CoalesceState()
    sink = _Sink()

    _round(state, sink, 0, node_id="a", text="a1", call_id="ca1")
    _round(state, sink, 0, node_id="b", text="b1", call_id="cb1")
    round_a2 = _round(state, sink, 0, node_id="a", text="a2", call_id="ca2")
    round_b2 = _round(state, sink, 0, node_id="b", text="b2", call_id="cb2")

    assert _text_pids(round_a2) == ["a:text:0:2"]
    assert _text_pids(round_b2) == ["b:text:0:2"]
