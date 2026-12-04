"""The workspace row's ``env_uses_secret`` flag (fix round 1, item 2).

The console cannot read the env values (the ``SecretStr`` JSON serializer
serves them masked), so the share dialog's boundary note - anyone who can
run commands in this workspace can use the secrets in its environment -
needs a server-computed boolean on the row: true when the workspace's own
env (the template snapshot plus its overrides) names a secret with a
``${secret:NAME}`` placeholder.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport

from tests.api.conftest import app, fake_provider_registry  # noqa: F401


@pytest.fixture
async def admin(app) -> AsyncIterator[httpx.AsyncClient]:  # noqa: F811
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/v1/auth/register", json={"username": "envflagadmin", "password": "envflagpass1"})
        assert r.status_code == 200, r.text
        yield c


async def _world(admin, tmp_path: Path) -> None:
    r = await admin.post(
        "/v1/workspace_providers",
        json={"id": "p-loc", "provider": "local", "config": {"kind": "local", "root_path": str(tmp_path)}},
    )
    assert r.status_code in (200, 201), r.text
    r = await admin.post(
        "/v1/secrets", json={"name": "API_TOKEN", "description": "env flag", "value": "tok-123"}
    )
    assert r.status_code == 201, r.text
    assert r.json()["value"] == "***"


async def _template(admin, env: dict[str, str], tpl_id: str = "tpl-env") -> None:
    r = await admin.post(
        "/v1/workspace_templates",
        json={"id": tpl_id, "description": "env flag", "provider_id": "p-loc", "backend": {"kind": "local"}, "env": env},
    )
    assert r.status_code in (200, 201), r.text


@pytest.mark.asyncio
async def test_the_flag_is_true_when_the_template_env_names_a_secret(app, admin, tmp_path: Path) -> None:  # noqa: F811
    await _world(admin, tmp_path)
    await _template(admin, {"API_TOKEN": "${secret:API_TOKEN}", "PLAIN": "literal"})

    r = await admin.post("/v1/workspaces", json={"template_id": "tpl-env"})
    assert r.status_code == 201, r.text
    ws_id = r.json()["id"]

    got = await admin.get(f"/v1/workspaces/{ws_id}")
    assert got.status_code == 200, got.text
    row = got.json()
    assert row["env_uses_secret"] is True
    # The env values themselves stay masked: the flag, not the values, is
    # the console's signal.
    assert "${secret" not in str(row["overrides"])


@pytest.mark.asyncio
async def test_the_flag_is_true_when_the_overrides_env_names_a_secret(app, admin, tmp_path: Path) -> None:  # noqa: F811
    await _world(admin, tmp_path)
    await _template(admin, {"PLAIN": "literal"})

    r = await admin.post(
        "/v1/workspaces",
        json={"template_id": "tpl-env", "overrides": {"env": {"API_TOKEN": "${secret:API_TOKEN}"}}},
    )
    assert r.status_code == 201, r.text
    ws_id = r.json()["id"]

    got = await admin.get(f"/v1/workspaces/{ws_id}")
    assert got.status_code == 200, got.text
    assert got.json()["env_uses_secret"] is True


@pytest.mark.asyncio
async def test_the_flag_is_false_for_a_literal_env(app, admin, tmp_path: Path) -> None:  # noqa: F811
    await _world(admin, tmp_path)
    await _template(admin, {"PLAIN": "literal"})

    r = await admin.post("/v1/workspaces", json={"template_id": "tpl-env"})
    assert r.status_code == 201, r.text
    ws_id = r.json()["id"]

    got = await admin.get(f"/v1/workspaces/{ws_id}")
    assert got.status_code == 200, got.text
    assert got.json()["env_uses_secret"] is False


@pytest.mark.asyncio
async def test_the_list_serves_the_flag_too(app, admin, tmp_path: Path) -> None:  # noqa: F811
    await _world(admin, tmp_path)
    await _template(admin, {"API_TOKEN": "${secret:API_TOKEN}"})

    r = await admin.post("/v1/workspaces", json={"template_id": "tpl-env"})
    assert r.status_code == 201, r.text

    page = await admin.get("/v1/workspaces")
    assert page.status_code == 200, page.text
    items = {item["id"]: item for item in page.json()["items"]}
    assert items[r.json()["id"]]["env_uses_secret"] is True
