"""The console shows EVERY open approval of a session, not only the first.

A graph superstep can suspend on two approval gates at once (a fan-out with
two siblings, each awaiting its own decision). The session view reads the
session's own pending list and renders one card per entry, so BOTH cards are
on screen; answering one goes to that card's own gate (its ``gate_id``), the
other card stays open and answerable, and the decision is recorded against
the gate that was answered.

Why the park is injected instead of driven: the scripted model of
``tests/ui_e2e`` can emit a tool batch on an AGENT session, but a graph
park with two approvals open needs a graph fan-out with agent nodes whose
tools are each gated by their own approval policy, which the scripted model
cannot drive deterministically. The park is injected through the
deterministic ``/_test/park_session`` endpoint instead (mounted only when
``PRIMER_ENABLE_TEST_ENDPOINTS=1``; the ui-e2e CI job enables it), mirroring
the shape a real graph fan-out park leaves on the row. The test skips
cleanly when the server has no console build or the endpoint is not mounted.

The injected park has no real graph behind it, so after the first answer the
row turns ``resumable`` and a worker COULD claim it and run the resume over
a checkpoint that never ran. The session is therefore PAUSED right after the
park injection: a claimed PAUSED row takes the worker's park-preserving
pause exit and the park survives, so no worker can run (or end) the session
before the journey's last check.

The second journey is driven whole: three calls of one message wait as jobs for their own approvals.
"""

from __future__ import annotations

import re
import time
import uuid

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._support.mock_llm import Rule, ToolEmit
from tests._support.model_profiles import profile_id_for
from tests.e2e.tool_jobs.harness import SLOW_SERVER
from tests.ui_e2e._scripted_session import seed_scripted_agent, start_session
from tests.ui_e2e._session_seed import delete_paths, seed_session

_TIMEOUT_MS = 30_000

# Two fan-out siblings, each a distinct approval gate. Both repeat the same
# raw tool_call_id (a provider that reuses one id across a fan-out), so only
# the per-gate ids tell them apart.
_CALL_ID = "call-shared"
_GATE_A = uuid.uuid4().hex
_GATE_B = uuid.uuid4().hex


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
        entry("worker[0]", _GATE_A, f"tool_approval:{sid}:worker[0]:{_CALL_ID}", "ws-a"),
        entry("worker[1]", _GATE_B, f"tool_approval:{sid}:worker[1]:{_CALL_ID}", "ws-b"),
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


def _poll_approval_record(base_url: str, sid: str, gate_id: str) -> dict | None:
    """The record written for ``gate_id``, or None within the poll budget."""
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        for _ in range(50):
            resp = c.get(
                "/v1/tool_approval/records",
                params={"session_id": sid, "length": 50},
            )
            assert resp.status_code == 200, resp.text
            for rec in resp.json()["items"]:
                if rec.get("gate_event_key", "").endswith(f"@{gate_id}"):
                    return rec
            time.sleep(0.2)
    return None


