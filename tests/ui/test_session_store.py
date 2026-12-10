"""Session conversation store (Phase 2): merge rules, channels, snapshot identity.

The store is a framework-free module (ui/foundation/session-store.js) loaded
here exactly like test_shell_turns.py loads shell-turns.js: a MiniRacer
context with `var window = globalThis;`, no React. We drive the merge through
the window.* API and inspect the committed transcript snapshot.

Covers the spec's merge table (section 2.5) and the snapshot-identity rule
(section 3.3): delta accumulate, durable-replace (A4), optimistic reconcile,
and a stable getSnapshot across a no-op frame.
"""

from __future__ import annotations

import json
import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "ui" / "foundation" / "session-store.js"


def _ctx() -> "py_mini_racer.MiniRacer":
    from py_mini_racer import MiniRacer

    ctx = MiniRacer()
    ctx.eval("var window = globalThis;")
    # Force the no-scheduler path so a transcript commit happens synchronously
    # (the min-commit gate would otherwise defer to rAF/timeout, neither of
    # which a bare MiniRacer context provides).
    ctx.eval("window.setTimeout = undefined; window.requestAnimationFrame = undefined;")
    ctx.eval(MODULE.read_text(encoding="utf-8"))
    return ctx


def _transcript(ctx, wid, sid, frames):
    """Apply `frames` to a fresh store and return the committed transcript
    rows as a list of dicts."""
    out = ctx.eval(
        "(function () {\n"
        "  var s = SS_getStore(" + json.dumps(wid) + ", " + json.dumps(sid) + ");\n"
        "  var frames = " + json.dumps(frames) + ";\n"
        "  for (var i = 0; i < frames.length; i++) SS_apply(s, frames[i]);\n"
        "  return JSON.stringify(SS_getSnapshot(s, 'transcript') || []);\n"
        "})()"
    )
    return json.loads(out)


def test_deltas_accumulate_into_a_live_part() -> None:
    ctx = _ctx()
    rows = _transcript(ctx, "w1", "s1", [
        {"class": "part_start", "session_id": "s1", "part_id": "n1:text", "kind": "text"},
        {"class": "text_delta", "session_id": "s1", "part_id": "n1:text", "delta": "Hel"},
        {"class": "text_delta", "session_id": "s1", "part_id": "n1:text", "delta": "lo"},
        {"class": "text_delta", "session_id": "s1", "part_id": "n1:text", "delta": "!"},
    ])
    parts = [r for r in rows if r["kind"] == "part"]
    assert len(parts) == 1
    assert parts[0]["partId"] == "n1:text"
    assert parts[0]["text"] == "Hello!"
    assert parts[0]["state"] == "streaming"


def test_reasoning_delta_uses_the_reasoning_part_id() -> None:
    ctx = _ctx()
    rows = _transcript(ctx, "w1", "s2", [
        {"class": "part_start", "session_id": "s2", "part_id": "n1:reasoning", "kind": "reasoning"},
        {"class": "reasoning_delta", "session_id": "s2", "part_id": "n1:reasoning", "delta": "let me"},
        {"class": "reasoning_delta", "session_id": "s2", "part_id": "n1:reasoning", "delta": " think"},
    ])
    parts = [r for r in rows if r["kind"] == "part"]
    assert parts[0]["partKind"] == "reasoning"
    assert parts[0]["text"] == "let me think"


def test_durable_record_replaces_the_live_part() -> None:
    """A4: a durable record with the same part_id REPLACES the accumulated
    live part; a later delta for it is a no-op and the snapshot is unchanged."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w2", "s3");
          SS_apply(s, {"class": "part_start", session_id: "s3",
            part_id: "n1:text", kind: "text"});
          SS_apply(s, {"class": "text_delta", session_id: "s3",
            part_id: "n1:text", delta: "partial"});
          var before = SS_getSnapshot(s, "transcript");
          SS_apply(s, {"class": "assistant_token", session_id: "s3", seq: 10,
            payload: {part_id: "n1:text", text: "final answer"}});
          var afterDurable = SS_getSnapshot(s, "transcript");
          var liveParts = afterDurable.filter(function (r) {
            return r.kind === "part" && r.partId === "n1:text"; });
          var rec = afterDurable.filter(function (r) {
            return r.kind === "record" && r.partId === "n1:text"; })[0];
          // a late delta for the finalized part must be a no-op
          SS_apply(s, {"class": "text_delta", session_id: "s3",
            part_id: "n1:text", "delta": "MORE"});
          var afterLate = SS_getSnapshot(s, "transcript");
          return JSON.stringify({
            liveParts: liveParts.length,
            recordText: rec ? rec.text : null,
            recordKind: rec ? rec.recordKind : null,
            unchangedAfterLateDelta: afterLate === afterDurable,
            changedByDurable: afterDurable !== before
          });
        })()
        """
    ))
    assert out["liveParts"] == 0          # superseded by the durable record
    assert out["recordText"] == "final answer"
    assert out["recordKind"] == "assistant_token"
    assert out["unchangedAfterLateDelta"] is True
    assert out["changedByDurable"] is True


