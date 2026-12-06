"""Journey: the console's Stop waiting bar (stop-waiting design, Task 3).

A session parked on a yield that is NOT a human gate draws the bar above the
composer: what the park waits on, its countdown to ``parked_until``, and a
"Stop waiting" button that POSTs the tool-agnostic cancel route with the kind
of yield the bar was drawn for (``expected_tool_name``). The first test drives
a REAL park (the scripted mock LLM + the real worker): the click cancels the
yield, the run resumes with the cancelled tool result, and the bar goes away.
A viewer holding only a read grant gets the bar without the button
(``SH_mayDecideFor``). A graph-node park (the outer yield is labelled
``_approval`` whatever its primary is) targets the LEAF's id with the leaf's
own tool name (review focus 1), and a cancel that loses the race to the
awaited event reads "Already resumed", not an error (review focus 2).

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
from tests._support.model_profiles import agent_model, seed_llm_provider_with
from tests.ui_e2e._studio_helpers import open_session_in_studio

CANVAS_APPLY = "canvas__canvas_apply"
CANVAS_WAIT = "canvas__canvas_wait"

# One Button, the same drawing shape the agent journeys in tests/e2e/test_canvas_journey.py
# apply: canvas_wait refuses to park on an EMPTY canvas (_never_ends), so the wait's
# three cases draw this first, then wait - with no ids, so the button can end it.
STOP_BUTTON = """
root = Column([go])
go = Button("Go", "primary")
"""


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
            "model": agent_model(ids["llm"], model_name), "tools": [CANVAS_APPLY, CANVAS_WAIT],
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


def _wait_for_park(base_url: str, sid: str, tool_name: str, timeout_s: float = 90.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        last = _row(base_url, sid)
        state = last.get("parked_state") or {}
        yielded = state.get("yielded") or {}
        if last.get("parked_status") == "parked" and yielded.get("tool_name") == tool_name:
            return last
        time.sleep(0.3)
    raise AssertionError(f"session {sid} never parked on {tool_name!r}; last row: {json.dumps(last)[:800]}")


def _wait_for_cancelled_result(base_url: str, sid: str, timeout_s: float = 60.0) -> None:
    """The resumed turn writes the cancelled tool result before the agent's next message."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.get(f"/v1/sessions/{sid}/messages", params={"limit": 200})
            if r.status_code == 200:
                items = r.json().get("items", [])
                if any("cancelled" in json.dumps(item) for item in items):
                    return
        time.sleep(0.5)
    raise AssertionError(f"session {sid} never wrote the cancelled tool result")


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
def test_stop_waiting_on_a_canvas_wait_park_resumes_the_turn(
    page: Page, base_url: str, console_url: str, mock_llm_lan, tmp_path: Path,
) -> None:
    """The real park: the bar names the wait and its countdown, the click cancels
    the yield with the kind the bar was drawn for, the run resumes with the
    cancelled result, and the bar goes away with the park."""
    registry, mock_base_url = mock_llm_lan
    suffix = uuid.uuid4().hex[:8]
    ids = _seed(base_url, mock_base_url, suffix, tmp_path)
    wid = ids["workspace"]
    registry.register(ids["model_name"], [
        # The cancelled wait's result answers the resumed turn: it takes the
        # round first, before the wait and apply rules can see it (the wait
        # keys on the drawing's "changed" result and the apply on the first
        # call - neither may re-wait or re-draw after a cancel).
        Rule(when_last_tool_result_contains='"cancelled": true', emit_text="stopped, carrying on"),
        Rule(when_last_user_contains="wait for the canvas", when_last_tool_result_contains='"changed"',
             emit_tool=CANVAS_WAIT, emit_args={}),
        Rule(when_tool_result=True, emit_text="stopped, carrying on"),
        Rule(when_tool_result=False, when_last_user_contains="wait for the canvas",
             emit_tool=CANVAS_APPLY, emit_args={"source": STOP_BUTTON}),
    ])
    sid = _start(base_url, wid, ids["agent"], "wait for the canvas", True)
    cancelled_bodies: list[dict] = []

    def _watch(req) -> None:
        if req.method == "POST" and "/yields/" in req.url and req.post_data:
            cancelled_bodies.append(json.loads(req.post_data))

    page.on("request", _watch)
    try:
        _wait_for_park(base_url, sid, "canvas_wait")
        open_session_in_studio(page, console_url, wid, sid)

        bar = page.get_by_test_id("nv-wait-bar")
        expect(bar).to_be_visible(timeout=20_000)
        expect(page.get_by_test_id("nv-wait-bar-label")).to_have_text("Waiting for a canvas interaction")
        expect(page.get_by_test_id("nv-wait-bar-countdown")).to_be_visible()
        expect(page.get_by_test_id("nv-wait-bar-stop")).to_be_visible()
        # The bar sits where the session's waiting state lives: above the input row, inside the composer.
        composer = page.get_by_test_id("nv-composer")
        order = composer.locator(".nv-wait-bar, .nv-composer-row").evaluate_all(
            "els => els.map(function (el) { return el.classList.contains('nv-wait-bar') ? 'bar' : 'row'; })",
        )
        assert order == ["bar", "row"], f"the bar must sit above the composer's input row; saw {order}"

        page.get_by_test_id("nv-wait-bar-stop").click()
        page.wait_for_timeout(1000)  # the request listener is synchronous; a beat for the listener
        assert any(b.get("expected_tool_name") == "canvas_wait" for b in cancelled_bodies), (
            f"the cancel must name the kind of yield the bar was drawn for; saw {cancelled_bodies}"
        )
        assert any(str(b.get("reason", "")).startswith("stopped by ") for b in cancelled_bodies), (
            "the reason names the person who stopped the wait"
        )

        expect(page.get_by_test_id("nv-wait-bar")).to_have_count(0, timeout=30_000)
        _wait_for_cancelled_result(base_url, sid)
        # The agent's next message follows the cancelled result. Its text
        # streams as assistant_token records (there is no assistant_message
        # kind), possibly split across records, so read the joined text.
        deadline = time.monotonic() + 30
        answered = False
        while time.monotonic() < deadline:
            with httpx.Client(base_url=base_url, timeout=30.0) as c:
                r = c.get(f"/v1/sessions/{sid}/messages", params={"limit": 200})
                if r.status_code == 200:
                    texts = "".join(
                        (item.get("payload") or {}).get("text", "")
                        for item in r.json().get("items", [])
                        if item.get("kind") == "assistant_token"
                        and isinstance(item.get("payload"), dict)
                    )
                    answered = "stopped, carrying on" in texts
            if answered:
                break
            time.sleep(0.5)
        assert answered, "the agent never answered after the cancelled result"
    finally:
        _cleanup(base_url, wid, sid, ids["agent"], ids["llm"])


