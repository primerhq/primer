"""GET / PUT /v1/egress_policy: the egress allowlist setting, admin only.

The stored list the agent web tools' guard unions with the env baseline
(``AppConfig.egress_allow``). The answer carries both halves: ``allow`` (the
stored list) and ``baseline`` (the env entries, read-only; a write only
replaces ``allow``). A floor entry (one covering 169.254.0.0/16 or fe80::/10,
its IPv4-mapped forms included, or a metadata host name) is a 422 that names
it, and nothing is stored then.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from fastapi import FastAPI

from primer.model.egress import EGRESS_POLICY_ID, EgressPolicy
from tests.conftest import _FakeStorageProvider


@pytest_asyncio.fixture
async def carol(app: FastAPI, client: httpx.AsyncClient) -> AsyncIterator[httpx.AsyncClient]:
    # A second account is a plain user: the first registered account is the admin.
    r = await client.post("/v1/admin/users", json={"username": "carol", "password": "carolpw1"})
    assert r.status_code == 201, r.text
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.post("/v1/auth/login", json={"username": "carol", "password": "carolpw1"})).status_code == 200
        yield c


async def test_an_admin_gets_the_empty_setting_and_puts_one(
    app: FastAPI, client, fake_storage_provider: _FakeStorageProvider
) -> None:
    # The test app's config carries a non-empty env baseline, so the answer's
    # read-only half is pinned against the deployment's own entries.
    app.state.config.egress_allow = ["10.20.0.0/16"]
    baseline = ["10.20.0.0/16"]

    r = await client.get("/v1/egress_policy")
    assert r.status_code == 200
    assert r.json() == {"allow": [], "baseline": baseline}
    assert await fake_storage_provider.get_storage(EgressPolicy).get(EGRESS_POLICY_ID) is None, "reading stores nothing"

    r = await client.put("/v1/egress_policy", json={"allow": ["100.64.0.0/10", "registry.internal"]})
    assert r.status_code == 200, r.text
    assert r.json() == {"allow": ["100.64.0.0/10", "registry.internal"], "baseline": baseline}

    r = await client.get("/v1/egress_policy")
    assert r.json() == {"allow": ["100.64.0.0/10", "registry.internal"], "baseline": baseline}
    row = await fake_storage_provider.get_storage(EgressPolicy).get(EGRESS_POLICY_ID)
    assert row.allow == ["100.64.0.0/10", "registry.internal"]

    # A PUT replaces the whole stored list; the env baseline is read-only and stays.
    r = await client.put("/v1/egress_policy", json={"allow": []})
    assert r.status_code == 200 and r.json() == {"allow": [], "baseline": baseline}
    assert app.state.config.egress_allow == baseline


async def test_a_user_role_is_refused_on_both_routes_and_nothing_is_stored(
    client, carol, fake_storage_provider: _FakeStorageProvider
) -> None:
    r = await carol.get("/v1/egress_policy")
    assert r.status_code == 403 and r.json()["extensions"]["error"] == "forbidden_role"

    r = await carol.put("/v1/egress_policy", json={"allow": ["100.0.0.0/8"]})
    assert r.status_code == 403 and r.json()["extensions"]["error"] == "forbidden_role"
    assert await fake_storage_provider.get_storage(EgressPolicy).get(EGRESS_POLICY_ID) is None


async def test_a_floor_entry_is_a_422_that_names_it_and_stores_nothing(
    client, fake_storage_provider: _FakeStorageProvider
) -> None:
    for entry in ("169.0.0.0/8", "metadata"):
        r = await client.put("/v1/egress_policy", json={"allow": ["100.64.0.0/10", entry]})
        assert r.status_code == 422, r.text
        assert r.json()["extensions"]["error"] == "validation-error"
        assert entry in r.json()["extensions"]["message"]
    assert await fake_storage_provider.get_storage(EgressPolicy).get(EGRESS_POLICY_ID) is None

    # An unparseable entry is refused the same way.
    r = await client.put("/v1/egress_policy", json={"allow": ["not a valid entry!!"]})
    assert r.status_code == 422
    assert "not a valid entry!!" in r.json()["extensions"]["message"]
    assert await fake_storage_provider.get_storage(EgressPolicy).get(EGRESS_POLICY_ID) is None