def test_optimistic_row_reconciles_with_the_server_record() -> None:
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          window.primerApi = { apiFetch: function () {
            return { then: function (cb) { if (cb) cb(); return this; },
                     catch: function () { return this; } };
          }};
          var s = SS_getStore("w4", "s4");
          SS_sendUserMessage(s, "hi there", "c1");
          var before = SS_getSnapshot(s, "transcript");
          var opt = before.filter(function (r) { return r.kind === "optimistic"; });
          var statusBefore = SS_getSnapshot(s, "status");
          // the server's user_input record reconciles the optimistic row
          SS_apply(s, {"class": "user_input", session_id: "s4", seq: 20,
            payload: {text: "hi there"}});
          var after = SS_getSnapshot(s, "transcript");
          var opt2 = after.filter(function (r) { return r.kind === "optimistic"; });
          var rec = after.filter(function (r) {
            return r.kind === "record" && r.recordKind === "user_input"; });
          return JSON.stringify({
            optBefore: opt.length,
            optBeforeText: opt[0] ? opt[0].text : null,
            sendingStatus: statusBefore ? statusBefore.verb : null,
            optAfter: opt2.length,
            recordAfter: rec.length,
            recordText: rec[0] ? rec[0].text : null
          });
        })()
        """
    ))
    assert out["optBefore"] == 1
    assert out["optBeforeText"] == "hi there"
    assert out["sendingStatus"] == "sending"
    assert out["optAfter"] == 0            # reconciled (removed)
    assert out["recordAfter"] == 1        # the durable record stands in
    assert out["recordText"] == "hi there"


def test_snapshot_is_stable_across_a_no_op_frame() -> None:
    """getSnapshot returns a stable reference across a no-op frame; a real
    change (connState) reassigns the gates snapshot."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w5", "s5");
          SS_apply(s, {"class": "part_start", session_id: "s5",
            part_id: "n1:text", kind: "text"});
          SS_apply(s, {"class": "text_delta", session_id: "s5",
            part_id: "n1:text", delta: "abc"});
          var a = SS_getSnapshot(s, "transcript");
          // a no-op frame (part_start for an existing part) must not
          // reassign the committed transcript snapshot
          SS_apply(s, {"class": "part_start", session_id: "s5",
            part_id: "n1:text", kind: "text"});
          var b = SS_getSnapshot(s, "transcript");
          var g0 = SS_getSnapshot(s, "gates");
          SS_setConnState(s, "error");
          var g1 = SS_getSnapshot(s, "gates");
          return JSON.stringify({
            aIsNull: a === null,
            transcriptStable: a === b,
            gatesChanged: g0 !== g1,
            gatesConnState: g1 ? g1.connState : null,
            gatesDegraded: g1 ? g1.degraded : null
          });
        })()
        """
    ))
    assert out["aIsNull"] is False
    assert out["transcriptStable"] is True
    assert out["gatesChanged"] is True
    assert out["gatesConnState"] == "error"
    assert out["gatesDegraded"] is True


def test_refcount_frees_accumulated_records_after_a_grace() -> None:
    """Lead ruling on UI-H1: once nothing displays a session (refs at zero), its accumulated records and live parts are
    freed after a 60 s grace from the last release, so reopening a tab within a minute does not refetch. The status and the
    high-water stay (the pulse dot and the tap cursor still work), and a re-mount inside the grace cancels the free."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          function filled(sid) {
            var s = SS_getStore("w6", sid);
            SS_retain(s);
            SS_apply(s, {"class": "tool_call", session_id: sid, seq: 1, payload: {name: "shell", id: "c1"}});
            SS_apply(s, {"class": "assistant_token", session_id: sid, seq: 2, payload: {text: "kept"}});
            SS_apply(s, {"class": "text_delta", session_id: sid, part_id: "n:text", kind: "text", delta: "live"});
            return s;
          }
          function kept(s) {
            var snap = SS_getSnapshot(s, "transcript") || [];
            return s.recordsBySeq.length === 2 && snap.filter(function (r) { return r.kind === "record"; }).length === 2
              && !!s.parts["n:text"];
          }
          var a = filled("s6");
          var b = filled("s6b");
          var TIMERS = [];
          window.setTimeout = function (fn, ms) { TIMERS.push({fn: fn, ms: ms, live: true}); return TIMERS.length; };
          window.clearTimeout = function (id) { if (TIMERS[id - 1]) TIMERS[id - 1].live = false; };
          SS_dispose(a);
          var withinGrace = kept(a);
          var graceMs = TIMERS.map(function (t) { return t.ms; }).filter(function (ms) { return ms === 60000; });
          SS_dispose(b);
          SS_retain(b);   // re-mounted inside the grace
          TIMERS.forEach(function (t) { if (t.live && t.ms === 60000) t.fn(); });
          return JSON.stringify({
            refs: a.refs,
            withinGrace: withinGrace,
            graceMs: graceMs,
            freedRecords: a.recordsBySeq.length + Object.keys(a.records).length,
            freedParts: Object.keys(a.parts).length,
            statusKept: a.status && a.status.verb,
            highWaterKept: SS_highWater(a),
            remountKept: kept(b),
            remountRefs: b.refs
          });
        })()
        """
    ))
    assert out["refs"] == 0
    assert out["withinGrace"] is True, "records are kept during the grace"
    assert out["graceMs"] == [60000]
    assert out["freedRecords"] == 0 and out["freedParts"] == 0, "freed after the grace"
    assert out["statusKept"] == "shell" and out["highWaterKept"] == 2
    assert out["remountKept"] is True and out["remountRefs"] == 1, "a re-mount inside the grace keeps them"


def test_frames_for_other_sessions_do_not_touch_the_store() -> None:
    """A frame naming a different session is dropped (the store is per-sid)."""
    ctx = _ctx()
    rows = _transcript(ctx, "w7", "s7", [
        {"class": "text_delta", "session_id": "other", "part_id": "n1:text", "delta": "nope"},
        {"class": "assistant_token", "session_id": "other", "seq": 99, "payload": {"text": "nope"}},
    ])
    assert rows == []


def test_tap_durable_frame_normalizes_class_to_kind() -> None:
    """A tap durable frame names its kind field `class`; the store must
    record it with kind set from class so SA_toTranscript (which reads
    rec.kind) does not map it to a blank lifecycle row - without mutating
    the original (the hub shares it with the sidebar/status subscribers)."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w9", "s9");
          var frame = {"class": "assistant_token", session_id: "s9",
            seq: 10, payload: {text: "hi"}};
          SS_apply(s, frame);
          var rec = s.records[10];
          return JSON.stringify({
            storedKind: rec ? rec.kind : null,
            storedClass: rec ? rec["class"] : null,
            storedIsClone: rec !== frame,
            originalHasKind: ("kind" in frame)
          });
        })()
        """
    ))
    assert out["storedKind"] == "assistant_token"
    assert out["storedClass"] == "assistant_token"   # the clone keeps class
    assert out["storedIsClone"] is True              # a new object was stored
    assert out["originalHasKind"] is False           # the original was not mutated


def test_record_already_carrying_kind_is_stored_as_is() -> None:
    """A record that already carries kind is stored as-is (no clone)."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w10", "s10");
          var frame = {kind: "assistant_token", session_id: "s10",
            seq: 5, payload: {text: "hi"}};
          SS_apply(s, frame);
          var rec = s.records[5];
          return JSON.stringify({
            storedIsSame: rec === frame,
            kind: rec ? rec.kind : null
          });
        })()
        """
    ))
    assert out["storedIsSame"] is True
    assert out["kind"] == "assistant_token"


def test_tool_result_metadata_survives_the_class_to_kind_clone() -> None:
    """UX reconcile wave 7 (audit A items 4/6, render half): a live
    tool_result tap frame (shaped like ui/fixtures/shell/tap-frames.json's
    c2 grep frame) carries payload.metadata (match_count/file_count,
    wave 5's server-computed data) - the store/pipeline must not be a
    fourth drop point after the three the backend already fixed. The
    class-to-kind clone (SS_insertRecord) does `Object.assign({}, rec,
    {kind: ...})`, a shallow copy that carries payload (and therefore
    payload.metadata) by reference; this pins that down for real rather
    than by reading the source."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("ws-3f8a9bc1d4e2", "sess-4f1a2b3c");
          var frame = {
            cursor: "c2", seq: 43,
            workspace_id: "ws-3f8a9bc1d4e2", session_id: "sess-4f1a2b3c",
            agent_id: "primer", graph_id: null, node_id: null,
            "class": "tool_result", ts: "2026-08-16T09:40:05+00:00",
            payload: {
              tool_call_id: "tc-1",
              content: "src/api.ts:88\\nsrc/api.ts:104",
              metadata: {match_count: 2, file_count: 1, truncated: false}
            }
          };
          SS_apply(s, frame);
          var rec = s.records[43];
          return JSON.stringify({
            kind: rec ? rec.kind : null,
            metadata: rec ? rec.payload.metadata : null
          });
        })()
        """
    ))
    assert out["kind"] == "tool_result"
    assert out["metadata"] == {
        "match_count": 2, "file_count": 1, "truncated": False,
    }


def test_legacy_role_parts_frame_renders_as_a_legacy_row() -> None:
    """SEV-2: refresh mid-turn returned a `{role, parts}` legacy Message row
    (primer/workspace/session.py's append_instruction, written for the
    user's own first instruction well before its SessionMessageRecord
    counterpart exists - primer/session/enqueue.py's dual-write) with no
    numeric seq at all. SS_apply used to drop it silently: not a delta frame
    (no class), not a durable record (no seq) - leaving the pane blank for
    the whole gap. This pins the fix: the placeholder is recognized and
    surfaced as a `kind: "legacy"` row, ahead of the (empty, here) real
    record list - see the next test for the supersede half."""
    ctx = _ctx()
    rows = _transcript(ctx, "w7", "s7", [
        {"role": "user", "parts": [{"type": "text", "text": "hello world"}],
         "session_id": "s7"},
    ])
    legacy = [r for r in rows if r["kind"] == "legacy"]
    assert len(legacy) == 1
    assert legacy[0]["role"] == "user"
    assert legacy[0]["text"] == "hello world"


def test_legacy_message_is_superseded_by_a_rest_shaped_real_record() -> None:
    """The real record can arrive REST-shaped (`kind`, not `class` - the
    same shape get_session_messages returns, per SS_insertRecord's own
    documented convention) rather than as a live tap frame. Pins two
    things at once: recordKind's `kind || frame.kind` fallback (a REST
    user_input used to be invisible to this check, `class` alone), and
    that a real record dedupes out the placeholder it supersedes rather
    than rendering both (the user's own message showing up twice)."""
    ctx = _ctx()
    rows = _transcript(ctx, "w8", "s8", [
        {"role": "user", "parts": [{"type": "text", "text": "hello world"}],
         "session_id": "s8"},
    ])
    assert len([r for r in rows if r["kind"] == "legacy"]) == 1

    rows = _transcript(ctx, "w8", "s8", [
        {"kind": "user_input", "session_id": "s8", "seq": 5,
         "payload": {"text": "hello world"}},
    ])
    legacy = [r for r in rows if r["kind"] == "legacy"]
    records = [r for r in rows if r["kind"] == "record"]
    assert legacy == []
    assert len(records) == 1
    assert records[0]["text"] == "hello world"


def test_legacy_assistant_message_is_superseded_by_its_assistant_token_twin() -> None:
    """Live finding 01a064d3: a legacy ASSISTANT placeholder races its
    modern `assistant_token` twin the same way a legacy USER placeholder
    races `user_input` (previous test) - _persist_turn writes the legacy
    `{role: "assistant", parts}` line to messages.jsonl before dispatch's
    flush lands the real assistant_token record, so REST-seeding this
    session in file order applies the placeholder first. The eviction
    used to be scoped to `recordKind === "user_input"` only, so this
    placeholder was never dropped once its real record arrived - it
    rendered a second, misattributed (hardcoded user_message, see the
    console-session-doc test) copy of the final answer ahead of the
    real transcript. Must dedupe exactly like the user_input case."""
    ctx = _ctx()
    rows = _transcript(ctx, "w8b", "s8b", [
        {"role": "assistant",
         "parts": [{"type": "text", "text": "the final answer"}],
         "session_id": "s8b"},
    ])
    legacy = [r for r in rows if r["kind"] == "legacy"]
    assert len(legacy) == 1
    assert legacy[0]["role"] == "assistant"

    rows = _transcript(ctx, "w8b", "s8b", [
        {"class": "assistant_token", "session_id": "s8b", "seq": 9,
         "payload": {"text": "the final answer"}},
    ])
    legacy = [r for r in rows if r["kind"] == "legacy"]
    records = [r for r in rows if r["kind"] == "record"]
    assert legacy == []
    assert len(records) == 1
    assert records[0]["text"] == "the final answer"


def test_legacy_message_is_deduped_against_a_repeat_of_itself() -> None:
    """messages.jsonl can carry the same instruction's legacy line twice
    (e.g. session create with initial_instructions plus a later steer
    sharing the file) - the placeholder must not render twice."""
    ctx = _ctx()
    frame = {"role": "user", "parts": [{"type": "text", "text": "hi"}],
             "session_id": "s9"}
    rows = _transcript(ctx, "w9", "s9", [frame, frame])
    assert len([r for r in rows if r["kind"] == "legacy"]) == 1


def test_legacy_message_is_skipped_when_a_real_record_already_exists() -> None:
    """Frame order is not guaranteed (a REST backfill page and a live tap
    catch-up can race) - if the real record is already present, a legacy
    line for the same text must never be added at all, not added-then-
    removed."""
    ctx = _ctx()
    rows = _transcript(ctx, "w10", "s10", [
        {"class": "user_input", "session_id": "s10", "seq": 1,
         "payload": {"text": "hi"}},
        {"role": "user", "parts": [{"type": "text", "text": "hi"}],
         "session_id": "s10"},
    ])
    assert len([r for r in rows if r["kind"] == "legacy"]) == 0
    assert len([r for r in rows if r["kind"] == "record"]) == 1


def test_legacy_placeholder_renders_ahead_of_a_later_unrelated_record() -> None:
    """Full reconnect sequence the diagnosis captured: mount with an empty
    store, backfill delivers the legacy placeholder for the first message
    AND an unrelated durable record (e.g. a later turn's assistant
    answer) in the same burst - the placeholder must render as the
    FIRST row, not be lost among or after the real records."""
    ctx = _ctx()
    rows = _transcript(ctx, "w11", "s11", [
        {"role": "user", "parts": [{"type": "text", "text": "first message"}],
         "session_id": "s11"},
        {"class": "assistant_token", "session_id": "s11", "seq": 7,
         "payload": {"text": "an answer"}},
    ])
    assert rows[0]["kind"] == "legacy"
    assert rows[0]["text"] == "first message"
    assert rows[1]["kind"] == "record"
    assert rows[1]["text"] == "an answer"


def test_text_delta_synthesizes_a_missed_part_start() -> None:
    """Phase 2 (01a04ddf) live finding: a client that reconnects mid-
    response never receives that part's part_start frame (the tap
    streams forward only) - a text_delta for an unknown part_id used to
    be dropped as a no-op forever, leaving the assistant's answer
    invisible for the rest of the stream even though tokens kept
    flowing. The first delta for an unknown part_id must now synthesize
    the missed start using the delta's OWN kind field."""
    ctx = _ctx()
    rows = _transcript(ctx, "w14", "s14", [
        {"class": "text_delta", "session_id": "s14", "part_id": "x:text",
         "kind": "text", "delta": "Based on "},
        {"class": "text_delta", "session_id": "s14", "part_id": "x:text",
         "kind": "text", "delta": "what"},
    ])
    parts = [r for r in rows if r["kind"] == "part"]
    assert len(parts) == 1
    assert parts[0]["partId"] == "x:text"
    assert parts[0]["text"] == "Based on what"
    assert parts[0]["partKind"] == "text"


def test_text_delta_for_an_already_finalized_part_is_still_a_no_op() -> None:
    """The synthesize-on-miss fix must not resurrect a part whose durable
    record already finalized it (a stale/duplicate delta arriving late) -
    only a COMPLETELY absent entry gets synthesized."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w15", "s15");
          SS_apply(s, {"class": "part_start", session_id: "s15",
            part_id: "x:text", kind: "text"});
          SS_apply(s, {"class": "assistant_token", session_id: "s15", seq: 1,
            payload: {part_id: "x:text", text: "final"}});
          SS_apply(s, {"class": "text_delta", session_id: "s15",
            part_id: "x:text", kind: "text", delta: "MORE"});
          var rows = SS_getSnapshot(s, "transcript");
          var parts = rows.filter(function (r) { return r.kind === "part"; });
          var rec = rows.filter(function (r) { return r.kind === "record"; })[0];
          return JSON.stringify({ liveParts: parts.length, recordText: rec.text });
        })()
        """
    ))
    assert out["liveParts"] == 0
    assert out["recordText"] == "final"