def test_console_shows_every_open_approval(
    page: Page,
    base_url: str,
    console_root_url: str,
    tmp_path,
    unique_suffix: str,
    failed_requests: list[dict],
    console_messages: list[dict],
    assert_no_console_errors_fn,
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
            # Pause right after the injection: the park has no real graph
            # behind it, and a claimed resumable row would run the resume
            # over a checkpoint that never ran. A PAUSED row is claimed only
            # into the worker's park-preserving pause exit, so the park (and
            # the second card) survives until the journey's last check.
            p = c.post(f"/v1/workspaces/{wid}/sessions/{sid}/pause")
            assert p.status_code == 204, p.text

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
        # card's own gate (its gate id), not the sibling's.
        approve_buttons.nth(0).click()
        found = _poll_approval_record(base_url, sid, _GATE_A)
        assert found is not None, (
            "no approval record was written for the answered gate "
            f"({_GATE_A}); the decision went to the wrong gate or nowhere"
        )
        assert found["decision"] == "approved"
        assert found["tool_call_id"] == _CALL_ID

        # The console re-reads the list: the answered gate is gone from the
        # park, so exactly ONE card is left and it is the SECOND gate's (its
        # arguments carry ws-b).
        expect(page.get_by_test_id("gate-card")).to_have_count(
            1, timeout=_TIMEOUT_MS
        )
        remaining = page.get_by_test_id("gate-card").first
        expect(remaining).to_contain_text("ws-b", timeout=_TIMEOUT_MS)
        expect(
            remaining.get_by_test_id("approve-button"),
        ).to_be_visible(timeout=_TIMEOUT_MS)

        # The second card is still answerable: answer it, and its record is
        # written against ITS gate.
        remaining.get_by_test_id("approve-button").click()
        found_b = _poll_approval_record(base_url, sid, _GATE_B)
        assert found_b is not None, (
            "no approval record was written for the second gate "
            f"({_GATE_B}); the second card was not answerable"
        )
        assert found_b["decision"] == "approved"

        # No console error and no unexpected failed request: the session view
        # read its ONE pending list and answered the gates it named. A 404
        # resource console line is the shell's pre-existing background noise,
        # allowed as the studio journeys allow it.
        assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
        unexpected = [
            r for r in failed_requests
            if r.get("status") is not None and r["status"] >= 400
        ]
        assert not unexpected, f"unexpected failed requests: {unexpected}"
    finally:
        left = delete_paths(base_url, seeded.delete_paths)
        assert not left, f"seeded rows that could not be deleted: {left}"


def test_console_answers_three_approvals_of_one_round(
    page: Page,
    base_url: str,
    console_root_url: str,
    mock_llm_lan,
    tmp_path,
    unique_suffix: str,
    console_messages: list[dict],
    assert_no_console_errors_fn,
) -> None:
    """Each card answers its own call, and each call's card then shows its own result."""
    console_messages.clear()
    registry, mock_url = mock_llm_lan
    # A toolset of its own per call: calls to one toolset run one after another, so only one of them would be open.
    toolsets = {label: f"jc-{label}-{unique_suffix}" for label in ("alpha", "beta", "gamma")}
    tools = [f"{toolset}__slow_write" for toolset in toolsets.values()]
    done = f"all-answered-{unique_suffix}"
    created: list[str] = []
    try:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            for toolset in toolsets.values():
                r = c.post("/v1/toolsets", json={"id": toolset, "provider": "mcp", "config": {
                    "transport": "stdio", "config": {"command": ["python", str(SLOW_SERVER)]},
                }})
                assert r.status_code == 201, r.text
                created.append(f"/v1/toolsets/{toolset}")
                r = c.post("/v1/tool_approval_policies", json={
                    "id": f"pol-{toolset}", "toolset_id": toolset, "tool_name": "slow_write", "enabled": True,
                    "approval": {"type": "required"},
                })
                assert r.status_code == 201, r.text
                created.append(f"/v1/tool_approval_policies/pol-{toolset}")
            assert c.post("/v1/tool_approval_policies/invalidate").status_code == 202

        ids = seed_scripted_agent(base_url, mock_url, unique_suffix, tmp_path, prefix="jc", tools=tools)
        created += [
            f"/v1/llm_providers/{ids['llm']}",
            f"/v1/model_profiles/{profile_id_for(ids['llm'], ids['model_name'])}",
            f"/v1/workspace_providers/{ids['wp']}",
            f"/v1/workspace_templates/{ids['tpl']}",
            f"/v1/workspaces/{ids['workspace']}",
            f"/v1/agents/{ids['agent']}",
        ]
        marker = str(tmp_path / "starts.txt")
        registry.register(ids["model_name"], [
            Rule(when_tool_result=True, emit_text=done),
            Rule(emit_tools=[
                ToolEmit(f"{toolset}__slow_write", {"marker": marker, "seconds": 0, "label": label}, f"call_{label}")
                for label, toolset in toolsets.items()
            ]),
        ])
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            sid = start_session(c, ids, "Run the three writes.", auto_start=True)
        created.append(f"/v1/workspaces/{ids['workspace']}/sessions/{sid}?force=true")

        page.goto(f"{console_root_url}/studio/w/{ids['workspace']}/s/{sid}", wait_until="domcontentloaded")
        page.get_by_test_id("session-header").wait_for(state="visible", timeout=_TIMEOUT_MS)
        cards = page.get_by_test_id("gate-card")
        expect(cards).to_have_count(3, timeout=_TIMEOUT_MS)

        # Answered in the reverse order of the calls, the middle one refused.
        for left, (label, button) in enumerate((("gamma", "Approve"), ("beta", "Reject"), ("alpha", "Approve"))):
            card = cards.filter(has_text=f"{toolsets[label]}__slow_write")
            expect(card).to_have_count(1, timeout=_TIMEOUT_MS)
            card.get_by_role("button", name=button, exact=True).click()
            expect(card).to_have_count(0, timeout=_TIMEOUT_MS)
            expect(page.get_by_test_id("approve-button")).to_have_count(2 - left, timeout=_TIMEOUT_MS)

        expect(page.get_by_text(done).first).to_be_visible(timeout=60_000)
        for label, toolset in toolsets.items():
            row = page.locator("button[aria-expanded]").filter(has_text=f"{toolset}__slow_write")
            row.click()
            result = row.locator("xpath=..")
            if label == "beta":
                expect(result).to_contain_text(re.compile("reject", re.IGNORECASE), timeout=_TIMEOUT_MS)
                expect(result).not_to_contain_text("write finished")
            else:
                expect(result).to_contain_text(f"write finished {label}", timeout=_TIMEOUT_MS)
            row.click()

        assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
    finally:
        left_over = delete_paths(base_url, created)
        assert not left_over, f"seeded rows that could not be deleted: {left_over}"