@pytest.mark.timeout(240)
def test_a_read_level_viewer_sees_the_bar_without_the_button(
    page: Page, base_url: str, console_url: str, mock_llm_lan, tmp_path: Path,
) -> None:
    """Below the workspace's decide level (a read grant, not full/owner) the bar
    stays drawn (the operator can still see what is waiting and its countdown)
    but offers no button: the shared access words instead (review focus 3)."""
    registry, mock_base_url = mock_llm_lan
    suffix = uuid.uuid4().hex[:8]
    ids = _seed(base_url, mock_base_url, suffix, tmp_path)
    wid = ids["workspace"]
    registry.register(ids["model_name"], [
        # The cancelled wait's result answers the resumed turn: it takes the
        # round first, before the wait and apply rules can see it (the wait
        # keys on the drawing's "changed" result and the apply on the first
        # call - neither may re-wait or re-draw after a cancel).
        Rule(when_last_tool_result_contains='"cancelled": true', emit_text="stopped, carrying on"),
        Rule(when_last_user_contains="wait for the canvas", when_last_tool_result_contains='"changed"',
             emit_tool=CANVAS_WAIT, emit_args={}),
        Rule(when_tool_result=True, emit_text="stopped, carrying on"),
        Rule(when_tool_result=False, when_last_user_contains="wait for the canvas",
             emit_tool=CANVAS_APPLY, emit_args={"source": STOP_BUTTON}),
    ])
    sid = _start(base_url, wid, ids["agent"], "wait for the canvas", True)
    try:
        _wait_for_park(base_url, sid, "canvas_wait")

        def _read_status(route):
            # The real body with the signed-in person replaced by a plain
            # user: the auth-disabled system principal fails OPEN in
            # SH_mayDecideFor, so only a non-admin principal exercises the
            # level check.
            response = route.fetch()
            route.fulfill(response=response, json={**response.json(),
                "authenticated": True, "username": "sw-reader", "role": "user",
                "principal": {"type": "user", "id": "sw-reader", "display": "sw-reader",
                              "role": "user", "source": "local", "user_id": "sw-reader"},
            })

        page.route("**/v1/auth/status", _read_status)
        page.route(
            f"**/v1/workspaces/{wid}/access*",
            lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"your_level": "read"}),
            ),
        )
        # A FRESH document: the page fixture already loaded the console root,
        # and a goto to a console URL from the console origin is a same-document
        # fragment navigation (no new document) - the shell's one-shot
        # auth-status resource would keep the real system principal (which
        # fails open in SH_mayDecideFor). The about:blank hop makes the next
        # load a new document whose first auth read is the mocked one (the
        # pattern of test_tab_groups_survive_reload_journey).
        page.goto("about:blank")
        open_session_in_studio(page, console_url, wid, sid)

        expect(page.get_by_test_id("nv-wait-bar")).to_be_visible(timeout=20_000)
        expect(page.get_by_test_id("nv-wait-bar-label")).to_have_text("Waiting for a canvas interaction")
        # The bar fails OPEN on an unknown viewer or level (like every decision
        # surface), so the button assertion is only meaningful once the mocked
        # inputs actually reached the shell: read back the shell's own resources
        # (window.primerApi._resource, the same cache the console draws from).
        # composeKey appends "::" + JSON.stringify(deps) to the access key.
        access_key = f"workspace-access:{wid}::[\"{wid}\"]"
        level = None
        principal = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            level = page.evaluate(
                "window.primerApi._resource.peekData(" + json.dumps(access_key) + ")"
            )
            status = page.evaluate(
                "window.primerApi._resource.peekData(" + json.dumps("nv-shell:auth-status") + ")"
            )
            principal = (status or {}).get("principal") if isinstance(status, dict) else None
            if isinstance(level, dict) and level.get("your_level") == "read" \
                    and isinstance(principal, dict) and principal.get("type") == "user":
                break
            time.sleep(0.3)
        assert isinstance(level, dict) and level.get("your_level") == "read", (
            f"the shell's workspace-access read never said read (the mocked access "
            f"view did not reach the shell; got {level!r})"
        )
        assert isinstance(principal, dict) and principal.get("type") == "user", (
            f"the shell's auth read never said a plain user (got {principal!r}); a "
            f"system principal fails open in SH_mayDecideFor"
        )
        expect(page.get_by_test_id("nv-wait-bar-stop")).to_have_count(0)
        expect(page.get_by_test_id("nv-wait-bar-rank-note")).to_have_text(
            "You need full access to this workspace to decide this."
        )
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