def test_a_second_turns_part_does_not_collide_with_the_first_turns_finalized_one() -> None:
    """01a04e02: primer/tap/delta.py's part_id() is now turn-scoped
    (f"{node}:{kind}:{turn_no}") specifically because store.parts is kept
    alive for the WHOLE SESSION (scrollback needs a finished turn's parts
    to still render), not reset per turn - node+kind alone repeated
    across turns on the same node, so turn 2's part_start landed on turn
    1's entry (SS_apply's part_start guard only creates when the key is
    ABSENT) and then found it already `final: true`, silently dropping
    every one of turn 2's deltas. This pins the fix at the store layer:
    two turns' parts, same node+kind, DIFFERENT turn-scoped ids, both
    accumulate independently."""
    ctx = _ctx()
    rows = _transcript(ctx, "w16", "s16", [
        {"class": "part_start", "session_id": "s16", "part_id": "x:text:1", "kind": "text"},
        {"class": "text_delta", "session_id": "s16", "part_id": "x:text:1", "delta": "turn one"},
        {"class": "assistant_token", "session_id": "s16", "seq": 1,
         "payload": {"text": "turn one", "part_id": "x:text:1"}},
        {"class": "part_start", "session_id": "s16", "part_id": "x:text:2", "kind": "text"},
        {"class": "text_delta", "session_id": "s16", "part_id": "x:text:2", "delta": "turn two"},
    ])
    records = [r for r in rows if r["kind"] == "record"]
    parts = [r for r in rows if r["kind"] == "part"]
    assert len(records) == 1 and records[0]["text"] == "turn one"
    assert len(parts) == 1, "turn 2's live part must render, not be dropped"
    assert parts[0]["partId"] == "x:text:2"
    assert parts[0]["text"] == "turn two"


