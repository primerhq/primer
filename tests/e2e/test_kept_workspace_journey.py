"""A kept workspace carries its purpose, its retention marker and its last use, over HTTP.

It is found by the retention and q filters, its purpose is patched, a reader is refused the patch, and a turn stamps
``last_used_at``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for

pytestmark = pytest.mark.asyncio

_PASSWORD = "kept-ws-journey-password-123"


@asynccontextmanager
async def _user(client: httpx.AsyncClient, base_url: str, username: str) -> AsyncIterator[tuple[str, httpx.AsyncClient]]:
    """A second user made by the admin, deleted afterwards."""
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
        # A user's default workspace cannot be deleted while the user exists, so the admin removes it afterwards.
        with contextlib.suppress(Exception):
            await client.delete(f"/v1/workspaces/ws-{user_id}")


async def _template_id(client: httpx.AsyncClient) -> str:
    templates = (await client.get("/v1/workspace_templates", params={"limit": 200})).json().get("items", [])
    if not templates:
        pytest.skip("no workspace template on this server")
    return templates[0]["id"]


async def _workspace(client: httpx.AsyncClient, wid: str, template_id: str, purpose: str, retention: str) -> dict:
    """A workspace with its purpose and retention marker; the create answer carries all three fields."""
    made = await client.post("/v1/workspaces", json={
        "id": wid, "template_id": template_id, "purpose": purpose, "retention": retention,
    })
    assert made.status_code == 201, made.text
    row = made.json()
    assert row["purpose"] == purpose, row
    assert row["retention"] == retention, row
    assert row["last_used_at"] is None, row
    return row


async def _drop(client: httpx.AsyncClient, *urls: str) -> None:
    for url in urls:
        try:
            await client.delete(url)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass


async def test_a_kept_workspace_is_found_by_its_purpose_and_updated(client: httpx.AsyncClient, unique_suffix: str) -> None:
    """The retention and q filters find it, not a throwaway with the same word, and a patch changes only the purpose."""
    tpl = await _template_id(client)
    kept_id, throw_id = f"kept-ws-{unique_suffix}", f"throw-ws-{unique_suffix}"
    word = f"digest{unique_suffix}"
    kept_purpose = f"Builds the quarterly invoice {word} from the ledger exports."
    try:
        await _workspace(client, kept_id, tpl, kept_purpose, "kept")
        await _workspace(client, throw_id, tpl, f"A throwaway bench for the {word} parser.", "throwaway")

        found = await client.get("/v1/workspaces", params={"retention": "kept", "q": word})
        assert found.status_code == 200, found.text
        ids = [w["id"] for w in found.json()["items"]]
        assert kept_id in ids, f"the kept workspace is not in the kept+q list: {ids}"
        assert throw_id not in ids, f"the throwaway workspace leaked into the kept+q list: {ids}"
        # The q filter alone matches both, so retention is what excludes the throwaway.
        both = await client.get("/v1/workspaces", params={"q": word})
        assert both.status_code == 200, both.text
        assert {kept_id, throw_id} <= {w["id"] for w in both.json()["items"]}, both.text

        new_purpose = f"Builds the monthly invoice {word} and the year-end summary."
        patched = await client.patch(f"/v1/workspaces/{kept_id}", json={"purpose": new_purpose})
        assert patched.status_code == 200, patched.text
        row = (await client.get(f"/v1/workspaces/{kept_id}")).json()
        assert row["purpose"] == new_purpose, row
        assert row["retention"] == "kept", row
    finally:
        await _drop(client, f"/v1/workspaces/{kept_id}", f"/v1/workspaces/{throw_id}")


async def test_a_read_only_person_is_refused_the_update(client: httpx.AsyncClient, base_url: str, unique_suffix: str) -> None:
    """A person with only read is refused the PATCH, which needs full access, and the purpose stays."""
    tpl = await _template_id(client)
    kept_id = f"kept-ws-{unique_suffix}"
    purpose = f"Builds the quarterly invoice digest{unique_suffix}."
    try:
        await _workspace(client, kept_id, tpl, purpose, "kept")
        async with _user(client, base_url, f"kept-ro-{unique_suffix}") as (b_id, b):
            access = (await client.get(f"/v1/workspaces/{kept_id}/access")).json()
            owner_id = access["owners"][0]["id"]  # the view's owners are user refs, not bare ids
            shared = await client.put(f"/v1/workspaces/{kept_id}/access", json={
                "owners": [owner_id], "grants": {b_id: "read"}, "rev": access["rev"],
            })
            assert shared.status_code == 200, shared.text
            refused = await b.patch(f"/v1/workspaces/{kept_id}", json={"purpose": "hijacked"})
            assert refused.status_code == 403, refused.text
            assert refused.json()["extensions"]["code"] == "access_denied", refused.text
            assert (await client.get(f"/v1/workspaces/{kept_id}")).json()["purpose"] == purpose
    finally:
        await _drop(client, f"/v1/workspaces/{kept_id}")


async def test_one_turn_in_the_workspace_stamps_its_last_use(client: httpx.AsyncClient, mock_llm, unique_suffix: str) -> None:
    """last_used_at is null until a session starts a turn there."""
    registry, mock_url = mock_llm
    model = f"kept-ws-{unique_suffix}"
    provider_id = f"llm-kept-ws-{unique_suffix}"
    profile = profile_id_for(provider_id, model)
    registry.register(model, [Rule(emit_text="ok")])
    r = await client.post("/v1/llm_providers", json={
        "id": provider_id, "provider": "openchat", "config": {"url": mock_url, "flavor": "lmstudio"}, "limits": {"max_concurrency": 4},
    })
    assert r.status_code in (200, 201), r.text
    r = await client.post("/v1/model_profiles", json={
        "id": profile, "description": "e2e kept-workspace profile", "provider_id": provider_id, "model_name": model, "context_length": 32000,
    })
    assert r.status_code in (200, 201), r.text
    agent_id = f"kept-ws-agent-{unique_suffix}"
    r = await client.post("/v1/agents", json={
        "id": agent_id, "description": "Kept-workspace journey agent.", "model": {"profile_id": profile}, "tools": [],
        "prompt": "Answer each message in one line.",
    })
    assert r.status_code in (200, 201), r.text

    tpl = await _template_id(client)
    kept_id = f"kept-ws-{unique_suffix}"
    try:
        await _workspace(client, kept_id, tpl, f"Builds the quarterly invoice digest{unique_suffix}.", "kept")
        r = await client.post(f"/v1/workspaces/{kept_id}/sessions", json={"binding": {"kind": "agent", "agent_id": agent_id}})
        assert r.status_code in (200, 201), r.text
        sid = r.json()["id"]
        r = await client.post(f"/v1/workspaces/{kept_id}/sessions/{sid}/steer", json={"instruction": f"hello-{unique_suffix}"})
        assert r.status_code in (200, 201, 202), r.text

        deadline = asyncio.get_running_loop().time() + 120.0
        stamped = False
        while asyncio.get_running_loop().time() < deadline and not stamped:
            items = (await client.get(f"/v1/sessions/{sid}/messages", params={"limit": 500})).json()
            if "ok" in json.dumps([rec for rec in items.get("items", []) if rec.get("kind") != "user_input"]):
                row = (await client.get(f"/v1/workspaces/{kept_id}")).json()
                stamped = row.get("last_used_at") is not None
            await asyncio.sleep(0.5)
        assert stamped, f"last_used_at was never stamped on workspace {kept_id}"
    finally:
        await _drop(client, f"/v1/workspaces/{kept_id}", f"/v1/agents/{agent_id}", f"/v1/llm_providers/{provider_id}")