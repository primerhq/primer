"""The knowledge collection screen must follow a background search index run.

Task 2 of the background search indexing plan: the enable PUT answers at
once with the ``indexing`` state, so the console can no longer treat the
answer as the finished outcome. The shared search-status fetch (threaded to
the indexing strip and the header facts row) must poll fast (1 s) while the
state is ``indexing`` and stop (pollMs null) at ``ready`` or ``error`` -
that makes a screen opened mid-run show live progress (Review Focus 5) and
the enable action's own refetch walk the same path. The strip's state pill
must read the run, not ``paused``, while it goes, and the enable toast must
not claim the index is finished.

Source scans plus MiniRacer over the cadence helper's own lines, matching
test_internal_collections_bootstrap_phases.py - no jsdom in this toolchain.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JSX = (ROOT / "ui" / "components" / "knowledge.jsx").read_text(encoding="utf-8")


def _fn_body(name: str) -> str:
    start = JSX.index(f"function {name}(")
    end = JSX.index("\nfunction ", start + 1)
    return JSX[start:end]


def test_the_cadence_polls_only_while_indexing() -> None:
    """The helper the search-status resource polls with: 1 s while a backfill
    runs, no polling at any other state (ready, error, disabled, never
    fetched). A screen opened mid-run therefore shows progress; an idle
    screen does not churn the network."""
    from py_mini_racer import MiniRacer

    m = re.search(r"function KN_searchPollMs\(state\) \{.*?\n\}", JSX, re.S)
    assert m, "KN_searchPollMs not found in knowledge.jsx"
    ctx = MiniRacer()
    ctx.eval(m.group(0).replace("const ", "var ", 1))
    out = ctx.eval(
        "JSON.stringify(["
        "KN_searchPollMs('indexing'),"
        "KN_searchPollMs('ready'),"
        "KN_searchPollMs('error'),"
        "KN_searchPollMs('disabled'),"
        "KN_searchPollMs(undefined)])"
    )
    assert json.loads(out) == [1000, None, None, None, None]


def test_the_search_status_resource_uses_the_driven_cadence() -> None:
    """The resource must take a driven pollMs (not pollMs: null) and the
    cadence must be recomputed from the FETCHED state, so a screen opened
    mid-run starts fast without anyone enabling anything."""
    m = re.search(
        r"const status = useResource\(\s*`kn:search-status:\$\{cid\}:\$\{reloadKey\}`.*?\n  \);\n",
        JSX, re.S,
    )
    assert m, "the shared search-status resource not found"
    assert "pollMs: null" not in m.group(0)
    assert re.search(r"pollMs: \w+", m.group(0)), "the resource must take a driven pollMs"
    assert re.search(
        r"KN_searchPollMs\(\s*st\?\.state\s*\)", JSX,
    ), "the cadence must be recomputed from the fetched search state"


def test_the_strip_pill_reads_the_run_not_paused() -> None:
    """While a backfill goes the state pill must read the run; painting it
    "paused" (the pre-background catch-all) tells the operator nothing is
    happening."""
    body = _fn_body("KN_IndexingStrip")
    m = re.search(r"<StatusPill status=\{([^}]*)\}", body)
    assert m, "the strip's state pill not found"
    expr = m.group(1)
    assert '"indexing"' in expr, "the pill expression must special-case the indexing state"
    assert '"running"' in expr, "while a backfill goes the pill must read the run"


def test_the_enable_action_says_the_run_continues_in_the_background() -> None:
    """The PUT answers at once with the indexing state; the success toast
    must say the run goes on in the background, not claim the index is
    finished."""
    start = JSX.index("const enable = async () => {")
    end = JSX.index("};", start)
    body = JSX[start:end]
    assert "background" in body, (
        "the enable toast must not read as a finished outcome for a run that "
        "the immediate answer says is still going"
    )