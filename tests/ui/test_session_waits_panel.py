"""The console's session waits panel (non-blocking waits, Task 5).

``NV_SessionWaits({sid, stopped, pushToast})`` sits under the transcript of the session
doc (desktop and phone, which reuses the doc verbatim): one quiet row per
waiting wait - what it waits for (its ``on``) and its deadline, with a Stop
waiting button that cancels the wait (it never fires and delivers no message).
It reads the session's waiting waits over ``SH_api.sessionWaits`` (the
``?state=waiting`` read), polls every 5 seconds under the shared per-session
resource key while the session is live (the doc's stopped state stops it: an
ended session's waits are dropped, so nothing is lost), and renders nothing
without a waiting wait - an error read or an empty answer draws no rows and no
words.

Runs the REAL ``ui/components/shell/sh-api.jsx`` and
``ui/components/console/nv-session-waits.jsx`` transpiled the way the server
bundles them, on the hook runtime of ``tests/ui/_mini_react.py`` (the
``_platform_page_harness.py`` pattern): ``window.primerApi.useResource``
answers a mutable ``WAITS`` and records the options each key was asked with,
and ``apiFetch`` records every call.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

import pytest

from tests.ui._mini_react import mini_react_context, transpile

ROOT = Path(__file__).resolve().parents[2]
SH_API = ROOT / "ui" / "components" / "shell" / "sh-api.jsx"
PANEL = ROOT / "ui" / "components" / "console" / "nv-session-waits.jsx"
SID = "sid-1"

PRELUDE = r"""
var WAITS = null;
var LOADING = false, ERROR = null;
var RESOURCE_OPTS = {}, FETCHERS = {};
var FETCHES = [];
window.primerApi = {
  useResource: function (key, fn, opts) {
    RESOURCE_OPTS[key] = opts || null;
    FETCHERS[key] = fn;
    return { data: WAITS, loading: LOADING, error: ERROR, degraded: false, refetch: function () {} };
  },
  apiFetch: function (method, path, body) {
    FETCHES.push([method, path, body === undefined ? null : body]);
    return Promise.resolve({});
  },
};
"""


def _wait(wait_id: str, on: str = "waiting for a timer (sleep)", deadline: str = "2026-12-11T10:00:00+00:00") -> dict:
    return {
        "id": wait_id, "session_id": SID, "workspace_id": "w-1",
        "tool_name": "sleep", "tool_call_id": "tc-" + wait_id,
        "event_keys": ["timer:" + SID + ":tc-" + wait_id],
        "resume_metadata": {"duration_s": 600}, "on": on,
        "deadline": deadline, "created_at": "2026-12-11T09:00:00+00:00",
        "state": "waiting", "fired_at": None, "delivered": False, "end_note": None,
    }


@cache
def _code() -> str:
    """The shell api, then the panel, in the order of ``ui/index.html``."""
    return transpile(SH_API) + "\n" + transpile(PANEL)


@pytest.fixture
def ctx():
    c = mini_react_context(_code(), PRELUDE)
    try:
        yield c
    finally:
        c.close()


def _answers(ctx, items: list) -> None:
    ctx.eval("WAITS = " + json.dumps({"items": items}))


def _mount(ctx) -> None:
    ctx.eval("MR.mount(NV_SessionWaits, { sid: '" + SID + "', pushToast: function () {} })")


# ---------------------------------------------------------------------------
# The nothing case
# ---------------------------------------------------------------------------


def test_nothing_renders_without_a_waiting_wait(ctx) -> None:
    _answers(ctx, [])
    _mount(ctx)
    assert ctx.eval("MR.find('nv-session-waits')") is None
    assert ctx.eval("JSON.stringify(MR.texts())") == "[]"


def test_nothing_renders_while_the_read_has_no_data(ctx) -> None:
    ctx.eval("WAITS = null")
    _mount(ctx)
    assert ctx.eval("MR.find('nv-session-waits')") is None


def test_nothing_renders_when_the_read_fails(ctx) -> None:
    """An error read (a session the person may not read) draws no rows and no words."""
    ctx.eval("WAITS = null; ERROR = { status: 403 }")
    _mount(ctx)
    assert ctx.eval("MR.find('nv-session-waits')") is None


# ---------------------------------------------------------------------------
# The rows
# ---------------------------------------------------------------------------


def test_each_waiting_wait_shows_what_it_waits_for_and_its_deadline(ctx) -> None:
    _answers(ctx, [
        _wait("wait-a", on="waiting for a timer (sleep)", deadline="2026-12-11T10:00:00+00:00"),
        _wait("wait-b", on="waiting for an event (webhook)", deadline="2026-12-11T11:30:00+00:00"),
    ])
    _mount(ctx)
    assert ctx.eval("MR.find('nv-session-waits')") is not None
    rows = ctx.eval("MR.findAll('nv-session-waits-row').length")
    assert rows == 2
    assert "waiting for a timer (sleep)" in ctx.eval("MR.texts().join(' | ')")
    assert "waiting for an event (webhook)" in ctx.eval("MR.texts().join(' | ')")
    assert ctx.eval("MR.find('nv-session-waits-on:wait-a').props.children") == "waiting for a timer (sleep)"
    assert ctx.eval("MR.find('nv-session-waits-deadline:wait-a').props.children") == "10:00:00"
    assert ctx.eval("MR.find('nv-session-waits-deadline:wait-b').props.children") == "11:30:00"
    assert ctx.eval("MR.find('nv-session-waits-stop:wait-a')") is not None
    assert ctx.eval("MR.find('nv-session-waits-stop:wait-b')") is not None


def test_the_read_asks_for_the_waiting_waits(ctx) -> None:
    """The fetcher the panel hands the resource is the ``?state=waiting`` read."""
    _answers(ctx, [])
    _mount(ctx)
    ctx.eval("FETCHERS['shell-session-waits:sid-1']({ abort: function () {} })")
    calls = json.loads(ctx.eval("JSON.stringify(FETCHES)"))
    assert ["GET", "/sessions/sid-1/waits?state=waiting", None] in calls


def test_the_panel_polls_every_5_seconds_under_the_shared_key(ctx) -> None:
    """The read sits under the shell's per-session waits key (the console's one).
    The poll is gated on the session's liveness, never the item list: a live
    session polls at 5 s even when the answer is empty (a wait created
    mid-turn must appear on the next poll), and a stopped one (the doc's
    terminal/gone state, passed down as ``stopped``) polls at 0 - an ended
    session's waits are dropped, so nothing is lost."""
    _answers(ctx, [])
    _mount(ctx)
    key = ctx.eval("SH_api.keys.sessionWaits('sid-1')")
    assert key == "shell-session-waits:sid-1"
    opts = json.loads(ctx.eval("JSON.stringify(RESOURCE_OPTS['shell-session-waits:sid-1'])"))
    assert opts["pollMs"] == 5000, "a live session polls at 5 s, empty answer included"
    # The stopped leg: the doc's stopped state stops the poll.
    ctx.eval("MR.rerender({ sid: '" + SID + "', stopped: true, pushToast: function () {} })")
    opts = json.loads(ctx.eval("JSON.stringify(RESOURCE_OPTS['shell-session-waits:sid-1'])"))
    assert opts["pollMs"] == 0, "a stopped session stops polling"