@pytest.mark.timeout(240)
def test_a_stale_cancel_reads_as_already_resumed(
    page: Page, base_url: str, console_url: str, mock_llm_lan, tmp_path: Path,
) -> None:
    """Review focus 2: the first decision wins. When the awaited event (or
    another Stop) lands first, the cancel answers 409 approval_stale and the
    click toasts a warning, not an error, leaving the bar for the row that
    still carries the park."""
    registry, mock_base_url = mock_llm_lan
    suffix = uuid.uuid4().hex[:8]
    ids = _seed(base_url, mock_base_url, suffix, tmp_path)
    wid = ids["workspace"]
    registry.register(ids["model_name"], [
        # The cancelled wait's result answers the resumed turn: it takes the
        # round first, before the wait and apply rules can see it (the wait
        # keys on the drawing's "changed" result and the apply on the first
        # call - neither may re-wait or re-draw after a cancel).
        Rule(when_last_tool_result_contains='"cancelled": true', emit_text="stopped, carrying on"),
        Rule(when_last_user_contains="wait for the canvas", when_last_tool_result_contains='"changed"',
             emit_tool=CANVAS_WAIT, emit_args={}),
        Rule(when_tool_result=True, emit_text="stopped, carrying on"),
        Rule(when_tool_result=False, when_last_user_contains="wait for the canvas",
             emit_tool=CANVAS_APPLY, emit_args={"source": STOP_BUTTON}),
    ])
    sid = _start(base_url, wid, ids["agent"], "wait for the canvas", True)
    try:
        _wait_for_park(base_url, sid, "canvas_wait")

        def _stale(route):
            route.fulfill(status=409, content_type="application/problem+json", body=json.dumps({
                "type": "/errors/conflict", "title": "Conflict", "status": 409,
                "detail": "this yield was replaced by a newer one; reload the pending list",
                "extensions": {"code": "approval_stale",
                               "message": "this yield was replaced by a newer one; reload the pending list"},
            }))

        page.route(f"**/v1/sessions/{sid}/yields/*/cancel*", _stale)
        open_session_in_studio(page, console_url, wid, sid)

        expect(page.get_by_test_id("nv-wait-bar")).to_be_visible(timeout=20_000)
        page.get_by_test_id("nv-wait-bar-stop").click()

        expect(page.locator(".toast-warning", has_text="Already resumed")).to_be_visible(timeout=10_000)
        # The session still parks: the bar stays, no error toast.
        expect(page.get_by_test_id("nv-wait-bar")).to_be_visible(timeout=5000)
        expect(page.locator(".toast-error", has_text="Could not stop waiting")).to_have_count(0)
    finally:
        _cleanup(base_url, wid, sid, ids["agent"], ids["llm"])
