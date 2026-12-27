"""The system tools refuse a credential field that names a secret the caller may not use.

The REST door is pinned in ``tests/api/test_secret_reference_write_surfaces.py``; the tool door answers
``type=validation-error`` with the same text (the field path first, then the field and the name) and
stores nothing: a non-admin saving a toolset that references another user's private secret, through
``create_toolset`` and through ``update_toolset``. The search provider tools do the same for the database password.
"""

from __future__ import annotations

import json

import pytest
from pydantic import SecretStr

from primer.api.registries import ProviderRegistry
from primer.common.secret_box import SecretBox
from primer.model.access import Access
from primer.model.provider import SemanticSearchProvider, Toolset
from primer.model.secret import Secret
from primer.secret.store import StoreSecretProvider
from primer.toolset.system import build_system_toolset
from tests._support.caller import caller
from tests.conftest import _FakeStorageProvider

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
BOB_REF = "${secret:BOB_KEY}"
MINE_REF = "${secret:MINE_KEY}"


async def _seed(sp) -> None:
    """One private secret per user: ``BOB_KEY`` (user-2) and ``MINE_KEY`` (user-1, the caller("user") id)."""
    for name, owner in [("BOB_KEY", "user-2"), ("MINE_KEY", "user-1")]:
        await sp.get_storage(Secret).create(
            Secret(name=name, description="A planted dummy secret",
                   value=SecretStr(BOX.encrypt("planted-dummy-value")), access=Access(owners=[owner]))
        )


def _toolset(sp) -> object:
    """The system toolset with a real secret provider on the fake storage (Review Focus 2's door)."""
    registry = ProviderRegistry(
        sp, llm_factory=lambda p: object(), embedder_factory=lambda p: object(),
        cross_encoder_factory=lambda p: object(), toolset_factory=lambda p: object(),
    )
    return build_system_toolset(storage_provider=sp, provider_registry=registry, secret_provider=StoreSecretProvider(sp, BOX))


def _refused(result: object) -> dict:
    assert result.is_error, result.output
    body = json.loads(result.output)
    assert body["type"] == "validation-error", body
    return body


@pytest.mark.asyncio
async def test_the_create_tool_refuses_another_users_private_secret_and_stores_nothing() -> None:
    sp = _FakeStorageProvider()
    await _seed(sp)
    body = {"id": "ts1", "provider": "mcp",
            "config": {"transport": "http",
                       "config": {"url": "http://mcp.example.com/mcp",
                                  "headers": {"Authorization": BOB_REF}}}}

    toolset = _toolset(sp)
    result = await toolset.call(tool_name="create_toolset", arguments={"entity": body}, principal=None, ctx=caller("user"))

    message = _refused(result)["message"]
    assert "config.config.headers.Authorization" in message
    assert "BOB_KEY" in message
    assert await sp.get_storage(Toolset).get("ts1") is None


@pytest.mark.asyncio
async def test_the_update_tool_refuses_a_reference_the_writer_cannot_use_and_keeps_the_row() -> None:
    sp = _FakeStorageProvider()
    await _seed(sp)
    toolset = _toolset(sp)

    created = await toolset.call(
        tool_name="create_toolset",
        arguments={"entity": {"id": "ts1", "provider": "mcp",
                              "config": {"transport": "http",
                                         "config": {"url": "http://mcp.example.com/mcp",
                                                    "headers": {"Authorization": MINE_REF}}}}},
        principal=None, ctx=caller("user"),
    )
    assert not created.is_error, created.output

    swapped = await toolset.call(
        tool_name="update_toolset",
        arguments={"id": "ts1",
                   "entity": {"id": "ts1", "provider": "mcp",
                              "config": {"transport": "http",
                                         "config": {"url": "http://mcp.example.com/mcp",
                                                    "headers": {"Authorization": BOB_REF}}}}},
        principal=None, ctx=caller("user"),
    )
    message = _refused(swapped)["message"]
    assert "config.config.headers.Authorization" in message
    assert "BOB_KEY" in message

    row = await sp.get_storage(Toolset).get("ts1")
    assert row.config.config.headers["Authorization"].get_secret_value() == MINE_REF


@pytest.mark.asyncio
async def test_the_create_tool_lets_an_admin_reference_any_secret() -> None:
    sp = _FakeStorageProvider()
    await _seed(sp)
    toolset = _toolset(sp)
    body = {"id": "ts2", "provider": "mcp",
            "config": {"transport": "stdio",
                       "config": {"command": ["python", "-m", "example"],
                                  "env": {"API_KEY": BOB_REF}}}}

    result = await toolset.call(tool_name="create_toolset", arguments={"entity": body}, principal=None, ctx=caller("admin"))

    assert not result.is_error, result.output
    row = await sp.get_storage(Toolset).get("ts2")
    assert row.config.config.env["API_KEY"].get_secret_value() == BOB_REF


def _search_entity(password: str) -> dict:
    return {"id": "ssp-1", "provider": "pgvector",
            "config": {"hostname": "h", "database": "d", "username": "u", "password": password}}


@pytest.mark.asyncio
async def test_the_search_provider_tools_check_and_stamp_a_password_reference() -> None:
    sp = _FakeStorageProvider()
    await _seed(sp)
    toolset = _toolset(sp)
    missing = _search_entity("${secret:NO_SUCH_NAME}")

    async def call(tool: str, **arguments):
        return await toolset.call(tool_name=tool, arguments=arguments, principal=None, ctx=caller("admin"))

    message = _refused(await call("create_semantic_search_provider", entity=missing))["message"]
    assert "config.password" in message and "NO_SUCH_NAME" in message
    assert await sp.get_storage(SemanticSearchProvider).get("ssp-1") is None

    created = await call("create_semantic_search_provider", entity=_search_entity("literal-value"))
    assert not created.is_error, created.output
    _refused(await call("update_semantic_search_provider", id="ssp-1", entity=missing))

    updated = await call("update_semantic_search_provider", id="ssp-1", entity=_search_entity(MINE_REF))
    assert not updated.is_error, updated.output
    row = await sp.get_storage(SemanticSearchProvider).get("ssp-1")
    assert row.secret_referrer == "user-1"
    assert row.config.password.get_secret_value() == MINE_REF