# ---------------------------------------------------------------------------
# Stop waiting
# ---------------------------------------------------------------------------


def test_stop_waiting_posts_the_cancel_and_the_row_goes(ctx) -> None:
    """The click cancels the wait over SH_api.cancelWait; the row is gone on the empty answer."""
    _answers(ctx, [_wait("wait-a"), _wait("wait-b")])
    _mount(ctx)
    assert ctx.eval("MR.findAll('nv-session-waits-row').length") == 2
    ctx.eval("MR.click('nv-session-waits-stop:wait-a')")
    calls = json.loads(ctx.eval("JSON.stringify(FETCHES)"))
    assert ["POST", "/sessions/sid-1/waits/wait-a/cancel", {"reason": None}] in calls
    # The next answer is without the cancelled wait: the row goes.
    _answers(ctx, [_wait("wait-b")])
    ctx.eval("MR.rerender()")
    assert ctx.eval("MR.find('nv-session-waits-row:wait-a')") is None
    assert ctx.eval("MR.find('nv-session-waits-row:wait-b')") is not None
    # ...and with no waits left the panel goes with it.
    _answers(ctx, [])
    ctx.eval("MR.rerender()")
    assert ctx.eval("MR.find('nv-session-waits')") is None


def test_stop_waiting_says_it_could_not_stop_on_a_failed_cancel(ctx) -> None:
    """A cancel that refuses (another stop won the race) toasts, not a silent drop."""
    ctx.eval(
        "window.primerApi.apiFetch = function (method, path, body) {"
        " FETCHES.push([method, path, body || null]);"
        " return Promise.reject(new Error('conflict'));"
        " };"
        " var TOASTS = [];"
    )
    _answers(ctx, [_wait("wait-a")])
    ctx.eval("MR.mount(NV_SessionWaits, { sid: '" + SID + "', pushToast: function (t, k) { TOASTS.push([t, k && k.kind]); } })")
    ctx.eval("MR.click('nv-session-waits-stop:wait-a')")
    kinds = json.loads(ctx.eval("JSON.stringify(TOASTS)"))
    assert any("could not stop" in str(message).lower() or "already" in str(message).lower()
               for message, _kind in kinds), kinds


# ---------------------------------------------------------------------------
# The deadline wording
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("deadline, word", [
    ("2026-12-11T10:00:00+00:00", "10:00:00"),
    ("2026-12-11T09:05:09.500000Z", "09:05:09"),
    (None, ""),
])
def test_the_deadline_is_the_stored_time(ctx, deadline, word) -> None:
    """The deadline is the stored time (UTC), zero-padded; a missing value is no word."""
    raw = "null" if deadline is None else json.dumps(deadline)
    assert ctx.eval("NV_sessionWaitDeadline(" + raw + ")") == word
