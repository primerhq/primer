"""One scripted session through every path of compaction (``tests/_support/off_golden.py``), and what each turn sent and wrote."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from primer.model.chat import TextPart
from tests._support.off_golden import PRIOR_SUMMARY, TOOL_RESULT_CHARS, part_fingerprint, run_scenario, trigger_tokens


@pytest.fixture(scope="module")
def scripted() -> dict[str, Any]:
    """A sync fixture, so the run gets its own event loop."""
    return asyncio.run(run_scenario())


def test_the_recent_window_keeps_the_newest_results_whole_so_tier_2_summarises(scripted) -> None:
    """Turn 1's four oversized results all sit inside the eight-newest recency window, so tier 1 elides
    nothing and tier 2 summarises: the turn's prompt still carries the newest result raw (the marker's
    kept tail), and the file holds every result raw."""
    turn = scripted["turns"][0]
    assert turn["llm_calls"] == 2
    assert len(turn["file"]["markers"]) == 1
    assert turn["file"]["bytes"] >= 4 * TOOL_RESULT_CHARS
    assert [l["preview"] for l in turn["file"]["lines"] if l.get("message") == "tool"] == [
        f"<tool_result call_{i} {TOOL_RESULT_CHARS} chars>" for i in range(4)
    ]
    sent = [p[1] for m in scripted["calls"][1]["messages"] if m["role"] == "tool" for p in m["parts"]]
    assert len(sent) == 1 and sent[0] > 50_000, "the kept tail's newest result goes out raw"


def test_tier_2_summarises_and_writes_one_marker(scripted) -> None:
    turn = scripted["turns"][1]
    assert turn["llm_calls"] == 2
    assert len(turn["file"]["markers"]) == 1
    summariser, answer = scripted["calls"][2], scripted["calls"][3]
    assert summariser["tool_ids"] == [] and answer["tool_ids"] != []


def test_the_tier_2_marker_keeps_the_tail_and_the_input_the_turn_answers(scripted) -> None:
    marker = scripted["turns"][1]["file"]["markers"][0]
    kept = marker["kept_tail"]
    assert kept[-1]["preview"] == "turn 2: next", "the unanswered input is the last thing the marker keeps"
    assert [k["message"] for k in kept] == ["assistant", "user", "assistant", "user"][-len(kept):]
    assert 2 <= len(kept) < 9, "a tail, bounded by size: not the whole history and not nothing"
    later = scripted["turns"][2]["file"]["markers"]
    assert all("kept_tail" in m for m in later), "every tier-2 marker records its tail"


def test_the_overflow_replay_force_compacts_and_reruns_the_loop(scripted) -> None:
    turn = scripted["turns"][2]
    assert turn["llm_calls"] == 3
    assert len(turn["file"]["markers"]) == 2, "the seeded prior marker, then the forced compaction's"
    rejected, summariser, retry = scripted["calls"][4:7]
    assert (bool(rejected["tool_ids"]), bool(summariser["tool_ids"]), bool(retry["tool_ids"])) == (True, False, True)


def test_the_forced_compaction_runs_over_a_reconstructed_summary_and_folds_it(scripted) -> None:
    """Turn 3's session was compacted before, so its history is [summary, tail, ...] when the forced compaction
    runs: the chain every long session lives in."""
    turn = scripted["turns"][2]
    first, second = turn["file"]["markers"]
    assert second["seq"] > first["seq"], "the forced marker is written after the seeded one"
    assert "kept_tail" in first and "kept_tail" in second
    assert [k["preview"] for k in first["kept_tail"]] == ["turn 3 earlier question", "turn 3 earlier answer"]
    prior = part_fingerprint(TextPart(text=PRIOR_SUMMARY), "no-session")
    rejected, summariser, retry = scripted["calls"][4:7]

    def holds_the_prior_summary(call) -> bool:
        return any(prior in message["parts"] for message in call["messages"])

    assert holds_the_prior_summary(rejected), "the rejected prompt began with the reconstructed summary"
    assert holds_the_prior_summary(summariser), "the summariser read the prior summary with the rest of the head"
    assert not holds_the_prior_summary(retry), "the retry's prompt holds the new summary, which folded the old one"


def test_steers_during_compaction_land_after_the_marker_in_order_and_the_turn_answers_them(scripted) -> None:
    turn = scripted["turns"][3]
    lines = turn["file"]["lines"]
    marker = max(i for i, l in enumerate(lines) if l.get("record") == "compaction_marker")
    assert [l["preview"] for l in lines[marker + 1:]] == [
        "STEER-DURING-COMPACTION-1", "STEER-DURING-COMPACTION-2", "turn-4-ok",
    ]
    # The steers the window's close drained are handed to the in-flight turn, after its history, in order.
    turn_call = scripted["calls"][8]
    steers = [
        {"role": "user", "parts": [part_fingerprint(TextPart(text=f"STEER-DURING-COMPACTION-{i}"), "no-session")]}
        for i in (1, 2)
    ]
    assert turn_call["messages"][-2:] == steers
    assert turn_call["messages"][-3]["role"] == "assistant"


def test_every_scripted_llm_call_is_accounted_for(scripted) -> None:
    assert scripted["call_count"] == 12 == sum(t["llm_calls"] for t in scripted["turns"])
    assert [c["call"] for c in scripted["calls"] if not c["tool_ids"]] == [1, 3, 6, 8, 11], "the five summariser calls"


def test_a_turn_call_carries_the_tools_and_the_summariser_call_none(scripted) -> None:
    turn_call, summariser = scripted["calls"][1], scripted["calls"][0]
    assert turn_call["kwargs"] == {"max_output_tokens": "None", "temperature": "None", "tool_choice": "'auto'"}
    assert summariser["kwargs"] == {"max_output_tokens": "4096", "temperature": "0.0"}
    assert turn_call["response_format"] is None
    assert (len(turn_call["tool_ids"]), summariser["tool_ids"]) == (7, [])


def test_the_boundary_turns_pin_that_the_trigger_fires_at_the_trigger_not_one_under(scripted) -> None:
    under, at = scripted["turns"][4], scripted["turns"][5]
    trigger = trigger_tokens()
    assert (under["target_estimate"], at["target_estimate"]) == (trigger - 1, trigger)
    assert under["llm_calls"] == 1 and at["llm_calls"] == 2
    assert under["file"]["markers"] == [], "one token under: no compaction at all"
    assert len(at["file"]["markers"]) == 1, "at the trigger: tier 2 summarises and writes a marker"
    sent = lambda call: [p[1] for m in call["messages"] if m["role"] == "tool" for p in m["parts"]]  # noqa: E731
    assert all(length > 50_000 for length in sent(scripted["calls"][9])), "one token under: the raw results are sent"
    assert len(sent(scripted["calls"][11])) == 1, \
        "at the trigger: the turn's prompt keeps only the marker's tail (the newest result), the rest summarised"