def test_phase_frame_lands_on_its_own_channel() -> None:
    """Phase 2 (01a04ddf): a PhaseFrame tap delta (primer/tap/delta.py,
    class:"phase") is turn-scoped, not part-scoped, and rides its own
    channel rather than "transcript"/"status" so a phase-only consumer
    (the in-chat indicator) doesn't re-render on every token."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w13", "s13");
          var before = SS_getSnapshot(s, "phase");
          SS_apply(s, {"class": "phase", session_id: "s13",
            phase: "executing", turn_no: 3});
          var after = SS_getSnapshot(s, "phase");
          return JSON.stringify({ before: before, after: after });
        })()
        """
    ))
    assert out["before"] is None
    assert out["after"] == {"phase": "executing", "turnNo": 3}


def test_status_updates_from_a_rest_shaped_record_too() -> None:
    """SS_updateStatus had the identical frame["class"]-only blind spot as
    SS_apply's old recordKind bug: a REST-seeded (kind, not class)
    user_input never set the live "thinking" status. Folded into this
    ticket per the lead's call (same shape, same file)."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w12", "s12");
          SS_apply(s, {"kind": "user_input", session_id: "s12", seq: 1,
            payload: {text: "hi"}});
          return JSON.stringify(SS_getSnapshot(s, "status"));
        })()
        """
    ))
    assert out["verb"] == "thinking"


# ---------------------------------------------------------------------------
# Console review 2026-10-08, C-021 (a failed send) and C-008/C-011 (a stale live status).
# ---------------------------------------------------------------------------


def _send_that_fails(ctx, wid: str, sid: str, *, before=None, during=None) -> dict:
    """Run ``SS_sendUserMessage`` against an ``apiFetch`` that rejects once ``reject()`` is called, and return the store's
    state afterwards. ``before`` is applied first (the status the send replaces); ``during`` is applied while the POST is in
    flight (a live frame landing meanwhile)."""
    ctx.eval(
        """
        (function () {
          window.primerApi = { apiFetch: function () {
            return new Promise(function (_resolve, reject) {
              globalThis.rejectSend = function () { reject(new Error("Failed to fetch")); };
            });
          }};
        })()
        """
    )
    ctx.eval(
        "globalThis.s = SS_getStore(" + json.dumps(wid) + ", " + json.dumps(sid) + "); "
        "var pre = " + json.dumps(before or []) + "; for (var i = 0; i < pre.length; i++) SS_apply(s, pre[i]);"
    )
    ctx.eval(
        "globalThis.statusBefore = s.status; globalThis.sendResult = 'pending';"
        "SS_sendUserMessage(s, 'hello', 'c1').then(function () { sendResult = 'ok'; }, function () { sendResult = 'failed'; });"
    )
    mid = json.loads(ctx.eval(
        "JSON.stringify({status: s.status && s.status.verb, pending: s.optimisticSendPending, "
        "optimistic: Object.keys(s.optimistic).length})"
    ))
    ctx.eval("var mid = " + json.dumps(during or []) + "; for (var j = 0; j < mid.length; j++) SS_apply(s, mid[j]);")
    ctx.eval("rejectSend();")
    after = json.loads(ctx.eval(
        "JSON.stringify({status: s.status && s.status.verb, statusSnap: (function () { var x = SS_getSnapshot(s, 'status'); "
        "return x && x.verb; })(), pending: s.optimisticSendPending, optimistic: Object.keys(s.optimistic).length, "
        "sendResult: sendResult, before: statusBefore && statusBefore.verb})"
    ))
    after["during_send"] = mid
    return after


def test_a_failed_send_on_an_idle_session_leaves_no_running_status() -> None:
    """The failure branch used to call SS_updateStatus({class: 'user_input'}), and that kind SETS ``thinking``: a send that
    never reached the server left 'running: thinking' (and a Queue button) on a session that ran nothing (C-021)."""
    out = _send_that_fails(_ctx(), "w6", "s6")
    assert out["during_send"]["status"] == "sending" and out["during_send"]["optimistic"] == 1
    assert out["sendResult"] == "failed"
    assert out["status"] is None and out["statusSnap"] is None, out
    assert out["pending"] is None and out["optimistic"] == 0


def test_a_failed_send_into_a_running_turn_gives_back_the_status_it_replaced() -> None:
    out = _send_that_fails(_ctx(), "w7", "s7", before=[
        {"class": "tool_call", "session_id": "s7", "seq": 3, "payload": {"name": "grep_src", "id": "t1"}},
    ])
    assert out["before"] == "grep_src"
    assert out["status"] == "grep_src" and out["statusSnap"] == "grep_src", out


def test_a_failed_send_does_not_clobber_a_status_a_live_frame_set_meanwhile() -> None:
    out = _send_that_fails(_ctx(), "w8", "s8", during=[
        {"class": "tool_call", "session_id": "s8", "seq": 5, "payload": {"name": "read_file", "id": "t2"}},
    ])
    assert out["status"] == "read_file", "the failure only gives back the 'sending' leg it set itself"


