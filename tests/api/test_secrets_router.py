"""The /v1/secrets write surface: the value is accepted in plaintext and never served back (task 1.3, spec 2.1).

A minimal app in the house style of test_access_routes: a test middleware that turns an
``X-Test-User: <id>:<role>`` header into the actor, a real SQLite provider, and the secrets
CRUD + access routers. The value is sealed by the pre-write hooks (ciphertext at rest);
every read serves the mask and the fingerprint; a duplicate name is a 409 conflict; a
replace that carries the served mask keeps the stored value; a new plaintext is re-sealed;
admins list every row, a non-admin only what it owns, is granted or is public.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request

from primer.api.deps import get_storage_provider
from primer.api.errors import register_error_handlers
from primer.api.routers.secrets import make_secret_access_router, make_secret_router
from primer.common.secret_box import SecretBox, is_sealed
from primer.model.principal import Principal
from primer.model.provider import SqliteConfig
from primer.model.secret import MASK, Secret, fingerprint_of
from primer.model.user import User
from primer.storage.sqlite import SqliteStorageProvider

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
PLAINTEXT = "s3cr3t-value-42"
FINGERPRINT = fingerprint_of(PLAINTEXT)


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "secrets.sqlite"))
    await provider.initialize()
    try:
        users = provider.get_storage(User)
        for uid, name, role in [("a1", "admin", "admin"), ("u1", "alice", "user"), ("u2", "bob", "user")]:
            await users.create(
                User(id=uid, username=name, password_hash=None, created_at=datetime.now(UTC), role=role, disabled=False)
            )
        app = FastAPI()
        register_error_handlers(app)
        app.state.storage_provider = provider
        app.state.provider_registry = object()  # get_storage_provider asserts the app was wired; nothing here reads it
        app.state.secret_box = BOX

        @app.middleware("http")
        async def _actor(request: Request, call_next):
            raw = request.headers.get("X-Test-User")
            if raw:
                uid, role = raw.split(":")
                request.state.actor = Principal(type="user", id=uid, display=uid, role=role, source="local", user_id=uid)
            else:
                request.state.actor = None
            return await call_next(request)

        def _secrets(request: Request):
            return get_storage_provider(request).get_storage(Secret)

        # The access sub-resource is mounted before the CRUD router (route-order rule in _crud.py).
        app.include_router(make_secret_access_router(), prefix="/v1")
        app.include_router(make_secret_router(), prefix="/v1")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            c.provider = provider  # for the at-rest assertions
            yield c
    finally:
        await provider.aclose()


def _as(uid: str, role: str = "user") -> dict[str, str]:
    return {"X-Test-User": f"{uid}:{role}"}


def _create(client, name: str, value: str = PLAINTEXT, description: str = "Deploy key", **headers) -> httpx.Response:
    return client.post(
        "/v1/secrets",
        json={"id": f"secret-{name}", "name": name, "description": description, "value": value},
        headers=headers,
    )


class TestCreate:
    @pytest.mark.asyncio
    async def test_a_create_seals_the_value_and_serves_the_mask(self, client) -> None:
        r = await _create(client, "deploy_key", **_as("a1", "admin"))
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["value"] == MASK, "the 201 body serves the mask, never the value"
        assert body["fingerprint"] == FINGERPRINT
        assert PLAINTEXT not in r.text
        # The read serves the same, and the row at rest is sealed.
        r = await client.get(f"/v1/secrets/{body['id']}", headers=_as("a1", "admin"))
        assert r.status_code == 200, r.text
        got = r.json()
        assert got["value"] == MASK
        assert got["fingerprint"] == FINGERPRINT
        assert PLAINTEXT not in r.text
        stored = await client.provider.get_storage(Secret).get(body["id"])
        assert is_sealed(stored.value.get_secret_value())
        assert PLAINTEXT not in stored.value.get_secret_value()

    @pytest.mark.asyncio
    async def test_a_duplicate_name_is_a_conflict(self, client) -> None:
        await _create(client, "deploy_key", **_as("a1", "admin"))
        r = await _create(client, "deploy_key", value="another-value-9", **_as("u1"))
        assert r.status_code == 409, r.text
        assert "deploy_key" in r.text

    @pytest.mark.asyncio
    async def test_a_create_carrying_the_served_mask_is_refused(self, client) -> None:
        r = await _create(client, "deploy_key", value=MASK, **_as("a1", "admin"))
        assert r.status_code == 422, r.text
        assert "mask" in r.text

    @pytest.mark.asyncio
    async def test_a_create_carrying_a_sealed_value_is_refused(self, client) -> None:
        r = await _create(client, "deploy_key", value=BOX.encrypt(PLAINTEXT), **_as("a1", "admin"))
        assert r.status_code == 422, r.text

    @pytest.mark.asyncio
    async def test_a_bad_name_shape_is_a_validation_error(self, client) -> None:
        r = await _create(client, "bad name", **_as("a1", "admin"))
        assert r.status_code == 422, r.text


class TestUpdate:
    @pytest.mark.asyncio
    async def test_a_replace_carrying_the_mask_keeps_the_stored_value(self, client) -> None:
        created = (await _create(client, "deploy_key", **_as("a1", "admin"))).json()
        row = (await client.get(f"/v1/secrets/{created['id']}", headers=_as("a1", "admin"))).json()
        body = {**row, "value": MASK, "description": "Edited"}
        r = await client.put(f"/v1/secrets/{created['id']}", json=body, headers=_as("a1", "admin"))
        assert r.status_code == 200, r.text
        updated = r.json()
        assert updated["value"] == MASK
        assert updated["fingerprint"] == FINGERPRINT, "the fingerprint is untouched when the value is not re-entered"
        assert updated["description"] == "Edited"

    @pytest.mark.asyncio
    async def test_a_new_plaintext_is_resealed_and_re_fingerprinted(self, client) -> None:
        created = (await _create(client, "deploy_key", **_as("a1", "admin"))).json()
        row = (await client.get(f"/v1/secrets/{created['id']}", headers=_as("a1", "admin"))).json()
        new_value = "rotated-value-77"
        r = await client.put(f"/v1/secrets/{created['id']}", json={**row, "value": new_value}, headers=_as("a1", "admin"))
        assert r.status_code == 200, r.text
        updated = r.json()
        assert updated["value"] == MASK
        assert updated["fingerprint"] == fingerprint_of(new_value)
        assert new_value not in r.text

    @pytest.mark.asyncio
    async def test_an_update_onto_another_rows_name_is_refused(self, client) -> None:
        await _create(client, "alpha_key", **_as("a1", "admin"))
        beta = (await _create(client, "beta_key", **_as("a1", "admin"))).json()
        row = (await client.get(f"/v1/secrets/{beta['id']}", headers=_as("a1", "admin"))).json()
        r = await client.put(f"/v1/secrets/{beta['id']}", json={**row, "name": "alpha_key"}, headers=_as("a1", "admin"))
        assert r.status_code == 409, r.text
        # The row is untouched.
        assert (await client.get(f"/v1/secrets/{beta['id']}", headers=_as("a1", "admin"))).json()["name"] == "beta_key"

    @pytest.mark.asyncio
    async def test_a_grantee_with_full_can_update_the_value(self, client) -> None:
        created = (await _create(client, "shared_key", **_as("a1", "admin"))).json()
        r = await client.put(
            f"/v1/secrets/{created['id']}/access", json={"owners": ["a1"], "grants": {"u2": "full"}}, headers=_as("a1", "admin"),
        )
        assert r.status_code == 200, r.text
        row = (await client.get(f"/v1/secrets/{created['id']}", headers=_as("u2"))).json()
        new_value = "grantee-rotation-5"
        r = await client.put(f"/v1/secrets/{created['id']}", json={**row, "value": new_value}, headers=_as("u2"))
        assert r.status_code == 200, r.text
        assert r.json()["fingerprint"] == fingerprint_of(new_value)


class TestVisibility:
    @pytest.mark.asyncio
    async def test_an_admin_lists_every_rows_metadata(self, client) -> None:
        await _create(client, "owned_key", **_as("u1"))
        r = await client.get("/v1/secrets", headers=_as("a1", "admin"))
        assert r.status_code == 200, r.text
        items = r.json()["items"]
        assert any(item["name"] == "owned_key" for item in items)
        for item in items:
            assert item["value"] == MASK
            assert PLAINTEXT not in str(item)

    @pytest.mark.asyncio
    async def test_a_non_admin_lists_only_what_it_owns_or_is_granted_or_is_public(self, client) -> None:
        await _create(client, "admin_key", **_as("a1", "admin"))
        public = (await _create(client, "public_key", **_as("a1", "admin"))).json()
        r = await client.put(f"/v1/secrets/{public['id']}/access", json={"owners": ["a1"], "public": True}, headers=_as("a1", "admin"))
        assert r.status_code == 200, r.text
        await _create(client, "mine_key", **_as("u1"))
        r = await client.get("/v1/secrets", headers=_as("u2"))
        assert r.status_code == 200, r.text
        names = [item["name"] for item in r.json()["items"]]
        assert "public_key" in names, "public rows are listed to every full user"
        assert "mine_key" not in names
        assert "admin_key" not in names, "a row the caller holds no level on is not listed"

    @pytest.mark.asyncio
    async def test_a_grantee_lists_the_granted_row(self, client) -> None:
        shared = (await _create(client, "shared_key", **_as("a1", "admin"))).json()
        r = await client.put(f"/v1/secrets/{shared['id']}/access", json={"owners": ["a1"], "grants": {"u2": "read"}}, headers=_as("a1", "admin"))
        assert r.status_code == 200, r.text
        r = await client.get("/v1/secrets", headers=_as("u2"))
        assert [item["name"] for item in r.json()["items"]] == ["shared_key"]

    @pytest.mark.asyncio
    async def test_a_non_admin_cannot_read_a_row_it_holds_no_level_on(self, client) -> None:
        created = (await _create(client, "admin_key", **_as("a1", "admin"))).json()
        r = await client.get(f"/v1/secrets/{created['id']}", headers=_as("u2"))
        assert r.status_code == 404, "out-of-access reads answer 404 with the missing-row text (spec 9)"


class TestAccess:
    @pytest.mark.asyncio
    async def test_the_access_view_and_a_grant_round_trip(self, client) -> None:
        created = (await _create(client, "shared_key", **_as("a1", "admin"))).json()
        r = await client.get(f"/v1/secrets/{created['id']}/access", headers=_as("a1", "admin"))
        assert r.status_code == 200, r.text
        view = r.json()
        assert [o["id"] for o in view["owners"]] == ["a1"]
        assert view["your_level"] == "owner"
        r = await client.put(
            f"/v1/secrets/{created['id']}/access", json={"owners": ["a1"], "grants": {"u2": "full"}}, headers=_as("a1", "admin"),
        )
        assert r.status_code == 200, r.text
        assert [g["level"] for g in r.json()["grants"]] == ["full"]
        # The grantee can now read the row (its metadata only).
        r = await client.get(f"/v1/secrets/{created['id']}", headers=_as("u2"))
        assert r.status_code == 200, r.text
        assert r.json()["value"] == MASK

    @pytest.mark.asyncio
    async def test_only_the_owner_changes_the_access(self, client) -> None:
        created = (await _create(client, "locked_key", **_as("a1", "admin"))).json()
        r = await client.put(f"/v1/secrets/{created['id']}/access", json={"owners": ["a1"], "grants": {"u2": "read"}}, headers=_as("a1", "admin"))
        assert r.status_code == 200, r.text
        r = await client.put(f"/v1/secrets/{created['id']}/access", json={"owners": ["a1"], "grants": {"u2": "full"}}, headers=_as("u2"))
        assert r.status_code == 403, r.text
        # The sharing is untouched.
        assert (await client.get(f"/v1/secrets/{created['id']}/access", headers=_as("u2"))).json()["your_level"] == "read"

    @pytest.mark.asyncio
    async def test_stale_revisions_are_refused(self, client) -> None:
        created = (await _create(client, "rev_key", **_as("a1", "admin"))).json()
        first = (await client.get(f"/v1/secrets/{created['id']}/access", headers=_as("a1", "admin"))).json()
        r = await client.put(f"/v1/secrets/{created['id']}/access", json={"owners": ["a1"], "rev": first["rev"]}, headers=_as("a1", "admin"))
        assert r.status_code == 200, r.text
        r = await client.put(f"/v1/secrets/{created['id']}/access", json={"owners": ["a1"], "rev": first["rev"]}, headers=_as("a1", "admin"))
        assert r.status_code == 409, "the compare-and-set guard of the access block"


class TestDelete:
    @pytest.mark.asyncio
    async def test_a_delete_removes_the_row(self, client) -> None:
        created = (await _create(client, "doomed_key", **_as("a1", "admin"))).json()
        r = await client.delete(f"/v1/secrets/{created['id']}", headers=_as("a1", "admin"))
        assert r.status_code == 204, r.text
        assert (await client.get(f"/v1/secrets/{created['id']}", headers=_as("a1", "admin"))).status_code == 404

    @pytest.mark.asyncio
    async def test_only_the_owner_deletes(self, client) -> None:
        created = (await _create(client, "locked_key", **_as("a1", "admin"))).json()
        r = await client.delete(f"/v1/secrets/{created['id']}", headers=_as("u2"))
        assert r.status_code == 404, "a row the caller holds no level on answers 404, like a missing one"
