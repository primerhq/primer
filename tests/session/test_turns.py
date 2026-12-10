"""A STEER record sits inside the open turn (mid-turn steering, plan Task 1).

Spec docs/superpowers/specs/2026-12-09-mid-turn-steering-design.md section
5.4. STEER is neither a USER_INPUT nor a terminal, so the turn counting and
the window scanner need no change; an unknown kind falls inside the open
window. These tests pin that the counting and the scanner agree on a log
whose turn carries a steer record.
"""

import json

from primer.session.terminals import CLOSES, INSIDE, TurnWindowScanner
from primer.session.turns import count_turn_state, has_open_turn


def _rec(seq, kind, **payload):
    return json.dumps({"seq": seq, "kind": kind, "payload": payload,
                       "created_at": "2026-12-09T00:00:00+00:00"})


def test_steer_is_inside_the_open_turn():
    """One turn, closed; the steer lands between the tool round and the done."""
    lines = [
        _rec(1, "user_input", text="hi"),
        _rec(2, "tool_call", tool_name="search"),
        _rec(3, "tool_result", ok=True),
        _rec(4, "steer", text="change course"),
        _rec(5, "done"),
    ]
    tc = count_turn_state(lines, cursor=0)
    assert (tc.open_user_inputs, tc.terminals, tc.open_turns) == (1, 1, 0)
    assert has_open_turn(lines, cursor=0) is False

    scanner = TurnWindowScanner()
    verdicts = [scanner.feed(json.loads(line)) for line in lines]
    assert verdicts == [INSIDE, INSIDE, INSIDE, INSIDE, CLOSES]