def test_expire_status_clears_the_status_it_was_asked_about() -> None:
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w9", "s9");
          SS_apply(s, {"class": "user_input", session_id: "s9", seq: 1, payload: {text: "hi"}});
          var thinking = s.status;
          var changed = SS_expireStatus(s, thinking);
          return JSON.stringify({changed: changed, status: s.status, snap: SS_getSnapshot(s, "status")});
        })()
        """
    ))
    assert out == {"changed": True, "status": None, "snap": None}


def test_expire_status_leaves_a_status_that_moved_on() -> None:
    """The caller decided on the status it SAW; a frame that replaced it since is newer than that decision."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w10", "s10");
          SS_apply(s, {"class": "user_input", session_id: "s10", seq: 1, payload: {text: "hi"}});
          var seen = s.status;
          SS_apply(s, {"class": "tool_call", session_id: "s10", seq: 2, payload: {name: "grep_src", id: "t"}});
          var changed = SS_expireStatus(s, seen);
          return JSON.stringify({changed: changed, verb: s.status && s.status.verb});
        })()
        """
    ))
    assert out == {"changed": False, "verb": "grep_src"}


def test_expire_status_never_drops_the_sending_leg_of_a_send_in_flight() -> None:
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          window.primerApi = { apiFetch: function () { return new Promise(function () {}); } };
          var s = SS_getStore("w11", "s11");
          SS_sendUserMessage(s, "hello", "c1");
          var changed = SS_expireStatus(s, s.status);
          return JSON.stringify({changed: changed, verb: s.status && s.status.verb});
        })()
        """
    ))
    assert out == {"changed": False, "verb": "sending"}


def test_a_mid_turn_steer_record_settles_an_optimistic_send_and_unblocks_expiry() -> None:
    """Live finding (session view, 2026-12-11): a steer sent mid-turn is queued,
    delivered into the running turn as a STEER record, and its queued row is
    deleted only when the turn's messages commit (settle) - it NEVER becomes a
    USER_INPUT. The optimistic send settled only on a user_input, so
    ``optimisticSendPending`` stayed set forever, and that blocked
    ``SS_expireStatus``: after the turn ended and the row went idle, the stale
    "running: {tool}" status of a lost terminal frame never expired, and the
    footer and the composer's steer mode stayed on screen. A STEER record
    settles the send exactly like the user_input does."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          window.primerApi = { apiFetch: function () { return Promise.resolve({}); } };
          var s = SS_getStore("w12", "s12");
          SS_apply(s, {"class": "tool_call", session_id: "s12", seq: 1, payload: {name: "workspace__edit", id: "t1"}});
          SS_sendUserMessage(s, "go", "c1");
          SS_apply(s, {seq: 2, "class": "steer", session_id: "s12",
                       payload: {text: "go", pending_id: "p1"}});
          var settled = {pending: s.optimisticSendPending,
                         optimistic: Object.keys(s.optimistic).length};
          var changed = SS_expireStatus(s, s.status);
          return JSON.stringify({settled: settled, expired: changed, status: s.status});
        })()
        """
    ))
    assert out["settled"]["pending"] is None, "the STEER record must settle the optimistic send"
    assert out["settled"]["optimistic"] == 0, "the optimistic row leaves the transcript"
    assert out["expired"] is True and out["status"] is None, (
        "with the send settled, the stale-status expiry is no longer blocked"
    )


def test_a_steer_record_does_not_settle_a_send_of_a_later_seq() -> None:
    """The same fencing as the user_input settle: only a record NEWER than the
    send's own high-water settles it, so an older record replayed after a send
    is history, not this send's delivery."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          window.primerApi = { apiFetch: function () { return Promise.resolve({}); } };
          var s = SS_getStore("w13", "s13");
          SS_apply(s, {"class": "tool_call", session_id: "s13", seq: 9, payload: {name: "grep_src", id: "t"}});
          SS_sendUserMessage(s, "go", "c1");
          SS_apply(s, {seq: 3, "class": "steer", session_id: "s13",
                       payload: {text: "old", pending_id: "p0"}});
          return JSON.stringify({pending: s.optimisticSendPending});
        })()
        """
    ))
    assert out["pending"] is not None, "an older steer record is history, not this send's"


# --- The canvas channel (pivot P5, Task 19) ---------------------------------

def test_a_canvas_frame_updates_the_canvas_channel_only() -> None:
    """Pivot P5 (Task 19): a CanvasFrame tap delta (primer/tap/delta.py,
    class:"canvas") rides its own channel so the panel (Task 20) can
    subscribe without re-rendering on every token. It says WHICH state the
    canvas is in ({rev, event_seq}) and nothing else - the panel refetches the
    snapshot when the channel moves - and it touches nothing else: no records,
    no transcript row."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w14", "s14");
          SS_apply(s, {"class": "canvas", session_id: "s14", rev: 3, event_seq: 5});
          SS_apply(s, {"class": "canvas", session_id: "s14", rev: 2, event_seq: 4});
          return JSON.stringify({
            store: s.canvas,
            snap: SS_getSnapshot(s, "canvas"),
            records: s.recordsBySeq.length,
            transcript: SS_getSnapshot(s, "transcript") || null
          });
        })()
        """
    ))
    assert out["store"] == {"rev": 3, "eventSeq": 5}
    assert out["snap"] == {"rev": 3, "eventSeq": 5}
    assert out["records"] == 0
    assert out["transcript"] in (None, [])


def test_the_canvas_channel_keeps_the_highest_values() -> None:
    """A late frame from a state the canvas already passed cannot un-move the
    channel: rev and event_seq each keep their highest value (a lost or
    repeated frame costs nothing, and the panel that is already at a value
    ignores the frame)."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w14b", "s14b");
          SS_apply(s, {"class": "canvas", session_id: "s14b", rev: 5, event_seq: 9});
          SS_apply(s, {"class": "canvas", session_id: "s14b", rev: 5, event_seq: 9});
          SS_apply(s, {"class": "canvas", session_id: "s14b", rev: 2, event_seq: 1});
          SS_apply(s, {"class": "canvas", session_id: "s14b", rev: 7, event_seq: 9});
          return JSON.stringify({ store: s.canvas, snap: SS_getSnapshot(s, "canvas") });
        })()
        """
    ))
    assert out["store"] == {"rev": 7, "eventSeq": 9}
    assert out["snap"] == {"rev": 7, "eventSeq": 9}


def _rows_by_kind(rows, kind):
    return [r for r in rows if r["kind"] == kind]


def test_deltas_arriving_after_their_durable_record_do_not_add_a_second_copy() -> None:
    """The deltas ride the bus and the record the durable log, so either can reach the store first. The turn persist makes a
    turn's records durable while the dispatch's delta buffer still holds the answer's deltas (up to its 100 ms interval; a fast
    model's whole answer), so a history read can hand the store the assistant_token record BEFORE the part_start / text_delta
    of the same part_id. Those late deltas used to open a fresh live part, rendered after the last record as a second copy of
    the answer (ui-e2e: "recovered after the retry" at nv-turn:6 and nv-turn:8). The record is final (A4) in either order."""
    ctx = _ctx()
    for shape in ({"kind": "assistant_token"}, {"class": "assistant_token"}):   # a REST history item, a tap frame
        sid = "s-late-" + next(iter(shape))
        rows = _transcript(ctx, "w-late", sid, [
            {**shape, "session_id": sid, "seq": 6, "payload": {"part_id": "x:text:1", "text": "recovered after the retry"}},
            {"class": "part_start", "session_id": sid, "part_id": "x:text:1", "kind": "text"},
            {"class": "text_delta", "session_id": sid, "part_id": "x:text:1", "kind": "text",
             "delta": "recovered after the retry"},
            {"class": "part_end", "session_id": sid, "part_id": "x:text:1", "kind": "text"},
        ])
        assert _rows_by_kind(rows, "part") == [], shape
        assert [r["text"] for r in _rows_by_kind(rows, "record")] == ["recovered after the retry"]


