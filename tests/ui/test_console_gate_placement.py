"""Gate cards render at their tool call, not pinned to the bottom of the transcript (console stream approvals fix).

Two production findings: approval and resolved-decision cards (gateItems) all drew in ONE trailing map after the
conversation rows - out of conversation order, pinned at the bottom forever - and a legacy park whose
``resume_metadata`` carries no ``original_call`` drew a card with a blank tool chip and blank preview.

The fix has three pure pieces (all real ``nv-session-doc.jsx`` functions, run in V8):

* :func:`NV_gateInlineAnchors` - a gate item that names a ``tool_call_id`` matching a VISIBLE row's call id
  (a tool_call row directly, or a section row that folds it) is anchored to that top-level row; an item that
  matches nothing keeps the bottom placement (a card is never dropped, only misplaced).
* :func:`NV_enrichGateRows` - a legacy park row is filled with the call name/arguments its transcript
  ``tool_call`` record still holds (matched by the pending route's ``tool_call_id``), without mutating the
  served rows.
* the document's own wiring, pinned here as source (the inline site draws the anchored cards after the row,
  the trailing map skips the anchored and the just-decided, and a decide refetches the resolved records).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

DOC_PATH = Path(__file__).resolve().parents[2] / "ui" / "components" / "console" / "nv-session-doc.jsx"
DOC = DOC_PATH.read_text(encoding="utf-8")


def _function(src: str, name: str) -> str:
    start = src.index("function " + name + "(")
    return src[start : src.index("\n}\n", start) + len("\n}\n")]


@pytest.fixture
def ctx():
    from py_mini_racer import MiniRacer

    c = MiniRacer()
    c.eval("var window = globalThis;")
    c.eval(_function(DOC, "NV_rowToolCallIds"))
    c.eval(_function(DOC, "NV_gateInlineAnchors"))
    c.eval(_function(DOC, "NV_enrichGateRows"))
    try:
        yield c
    finally:
        c.close()


def _js(ctx, expr: str):
    return json.loads(ctx.eval(f"JSON.stringify({expr})"))


# ---------------------------------------------------------------------------
# NV_gateInlineAnchors
# ---------------------------------------------------------------------------


def _tool_call_row(seq: int, **payload):
    return {"seq": seq, "kind": "tool_call", "payload": payload}


def _section_row(seq: int, *children):
    return {"seq": seq, "kind": "section", "label": "working", "count": len(children), "rows": list(children)}


_ITEM = {"id": "pending:s-1:g1", "toolCallId": "call_raw_7", "kind": "approval"}


def test_an_item_anchors_to_the_tool_call_row_that_carries_its_provider_id(ctx) -> None:
    rows = [
        _tool_call_row(3, id="x:tool:0:1", raw_id="call_raw_7", name="write_file"),
        _tool_call_row(4, id="x:tool:0:2", raw_id="call_raw_8", name="read_file"),
    ]
    out = _js(ctx, f"NV_gateInlineAnchors([{json.dumps(_ITEM)}], {json.dumps(rows)})")
    assert out == {"byRow": {"3": [_ITEM]}, "inline": {"pending:s-1:g1": True}}


def test_an_item_anchors_to_the_section_row_that_folds_its_call(ctx) -> None:
    # A finished turn folds its call traffic into a section row (SH_collapseTurns): the
    # call row is a CHILD, the section is the top-level row the transcript map iterates
    # (a section carries its first child's seq). The card draws after the section.
    folded = _section_row(4, _tool_call_row(4, id="x:tool:0:2", raw_id="call_raw_7", name="write_file"))
    rows = [
        {"seq": 2, "kind": "assistant_message", "payload": {"text": "working"}},
        folded,
        {"seq": 5, "kind": "assistant_message", "payload": {"text": "done"}},
    ]
    out = _js(ctx, f"NV_gateInlineAnchors([{json.dumps(_ITEM)}], {json.dumps(rows)})")
    assert out["byRow"] == {"4": [_ITEM]}
    assert out["inline"] == {"pending:s-1:g1": True}


def test_the_newest_matching_row_wins_when_the_id_is_repeated(ctx) -> None:
    # The provider repeats tool_call ids across rounds; the anchor is the LAST matching
    # top-level row (the pending gate is the newest call the id names).
    rows = [
        _tool_call_row(3, id="x:tool:0:1", raw_id="call_raw_7", name="write_file"),
        _tool_call_row(7, id="x:tool:0:2", raw_id="call_raw_7", name="write_file"),
    ]
    out = _js(ctx, f"NV_gateInlineAnchors([{json.dumps(_ITEM)}], {json.dumps(rows)})")
    assert out["byRow"] == {"7": [_ITEM]}


def test_an_item_with_no_matching_row_is_not_inline(ctx) -> None:
    rows = [_tool_call_row(3, id="x:tool:0:1", raw_id="call_other", name="write_file")]
    out = _js(ctx, f"NV_gateInlineAnchors([{json.dumps(_ITEM)}], {json.dumps(rows)})")
    assert out == {"byRow": {}, "inline": {}}


def test_an_item_without_a_tool_call_id_is_not_inline(ctx) -> None:
    rows = [_tool_call_row(3, id="x:tool:0:1", raw_id="call_raw_7", name="write_file")]
    item = {"id": "pending:s-1:g2", "toolCallId": None, "kind": "approval"}
    out = _js(ctx, f"NV_gateInlineAnchors([{json.dumps(item)}], {json.dumps(rows)})")
    assert out == {"byRow": {}, "inline": {}}


def test_scoped_id_and_raw_id_and_tool_call_id_all_match(ctx) -> None:
    item = {"id": "pending:s-1:g3", "toolCallId": "x:tool:0:1", "kind": "approval"}
    rows = [_tool_call_row(3, id="x:tool:0:1", raw_id="call_raw_7", name="write_file")]
    out = _js(ctx, f"NV_gateInlineAnchors([{json.dumps(item)}], {json.dumps(rows)})")
    assert out["byRow"] == {"3": [item]}

    item2 = {"id": "pending:s-1:g4", "toolCallId": "call_raw_7", "kind": "approval"}
    out2 = _js(ctx, f"NV_gateInlineAnchors([{json.dumps(item2)}], {json.dumps(rows)})")
    assert out2["byRow"] == {"3": [item2]}

    row3 = {"seq": 9, "kind": "tool_call", "payload": {"tool_call_id": "call_raw_7", "name": "write_file"}}
    item3 = {"id": "pending:s-1:g5", "toolCallId": "call_raw_7", "kind": "approval"}
    out3 = _js(ctx, f"NV_gateInlineAnchors([{json.dumps(item3)}], {json.dumps([row3])})")
    assert out3["byRow"] == {"9": [item3]}


def test_several_items_on_one_row_and_two_rows_kept_separate(ctx) -> None:
    rows = [_tool_call_row(3, id="a", raw_id="r1", name="w"), _tool_call_row(4, id="b", raw_id="r2", name="r")]
    i1 = {"id": "p1", "toolCallId": "r1", "kind": "approval"}
    i2 = {"id": "p2", "toolCallId": "r1", "kind": "question"}
    i3 = {"id": "p3", "toolCallId": "r2", "kind": "approval"}
    out = _js(ctx, f"NV_gateInlineAnchors([{json.dumps(i1)}, {json.dumps(i2)}, {json.dumps(i3)}], {json.dumps(rows)})")
    assert out["byRow"] == {"3": [i1, i2], "4": [i3]}
    assert out["inline"] == {"p1": True, "p2": True, "p3": True}


def test_non_call_rows_name_nothing(ctx) -> None:
    rows = [{"seq": 1, "kind": "user_message", "payload": {"id": "call_raw_7", "text": "hi"}}]
    out = _js(ctx, f"NV_gateInlineAnchors([{json.dumps(_ITEM)}], {json.dumps(rows)})")
    assert out == {"byRow": {}, "inline": {}}


# ---------------------------------------------------------------------------
# NV_enrichGateRows
# ---------------------------------------------------------------------------


def test_a_legacy_park_row_is_filled_from_the_transcript_record(ctx) -> None:
    rows = [{
        "session_id": "s-1", "kind": "approval", "tool_call_id": "call_raw_7", "gate_id": "g1",
        "prompt": "write_file", "parked_at": "2026-11-01T00:00:00Z",
    }]
    records = [
        {"seq": 1, "kind": "user_input", "payload": {"text": "go"}},
        {"seq": 2, "kind": "tool_call", "payload": {
            "id": "x:tool:0:1", "raw_id": "call_raw_7", "name": "workspace__write_file",
            "arguments": {"path": "src/x.ts", "content": "y"},
        }},
    ]
    out = _js(ctx, f"NV_enrichGateRows({json.dumps(rows)}, {json.dumps(records)})")
    assert out[0]["resume_metadata"]["original_call"] == {
        "id": "call_raw_7", "name": "workspace__write_file",
        "arguments": {"path": "src/x.ts", "content": "y"},
    }
    # The served row is untouched (the resource's data is left as served).
    assert "resume_metadata" not in rows[0]


def test_a_row_that_already_names_a_call_passes_through_untouched(ctx) -> None:
    rows = [{
        "session_id": "s-1", "kind": "approval", "tool_call_id": "call_raw_7",
        "resume_metadata": {"original_call": {"name": "workspace__write", "arguments": {"p": "q"}}},
    }]
    records = [{"seq": 2, "kind": "tool_call", "payload": {"raw_id": "call_raw_7", "name": "other"}}]
    out = _js(ctx, f"NV_enrichGateRows({json.dumps(rows)}, {json.dumps(records)})")
    assert out[0]["resume_metadata"]["original_call"]["name"] == "workspace__write"


def test_a_row_with_no_matching_record_passes_through(ctx) -> None:
    rows = [{"session_id": "s-1", "kind": "approval", "tool_call_id": "call_x"}]
    out = _js(ctx, f"NV_enrichGateRows({json.dumps(rows)}, {json.dumps([])})")
    assert out == rows


# ---------------------------------------------------------------------------
# the document's wiring (source pins)
# ---------------------------------------------------------------------------


def test_the_transcript_draws_the_anchored_cards_after_their_row() -> None:
    """The row map wraps each row and draws the cards NV_gateInlineAnchors assigned to it."""
    m = re.search(r"NV_scopeToNode\(rows, nodeFilter\)\.map\(function \(r\) \{[\s\S]{0,700}?\}\)\}", DOC)
    assert m, "the transcript row map is intact"
    body = m.group(0)
    assert "gateAnchors.byRow[r.seq]" in body
    assert "renderTurn(r, 0)" in body
    assert "anchored.map(renderGateCard)" in body


def test_the_trailing_map_skips_the_anchored_and_the_just_decided() -> None:
    m = re.search(r"gateItems\.map\(function \(item\) \{[\s\S]{0,400}", DOC)
    assert m
    assert "if (gateAnchors.inline[item.id] || decided[item.id]) return null;" in m.group(0)


def test_the_anchors_are_computed_on_the_node_scoped_rows() -> None:
    """A card whose call row is outside the node filter keeps the bottom placement (never dropped)."""
    assert "NV_gateInlineAnchors(gateItems, NV_scopeToNode(rows, nodeFilter))" in DOC


def test_the_legacy_parks_are_enriched_before_the_attention_model_reads_them() -> None:
    m = re.search(r"var gateItems = window\.SH_toAttentionItems\(\{[\s\S]{0,300}\}\);", DOC)
    assert m
    assert "NV_enrichGateRows(gatePendingRows, records)" in m.group(0)


def test_a_decide_refetches_the_resolved_records() -> None:
    m = re.search(r"function refetchAll\(\) \{[\s\S]{0,500}?\n  \}", DOC)
    assert m
    assert "resolvedRecords.refetch();" in m.group(0)


def test_the_decided_marks_prune_when_the_pending_list_stops_carrying_them() -> None:
    m = re.search(r"React\.useEffect\(function \(\) \{\n    var items = \(gates\.data && gates\.data\.items\) \|\| \[\];\n    var stale = null;[\s\S]{0,700}?\n  \}, \[gates\.data, decided\]\);", DOC)
    assert m, "the prune effect runs on the refetched pending list"
    assert "SH_pendingId(items[pi].session_id, items[pi].gate_id, items[pi].tool_call_id)" in m.group(0)


def test_the_on_decided_callback_reaches_both_card_kinds_from_both_sites() -> None:
    assert DOC.count("onDecided={markGateDecided}") >= 4  # renderGateCard (both kinds) + the trailing map (both kinds)


def test_enrich_gate_rows_does_not_mutate_the_js_input_array(ctx) -> None:
    """In JS, NV_enrichGateRows slices lazily before replacing an element so gates.data.items stays untouched."""
    unchanged = _js(
        ctx,
        "(() => {"
        "  var input = [{session_id: 's-1', kind: 'approval', tool_call_id: 'call_raw_7'}];"
        "  var recs = [{seq: 2, kind: 'tool_call', payload: {raw_id: 'call_raw_7', name: 'workspace__write', arguments: {path: 'a.txt'}}}];"
        "  var out = NV_enrichGateRows(input, recs);"
        "  return {sameArray: out === input, inputHasMeta: !!input[0].resume_metadata, outTool: out[0].resume_metadata.original_call.name};"
        "})()",
    )
    assert unchanged == {"sameArray": False, "inputHasMeta": False, "outTool": "workspace__write"}


def test_render_gate_card_hides_inline_decided_pending_cards_and_keeps_resolved_ones() -> None:
    """Inline anchored.map(renderGateCard) must hide optimistically decided pending gates while still rendering resolved records."""
    m = re.search(r"function renderGateCard\(item\) \{[\s\S]{0,1500}?\n  \}", DOC)
    assert m, "renderGateCard is present"
    body = m.group(0)
    assert "if (!item.resolved && decided[item.id]) return null;" in body
    assert "if (item.resolved)" in body

