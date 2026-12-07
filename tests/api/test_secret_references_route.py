"""The per-secret "rows that reference it" read (spec 5.6).

``GET /v1/secrets/{id}/references`` answers the section-2 rows whose credential field names the
secret, scoped to the rows the caller may see. A secret the caller may not see answers a 404 exactly
like a missing one (spec 9) - never a 403 that would name it. The scan itself (whole-value, mixed and
dict-field references, per-person scoping) is unit-tested in tests/secret/test_usage.py.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from pydantic import SecretStr

from primer.auth.passwords import hash_password
from primer.model.access import Access
from primer.model.secret import Secret
from primer.model.user import User


async def _login_as(client, username: str, password: str) -> None:
    """Switch the client's session to ``username`` (logging the current one out first)."""
    await client.post("/v1/auth/logout")
    client.cookies.clear()
    r = await client.post("/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_a_visible_secret_lists_the_rows_that_reference_it(client, app):
    secret = await client.post("/v1/secrets", json={"name": "ref_key", "description": "d", "value": "the-value"})
    assert secret.status_code == 201, secret.text
    secret_id = secret.json()["id"]

    slug = f"ref-{uuid.uuid4().hex[:8]}"
    trigger = await client.post(
        "/v1/triggers",
        json={"slug": slug, "name": slug, "config": {"kind": "webhook", "hmac_secret": "${secret:ref_key}"}, "enabled": True},
    )
    assert trigger.status_code == 201, trigger.text
    trigger_id = trigger.json()["id"]

    r = await client.get(f"/v1/secrets/{secret_id}/references")
    assert r.status_code == 200, r.text
    listed = r.json()
    assert {"kind": "triggers", "id": trigger_id, "field": "config.hmac_secret"} in listed

    # A row that does not reference the secret is not listed.
    other = await client.post(
        "/v1/triggers",
        json={"slug": f"nor-{uuid.uuid4().hex[:8]}", "name": "nor", "config": {"kind": "webhook", "hmac_secret": "literal"}, "enabled": True},
    )
    other_id = other.json()["id"]
    assert all(item["id"] != other_id for item in listed)


@pytest.mark.asyncio
async def test_an_unknown_secret_answers_a_404(client):
    r = await client.get("/v1/secrets/secret-does-not-exist/references")
    assert r.status_code == 404
    body = r.json()
    assert body["status"] == 404 and body["title"]


@pytest.mark.asyncio
async def test_a_secret_the_caller_cannot_see_answers_a_404(client, app):
    # A secret owned by someone else: a non-admin caller may not see it, so the read must
    # answer a 404 like a missing secret, not a 403 that names it. The test client is the
    # first (admin) user, so switch the session to a seeded ordinary user.
    hidden = Secret(
        id="secret-hidden-1",
        name="hidden_key",
        description="owned by someone else",
        value=SecretStr("never-shown"),
        access=Access(owners=["someone-else"]),
    )
    sp = app.state.storage_provider
    await sp.get_storage(Secret).create(hidden)
    await sp.get_storage(User).create(
        User(id="user-bob", username="bob", role="user",
             password_hash=await hash_password("supersecret"),
             created_at=datetime.now(timezone.utc))
    )
    await _login_as(client, "bob", "supersecret")

    r = await client.get("/v1/secrets/secret-hidden-1/references")
    assert r.status_code == 404, r.text