def test_a_late_tool_input_delta_does_not_reopen_a_recorded_tool_call() -> None:
    ctx = _ctx()
    rows = _transcript(ctx, "w-late", "s-late-tool", [
        {"class": "tool_call", "session_id": "s-late-tool", "seq": 3,
         "payload": {"id": "x:tool:0:1", "name": "workspace__exec", "arguments": {"command": "true"}}},
        {"class": "tool_input_delta", "session_id": "s-late-tool", "part_id": "x:tool:0:1", "kind": "tool",
         "delta": '{"command": "true"}'},
    ])
    assert _rows_by_kind(rows, "part") == []


def test_a_delta_for_another_part_still_streams_after_a_record() -> None:
    """Only the recorded part is closed: the next part's deltas stream as before."""
    ctx = _ctx()
    rows = _transcript(ctx, "w-late", "s-late-next", [
        {"class": "assistant_token", "session_id": "s-late-next", "seq": 6, "payload": {"part_id": "x:text:1", "text": "one"}},
        {"class": "part_start", "session_id": "s-late-next", "part_id": "x:text:2", "kind": "text"},
        {"class": "text_delta", "session_id": "s-late-next", "part_id": "x:text:2", "kind": "text", "delta": "tw"},
    ])
    assert [(r["partId"], r["text"], r["state"]) for r in _rows_by_kind(rows, "part")] == [("x:text:2", "tw", "streaming")]


# ---------------------------------------------------------------------------
# UI-M7: the session document re-applies its history page on every poll. An already-known record must not settle the
# pending send or walk the status back (probe /tmp/review-ui/ss.js).
# ---------------------------------------------------------------------------

_PAGE = [
    {"seq": 1, "kind": "user_input", "payload": {"text": "first ask"}, "ts": "2026-10-31T10:00:00Z", "session_id": "s1"},
    {"seq": 2, "kind": "tool_call", "payload": {"name": "shell", "id": "c1"}, "ts": "2026-10-31T10:00:01Z", "session_id": "s1"},
]


def _status(ctx) -> dict:
    return json.loads(ctx.eval(
        "JSON.stringify({verb: s.status && s.status.verb, startedMs: s.status && s.status.startedMs,"
        " snap: (SS_getSnapshot(s, 'status') || {}).verb, pending: s.optimisticSendPending,"
        " optimistic: Object.keys(s.optimistic)})"
    ))


def test_records_applied_in_order_walk_the_status_to_the_newest() -> None:
    ctx = _ctx()
    ctx.eval("globalThis.s = SS_getStore('w-m7', 's1'); var p = " + json.dumps(_PAGE) + "; p.forEach(function (r) { SS_apply(s, r); });")
    assert _status(ctx)["verb"] == "shell"
    ctx.eval("SS_apply(s, {seq: 3, kind: 'done', payload: {}, session_id: 's1'});")
    assert _status(ctx)["verb"] is None


def test_a_reseeded_page_keeps_the_pending_send_and_its_sending_status() -> None:
    """The operator steers a running turn; before the loop takes the message, the turn writes one more record and the next
    history poll re-applies the page. The old user_input that started the turn used to settle the send (pending cleared, the
    optimistic row gone) and the old shell call to become the status again, with its old start time."""
    ctx = _ctx()
    ctx.eval("window.primerApi = { apiFetch: function () { return new Promise(function () {}); } };")  # the steer is accepted, not yet recorded
    ctx.eval("globalThis.s = SS_getStore('w-m7', 's1'); var p = " + json.dumps(_PAGE) + "; p.forEach(function (r) { SS_apply(s, r); });")
    ctx.eval("SS_sendUserMessage(s, 'steer: stop and do X', 'cid-1');")
    page2 = _PAGE + [{"seq": 3, "kind": "tool_result", "payload": {"text": "ok"}, "ts": "2026-10-31T10:00:05Z", "session_id": "s1"}]
    ctx.eval("var p2 = " + json.dumps(page2) + "; p2.forEach(function (r) { SS_apply(s, r); });")
    after = _status(ctx)
    assert after["pending"] == "cid-1" and after["optimistic"] == ["cid-1"], after
    assert after["verb"] == "sending" and after["snap"] == "sending", after
    # The server's own record of the steer (a newer user_input) still settles it.
    ctx.eval("SS_apply(s, {seq: 4, kind: 'user_input', payload: {text: 'steer: stop and do X'}, session_id: 's1'});")
    settled = _status(ctx)
    assert settled["pending"] is None and settled["optimistic"] == [] and settled["verb"] == "thinking", settled


def test_an_older_page_does_not_walk_back_a_status_the_tap_already_moved() -> None:
    ctx = _ctx()
    ctx.eval("globalThis.s = SS_getStore('w-m7', 's1');")
    ctx.eval("SS_apply(s, {'class': 'tool_call', seq: 5, payload: {name: 'read_file', id: 'c5'}, ts: '2026-10-31T10:01:00Z', session_id: 's1'});")
    ctx.eval("var p = " + json.dumps(_PAGE) + "; p.forEach(function (r) { SS_apply(s, r); });")
    after = _status(ctx)
    assert after["verb"] == "read_file" and after["startedMs"] == ctx.eval("Date.parse('2026-10-31T10:01:00Z')"), after


def test_records_are_kept_sorted_without_sorting_per_insert() -> None:
    """Review 8.8: every insert re-sorted the whole record array, so a catch-up of thousands of records was quadratic. In-order records append,
    one out of order is placed by binary search, a duplicate seq is refused; and the array is never sorted by the insert."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var sorts = 0, orig = Array.prototype.sort;
          Array.prototype.sort = function () { sorts += 1; return orig.apply(this, arguments); };
          var s = SS_getStore("w8", "s8");
          for (var i = 1; i <= 3000; i++) SS_apply(s, {"class": "assistant_token", session_id: "s8", seq: i * 2, payload: {text: "t" + i}});
          var late = [3001, 1, 4999, 2999, 6000, 6000];      // odd seqs fall between, 6000 is already there
          var added = late.map(function (q) { return SS_apply(s, {"class": "assistant_token", session_id: "s8", seq: q, payload: {text: "x"}}); });
          Array.prototype.sort = orig;
          var seqs = s.recordsBySeq.map(function (r) { return r.seq; });
          var sorted = seqs.every(function (q, i) { return i === 0 || seqs[i - 1] < q; });
          return JSON.stringify({ sorts: sorts, n: seqs.length, sorted: sorted, first: seqs[0], has: [1, 2999, 3001, 4999].map(function (q) { return !!s.records[q]; }) });
        })()
        """
    ))
    assert out["sorted"] is True and out["n"] == 3000 + 4 and out["first"] == 1
    assert out["has"] == [True, True, True, True]
    assert out["sorts"] <= 1, "inserting a record must not sort the array (the transcript derivation may sort once per commit)"

# ---------------------------------------------------------------------------
# Console stream fixes: the REST-shape tool_call reconcile, the multi-round
# part ids, and the lingering-parts cleanup a turn-closing terminal brings
# ---------------------------------------------------------------------------


