"""The console's session view must not draw an approval card for a wait.

A session parked on canvas__canvas_wait, reached through
system__call_tool, is not an approval gate: no approval policy fires, no
approval record is created, and POST /sessions/{sid}/tool_approval/respond
answers 404. The console used to draw an Approve card for such a park,
titled after the transcript's call (call_tool); pressing it 404'd, which
an operator reads as "approvals are back". A wait stays shown where the
session's waiting state already lives (the status line and the canvas);
it gets no decision card.

Strategy (the same as test_ask_user_panel.py): seed the session +
workspace rows via the REST API so the shell renders honestly, and
page.route the session-scoped /yields/pending snapshot (plus the
workspace-level and the cross-workspace aggregate snapshots the rail's
Inbox reads) with a canvas_wait item shaped exactly as the session route
serves it.
"""

from __future__ import annotations

import json

import httpx
from playwright.sync_api import expect

from tests.ui_e2e._studio_helpers import open_session_in_studio
from tests._support.model_profiles import agent_model, seed_llm_provider_with


# ---------------------------------------------------------------------------
# Seed helpers - the same self-contained ladder the rest of the UI suite
# uses (test_ask_user_panel.py is the reference shape).
# ---------------------------------------------------------------------------


def _seed_llm_provider(base_url: str, pid: str) -> None:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = seed_llm_provider_with(c, {
            "id": pid,
            "provider": "ollama",
            "config": {"url": "http://127.0.0.1:9999"},
            "models": [{"name": "fake-model", "context_length": 4096}],
            "limits": {"max_concurrency": 1},
        })
        assert r.status_code == 201, f"seed LLM failed: {r.text}"


def _seed_agent(base_url: str, agent_id: str, provider_id: str) -> None:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.post("/v1/agents", json={
            "id": agent_id,
            "description": "ui-e2e canvas_wait probe",
            "model": agent_model(provider_id, "fake-model"),
            "tools": [],
            "system_prompt": ["test"],
        })
        assert r.status_code == 201, f"seed agent failed: {r.text}"


def _seed_workspace(base_url: str, wp_id: str, tpl_id: str, tmp_path) -> str:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.post("/v1/workspace_providers", json={
            "id": wp_id,
            "provider": "local",
            "config": {"kind": "local", "root_path": str(tmp_path)},
        })
        assert r.status_code == 201, f"seed wp provider failed: {r.text}"
        r = c.post("/v1/workspace_templates", json={
            "id": tpl_id,
            "description": "ui-e2e ws template",
            "provider_id": wp_id,
            "backend": {"kind": "local"},
        })
        assert r.status_code == 201, f"seed wp template failed: {r.text}"
        r = c.post("/v1/workspaces", json={"template_id": tpl_id})
        assert r.status_code == 201, f"seed workspace failed: {r.text}"
        return r.json()["id"]


def _seed_session(base_url: str, workspace_id: str, agent_id: str) -> str:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.post(
            f"/v1/workspaces/{workspace_id}/sessions",
            json={
                "binding": {"kind": "agent", "agent_id": agent_id},
                "auto_start": False,  # stay CREATED so the polling stays active
            },
        )
        assert r.status_code == 201, f"seed session failed: {r.text}"
        return r.json()["id"]


def _cleanup(base_url: str, urls: list[str]) -> None:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        for url in urls:
            try:
                c.delete(url)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass


def _seed_ladder(base_url: str, unique_suffix: str, tmp_path):
    """Seed the four prerequisite rows + return (wid, sid, cleanup_urls)."""
    pid = f"llm-w-{unique_suffix}"
    aid = f"ag-w-{unique_suffix}"
    wp_id = f"wp-w-{unique_suffix}"
    tpl_id = f"tpl-w-{unique_suffix}"
    _seed_llm_provider(base_url, pid)
    _seed_agent(base_url, aid, pid)
    wid = _seed_workspace(base_url, wp_id, tpl_id, tmp_path)
    sid = _seed_session(base_url, wid, aid)
    cleanup_urls = [
        f"/v1/workspaces/{wid}/sessions/{sid}/cancel",
        f"/v1/workspaces/{wid}",
        f"/v1/workspace_templates/{tpl_id}",
        f"/v1/workspace_providers/{wp_id}",
        f"/v1/agents/{aid}",
        f"/v1/llm_providers/{pid}",
    ]
    return wid, sid, cleanup_urls


