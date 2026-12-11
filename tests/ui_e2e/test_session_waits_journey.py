"""Journey: the console's session waits panel (non-blocking waits, Task 5).

A session's waiting waits draw the panel under the transcript: what each waits
for and its deadline, with a Stop waiting button per wait. The seeded wait
(Task 2's engine detach is not on this branch, so no converted tool call - the
row goes into the waits table the way a wait would, and it is exactly what the
new routes and the panel operate on) shows on the panel's 5 second poll; the
click cancels the wait over the new route and the row goes on the next poll.
The cancelled record keeps its reason as its end note.

The lead runs this file (the ui e2e lane is CPU-exclusive).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._support.default_workspace import default_workspace_id_sync
from tests.ui_e2e._studio_helpers import open_session_in_studio


def _main_session(base_url: str) -> tuple[str, str]:
    """The test user's main operator session on the default workspace (its id and the workspace's)."""
    wid = default_workspace_id_sync(base_url)
    with httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.post(f"/v1/workspaces/{wid}/main_session")
        assert r.status_code in (200, 201), f"could not make the main session: {r.status_code} {r.text}"
        return r.json()["id"], wid


def _ensure_waits_table(base_url: str, sid: str) -> None:
    """The lazy storage table: the route's own read creates it on first use, before the seed can write it."""
    with httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.get(f"/v1/sessions/{sid}/waits")
        assert r.status_code == 200, f"the waits read must open the table: {r.status_code} {r.text}"


def _pg() -> Any:
    """The e2e Postgres the ui_e2e server was brought up against: the SAME variable the bringup
    script and every tests/e2e DB helper read (PRIMER_DB_PORT, default 5432; the database name
    PRIMER_UI_E2E_DB, default primer_e2e)."""
    import asyncpg

    db = os.environ.get("PRIMER_UI_E2E_DB", "primer_e2e")
    port = int(os.environ.get("PRIMER_DB_PORT", "5432"))
    return asyncpg.connect(
        host="localhost", port=port, user="primer", password="primer", database=db,
    )


def _seed_wait(sid: str, wid: str) -> str:
    """One waiting wait of the session, into the waits table (the shape ``create_wait`` stores)."""
    wait_id = "wait-" + uuid.uuid4().hex[:12]
    now = datetime.now(UTC)
    data = {
        "session_id": sid,
        "workspace_id": wid,
        "tool_name": "sleep",
        "tool_call_id": "tc-" + wait_id,
        "event_keys": [f"timer:{sid}:tc-{wait_id}"],
        "resume_metadata": {"duration_s": 3600},
        "on": "waiting for a timer (sleep)",
        "deadline": (now + timedelta(hours=1)).isoformat(),
        "created_at": now.isoformat(),
        "state": "waiting",
        "fired_at": None,
        "delivered": False,
        "end_note": None,
    }

    async def run() -> None:
        conn = await _pg()
        try:
            await conn.execute(
                "INSERT INTO sessionwait (id, data) VALUES ($1, $2::jsonb)",
                wait_id, json.dumps(data),
            )
        finally:
            await conn.close()

    box: dict = {}

    def _runner() -> None:
        try:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(run())
            finally:
                loop.close()
        except BaseException as exc:  # noqa: BLE001
            box["err"] = exc

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join(timeout=15.0)
    if "err" in box:
        raise box["err"]
    return wait_id


def _wait_state(base_url: str, sid: str, wait_id: str) -> dict | None:
    """The wait's record over the new read, or None once it is gone from the list."""
    with httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.get(f"/v1/sessions/{sid}/waits", params={"state": "waiting"})
        assert r.status_code == 200, r.text
        return next((w for w in r.json().get("items", []) if w["id"] == wait_id), None)


def _drop_wait(wait_id: str) -> None:
    """Best-effort unwind of the seeded record (a cancelled one keeps its row until the drop)."""

    async def run() -> None:
        conn = await _pg()
        try:
            await conn.execute("DELETE FROM sessionwait WHERE id = $1", wait_id)
        finally:
            await conn.close()

    box: dict = {}

    def _runner() -> None:
        try:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(run())
            finally:
                loop.close()
        except BaseException as exc:  # noqa: BLE001
            box["err"] = exc

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join(timeout=15.0)
    if "err" in box:
        raise box["err"]


@pytest.mark.timeout(180)
def test_a_seeded_wait_shows_and_stop_waiting_removes_it(page: Page, base_url: str, console_url: str) -> None:
    """The panel names the wait and its deadline; the click cancels it and the row goes."""
    sid, wid = _main_session(base_url)
    _ensure_waits_table(base_url, sid)
    wait_id = _seed_wait(sid, wid)
    cancelled_bodies: list[dict] = []

    def _watch(req) -> None:
        if req.method == "POST" and "/waits/" in req.url and req.post_data:
            cancelled_bodies.append(json.loads(req.post_data))

    page.on("request", _watch)
    try:
        open_session_in_studio(page, console_url, wid, sid)

        # The panel's 5 second poll: the row lands with what the wait waits for.
        row = page.get_by_test_id(f"nv-session-waits-row:{wait_id}")
        expect(row).to_be_visible(timeout=20_000)
        expect(page.get_by_test_id(f"nv-session-waits-on:{wait_id}")).to_have_text("waiting for a timer (sleep)")
        expect(page.get_by_test_id(f"nv-session-waits-deadline:{wait_id}")).to_have_text(re.compile(r"\d\d:\d\d:\d\d"))
        expect(page.get_by_test_id(f"nv-session-waits-stop:{wait_id}")).to_be_visible()

        page.get_by_test_id(f"nv-session-waits-stop:{wait_id}").click()
        page.wait_for_timeout(1000)  # the request listener is synchronous; a beat for the listener
        assert cancelled_bodies, "the click must post the cancel route"
        assert all(b.get("reason") is None for b in cancelled_bodies), (
            f"the panel's cancel posts the route's optional-reason body (no reason); saw {cancelled_bodies}"
        )

        # The row is gone on the panel's next poll, and the record is the cancelled one.
        expect(row).to_have_count(0, timeout=20_000)
        state = _wait_state(base_url, sid, wait_id)
        assert state is None, f"the cancelled wait must leave the waiting list; saw {state!r}"
        with httpx.Client(base_url=base_url, timeout=60.0) as c:
            r = c.get(f"/v1/sessions/{sid}/waits", params={"state": "cancelled"})
            assert r.status_code == 200, r.text
            cancelled = next((w for w in r.json().get("items", []) if w["id"] == wait_id), None)
            assert cancelled is not None and cancelled["state"] == "cancelled"
    finally:
        page.remove_listener("request", _watch)
        try:
            _drop_wait(wait_id)
        except Exception:  # noqa: BLE001 - the row is a cancelled record; the drop is best-effort
            pass
