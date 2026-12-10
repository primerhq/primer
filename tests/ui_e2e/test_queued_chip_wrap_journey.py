"""Live finding 2026-12-11 (item 3): a queued steer holding one long unbroken
token must not push the queued chip past the chat's right edge or give the
transcript a horizontal scrollbar.

A scripted agent whose round 1 runs a deliberately slow ``workspace__exec``;
the test sends a steer whose text is a single long unbroken token while the
tool runs, so the steer sits in the pending queue (its chip is the only way
to watch it) for the whole sleep. The chip must wrap the token (multi-line),
stay inside the transcript's box, and leave the transcript without a
horizontal scrollbar. The store-level half of the same finding (the delivered
steer leaving the queued list, the stale running status) is pinned in
tests/ui/test_session_store.py and tests/ui/test_console_session_doc.py.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import httpx
from playwright.sync_api import expect

from tests._support.mock_llm import AfterTool, Rule
from tests._support.model_profiles import agent_model, seed_llm_provider_with
from tests.ui_e2e._studio_helpers import open_session_in_studio


def _seed(base_url: str, mock_base_url: str, suffix: str, tmp_path: Path) -> dict:
    ids = {
        "llm": f"qsc-llm-{suffix}", "wp": f"qsc-wp-{suffix}",
        "tpl": f"qsc-tpl-{suffix}", "agent": f"qsc-ag-{suffix}",
    }
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = seed_llm_provider_with(c, {
            "id": ids["llm"], "provider": "openchat",
            "models": [{"name": "scripted:queued-chip", "context_length": 8192}],
            "config": {"url": mock_base_url, "flavor": "other"},
            "limits": {"max_concurrency": 1},
        })
        assert r.status_code == 201, f"seed llm failed: {r.status_code} {r.text}"

        r = c.post("/v1/workspace_providers", json={
            "id": ids["wp"], "provider": "local",
            "config": {"kind": "local", "root_path": str(tmp_path)},
        })
        assert r.status_code == 201, f"seed wp failed: {r.status_code} {r.text}"

        r = c.post("/v1/workspace_templates", json={
            "id": ids["tpl"], "description": "queued chip wrap journey",
            "provider_id": ids["wp"], "backend": {"kind": "local"},
        })
        assert r.status_code == 201, f"seed tpl failed: {r.status_code} {r.text}"

        r = c.post("/v1/workspaces", json={"template_id": ids["tpl"]})
        assert r.status_code == 201, f"seed workspace failed: {r.status_code} {r.text}"
        ids["workspace"] = r.json()["id"]

        r = c.post("/v1/agents", json={
            "id": ids["agent"], "description": "queued chip wrap journey agent",
            "model": agent_model(ids["llm"], "scripted:queued-chip"),
            "tools": [],
        })
        assert r.status_code == 201, f"seed agent failed: {r.status_code} {r.text}"
    return ids


def _wait_turn_running(client: httpx.Client, sid: str, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 200, r.text
        row = r.json()
        # turn_no counts COMPLETED turns; while the first one runs the row's
        # own turn_status is the signal (arming -> claimable -> running).
        if row.get("turn_status") in ("arming", "claimable", "running"):
            return
        time.sleep(0.2)
    raise AssertionError("the session's first turn never started")


def test_a_queued_chip_with_a_long_token_wraps_and_never_widens_the_chat(
    page, base_url: str, console_url: str, mock_llm_lan, tmp_path: Path,
):
    registry, mock_base_url = mock_llm_lan
    registry.register("scripted:queued-chip", [
        Rule(
            when_last_user_contains="run the slow command",
            emit_tool="workspace__exec",
            emit_args={
                "command": "sleep 15 && echo done",
                "description": "a deliberately slow command",
            },
            emit_tool_call_id="qsc-slow-call",
        ),
        AfterTool("qsc-slow-call", emit_text="done"),
    ])
    suffix = uuid.uuid4().hex[:8]
    ids = _seed(base_url, mock_base_url, suffix, tmp_path)
    wid = ids["workspace"]
    # One unbroken token longer than any chat column: pre-fix this pushed the
    # chip past the transcript's right edge and opened a horizontal scrollbar.
    steer_text = "QUEUEDCHIPWRAP" + "x" * 400

    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        r = client.post(f"/v1/workspaces/{wid}/sessions", json={
            "binding": {"kind": "agent", "agent_id": ids["agent"]},
            "initial_instructions": "run the slow command",
            "auto_start": True,
        })
        assert r.status_code == 201, f"create session failed: {r.status_code} {r.text}"
        sid = r.json()["id"]
        _wait_turn_running(client, sid)

        # The console is open BEFORE the steer: the chip rides the session
        # row poll while the slow tool holds the turn.
        open_session_in_studio(page, console_url, wid, sid)
        doc = page.get_by_test_id(f"nv-session-doc:{sid}")

        r = client.post(
            f"/v1/workspaces/{wid}/sessions/{sid}/steer",
            json={"instruction": steer_text},
        )
        assert r.status_code in (200, 201, 202), f"steer failed: {r.status_code} {r.text}"

        chip = doc.locator('[data-testid^="nv-queued:"]').first
        expect(chip).to_be_visible(timeout=15_000)

        transcript = doc.locator(".nv-transcript").first
        chip_box = chip.bounding_box()
        chat_box = transcript.bounding_box()
        assert chip_box is not None and chat_box is not None

        # The chip never widens or escapes the chat: it stays fully inside the
        # transcript's box (pre-fix a long token made the chip wider than the
        # column and, right-aligned in its wrap, it ran off BOTH edges), and
        # the transcript has no horizontal overflow to scroll.
        assert chip_box["x"] >= chat_box["x"] - 1, (
            f"the chip ({chip_box}) runs off the transcript's left edge ({chat_box})"
        )
        assert chip_box["x"] + chip_box["width"] <= chat_box["x"] + chat_box["width"] + 1, (
            f"the chip ({chip_box}) reaches past the transcript's right edge ({chat_box})"
        )
        overflow = transcript.evaluate("el => el.scrollWidth - el.clientWidth")
        assert overflow <= 1, f"the transcript got a horizontal scrollbar ({overflow}px of overflow)"
        # The token wrapped: the chip holds several lines, not one.
        assert chip_box["height"] > 40, f"the chip did not wrap ({chip_box})"