def test_a_rest_tool_call_record_finalizes_the_live_tool_part_it_scoped() -> None:
    """The REST history and the SS_catchUp records name the kind `kind` (a tap
    frame names it `class`). Before the kind fallback the reconcile's
    tool_call branch never fired for them, so a tool part whose durable record
    arrived over REST stayed non-final forever (a stuck "forming a tool
    call... streaming" card beside the real row, never going away)."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w9", "s-rest-tool");
          SS_apply(s, {"class": "part_start", session_id: "s-rest-tool",
            part_id: "c1", kind: "tool"});
          SS_apply(s, {"class": "tool_input_delta", session_id: "s-rest-tool",
            part_id: "c1", kind: "tool", delta: '{"path": "src/x.ts"}'});
          // the record exactly as the REST history page serves it: kind, no class
          SS_apply(s, {seq: 40, kind: "tool_call", session_id: "s-rest-tool",
            payload: {id: "c1", raw_id: "r1", name: "workspace__write_file",
                      arguments: {path: "src/x.ts"}}});
          var live = 0, rec = null;
          var rows = SS_getSnapshot(s, "transcript");
          for (var i = 0; i < rows.length; i++) {
            if (rows[i].kind === "part" && rows[i].partId === "c1") live++;
            if (rows[i].kind === "record" && rows[i].seq === 40) rec = rows[i];
          }
          var part = s.parts["c1"];
          return JSON.stringify({
            liveParts: live,
            recordLanded: !!rec,
            partFinal: part ? part.final : null,
            partState: part ? part.state : null,
            partText: part ? part.text : null
          });
        })()
        """
    ))
    assert out["liveParts"] == 0, "the durable record supersedes the live tool part"
    assert out["recordLanded"] is True
    assert out["partFinal"] is True and out["partState"] == "done"
    assert out["partText"] == '{"path": "src/x.ts"}', "the tool record carries no text: the part keeps its streamed args"


def test_the_tap_shaped_tool_call_record_still_finalizes_the_live_tool_part() -> None:
    """The `class`-shaped frame the tap streams is the branch that worked before;
    the `kind` fallback must not have shadowed it."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w9", "s-tap-tool");
          SS_apply(s, {"class": "part_start", session_id: "s-tap-tool",
            part_id: "c2", kind: "tool"});
          SS_apply(s, {"class": "tool_call", session_id: "s-tap-tool", seq: 41,
            payload: {id: "c2", name: "workspace__write_file"}});
          var part = s.parts["c2"];
          return JSON.stringify({ final: part ? part.final : null,
            state: part ? part.state : null });
        })()
        """
    ))
    assert out == {"final": True, "state": "done"}, out


def test_a_rounds_part_start_opens_a_fresh_part_after_the_previous_round_finalized() -> None:
    """A multi-round turn flushes its text/reasoning into a durable record at the
    end of each round, and the writer gives every round its own part_id
    (persistence.py's _round_part_id: round 1 the legacy id, later rounds the
    id with the round number appended), so round 2's part_start names a NEW id.
    The store opens a fresh part for it and round 1's finalized part stands
    with its own text; a repeated start for the finalized id resets nothing."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w9", "s-rounds");
          SS_apply(s, {"class": "part_start", session_id: "s-rounds", part_id: "n:text:1", kind: "text"});
          SS_apply(s, {"class": "text_delta", session_id: "s-rounds", part_id: "n:text:1", delta: "first round "});
          SS_apply(s, {"class": "text_delta", session_id: "s-rounds", part_id: "n:text:1", delta: "text"});
          SS_apply(s, {seq: 10, class: "assistant_token", session_id: "s-rounds",
            payload: {part_id: "n:text:1", text: "first round text"}});
          // round 2: the writer streams into the fresh part id and the tap announces it
          SS_apply(s, {"class": "part_start", session_id: "s-rounds", part_id: "n:text:2", kind: "text"});
          SS_apply(s, {"class": "text_delta", session_id: "s-rounds", part_id: "n:text:2", delta: "second round "});
          SS_apply(s, {"class": "text_delta", session_id: "s-rounds", part_id: "n:text:2", delta: "text"});
          // a late duplicate of round 1's start (a tap replay) must not reset the finalized part
          SS_apply(s, {"class": "part_start", session_id: "s-rounds", part_id: "n:text:1", kind: "text"});
          var p1 = s.parts["n:text:1"], p2 = s.parts["n:text:2"];
          return JSON.stringify({
            p1: { final: p1.final, state: p1.state, text: p1.text },
            p2: { final: p2.final, state: p2.state, text: p2.text }
          });
        })()
        """
    ))
    assert out["p1"] == {"final": True, "state": "done", "text": "first round text"}
    assert out["p2"] == {"final": False, "state": "streaming", "text": "second round text"}


def _terminal_cleanup_case(terminal: dict) -> dict:
    """Two live parts (a text, a tool) whose durable records never land, then the
    terminal; what the store does to the parts."""
    ctx = _ctx()
    frames = [
        {"class": "part_start", "session_id": "s-term", "part_id": "t1", "kind": "text"},
        {"class": "text_delta", "session_id": "s-term", "part_id": "t1", "delta": "half of it"},
        {"class": "part_start", "session_id": "s-term", "part_id": "c1", "kind": "tool"},
        {"class": "tool_input_delta", "session_id": "s-term", "part_id": "c1", "kind": "tool", "delta": "{}"},
    ]
    js = (
        """
        (function () {
          var s = SS_getStore("w9", "s-term");
          var frames = """
        + json.dumps(frames)
        + """;
          frames.forEach(function (f) { SS_apply(s, f); });
          SS_apply(s, """
        + json.dumps(terminal)
        + """);
          var t1 = s.parts["t1"], c1 = s.parts["c1"];
          var live = SS_getSnapshot(s, "transcript")
            .filter(function (r) { return r.kind === "part"; }).length;
          return JSON.stringify({ t1: t1 ? t1.final : null, c1: c1 ? c1.final : null,
            t1state: t1 ? t1.state : null, liveParts: live });
        })()
        """
    )
    return json.loads(ctx.eval(js))


@pytest.mark.parametrize(
    "terminal",
    [
        pytest.param({"seq": 50, "class": "done", "payload": {}, "session_id": "s-term"}, id="done"),
        pytest.param({"seq": 50, "class": "done", "payload": {"stop_reason": "stop"}, "session_id": "s-term"},
                     id="done_naming_its_reason"),
        pytest.param({"seq": 50, "class": "cancelled", "payload": {}, "session_id": "s-term"}, id="cancelled"),
        pytest.param({"seq": 50, "class": "error", "payload": {"fatal": True, "text": "it refused"},
                     "session_id": "s-term"}, id="fatal_error"),
        pytest.param({"seq": 50, "class": "error", "payload": {"text": "it refused"},
                     "session_id": "s-term"}, id="unmarked_error"),
    ],
)
def test_a_terminal_that_closes_the_turn_finalizes_the_live_parts_its_records_never_landed(terminal) -> None:
    """The durable records of the two live parts never land (a tool call the
    stream dropped before ToolCallEnd, a text batch the writer abandoned). The
    turn's end is the store's only signal that they will not: without it both
    render as still streaming on a session that has long been idle."""
    out = _terminal_cleanup_case(terminal)
    assert out == {"t1": True, "c1": True, "t1state": "done", "liveParts": 0}, out


