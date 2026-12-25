"""Driving a session and a user over HTTP in end-to-end tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from tests._support.default_workspace import default_workspace_id


async def poll_session(
    client: httpx.AsyncClient, session_id: str, *, timeout_s: float, until
) -> dict:
    """Poll the session row until ``until(row)`` is true; the last row on timeout."""
    iters = max(1, int(timeout_s / 0.5))
    last: dict = {}
    for _ in range(iters):
        r = await client.get(f"/v1/sessions/{session_id}")
        if r.status_code == 200:
            last = r.json()
            if until(last):
                return last
        await asyncio.sleep(0.5)
    return last


async def start_session(
    client: httpx.AsyncClient, agent_id: str, instruction: str,
) -> tuple[str, str]:
    """Create a workspace session bound to the agent and steer it; return (wid, sid)."""
    wid = await default_workspace_id(client)
    sess = await client.post(
        f"/v1/workspaces/{wid}/sessions",
        json={"binding": {"kind": "agent", "agent_id": agent_id}},
    )
    assert sess.status_code in (200, 201), sess.text
    session_id = sess.json()["id"]
    steer = await client.post(
        f"/v1/workspaces/{wid}/sessions/{session_id}/steer",
        json={"instruction": instruction},
    )
    assert steer.status_code in (200, 201, 202), steer.text
    return wid, session_id


async def delete_urls(client: httpx.AsyncClient, urls: list[str]) -> None:
    for url in urls:
        try:
            await client.delete(url)
        except Exception:  # noqa: BLE001
            pass


async def follow_tap(client: httpx.AsyncClient, workspace_id: str, frames: list[dict]) -> None:
    async with client.stream("GET", f"/v1/workspaces/{workspace_id}/tap", timeout=None) as response:
        assert response.status_code == 200, response.status_code
        async for line in response.aiter_lines():
            if line.startswith("data: "):
                with contextlib.suppress(ValueError):
                    frames.append(json.loads(line[6:]))


def dispatched_session_id(fire_result: dict) -> str | None:
    for res in fire_result.get("results", []):
        if res.get("ok") and res.get("artefact_id"):
            return res["artefact_id"]
    return None


_PASSWORD = "access-journey-password-123"


@asynccontextmanager
async def logged_in_user(client: httpx.AsyncClient, base_url: str, username: str) -> AsyncIterator[tuple[str, httpx.AsyncClient]]:
    made = await client.post("/v1/admin/users", json={"username": username, "password": _PASSWORD, "role": "user"})
    assert made.status_code == 201, made.text
    user_id = made.json()["id"]
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(30.0, connect=10.0)) as c:
            login = await c.post("/v1/auth/login", json={"username": username, "password": _PASSWORD})
            assert login.status_code == 200, login.text
            yield user_id, c
    finally:
        await client.delete(f"/v1/admin/users/{user_id}")
