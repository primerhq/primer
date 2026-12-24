"""The console shows EVERY open approval of a session, not only the first.

A graph superstep can suspend on two approval gates at once (a fan-out with
two siblings, each awaiting its own decision). The session view reads the
session's own pending list and renders one card per entry, so BOTH cards are
on screen; answering one goes to that card's own gate (its ``gate_id``), the
other card stays open and answerable, and the decision is recorded against
the gate that was answered.

The park is injected through the deterministic ``/_test/park_session``
endpoint (mounted only when ``PRIMER_ENABLE_TEST_ENDPOINTS=1``; the ui-e2e
CI job enables it), mirroring the shape a real graph fan-out park leaves on
the row. The test skips cleanly when the server has no console build or the
endpoint is not mounted.
"""

from __future__ import annotations

import time

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.ui_e2e._session_seed import delete_paths, seed_session

_TIMEOUT_MS = 30_000

# Two fan-out siblings, each a distinct approval gate. Both repeat the same
# raw tool_call_id (a provider that reuses one id across a fan-out), so only
# the per-gate ids tell them apart.
_CALL_ID = "call-shared"
_GATE_A = "a" * 32
_GATE_B = "b" * 32
_KEY_A = f"tool_approval:SESS:worker[0]:{_CALL_ID}"
_KEY_B = f"tool_approval:SESS:worker[1]:{_CALL_ID}"


@pytest.fixture(scope="module")
def console_root_url(base_url: str) -> str:
    """The SPA root, or a clean skip when the server has no build to serve."""
    url = f"{base_url}/console/"
    try:
        with httpx.Client(timeout=10.0) as c:
            resp = c.get(url)
    except httpx.HTTPError as exc:
        pytest.skip(f"server at {base_url} not reachable: {exc}")
    if resp.status_code != 200:
        pytest.skip(
            f"{url} answered {resp.status_code}: the server has no "
            "console build (run pnpm build inside web/)"
        )
    return url.rstrip("/")


def _park_body(sid: str) -> dict:
    """A graph fan-out park with two pending approval gates, one per sibling.

    Mirrors the shape ``_two_gate_graph_parked_session`` builds in
    ``tests/api/test_tool_approval_graph_routing.py``: the top-level
    ``yielded`` projects only the first gate, the second lives in the
    checkpoint's ``pending_toolcalls``, and the row carries the full key set
    so the resume accumulates instead of clobbering.
    """
    def entry(node_id: str, gate_id: str, key: str, ws: str) -> dict:
        return {
            "node_id": node_id,
            "tool_call_id": _CALL_ID,
            "parked_event_key": key,
            "arguments": {"id": ws},
            "tool_name": "_approval",
            "resume_metadata": {
                "policy_id": "pol-fanout",
                "approval_type": "required",
                "gate_reason": "matched policy",
                "approvers": None,
                "gate_id": gate_id,
                "original_call": {
                    "id": _CALL_ID, "name": "delete_workspace",
                    "arguments": {"id": ws},
                },
            },
            "scoped_tool_call_id": None,
        }

    entries = [
        entry("worker[0]", _GATE_A, _KEY_A.format(SESS=sid), "ws-a"),
        entry("worker[1]", _GATE_B, _KEY_B.format(SESS=sid), "ws-b"),
    ]
    primary = entries[0]
    all_keys = [e["parked_event_key"] for e in entries]
    return {
        "parked_state": {
            "tool_call_id": _CALL_ID,
            "yielded": {
                "tool_name": "_approval",
                "event_key": primary["parked_event_key"],
                "resume_metadata": primary["resume_metadata"],
                "event_keys": all_keys,
            },
            "graph_checkpoint": {
                "pending_toolcalls": entries,
                "pending_agent_yields": [],
                "pending_dispatch": [],
            },
        },
        "parked_event_key": primary["parked_event_key"],
        "parked_event_keys": all_keys,
    }


def test_console_shows_every_open_approval(
    page: Page,
    base_url: str,
    console_root_url: str,
    tmp_path,
    unique_suffix: str,
    failed_requests: list[dict],
    console_messages: list[dict],
) -> None:
    console_messages.clear()
    failed_requests.clear()
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="open gates journey")
    wid, sid = seeded.wid, seeded.sid
    try:
        # Inject the two-gate graph park through the deterministic endpoint.
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.post(f"/v1/_test/park_session/{sid}", json=_park_body(sid))
        if r.status_code == 404:
            pytest.skip(
                "the deterministic park endpoint is not mounted "
                "(PRIMER_ENABLE_TEST_ENDPOINTS is not set on this server)"
            )
        assert r.status_code == 200, r.text

        # Open the session and wait for the transcript surface.
        page.goto(
            f"{console_root_url}/studio/w/{wid}/s/{sid}",
            wait_until="domcontentloaded",
        )
        page.get_by_test_id("session-header").wait_for(
            state="visible", timeout=_TIMEOUT_MS
        )

        # BOTH open approvals are on screen, each with its own Approve button.
        cards = page.get_by_test_id("gate-card")
        expect(cards).to_have_count(2, timeout=_TIMEOUT_MS)
        approve_buttons = page.get_by_test_id("approve-button")
        expect(approve_buttons).to_have_count(2, timeout=_TIMEOUT_MS)

        # Answer the FIRST card. The decision must be recorded against that
        # card's own gate (gate_id _GATE_A), not the sibling's. The record is
        # written at respond time, so it lands while the row is still parked.
        approve_buttons.nth(0).click()
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            found = None
            for _ in range(50):
                resp = c.get(
                    "/v1/tool_approval/records",
                    params={"session_id": sid, "length": 50},
                )
                assert resp.status_code == 200, resp.text
                for rec in resp.json()["items"]:
                    if rec.get("gate_event_key", "").endswith(f"@{_GATE_A}"):
                        found = rec
                        break
                if found is not None:
                    break
                time.sleep(0.2)
        assert found is not None, (
            "no approval record was written for the answered gate "
            f"({_GATE_A}); the decision went to the wrong gate or nowhere"
        )
        assert found["decision"] == "approved"
        assert found["tool_call_id"] == _CALL_ID

        # The second card stays open and answerable: its Approve button is
        # still there, and it was NOT resolved by the first answer.
        expect(page.get_by_test_id("approve-button")).to_have_count(
            1, timeout=_TIMEOUT_MS
        )
        expect(page.get_by_test_id("gate-card")).to_have_count(
            1, timeout=_TIMEOUT_MS
        )
        # The answered card collapsed to its calm resolved line.
        expect(page.get_by_test_id("gate-resolved")).to_have_count(1)

        # No console error and no unexpected failed request: the session view
        # read its ONE pending list and answered the gate it named.
        errors = [m for m in console_messages if m["level"] == "error"]
        assert not errors, f"console errors: {errors}"
        unexpected = [
            r for r in failed_requests
            if r.get("status") is not None and r["status"] >= 400
        ]
        assert not unexpected, f"unexpected failed requests: {unexpected}"
    finally:
        left = delete_paths(base_url, seeded.delete_paths)
        assert not left, f"seeded rows that could not be deleted: {left}"