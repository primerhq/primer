"""The messages route serves legacy role="user" Message lines reconciled against the modern
records (``_dedupe_legacy_user_input``): a line whose text a modern record already carries is
dropped, an uncovered one is backfilled as a synthesized USER_INPUT counting DOWN from seq 0.
A mid-turn steer writes its text BOTH as a steer record and as the user Message line
``_persist_turn`` commits at turn end, so the steer record must count as coverage: counting
user_input alone re-synthesized every fresh steer as a duplicate user_input at the END of the
log (the route serves file order unsorted, so the synthesized seq landed after the turn's
records, out of order) and showed the steer twice in the transcript.
"""

from __future__ import annotations

from primer.api.routers.sessions import _dedupe_legacy_user_input


def _user_line(text: str) -> dict:
    return {"role": "user", "parts": [{"type": "text", "text": text}]}


def test_a_mid_turn_steer_is_covered_by_its_steer_record():
    """The rotation journey's log shape: the wake steers' lines are covered by their user_input
    records and the mid-turn steer's line by its STEER record - nothing synthesizes, the record
    seqs stay sorted and unique, and the steer stays a steer."""
    items = [{"seq": 1, "kind": "user_input", "payload": {"text": "turn-00 begin"}}]
    items += [
        {"seq": n + 1, "kind": "user_input", "payload": {"text": f"turn-{n:02d} please"}}
        for n in range(1, 9)
    ]
    items.append({"seq": 10, "kind": "steer", "payload": {"text": "turn-09 please", "attribution": None, "pending_id": "p1"}})
    items += [{"seq": s, "kind": "assistant_token", "payload": {"text": "ANSWER-08"}} for s in range(11, 48)]
    items.append({"seq": 48, "kind": "tool_call", "payload": {"name": "workspace__exec"}})
    items.append({"seq": 49, "kind": "tool_result", "payload": {"output": "done"}})
    # the legacy user Message lines _persist_turn committed: the instruction, the wake steers, and
    # the mid-turn steer's (after the turn's seq-numbered records - the synthesized seq landed there)
    items += [_user_line(text) for text in ["turn-00 begin", *(f"turn-{n:02d} please" for n in range(1, 9)), "turn-09 please"]]
    items.append({"role": "assistant", "parts": [{"type": "text", "text": "ANSWER-08 ANSWER-09"}]})

    out = _dedupe_legacy_user_input(items, fallback_created_at="2026-12-10T00:00:00+00:00")

    assert not [o for o in out if isinstance(o.get("seq"), int) and o["seq"] <= 0], f"synthesized a record for a covered line: {out}"
    seqs = [o["seq"] for o in out if isinstance(o.get("seq"), int)]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs)) == 49
    assert [o["payload"]["text"] for o in out if o.get("kind") == "steer"] == ["turn-09 please"]
    user_inputs = sorted(o["payload"]["text"] for o in out if o.get("kind") == "user_input")
    assert user_inputs == sorted(["turn-00 begin", *(f"turn-{n:02d} please" for n in range(1, 9))])
    assert not [o for o in out if o.get("role") == "user"], "every legacy line was covered"


def test_a_legacy_opening_instruction_still_backfills_at_seq_zero():
    """The genuine case the synthesis exists for: a session created before the write-side fix,
    whose opening instruction lives ONLY as a legacy line, still gets its modern counterpart -
    synthesized at seq 0, ahead of every real record."""
    items = [
        _user_line("the old opening instruction"),
        {"seq": 1, "kind": "assistant_token", "payload": {"text": "hi"}},
        {"seq": 2, "kind": "done", "payload": {}},
    ]
    out = _dedupe_legacy_user_input(items, fallback_created_at="2026-11-01T00:00:00+00:00")
    [backfill] = [o for o in out if o.get("kind") == "user_input"]
    assert backfill["seq"] == 0
    assert backfill["payload"]["text"] == "the old opening instruction"
    assert backfill["created_at"] == "2026-11-01T00:00:00+00:00"
    assert [o["seq"] for o in out if isinstance(o.get("seq"), int)] == [0, 1, 2]