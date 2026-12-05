"""The shell's canvas state (pivot P5 Task 18): the grammar's ``canvas=`` is read on navigation, kept beside the anchor, written back by the URL-write effect, exposed on the console context (``con.canvas`` / ``con.setCanvas``, a replace, not a history push), and a doc change NOT made by the URL resets it, so a stale value never rides the URL write onto another document.

The grammar itself (parse/build/drop rules, the manifest mirror) is pinned by ``test_shell_url.py``; these are source slices of the shell wiring, executed nowhere - the shell is a React component, so its seams are read as written.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHELL = ROOT / "ui" / "components" / "console" / "nv-shell.jsx"
SRC = SHELL.read_text(encoding="utf-8")


def test_the_shell_reads_the_canvas_state_from_the_url() -> None:
    # The navigation listener applies it beside the anchor.
    assert "setCanvas(parsed.canvas)" in SRC


def test_the_shell_keeps_the_canvas_state_beside_the_anchor() -> None:
    assert re.search(r"var canvasState = React\.useState\(initial\.canvas\);", SRC)
    assert re.search(r"var canvas = canvasState\[0\];\s*var setCanvas = canvasState\[1\];", SRC)


def test_the_write_effect_passes_the_canvas_state_and_lists_it_in_its_deps() -> None:
    # The grammar writes it only for a session doc; the effect must hand it over and re-run when it moves.
    assert "canvas: canvas," in SRC
    assert re.search(r"anchor, canvas\]\);", SRC)


def test_the_context_exposes_canvas_and_setCanvas_as_a_replace() -> None:
    ctx_block = SRC[SRC.index("var ctx = React.useMemo") : SRC.index("var viewName = ctx.view.name;")]
    assert "canvas: canvas," in ctx_block
    # A replace, not a history push: the bare setter is exposed (no wrapper that would markPush).
    assert re.search(r"setCanvas: setCanvas,", ctx_block)
    line = [l for l in ctx_block.splitlines() if "setCanvas: setCanvas," in l][0]
    assert "markPush" not in line


def test_a_doc_change_not_made_by_the_url_resets_the_canvas_state() -> None:
    # The listener marks the doc change it makes; the reset effect consumes the mark and resets the rest.
    assert "docFromUrlRef.current = true" in SRC
    assert re.search(r"if \(docFromUrlRef\.current\) \{\s*docFromUrlRef\.current = false;\s*return;\s*\}\s*setCanvas\(null\);", SRC)


def test_an_old_canvas_open_link_quiet_opens_the_canvas_tab() -> None:
    # The old link keeps working (feat/canvas-tab): a session doc's canvas=open opens the
    # session doc AND its canvas tab, WITHOUT taking focus from the session doc (the quiet
    # open, not TG_openTab); canvas=closed opens the session doc only. The canvas's own home
    # is now its own doc kind (doc=canvas:<sid>), so nothing writes the param fresh.
    assert re.search(r'if \(parsed\.canvas === "open" && parsed\.doc && parsed\.doc\.kind === "session"\)', SRC)
    assert "window.TG_openTabQuiet(m, { kind: \"canvas\", ref: parsed.doc.ref }, {})" in SRC


def test_the_context_opens_and_closes_the_canvas_tab_without_a_history_push() -> None:
    # The quiet open (the agent's first draw, the old canvas=open link) and the close
    # (canvas.hide) never move the focused doc, so neither marks a push.
    ctx_block = SRC[SRC.index("var ctx = React.useMemo") : SRC.index("var viewName = ctx.view.name;")]
    assert re.search(r"openCanvasTabQuiet: function \(sid\)", ctx_block)
    assert re.search(r"closeCanvasTab: function \(sid\)", ctx_block)
    for line in ctx_block.splitlines():
        if "TG_openTabQuiet" in line:
            assert "markPush" not in line
        if "closeCanvasTab: function (sid)" in line:
            assert "markPush" not in line
