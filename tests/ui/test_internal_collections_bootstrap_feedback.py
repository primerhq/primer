"""internal-collections.jsx's bootstrap mutation must read the response body
of POST /internal_collections/bootstrap and act on it.

The route's shape changed under this file's original premise (01a08c05): it
is no longer fully synchronous. Enabling search now writes the indexing
state synchronously and runs the backfill in the background, so the answer
carries {status: "running", state: "indexing"} while the run goes (background
search indexing plan, Task 2). The mutation's onSuccess must therefore:

* on the immediate running answer, say the run started, keep the own-run
  settle window closed (ownRunUntil = 0) so the status poll's
  running-to-terminal transition becomes this client's terminal signal, and
  never toast a failure for a run that is going;
* on a terminal answer (succeeded / failed), keep reporting it from the
  body, as 01a08c05 fixed.

The poll-transition effect remains the cross-client path (a run started from
another tab, or the 409-already-running case).

Static-source checks, matching the rest of this file's suite
(test_internal_collections_mobile.py) - no jsdom in this toolchain.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "ui" / "components" / "internal-collections.jsx"


def _src() -> str:
    return SRC.read_text(encoding="utf-8")


def _fn_body(name: str) -> str:
    src = _src()
    start = src.index(f"function {name}(")
    # Matches this file's own function boundaries: top-level functions are
    # separated by a blank line then the next `function `/`// ====` marker.
    end = src.index("\nfunction ", start + 1)
    return src[start:end]


def _on_success(body: str) -> str:
    start = body.index("onSuccess: (data) => {")
    end = body.index("},\n      onError:", start)
    return body[start:end]


def test_the_started_copy_is_tied_to_the_running_answer() -> None:
    """The copy the 01a08c05 fix removed (the route was synchronous then, so
    a "started" toast described a process model the backend did not have) is
    back for the background run - and only inside the onSuccess branch that
    checked the response says running, never as a fixed toast independent of
    the answer."""
    for name, title in (
        ("ConfiguredCard", "Bootstrap started"),
        ("ActiveCard", "Re-bootstrap started"),
    ):
        on_success = _on_success(_fn_body(name))
        assert 'data?.status === "running"' in on_success, name
        assert title in on_success, name
        assert on_success.index('data?.status === "running"') < on_success.index(title), name


def test_the_running_branch_returns_before_the_terminal_handling() -> None:
    """A background run is not a failure: the running branch answers and
    returns before the succeeded/failed handling, and it keeps the
    own-run settle window closed (ownRunUntil = 0) so the poll's
    running-to-terminal transition toasts this client's outcome."""
    for name in ("ConfiguredCard", "ActiveCard"):
        on_success = _on_success(_fn_body(name))
        running_at = on_success.index('data?.status === "running"')
        settled_at = on_success.index("ownRunUntil.current = 0", running_at)
        returned_at = on_success.index("return", settled_at)
        succeeded_at = on_success.index('data?.status === "succeeded"')
        assert settled_at < returned_at < succeeded_at, name


def test_configured_card_on_success_reads_the_response_body() -> None:
    body = _fn_body("ConfiguredCard")
    on_success_start = body.index("onSuccess: (data) => {")
    on_success_end = body.index("},\n      onError:", on_success_start)
    on_success = body[on_success_start:on_success_end]
    assert 'data?.status === "succeeded"' in on_success
    assert "Bootstrap complete" in on_success
    assert "onRefresh()" in on_success, (
        "onSuccess must call onRefresh() itself so ConfiguredCard flips to "
        "ActiveCard immediately, not after the page-level 30s poll or the "
        "poll-transition effect (whose own 'running' tick this client is "
        "unlikely to ever observe for its own synchronous request)"
    )
    assert "Bootstrap failed" in on_success
    assert "data?.error" in on_success


def test_active_card_on_success_reads_the_response_body() -> None:
    body = _fn_body("ActiveCard")
    on_success_start = body.index("onSuccess: (data) => {")
    on_success_end = body.index("},\n      onError:", on_success_start)
    on_success = body[on_success_start:on_success_end]
    assert 'data?.status === "succeeded"' in on_success
    assert "Re-bootstrap complete" in on_success
    assert "onRefresh()" in on_success
    assert "Re-bootstrap failed" in on_success
    assert "data?.error" in on_success


def test_poll_transition_fallback_still_present_for_cross_client_sync() -> None:
    """The poll-observed transition effect must NOT be deleted outright -
    it is still the only way a client learns about a bootstrap started
    from elsewhere (a different tab, or the 409-already-running case),
    which never calls this client's own onSuccess."""
    src = _src()
    assert src.count('prev === "running" && curr === "succeeded"') == 2
    assert src.count('prev === "running" && curr === "failed"') == 2


def test_409_already_running_still_defers_to_the_poll_fallback() -> None:
    """The 409 branch genuinely has no terminal outcome to report from
    ITS OWN request (the run belongs to whoever else triggered it) -
    unlike the happy path, this one is correctly left depending on the
    poll-transition effect, not the response body."""
    for name in ("ConfiguredCard", "ActiveCard"):
        body = _fn_body(name)
        on_error_start = body.index("onError: (err) => {")
        on_error_end = body.index("},\n    }\n  );", on_error_start)
        on_error = body[on_error_start:on_error_end]
        assert "err?.status === 409" in on_error
        assert "bootstrapStatus.refetch();" in on_error
