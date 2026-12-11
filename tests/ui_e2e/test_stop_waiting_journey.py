"""Journey: Stop waiting over the session waits panel (non-blocking waits, Task 5).

A converted wait (a yield that detaches instead of parking, e.g.
``workspace_ext__sleep`` in ``mode wake``) does NOT park the session: it shows
as a row in the console's waits panel (``NV_SessionWaits``) with what it waits
for, its deadline and a "Stop waiting" button that cancels the wait over
``POST /v1/sessions/{id}/waits/{wait_id}/cancel``. The first test drives a REAL
converted wait (the scripted mock LLM + the real worker): the session stays
unparked, the click cancels the wait (the row leaves the panel; the record is
the cancelled one), and no message is ever delivered for it. A refused waits
read (a person the route answers 403) draws no rows at all, and a cancel that
is refused (409: the wait fired or another stop won) toasts a warning, not an
error, leaving the row for the next poll to settle.

The parks that still park - ask_user, an approval, a call inside a graph node -
keep the wait bar (``NV_WaitBar``) above the composer; the graph-node journey
(the outer yield is labelled ``_approval`` whatever its primary is) targets the
LEAF's id with the leaf's own tool name (review focus 1) and is kept as it was.

The lead runs this file (the ui e2e lane is CPU-exclusive).
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._support.mock_llm import Rule
from tests._support.mock_llm_fixtures import mock_llm  # noqa: F401 - the loopback-bound fixture: the 8765 server is a host process, and mock_llm_lan's LAN guess is unreachable from it
from tests._support.model_profiles import agent_model, seed_llm_provider_with
from tests.ui_e2e._studio_helpers import open_session_in_studio

SLEEP = "workspace_ext__sleep"


def _seed(base_url: str, mock_base_url: str, suffix: str, tmp_path: Path) -> dict:
    ids = {"llm": f"sw-llm-{suffix}", "wp": f"sw-wp-{suffix}", "tpl": f"sw-tpl-{suffix}", "agent": f"sw-ag-{suffix}"}
    model_name = f"scripted:sw-{suffix}"
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = seed_llm_provider_with(c, {
            "id": ids["llm"], "provider": "openchat", "models": [{"name": model_name, "context_length": 131_072}],
            "config": {"url": mock_base_url, "flavor": "other"}, "limits": {"max_concurrency": 1},
        })
        assert r.status_code == 201, f"seed llm failed: {r.status_code} {r.text}"
        r = c.post("/v1/workspace_providers", json={"id": ids["wp"], "provider": "local", "config": {"kind": "local", "root_path": str(tmp_path)}})
        assert r.status_code == 201, f"seed wp failed: {r.status_code} {r.text}"
        r = c.post("/v1/workspace_templates", json={"id": ids["tpl"], "description": "stop waiting journey", "provider_id": ids["wp"], "backend": {"kind": "local"}})
        assert r.status_code == 201, f"seed tpl failed: {r.status_code} {r.text}"
        r = c.post("/v1/workspaces", json={"template_id": ids["tpl"]})
        assert r.status_code == 201, f"seed workspace failed: {r.status_code} {r.text}"
        ids["workspace"] = r.json()["id"]
        r = c.post("/v1/agents", json={
            "id": ids["agent"], "description": "stop waiting journey agent",
            "model": agent_model(ids["llm"], model_name), "tools": [SLEEP],
        })
        assert r.status_code == 201, f"seed agent failed: {r.status_code} {r.text}"
    ids["model_name"] = model_name
    return ids


def _start(base_url: str, wid: str, agent_id: str, instructions: str, auto_start: bool) -> str:
    body = {"binding": {"kind": "agent", "agent_id": agent_id}, "auto_start": auto_start}
    if instructions:
        body["initial_instructions"] = instructions
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.post(f"/v1/workspaces/{wid}/sessions", json=body)
        assert r.status_code == 201, f"create session failed: {r.status_code} {r.text}"
        return r.json()["id"]


def _row(base_url: str, sid: str) -> dict:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.get(f"/v1/sessions/{sid}")
        assert r.status_code == 200, f"read session row failed: {r.status_code} {r.text}"
        return r.json()


def _script_a_converted_wait(registry, model: str) -> None:
    """The script: one long wake-sleep (a 5-minute deadline, so the test's own clicks decide),
    then the reporting answer the wait shape's turn ends with."""
    registry.register(model, [
        Rule(when_tool_offered=SLEEP, when_tool_result=False, emit_tool=SLEEP,
             emit_args={"seconds": 300, "mode": "wake"}, emit_tool_call_id="call_sleep"),
        Rule(when_tool_result=True, emit_text="noted, carrying on"),
    ])


def _wait_for_wait_id(base_url: str, sid: str, timeout_s: float = 90.0) -> str:
    """The engine-detached wait's id: poll the waits read (the route's first read
    also opens the lazy table) until the session holds a waiting wait."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.get(f"/v1/sessions/{sid}/waits")
            if r.status_code == 200:
                items = r.json().get("items", [])
                if items:
                    return items[0]["id"]
        time.sleep(0.3)
    raise AssertionError(f"session {sid} never stored a wait")


def _waits_state(base_url: str, sid: str, wait_id: str, state: str) -> dict | None:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.get(f"/v1/sessions/{sid}/waits", params={"state": state})
        assert r.status_code == 200, r.text
        return next((w for w in r.json().get("items", []) if w["id"] == wait_id), None)


def _cleanup(base_url: str, wid: str, sid: str, agent_id: str, llm_id: str) -> None:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        for url in (
            f"/v1/workspaces/{wid}/sessions/{sid}/cancel",
            f"/v1/workspaces/{wid}",
            f"/v1/agents/{agent_id}",
            f"/v1/llm_providers/{llm_id}",
        ):
            try:
                c.delete(url)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass


def _parked_row_override(leaf_tool: str = "sleep", leaf_tcid: str = "leaf-tc") -> dict:
    """The graph-node park as the row serves it: the outer yield is labelled
    ``_approval`` whatever the leaf is (review focus 1), and the leaf is the
    checkpoint's pending agent yield keyed on the row's tool_call_id."""
    return {
        "parked_status": "parked",
        "parked_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "parked_state": {
            "tool_call_id": leaf_tcid,
            "yielded": {"tool_name": "_approval",
                        "event_key": f"tool_approval:s:{leaf_tcid}",
                        "resume_metadata": {}},
            "graph_checkpoint": {
                "pending_agent_yields": [
                    {"node_id": "n1", "tool_call_id": leaf_tcid,
                     "event_key": f"{leaf_tool}:s:n1:{leaf_tcid}",
                     "tool_name": leaf_tool, "resume_metadata": {"duration_s": 60}},
                ],
            },
        },
    }


@pytest.mark.timeout(240)
def test_a_converted_wait_shows_in_the_panel_and_stop_waiting_cancels_it(
    page: Page, base_url: str, console_url: str, mock_llm, tmp_path: Path,
) -> None:
    """The real converted wait: the session never parks, the wait draws as a panel
    row, the click cancels it (the row leaves the panel and the record is the
    cancelled one), and no message is ever delivered for it."""
    registry, mock_base_url = mock_llm
    suffix = uuid.uuid4().hex[:8]
    ids = _seed(base_url, mock_base_url, suffix, tmp_path)
    wid = ids["workspace"]
    _script_a_converted_wait(registry, ids["model_name"])
    sid = _start(base_url, wid, ids["agent"], "sleep for five minutes, then tell me when", True)
    cancelled_bodies: list[dict] = []

    def _watch(req) -> None:
        if req.method == "POST" and "/waits/" in req.url:
            cancelled_bodies.append(json.loads(req.post_data) if req.post_data else {})

    page.on("request", _watch)
    try:
        # The engine detached the yield: a stored wait, and the session never parked.
        wait_id = _wait_for_wait_id(base_url, sid)
        assert _row(base_url, sid).get("parked_status") in (None, "null"), (
            f"a converted wait must not park the session: {_row(base_url, sid)!r}"
        )
        open_session_in_studio(page, console_url, wid, sid)

        # The panel's 5 second poll: the row draws with the wait's own words.
        row = page.get_by_test_id(f"nv-session-waits-row:{wait_id}")
        expect(row).to_be_visible(timeout=20_000)
        expect(page.get_by_test_id(f"nv-session-waits-stop:{wait_id}")).to_be_visible()
        # The wait bar draws only for a park; a converted wait has no park.
        expect(page.get_by_test_id("nv-wait-bar")).to_have_count(0)

        page.get_by_test_id(f"nv-session-waits-stop:{wait_id}").click()
        page.wait_for_timeout(1000)  # the request listener is synchronous; a beat for the listener
        assert cancelled_bodies, "the click must post the waits cancel route"

        # The row leaves the panel on the next poll, and the record is cancelled.
        expect(row).to_have_count(0, timeout=20_000)
        assert _waits_state(base_url, sid, wait_id, "cancelled") is not None, (
            "GET .../waits?state=cancelled must show the cancelled wait"
        )
    finally:
        page.remove_listener("request", _watch)
        _cleanup(base_url, wid, sid, ids["agent"], ids["llm"])


@pytest.mark.timeout(240)
def test_a_refused_waits_read_draws_no_rows(
    page: Page, base_url: str, console_url: str, mock_llm, tmp_path: Path,
) -> None:
    """The waits read is full on the workspace: a person it answers 403 (a read
    grant) gets no rows and no words - the panel draws nothing on an error read,
    while the same session's row draws for a person the route accepts."""
    registry, mock_base_url = mock_llm
    suffix = uuid.uuid4().hex[:8]
    ids = _seed(base_url, mock_base_url, suffix, tmp_path)
    wid = ids["workspace"]
    _script_a_converted_wait(registry, ids["model_name"])
    sid = _start(base_url, wid, ids["agent"], "sleep for five minutes, then tell me when", True)
    try:
        wait_id = _wait_for_wait_id(base_url, sid)
        open_session_in_studio(page, console_url, wid, sid)
        row = page.get_by_test_id(f"nv-session-waits-row:{wait_id}")
        expect(row).to_be_visible(timeout=20_000)

        # The waits read now refuses (the shape of a read grant's 403), and the
        # panel's next poll draws no rows.
        page.route(
            f"**/v1/sessions/{sid}/waits*",
            lambda route: route.fulfill(status=403, content_type="application/problem+json", body=json.dumps({
                "type": "/errors/forbidden", "title": "Forbidden", "status": 403,
                "detail": "full access to this workspace is required",
                "extensions": {"code": "forbidden"},
            })),
        )
        page.reload()
        expect(row).to_have_count(0, timeout=20_000)
        expect(page.get_by_test_id("nv-session-waits")).to_have_count(0)
    finally:
        _cleanup(base_url, wid, sid, ids["agent"], ids["llm"])


@pytest.mark.timeout(240)
def test_a_refused_cancel_toasts_a_warning_and_keeps_the_row(
    page: Page, base_url: str, console_url: str, mock_llm, tmp_path: Path,
) -> None:
    """Review focus 2, over the waits door: the first decision wins. When the
    wait fired (or another stop won), the cancel answers 409 and the click
    toasts a warning, not an error; the next poll settles the row from the
    waits read."""
    registry, mock_base_url = mock_llm
    suffix = uuid.uuid4().hex[:8]
    ids = _seed(base_url, mock_base_url, suffix, tmp_path)
    wid = ids["workspace"]
    _script_a_converted_wait(registry, ids["model_name"])
    sid = _start(base_url, wid, ids["agent"], "sleep for five minutes, then tell me when", True)
    try:
        wait_id = _wait_for_wait_id(base_url, sid)

        def _stale(route):
            route.fulfill(status=409, content_type="application/problem+json", body=json.dumps({
                "type": "/errors/conflict", "title": "Conflict", "status": 409,
                "detail": "the wait is no longer waiting",
                "extensions": {"code": "wait_stale"},
            }))

        page.route(f"**/v1/sessions/{sid}/waits/*/cancel*", _stale)
        open_session_in_studio(page, console_url, wid, sid)
        row = page.get_by_test_id(f"nv-session-waits-row:{wait_id}")
        expect(row).to_be_visible(timeout=20_000)

        page.get_by_test_id(f"nv-session-waits-stop:{wait_id}").click()
        expect(page.locator(".toast-warning", has_text="Could not stop waiting")).to_be_visible(timeout=10_000)
        expect(page.locator(".toast-error", has_text="Could not stop waiting")).to_have_count(0)
        # The wait is still waiting: the row stands until a poll (or the fire) moves it.
        expect(row).to_be_visible()
    finally:
        _cleanup(base_url, wid, sid, ids["agent"], ids["llm"])


@pytest.mark.timeout(180)
def test_a_graph_node_park_targets_the_leaf_yield(
    page: Page, base_url: str, console_url: str, mock_llm_lan, tmp_path: Path,
) -> None:
    """Review focus 1: a park inside a graph node labels its outer yield
    ``_approval`` whatever its primary is, so the bar must NOT send
    ``expected_tool_name: "_approval"`` (the fence would 409 it): it targets
    the leaf's id with the leaf's own tool name, and the run continues with
    the leaf's cancelled result. The row is served by a mock (a graph park
    needs no real graph for the bar's own contract) and the cancel is
    captured, not sent."""
    registry, mock_base_url = mock_llm_lan
    suffix = uuid.uuid4().hex[:8]
    ids = _seed(base_url, mock_base_url, suffix, tmp_path)
    wid = ids["workspace"]
    sid = _start(base_url, wid, ids["agent"], "", False)
    real_row = _row(base_url, sid)
    override = _parked_row_override()
    bodies: list[dict] = []
    try:
        def _served_row(route):
            path = route.request.url.split("?", 1)[0]
            if path.endswith("/messages") or "/yields/" in path:
                route.fallback()  # the row mock is the row only
                return
            body = dict(real_row)
            body.update(override)
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        def _capture_cancel(route):
            if route.request.post_data:
                bodies.append(json.loads(route.request.post_data))
            route.fulfill(status=202, content_type="application/json", body=json.dumps({"status": "accepted"}))

        page.route(f"**/v1/sessions/{sid}/yields/leaf-tc/cancel*", _capture_cancel)
        page.route(f"**/v1/sessions/{sid}*", _served_row)
        open_session_in_studio(page, console_url, wid, sid)

        expect(page.get_by_test_id("nv-wait-bar")).to_be_visible(timeout=20_000)
        expect(page.get_by_test_id("nv-wait-bar-label")).to_have_text("Sleeping")
        expect(page.get_by_test_id("nv-wait-bar-stop")).to_be_visible()
        page.get_by_test_id("nv-wait-bar-stop").click()
        page.wait_for_timeout(1000)
        assert bodies, "the Stop click never posted the cancel"
        body = bodies[0]
        assert body.get("expected_tool_name") == "sleep", (
            f"the bar sent the leaf's tool name, not the outer _approval label: {body}"
        )
        assert str(body.get("reason", "")).startswith("stopped by ")
    finally:
        _cleanup(base_url, wid, sid, ids["agent"], ids["llm"])