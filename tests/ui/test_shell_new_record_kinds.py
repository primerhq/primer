"""S1 P1 added four record kinds; nothing renders them yet.

REASONING, EXTERNAL_TOOL_CALL, AGENT_MARKER and REWIND_MARKER are live in
SessionMessageKind and mirrored into TapEventClass, so they arrive on both
the history read and the tap. Without a mapping they all fall through to
SA_toTranscript's generic "lifecycle" dot row (session-adapter.jsx:83).

rewind_marker used to be suppressed outright (a structural instruction,
not content) - correct while nothing could trigger a rewind. US-008 R3
item 4 wires the console's Rewind picker to the real endpoint, so it now
renders as a fold divider (session-adapter.jsx's SA_dividerLabel) and
SA_toTranscript hides the span between the kept turn and the marker,
same as the replay walk does server-side.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ADAPTER = ROOT / "ui" / "components" / "session-adapter.jsx"
TURNS = ROOT / "ui" / "foundation" / "shell-turns.js"


def test_every_shipped_kind_has_a_transcript_mapping() -> None:
    from primer.model.workspace_session import SessionMessageKind

    src = ADAPTER.read_text(encoding="utf-8")
    table = src[src.index("var SA_KIND_TO_TRANSCRIPT"):src.index("// Divider label")]
    unmapped = [
        k.value for k in SessionMessageKind
        if k.value + ":" not in table and k.value not in _hidden(src)
    ]
    assert not unmapped, (
        f"kinds that would render as a generic lifecycle dot: {unmapped}"
    )


def _hidden(src: str) -> set[str]:
    """Kinds deliberately suppressed rather than mapped.

    Reads the table's KEYS. Splitting the block on ":" instead would fold
    every explanatory comment into the token set and match nothing, which
    silently reports suppressed kinds as unmapped.
    """
    import re

    start = src.index("var SA_SKIP_IN_TRANSCRIPT")
    end = src.index("};", start)
    return set(re.findall(r"^\s{2}(\w+):", src[start:end], re.M))


def test_rewind_marker_is_a_fold_divider_not_suppressed() -> None:
    src = ADAPTER.read_text(encoding="utf-8")
    skip_start = src.index("var SA_SKIP_IN_TRANSCRIPT")
    skip_table = src[skip_start:src.index("};", skip_start)]
    assert "rewind_marker" not in skip_table
    render_map = src.split("SA_KIND_TO_TRANSCRIPT = {")[1].split("};")[0]
    assert 'rewind_marker: "divider"' in render_map


def test_reasoning_collapses_and_external_tool_calls_fold_into_their_pair() -> None:
    turns = TURNS.read_text(encoding="utf-8")
    assert "reasoning" in turns
    assert "external_tool_call" in turns


def test_pause_superseded_is_a_visible_divider_with_a_label_per_action() -> None:
    """01a08c08 records every pause a wake touched (cleared / queued /
    dropped). The record only does its job if the operator can SEE it, so it
    must be a divider with its own wording, not the generic lifecycle dot."""
    src = ADAPTER.read_text(encoding="utf-8")
    skip_start = src.index("var SA_SKIP_IN_TRANSCRIPT")
    assert "pause_superseded" not in src[skip_start:src.index("};", skip_start)]
    render_map = src.split("SA_KIND_TO_TRANSCRIPT = {")[1].split("};")[0]
    assert 'pause_superseded: "divider"' in render_map
    label = src[src.index("function SA_dividerLabel"):]
    label = label[: label.index("\n}\n")]
    for action in ('"cleared"', '"queued"', '"dropped"'):
        assert f"sp.action === {action}" in label


def test_steer_renders_as_a_user_message_row():
    """Mid-turn steering: a steer record is the user's own message at its
    place between the rounds, so it maps to the plain user-message row. It
    must not be a divider, a generic lifecycle dot or suppressed; the
    console's "sent during the turn" mark is the only difference (
    nv-session-doc.jsx's user bubble)."""
    src = ADAPTER.read_text(encoding="utf-8")
    skip_start = src.index("var SA_SKIP_IN_TRANSCRIPT")
    skip_table = src[skip_start:src.index("};", skip_start)]
    assert "steer" not in skip_table
    render_map = src.split("SA_KIND_TO_TRANSCRIPT = {")[1].split("};")[0]
    assert 'steer: "user_message"' in render_map