@pytest.mark.parametrize(
    "terminal",
    [
        pytest.param({"seq": 50, "class": "done", "payload": {"stop_reason": "tool_use"},
                     "session_id": "s-term"}, id="round_ending_done"),
        pytest.param({"seq": 50, "class": "error", "payload": {"fatal": False, "text": "a notice"},
                     "session_id": "s-term"}, id="non_fatal_error"),
        pytest.param({"seq": 50, "class": "done", "node_id": "n1", "payload": {}, "session_id": "s-term"},
                     id="graph_node_terminal"),
        pytest.param({"seq": 50, "class": "done", "payload": {"delegated": "sub-1"}, "session_id": "s-term"},
                     id="subagent_terminal"),
    ],
)
def test_a_terminal_that_does_not_close_the_session_turn_leaves_the_live_parts_streaming(terminal) -> None:
    """A done that ends a round (the tools run next, the model is called again),
    a non-fatal error notice, a graph node's own end and a subagent's end do not
    end the session's turn: the healthy siblings and the live round keep
    streaming, so the cleanup must not touch them."""
    out = _terminal_cleanup_case(terminal)
    assert out == {"t1": False, "c1": False, "t1state": "streaming", "liveParts": 2}, out


def test_a_terminal_that_is_not_the_newest_record_leaves_the_live_parts_alone() -> None:
    """The feeders apply in seq order, so a terminal that is not the tail has a
    newer record behind it already: the session moved on past that turn, and the
    stale terminal must not clean up the live parts the newer turn is
    streaming."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w9", "s-stale");
          SS_apply(s, {"class": "part_start", session_id: "s-stale", part_id: "t1", kind: "text"});
          SS_apply(s, {"class": "text_delta", session_id: "s-stale", part_id: "t1", delta: "next turn"});
          // the newer record (the next turn's user_input) already landed when the older done arrives
          SS_apply(s, {seq: 60, class: "user_input", session_id: "s-stale", payload: {text: "again"}});
          SS_apply(s, {seq: 50, class: "done", session_id: "s-stale", payload: {}});
          var p = s.parts["t1"];
          return JSON.stringify({ final: p ? p.final : null, state: p ? p.state : null });
        })()
        """
    ))
    assert out == {"final": False, "state": "streaming"}, out


# ---- tap frame ts -> created_at normalization (message timestamps) ---------------------------------------

ADAPTER = ROOT / "ui" / "components" / "session-adapter.jsx"


def _ctx_with_adapter() -> "py_mini_racer.MiniRacer":
    """The store plus the REAL record->transcript adapter (SA_toTranscript)
    in one context, so the tap-shaped record is asserted through the
    transcript row it becomes, not just the stored clone."""
    ctx = _ctx()
    ctx.eval(ADAPTER.read_text(encoding="utf-8"))
    return ctx


def test_a_live_tap_frame_inserted_via_ss_insertrecord_carries_its_ts_to_the_transcript() -> None:
    """A live tap frame names its kind `class` and its timestamp `ts` (a REST
    history record names them `kind`/`created_at`): the store normalizes both
    on insert, so the record SA_toTranscript reads carries the frame's own
    time - and a raw tap frame passed straight to SA_toTranscript (rec.ts)
    keeps it too."""
    ctx = _ctx_with_adapter()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w1", "s-tap");
          var rec = {seq: 1, "class": "user_input", ts: "2026-12-01T13:48:43Z",
                     payload: {text: "hi"}};
          var inserted = SS_insertRecord(s, rec);
          var stored = s.recordsBySeq[0];
          var viaStore = window.SA_toTranscript([stored], {id: "s-tap"});
          var viaRaw = window.SA_toTranscript([rec], {id: "s-tap"});
          return JSON.stringify({
            inserted: inserted,
            storedKind: stored.kind,
            storedCreatedAt: stored.created_at,
            rawUntouched: rec.created_at === undefined && rec.kind === undefined,
            storeCreatedAt: viaStore[0] && viaStore[0].createdAt,
            rawCreatedAt: viaRaw[0] && viaRaw[0].createdAt
          });
        })()
        """
    ))
    assert out["inserted"] is True
    assert out["storedKind"] == "user_input"
    assert out["storedCreatedAt"] == "2026-12-01T13:48:43Z"
    assert out["rawUntouched"] is True, "the frame is shared with other subscribers: clone it, do not mutate it"
    assert out["storeCreatedAt"] == "2026-12-01T13:48:43Z"
    assert out["rawCreatedAt"] == "2026-12-01T13:48:43Z"


def test_an_earlier_record_lacking_created_at_stays_blank_and_a_later_one_keeps_its_own() -> None:
    """The normalization is per record: a record with no ts and no created_at
    (an old log line) stays blank, and a later tap frame stamps only itself -
    SA_toTranscript reads each record's own field."""
    ctx = _ctx_with_adapter()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w1", "s-mixed");
          SS_insertRecord(s, {seq: 1, kind: "user_input", payload: {text: "old"}});
          SS_insertRecord(s, {seq: 2, "class": "user_input", ts: "2026-12-01T13:49:00Z", payload: {text: "new"}});
          var rows = window.SA_toTranscript(s.recordsBySeq, {id: "s-mixed"});
          return JSON.stringify({
            first: rows[0] && rows[0].createdAt,
            second: rows[1] && rows[1].createdAt
          });
        })()
        """
    ))
    assert out["first"] is None
    assert out["second"] == "2026-12-01T13:49:00Z"


def test_live_parts_stamp_started_at_from_the_first_frame() -> None:
    """A live text/reasoning part records when it STARTED streaming (the frame's
    ts/created_at when it carries one, else the client clock at first sight):
    the session document draws it as the row's createdAt before the durable
    record lands, and a part that starts without a frame ts falls back to the
    clock rather than to no time."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          var s = SS_getStore("w1", "s-parts");
          SS_apply(s, {class: "part_start", session_id: "s-parts", part_id: "n1:text", kind: "text", ts: "2026-12-01T13:48:44Z"});
          SS_apply(s, {class: "text_delta", session_id: "s-parts", part_id: "n1:text", delta: "hi"});
          SS_apply(s, {class: "part_start", session_id: "s-parts", part_id: "n2:text", kind: "text"});
          var withTs = s.parts["n1:text"];
          var withoutTs = s.parts["n2:text"];
          return JSON.stringify({
            fromFrame: withTs && withTs.startedAt === "2026-12-01T13:48:44Z",
            clockStamp: !!(withoutTs && withoutTs.startedAt) && !isNaN(Date.parse(withoutTs.startedAt))
          });
        })()
        """
    ))
    assert out == {"fromFrame": True, "clockStamp": True}, out


def test_optimistic_pending_sends_carry_a_created_at() -> None:
    """The optimistic row a send appends BEFORE the POST stamps the client
    time, so the pending user message shows when it was sent (the server's
    user_input record supersedes it with its own time on reconcile)."""
    ctx = _ctx()
    out = json.loads(ctx.eval(
        """
        (function () {
          window.primerApi = { apiFetch: function () { return Promise.resolve({}); } };
          var s = SS_getStore("w1", "s-opt");
          SS_sendUserMessage(s, "hello", "c1", null);
          var opt = s.optimistic["c1"];
          return JSON.stringify({
            state: opt && opt.state,
            created: !!(opt && opt.createdAt) && !isNaN(Date.parse(opt.createdAt))
          });
        })()
        """
    ))
    assert out == {"state": "pending", "created": True}, out
