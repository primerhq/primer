"""The server's timeline nests every delegated call under the call that delegated it (tickets 01a11cca, 01a11cd4, the lead's review of #660).

The timeline and the transcript reader each nest a delegated record under the call that delegated to it and pair a result with the call that made it. The transcript reader this file used to
compare against belonged to the legacy console; with that console retired the comparison is gone, and what remains pinned here is the server half of the same contract, on the records written by
the current producer and on records written BEFORE run ids existed (``delegated`` and ``delegate_tool_call_id`` only):

* a delegated call there carries the same raw id as the call that delegated to it (providers that synthesise ids reuse ``call_0``). The timeline registered the call in its raw-id map BEFORE it
  looked up where to attach it, so it attached to ITSELF and vanished from the tree with everything under it; it looks the parent up first, so the delegated call keeps its place and its subtree.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from primer.session.timeline import build_turn_timeline
from tests.ui_e2e import _delegation_seed as seed

RUN_FIELDS = ("delegate_run_id", "delegate_parent_run_id", "delegate_depth", "delegate_node_id")


def _without(records: list[dict], names: tuple[str, ...]) -> list[dict]:
    out = []
    for rec in records:
        rec = json.loads(json.dumps(rec))
        for name in names:
            rec["payload"].pop(name, None)
        out.append(rec)
    return out


def _py_view(records: list[dict]) -> dict[int, list]:
    """call seq -> [the seq of the call it is nested under or None, its result's output, its status], from the timeline."""
    tl = build_turn_timeline(message_lines=[json.dumps(r) for r in records], turn_log_lines=[], turn_no=0)
    out: dict[int, list] = {}

    def walk(node: dict, parent_call: int | None, seen: frozenset) -> None:
        for child in node.get("children", []):
            if id(child) in seen:
                continue
            if child["kind"] == "tool_call":
                result = child.get("result") or {}
                out[child["seq"]] = [parent_call, result.get("output"), child.get("status")]
                walk(child, child["seq"], seen | {id(child)})
            else:
                walk(child, parent_call, seen | {id(child)})

    walk(tl, None, frozenset())
    return out


SCENARIOS = {
    "the current producer's delegation": lambda: seed.build().records,
    "the current producer's failures": lambda: seed.build(failures=True).records,
    "a nested notice": lambda: seed.build_nested_notice(False).records,
    "the fan-out of two nodes": lambda: seed.build_fanout().records,
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_delegated_call_is_nested_under_a_call_of_its_own(name: str) -> None:
    """Every delegated tool_call attaches under another tool_call (the call that delegated to it), never at the root - with and without the run ids."""
    for records in (SCENARIOS[name](), _without(SCENARIOS[name](), RUN_FIELDS)):
        view = _py_view(records)
        delegated = [
            r["seq"] for r in records
            if r.get("kind") == "tool_call" and r["payload"].get("delegated")
        ]
        assert delegated, f"{name}: the seed writes no delegated call"
        for seq in delegated:
            parent = view[seq][0]
            assert parent is not None, f"{name}: seq {seq} attached to the root"
            assert parent in view, f"{name}: seq {seq}'s parent {parent} is not a call in the tree"


def test_a_delegated_call_from_before_run_ids_keeps_its_place_and_its_subtree() -> None:
    """The timeline attached it to ITSELF (its raw id equals its delegating call's, and it had just registered itself under that id)."""
    seeded = seed.build()
    records = _without(seeded.records, RUN_FIELDS)
    view = _py_view(records)
    assert view[seeded.child_call_seq][0] == seeded.parent_call_seq, view
    tl = build_turn_timeline(message_lines=[json.dumps(r) for r in records], turn_log_lines=[], turn_no=0)

    def find(node: dict, seq: int):
        for child in node.get("children", []):
            if child.get("seq") == seq:
                return child
            hit = find(child, seq)
            if hit is not None:
                return hit
        return None

    child_call = find(tl, seeded.child_call_seq)
    assert child_call is not None and child_call["name"] == "system__invoke_agent", "the delegated call vanished from the tree"