# ---------------------------------------------------------------------------
# Route-mock helpers (the same shape as test_ask_user_panel.py's).
# ---------------------------------------------------------------------------


def _route_pending_items(page, wid: str, items: list[dict]) -> list[str]:
    """Route the pending-yield snapshots the shell reads to the given
    items: the workspace-level route, the session-scoped route the
    console's inline cards ride, and the cross-workspace aggregate the
    rail's Inbox reads. Returns the list each intercepted URL is appended
    to, so a mock that quietly fails to match is told apart from a
    surface rendering nothing.

    The trailing ``*`` matters: without it the glob stops matching the
    moment anything appends a query string.
    """
    seen: list[str] = []
    # Every request the page makes, so a miss can say what WAS asked for
    # rather than only that the pattern matched nothing.
    asked: list[str] = []
    page.on("request", lambda req: asked.append(req.url))
    _ASKED[id(page)] = asked

    def _handler(route):
        seen.append(route.request.url)
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"items": items}),
        )

    page.route(f"**/v1/workspaces/{wid}/yields/pending*", _handler)
    page.route(f"**/v1/workspaces/{wid}/sessions/*/yields/pending*", _handler)

    def _aggregate_handler(route):
        seen.append(route.request.url)
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "items": [
                    dict(it, workspace_id=it.get("workspace_id", wid))
                    for it in items
                ],
                "total": len(items),
            }),
        )

    page.route("**/v1/yields/pending*", _aggregate_handler)
    return seen


_ASKED: dict = {}


def _assert_polled(page, polled: list[str], *, timeout_ms: int = 10_000) -> None:
    """Wait until the shell has actually asked for the pending yields.

    The rail fetches on mount, so this normally returns on the first
    tick; it waits rather than asserting outright so a slow first paint
    does not read as a mock that never matched.
    """
    waited = 0
    while not polled and waited < timeout_ms:
        page.wait_for_timeout(250)
        waited += 250
    if not polled:
        asked = _ASKED.get(id(page), [])
        near = [u for u in asked if "yields" in u or "workspaces" in u]
        raise AssertionError(
            "the shell never requested the workspace's pending yields, so "
            "the mock matched nothing: everything below would be comparing "
            "an empty list against an empty list.\n"
            f"workspace-ish requests the page DID make ({len(asked)} total): "
            + "\n  ".join([""] + near[:25])
        )


def _wait_item(sid: str, *, tool_call_id: str = "tc-wait-1") -> dict:
    """The canvas_wait park reached through the meta-tool wrap, in the
    shape the session route serves it: the kind is the tool name and the
    original_call is the wrap (whose name is what the bogus card used to
    be titled after)."""
    return {
        "kind": "canvas_wait",
        "session_id": sid,
        "tool_call_id": tool_call_id,
        "prompt": "",
        "parked_at": "2026-12-05T10:00:00Z",
        "resume_metadata": {
            "original_call": {
                "id": tool_call_id,
                "name": "system__call_tool",
                "arguments": {
                    "toolset_id": "canvas",
                    "tool_name": "canvas_wait",
                    "arguments": {"reason": "the canvas is busy"},
                },
            }
        },
    }


# ---------------------------------------------------------------------------
# The case: a wait is not an approval
# ---------------------------------------------------------------------------


def test_a_canvas_wait_park_shows_no_approve_card(
    page, base_url, console_url, unique_suffix, tmp_path,
) -> None:
    """With the session's /yields/pending snapshot carrying a canvas_wait
    item (reached through system__call_tool), the session view draws NO
    decision card for it: no nv-decision card, no Approve button, and
    the wait is not hidden either (the session doc itself still renders).
    A card for a wait would only offer a button whose respond call 404s.
    """
    wid, sid, cleanup_urls = _seed_ladder(base_url, unique_suffix, tmp_path)
    try:
        polled = _route_pending_items(page, wid, [_wait_item(sid)])
        open_session_in_studio(page, console_url, wid, sid)

        # The shell has to have ASKED before an absence assertion means
        # anything (the same discipline as test_ask_user_panel.py).
        _assert_polled(page, polled)

        # The session doc rendered (the wait is not hidden with it).
        expect(page.get_by_test_id(f"nv-session-doc:{sid}")).to_be_visible()
        # No approval card for the wait, and no Approve button at all.
        expect(page.get_by_test_id("nv-decision:tc-wait-1")).to_have_count(0)
        expect(page.get_by_test_id("nv-approve")).to_have_count(0)
    finally:
        _cleanup(base_url, cleanup_urls)
