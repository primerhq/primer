"""Spec 5.7: a secret change refreshes every build that references it.

On a secret update, delete, access change (and rename: the old and the new name) the cached builds of
every row whose credential field names the secret are dropped, so the next build resolves again and
fails closed when the secret is gone or no longer usable (Review Focus 1). A referrer user who is
disabled, deleted or demoted drops the builds that recorded them as ``secret_referrer`` (spec 5.3's
fail-closed must not wait for a cache to expire). A renamed secret leaves its references to the old
name failing closed with the old name in the message (Review Focus 5).
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from pydantic import SecretStr

from primer.access.person import Person
from primer.api.deps import require_admin
from primer.api.errors import register_error_handlers
from primer.api.registries.provider_registry import ProviderRegistry
from primer.api.registries.web_fetch_registry import WebFetchRegistry
from primer.api.registries.web_search_registry import WebSearchRegistry
from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.api.routers.admin_users import admin_users_router
from primer.api.routers.secrets import make_secret_access_router, make_secret_router
from primer.common.secret_box import SecretBox
from primer.model.access import Access
from primer.model.except_ import ConfigError
from primer.model.principal import Principal, PrincipalRef
from primer.model.provider import Toolset
from primer.model.providers.toolset import (
    HttpConfig,
    McpConfig,
    ToolsetProviderType,
    TransportType,
)
from primer.model.secret import Secret
from primer.model.storage import OffsetPage
from primer.model.user import User
from primer.model.web_fetch import WebFetchProvider
from primer.model.web_search import WebSearchProvider
from primer.model.workspace import WorkspaceProvider
from primer.model.yield_ import ToolContext
from primer.secret.store import StoreSecretProvider
from primer.toolset.system import build_system_toolset
from tests.conftest import _FakeStorageProvider

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
V1 = "planted-dummy-value-one"
V2 = "planted-dummy-value-two"
MINE_REF = "${secret:MINE_KEY}"


# ===========================================================================
# Seeding and the minimal app
# ===========================================================================


async def _add_user(sp, uid: str, role: str = "user", disabled: bool = False) -> None:
    await sp.get_storage(User).create(
        User(id=uid, username=uid, password_hash=None, created_at=datetime.now(UTC), role=role, disabled=disabled)
    )


async def _seed(sp) -> None:
    """Users, one private secret, and one row per cached build kind that references it."""
    for uid, role in [("u1", "user"), ("a1", "admin"), ("a2", "admin"), ("u2", "user")]:
        await _add_user(sp, uid, role)
    await sp.get_storage(Secret).create(
        Secret(name="MINE_KEY", description="A planted dummy secret",
               value=SecretStr(BOX.encrypt(V1)), access=Access(owners=["u1"]))
    )
    await sp.get_storage(Toolset).create(
        Toolset(
            id="ts1",
            provider=ToolsetProviderType.MCP,
            config=McpConfig(
                transport=TransportType.HTTP,
                config=HttpConfig(url="https://mcp.example/mcp", headers={"Authorization": SecretStr(MINE_REF)}),
            ),
            secret_referrer="u1",
            access=Access(owners=["u1"]),
        )
    )
    await sp.get_storage(WorkspaceProvider).create(
        WorkspaceProvider.model_validate(
            {
                "id": "wp1", "provider": "kubernetes",
                "config": {
                    "kind": "kubernetes",
                    "connection": {
                        "kind": "service_account_token",
                        "apiserver_url": "https://127.0.0.1:6443",
                        "ca_data": "FAKE-CA-PEM",
                        "token": MINE_REF,
                        "namespace": "ns",
                    },
                    "namespace": "ns",
                    "reachability": {"kind": "in_cluster"},
                },
                "secret_referrer": "u1",
                "access": Access(owners=["u1"]),
            }
        )
    )
    await sp.get_storage(WebSearchProvider).create(
        WebSearchProvider.model_validate(
            {"id": "wsp1", "provider_type": "exa", "config": {"type": "exa", "api_key": MINE_REF},
             "secret_referrer": "u1", "access": Access(owners=["u1"])}
        )
    )
    await sp.get_storage(WebFetchProvider).create(
        WebFetchProvider.model_validate(
            {"id": "wfp1", "provider_type": "firecrawl", "config": {"type": "firecrawl", "api_key": MINE_REF},
             "secret_referrer": "u1", "access": Access(owners=["u1"])}
        )
    )


async def _secret_id(sp) -> str:
    page = await sp.get_storage(Secret).find(None, OffsetPage(offset=0, length=1))
    return page.items[0].id


def _toolset_registry(sp, captured: list) -> ProviderRegistry:
    return ProviderRegistry(
        sp,
        toolset_factory=lambda r: (captured.append(r), r)[1],
        secret_provider=StoreSecretProvider(sp, BOX),
    )


def _ws_registry(sp, captured: list) -> WorkspaceRegistry:
    class _StubBackend:
        def __init__(self, row) -> None:
            self._row = row

        async def initialize(self) -> None:
            return None

        async def aclose(self) -> None:
            return None

    return WorkspaceRegistry(
        sp,
        factory=lambda r: (captured.append(r), _StubBackend(r))[1],
        secret_provider=StoreSecretProvider(sp, BOX),
    )


def _web_search_registry(sp, captured: list) -> WebSearchRegistry:
    class _StubAdapter:
        def __init__(self, row) -> None:
            self._row = row

        async def aclose(self) -> None:
            return None

    return WebSearchRegistry(
        storage=sp.get_storage(WebSearchProvider),
        factory=lambda r: (captured.append(r), _StubAdapter(r))[1],
        secret_provider=StoreSecretProvider(sp, BOX),
        storage_provider=sp,
    )


def _web_fetch_registry(sp, captured: list) -> WebFetchRegistry:
    class _StubAdapter:
        def __init__(self, row) -> None:
            self._row = row

        async def aclose(self) -> None:
            return None

    return WebFetchRegistry(
        storage=sp.get_storage(WebFetchProvider),
        factory=lambda r: (captured.append(r), _StubAdapter(r))[1],
        secret_provider=StoreSecretProvider(sp, BOX),
        storage_provider=sp,
    )


@pytest.fixture
async def client() -> httpx.AsyncClient:
    sp = _FakeStorageProvider()
    await _seed(sp)
    ts_captured: list = []
    ws_captured: list = []
    wsp_captured: list = []
    wfp_captured: list = []
    provider_registry = _toolset_registry(sp, ts_captured)
    workspace_registry = _ws_registry(sp, ws_captured)
    web_search_registry = _web_search_registry(sp, wsp_captured)
    web_fetch_registry = _web_fetch_registry(sp, wfp_captured)

    app = FastAPI()
    register_error_handlers(app)
    app.state.storage_provider = sp
    app.state.provider_registry = provider_registry
    app.state.workspace_registry = workspace_registry
    app.state.web_search_registry = web_search_registry
    app.state.web_fetch_registry = web_fetch_registry
    app.state.secret_box = BOX
    app.state.secret_provider = StoreSecretProvider(sp, BOX)

    @app.middleware("http")
    async def _actor(request: Request, call_next):
        raw = request.headers.get("X-Test-User")
        if raw:
            uid, role = raw.split(":")
            request.state.user = await sp.get_storage(User).get(uid)
            request.state.actor = Principal(type="user", id=uid, display=uid, role=role, source="local", user_id=uid)
        else:
            request.state.user = None
            request.state.actor = None
        return await call_next(request)

    app.include_router(make_secret_access_router(), prefix="/v1")
    app.include_router(make_secret_router(), prefix="/v1")
    app.include_router(admin_users_router, prefix="/v1", dependencies=[Depends(require_admin)])

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        c.sp = sp
        c.ts_captured = ts_captured
        c.ws_captured = ws_captured
        c.wsp_captured = wsp_captured
        c.wfp_captured = wfp_captured
        c.provider_registry = provider_registry
        c.workspace_registry = workspace_registry
        c.web_search_registry = web_search_registry
        c.web_fetch_registry = web_fetch_registry
        yield c


def _as(uid: str, role: str = "user") -> dict[str, str]:
    return {"X-Test-User": f"{uid}:{role}"}


def _secret_body(sid: str, name: str = "MINE_KEY", value: str = V2) -> dict:
    """The whole-replace update body (a Secret write carries every field)."""
    return {"id": sid, "name": name, "value": value, "description": "A planted dummy secret"}


# ===========================================================================
# A secret change drops every cached build that references it (spec 5.7)
# ===========================================================================


class TestASecretChangeDropsTheCachedBuilds:
    @pytest.mark.asyncio
    async def test_a_rotation_changes_the_value_the_next_build_sends(self, client) -> None:
        sp = client.sp
        sid = await _secret_id(sp)
        row1 = await client.provider_registry.get_toolset("ts1")
        assert row1.config.config.headers["Authorization"].get_secret_value() == V1

        resp = await client.put(f"/v1/secrets/{sid}", headers=_as("u1"), json=_secret_body(sid))
        assert resp.status_code == 200, resp.text

        row2 = await client.provider_registry.get_toolset("ts1")
        assert row2.config.config.headers["Authorization"].get_secret_value() == V2

    @pytest.mark.asyncio
    async def test_a_delete_makes_the_next_build_fail_closed_naming_the_secret(self, client) -> None:
        sp = client.sp
        sid = await _secret_id(sp)
        await client.provider_registry.get_toolset("ts1")

        resp = await client.delete(f"/v1/secrets/{sid}", headers=_as("u1"))
        assert resp.status_code == 204, resp.text

        with pytest.raises(ConfigError, match="MINE_KEY"):
            await client.provider_registry.get_toolset("ts1")

    @pytest.mark.asyncio
    async def test_an_unshare_makes_the_next_build_fail_closed(self, client) -> None:
        sp = client.sp
        sid = await _secret_id(sp)
        await client.provider_registry.get_toolset("ts1")

        # The service refuses a row with no owner, so u2 takes over the sharing and then strips u1:
        # the referrer (u1) holds nothing on the next resolution.
        resp = await client.put(f"/v1/secrets/{sid}/access", headers=_as("u1"), json={"owners": ["u1", "u2"]})
        assert resp.status_code == 200, resp.text
        resp = await client.put(f"/v1/secrets/{sid}/access", headers=_as("u2"), json={"owners": ["u2"]})
        assert resp.status_code == 200, resp.text

        with pytest.raises(ConfigError, match="MINE_KEY"):
            await client.provider_registry.get_toolset("ts1")

    @pytest.mark.asyncio
    async def test_a_rename_makes_references_to_the_old_name_fail_closed(self, client) -> None:
        # Review Focus 5: the name is the identity; the references keep the old name.
        sp = client.sp
        sid = await _secret_id(sp)
        await client.provider_registry.get_toolset("ts1")

        resp = await client.put(
            f"/v1/secrets/{sid}", headers=_as("u1"),
            json=_secret_body(sid, name="NEW_NAME"),
        )
        assert resp.status_code == 200, resp.text

        with pytest.raises(ConfigError) as exc:
            await client.provider_registry.get_toolset("ts1")
        assert "MINE_KEY" in str(exc.value)
        assert "NEW_NAME" not in str(exc.value)

    @pytest.mark.asyncio
    async def test_a_workspace_provider_rotation_refreshes_its_backend(self, client) -> None:
        sp = client.sp
        sid = await _secret_id(sp)
        await client.workspace_registry.get_backend("wp1")
        assert client.ws_captured[0].config.connection.token.get_secret_value() == V1

        resp = await client.put(f"/v1/secrets/{sid}", headers=_as("u1"), json=_secret_body(sid))
        assert resp.status_code == 200, resp.text

        await client.workspace_registry.get_backend("wp1")
        assert client.ws_captured[-1].config.connection.token.get_secret_value() == V2

    @pytest.mark.asyncio
    async def test_a_web_search_rotation_refreshes_its_adapter(self, client) -> None:
        sp = client.sp
        sid = await _secret_id(sp)
        await client.web_search_registry.get("wsp1")
        assert client.wsp_captured[0].config.api_key.get_secret_value() == V1

        resp = await client.put(f"/v1/secrets/{sid}", headers=_as("u1"), json=_secret_body(sid))
        assert resp.status_code == 200, resp.text

        await client.web_search_registry.get("wsp1")
        assert client.wsp_captured[-1].config.api_key.get_secret_value() == V2

    @pytest.mark.asyncio
    async def test_a_web_fetch_rotation_refreshes_its_adapter(self, client) -> None:
        sp = client.sp
        sid = await _secret_id(sp)
        await client.web_fetch_registry.get("wfp1")
        assert client.wfp_captured[0].config.api_key.get_secret_value() == V1

        resp = await client.put(f"/v1/secrets/{sid}", headers=_as("u1"), json=_secret_body(sid))
        assert resp.status_code == 200, resp.text

        await client.web_fetch_registry.get("wfp1")
        assert client.wfp_captured[-1].config.api_key.get_secret_value() == V2


# ===========================================================================
# A referrer change drops the builds that recorded them (spec 5.3, live lookup)
# ===========================================================================


class TestAReferrerChangeDropsTheCachedBuilds:
    @pytest.mark.asyncio
    async def test_a_disabled_referrer_makes_the_next_build_fail_closed(self, client) -> None:
        await client.provider_registry.get_toolset("ts1")
        assert client.ts_captured[0].config.config.headers["Authorization"].get_secret_value() == V1

        resp = await client.patch("/v1/admin/users/u1", headers=_as("a1"), json={"disabled": True})
        assert resp.status_code == 200, resp.text

        with pytest.raises(ConfigError) as exc:
            await client.provider_registry.get_toolset("ts1")
        assert "MINE_KEY" in str(exc.value)
        assert "disabled" in str(exc.value)

    @pytest.mark.asyncio
    async def test_a_demoted_admin_referrer_makes_the_next_build_fail_closed(self, client) -> None:
        sp = client.sp
        # The row's referrer is an admin (admins use every secret), so the first build resolves as the admin.
        row = await sp.get_storage(Toolset).get("ts1")
        await sp.get_storage(Toolset).update(row.model_copy(update={"secret_referrer": "a1"}))
        await client.provider_registry.invalidate_toolset("ts1")
        await client.provider_registry.get_toolset("ts1")
        assert client.ts_captured[0].config.config.headers["Authorization"].get_secret_value() == V1

        # A second admin demotes the first: the referrer keeps only a user's rights, and u1's private secret is out of reach.
        resp = await client.patch("/v1/admin/users/a1", headers=_as("a2"), json={"role": "user"})
        assert resp.status_code == 200, resp.text

        with pytest.raises(ConfigError, match="MINE_KEY"):
            await client.provider_registry.get_toolset("ts1")

    @pytest.mark.asyncio
    async def test_a_deleted_referrer_makes_the_next_build_fail_closed(self, client) -> None:
        await client.provider_registry.get_toolset("ts1")

        resp = await client.delete("/v1/admin/users/u1", headers=_as("a1"))
        assert resp.status_code == 204, resp.text

        with pytest.raises(ConfigError) as exc:
            await client.provider_registry.get_toolset("ts1")
        assert "MINE_KEY" in str(exc.value)


# ===========================================================================
# The system tools that write secrets run the same invalidation
# ===========================================================================


def _ctx_as(uid: str, role: str) -> ToolContext:
    return ToolContext(
        tool_call_id="tc", session_id="s", workspace_id="w",
        initiated_by=PrincipalRef(type="user", id=uid, display=uid, role=role, source="local"),
    )


class TestTheSystemToolsInvalidateToo:
    @pytest.mark.asyncio
    async def test_the_update_secret_tool_rotation_refreshes_the_next_build(self) -> None:
        sp = _FakeStorageProvider()
        await _seed(sp)
        captured: list = []
        provider_registry = _toolset_registry(sp, captured)
        toolset = build_system_toolset(
            storage_provider=sp, provider_registry=provider_registry,
            secret_provider=StoreSecretProvider(sp, BOX), secret_box=BOX,
        )
        sid = await _secret_id(sp)
        row1 = await provider_registry.get_toolset("ts1")
        assert row1.config.config.headers["Authorization"].get_secret_value() == V1

        result = await toolset.call(
            tool_name="update_secret",
            arguments={"id": sid, "entity": _secret_body(sid)},
            principal=None, ctx=_ctx_as("u1", "user"),
        )
        assert not result.is_error, result.output

        row2 = await provider_registry.get_toolset("ts1")
        assert row2.config.config.headers["Authorization"].get_secret_value() == V2

    @pytest.mark.asyncio
    async def test_the_delete_secret_tool_makes_the_next_build_fail_closed(self) -> None:
        sp = _FakeStorageProvider()
        await _seed(sp)
        captured: list = []
        provider_registry = _toolset_registry(sp, captured)
        toolset = build_system_toolset(
            storage_provider=sp, provider_registry=provider_registry,
            secret_provider=StoreSecretProvider(sp, BOX), secret_box=BOX,
        )
        sid = await _secret_id(sp)
        await provider_registry.get_toolset("ts1")

        result = await toolset.call(
            tool_name="delete_secret", arguments={"id": sid},
            principal=None, ctx=_ctx_as("u1", "user"),
        )
        assert not result.is_error, result.output

        with pytest.raises(ConfigError, match="MINE_KEY"):
            await provider_registry.get_toolset("ts1")
