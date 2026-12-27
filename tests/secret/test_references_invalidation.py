"""A secret change refreshes every build that references it.

On a secret update, delete, access change (and rename: the old and the new name) the cached builds of every row whose
credential field names the secret are dropped, so the next build resolves again and fails closed when the secret is gone
or no longer usable. The channel-provider and artifact-storage kinds drop through their own registries
the same way. A referrer user who is disabled, deleted or demoted drops the builds that recorded them as
``secret_referrer``, including a user delete that fails after the disable write. A renamed secret leaves its references
to the old name failing closed with the old name in the message.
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
from primer.api.registries.artifact_storage_registry import ArtifactStorageRegistry
from primer.api.registries.channel_registry import ChannelRegistry
from primer.api.registries.provider_registry import ProviderRegistry
from primer.api.registries.semantic_search_registry import SemanticSearchRegistry
from primer.api.registries.speech_registry import SpeechRegistry
from primer.api.registries.web_fetch_registry import WebFetchRegistry
from primer.api.registries.web_search_registry import WebSearchRegistry
from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.api.routers.admin_users import admin_users_router
from primer.api.routers.secrets import make_secret_access_router, make_secret_router
from primer.channel.factory import clear_factories_for_tests, register_adapter_factory
from primer.channel.inbox import ChannelInbox
from primer.channel.null_adapter import NullChannelAdapter
from primer.common.secret_box import SecretBox
from primer.int.coordinator import InvalidationTopic
from primer.model.access import Access
from primer.model.channel import (
    Channel,
    ChannelProvider,
    ChannelProviderType,
    SlackChannelProviderConfig,
)
from primer.model.except_ import ConfigError
from primer.model.principal import Principal, PrincipalRef
from primer.model.provider import Toolset
from primer.model.providers.artifact import (
    ArtifactStorageProvider,
    ArtifactStorageProviderType,
    S3ArtifactConfig,
)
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
from tests._support.api_users import as_user as _as
from tests._support.secret_rows import KINDS, MODELS, Built, credential_of, credential_row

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
    # The channel CREDENTIALS live on the provider row (the room row carries no secret fields):
    # the signing secret is the one token field with no platform-shape rule, so a whole reference
    # there passes the model and is judged only on its resolved value at build.
    await sp.get_storage(ChannelProvider).create(
        ChannelProvider(
            id="cp1",
            provider=ChannelProviderType.SLACK,
            config=SlackChannelProviderConfig(
                app_token=SecretStr("xapp-planted-dummy"),
                bot_token=SecretStr("xoxb-planted-dummy"),
                signing_secret=SecretStr(MINE_REF),
            ),
            secret_referrer="u1",
            access=Access(owners=["u1"]),
        )
    )
    await sp.get_storage(Channel).create(
        Channel(
            id="ch1", provider_id="cp1", provider=ChannelProviderType.SLACK,
            external_id="C1", access=Access(owners=["u1"]),
        )
    )
    await sp.get_storage(ArtifactStorageProvider).create(
        ArtifactStorageProvider(
            id="as1",
            provider=ArtifactStorageProviderType.S3,
            config=S3ArtifactConfig(bucket="planted-bucket", secret_key=SecretStr(MINE_REF)),
            secret_referrer="u1",
        )
    )
    for kind in KINDS:
        await sp.get_storage(MODELS[kind]).create(credential_row(kind, MINE_REF, referrer="a2", row_id=f"row-{kind}"))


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


def _artifact_registry(sp, captured: list) -> ArtifactStorageRegistry:
    class _StubStore:
        def __init__(self, row) -> None:
            self._row = row

        async def initialize(self) -> None:
            return None

        async def aclose(self) -> None:
            return None

    return ArtifactStorageRegistry(
        storage=sp.get_storage(ArtifactStorageProvider),
        storage_provider=sp,
        factory=lambda row, sp2: (captured.append(row), _StubStore(row))[1],
        secret_provider=StoreSecretProvider(sp, BOX),
    )


def _admin_row_registries(sp, built: list) -> dict:
    """The search and speech registries, by the app.state names an eviction reads."""
    factory = lambda row: (built.append(row), Built())[1]  # noqa: E731
    wiring = {"secret_provider": StoreSecretProvider(sp, BOX), "storage_provider": sp}
    return {
        "semantic_search_registry": SemanticSearchRegistry(storage=sp.get_storage(MODELS["search"]), factory=factory, **wiring),
        "stt_registry": SpeechRegistry(storage=sp.get_storage(MODELS["stt"]), factory=factory, label="stt", **wiring),
        "tts_registry": SpeechRegistry(storage=sp.get_storage(MODELS["tts"]), factory=factory, label="tts", **wiring),
    }


async def _build_of(registries: dict, kind: str) -> None:
    if kind == "search":
        await registries["semantic_search_registry"].get_provider("row-search")
    else:
        await registries[f"{kind}_registry"].get(f"row-{kind}")


@pytest.fixture
async def client() -> httpx.AsyncClient:
    sp = _FakeStorageProvider()
    await _seed(sp)
    ts_captured: list = []
    ws_captured: list = []
    wsp_captured: list = []
    wfp_captured: list = []
    art_captured: list = []
    provider_registry = _toolset_registry(sp, ts_captured)
    workspace_registry = _ws_registry(sp, ws_captured)
    web_search_registry = _web_search_registry(sp, wsp_captured)
    web_fetch_registry = _web_fetch_registry(sp, wfp_captured)
    channel_registry = ChannelRegistry(
        channel_storage=sp.get_storage(Channel),
        channel_provider_storage=sp.get_storage(ChannelProvider),
        inbox=ChannelInbox(event_bus=None),
        storage_provider=sp,
        secret_provider=StoreSecretProvider(sp, BOX),
    )
    artifact_storage_registry = _artifact_registry(sp, art_captured)
    built: list = []
    admin_rows = _admin_row_registries(sp, built)

    app = FastAPI()
    register_error_handlers(app)
    app.state.storage_provider = sp
    app.state.provider_registry = provider_registry
    app.state.workspace_registry = workspace_registry
    app.state.web_search_registry = web_search_registry
    app.state.web_fetch_registry = web_fetch_registry
    app.state.channel_registry = channel_registry
    app.state.artifact_storage_registry = artifact_storage_registry
    for name, registry in admin_rows.items():
        setattr(app.state, name, registry)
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
        c.channel_registry = channel_registry
        c.artifact_storage_registry = artifact_storage_registry
        c.art_captured = art_captured
        c.built = built
        c.admin_rows = admin_rows
        yield c


def _secret_body(sid: str, name: str = "MINE_KEY", value: str = V2) -> dict:
    """The whole-replace update body (a Secret write carries every field)."""
    return {"id": sid, "name": name, "value": value, "description": "A planted dummy secret"}


# ===========================================================================
# A secret change drops every cached build that references it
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
        # The name is the identity; the references keep the old name.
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
# The channel and artifact-storage kinds drop through their own registries
# ===========================================================================


class TestTheChannelAndArtifactKindsDropToo:
    @pytest.mark.asyncio
    async def test_a_channel_provider_rotation_refreshes_its_adapter(self, client) -> None:
        # The room row carries no secret fields, so the reference lives on the provider row's
        # signing secret; the drop branch for the channel PROVIDER kind must fire. (The branch for
        # the channel kind itself is defensive: a Channel row has no SecretStr field the scan
        # could match, so no row of that kind can ever reference a secret.)
        built: list = []

        async def _factory(provider_row, channel_row, inbox, **_kw):
            built.append(provider_row)
            adapter = NullChannelAdapter()
            await adapter.initialize()
            return adapter

        # The import chain of this test has already registered the real slack adapter (the
        # extras install), and the registry refuses to overwrite a different factory, so clear
        # first and register the recording one, the way the channel registry tests do.
        clear_factories_for_tests()
        register_adapter_factory(ChannelProviderType.SLACK, _factory)
        calls: list = []
        original_changed = client.channel_registry.changed

        async def _recording_changed(topic, key):
            calls.append((topic, key))
            await original_changed(topic, key)

        client.channel_registry.changed = _recording_changed  # instance shadow, like a spy
        try:
            sid = await _secret_id(client.sp)
            adapter1 = await client.channel_registry.get_adapter("ch1")
            assert built[0].config.signing_secret.get_secret_value() == V1
            assert adapter1 is await client.channel_registry.get_adapter("ch1")  # cached

            resp = await client.put(f"/v1/secrets/{sid}", headers=_as("u1"), json=_secret_body(sid))
            assert resp.status_code == 200, resp.text

            # The drop must notify through the same call the channel write cascade makes; the
            # bus-bound install's wake handler then reconciles, and the stored placeholder row
            # differs from the cached resolved one, so the stale adapter is evicted. The inline
            # reconcile below is that handler's own work, run where the test can observe it.
            assert (InvalidationTopic.CHANNEL_PROVIDER, "cp1") in calls
            await client.channel_registry.reconcile()

            adapter2 = await client.channel_registry.get_adapter("ch1")
            assert adapter2 is not adapter1
            assert built[-1].config.signing_secret.get_secret_value() == V2
        finally:
            clear_factories_for_tests()

    @pytest.mark.asyncio
    async def test_an_artifact_storage_rotation_refreshes_its_store(self, client) -> None:
        sid = await _secret_id(client.sp)
        store1 = await client.artifact_storage_registry.get_provider("as1")
        try:
            assert client.art_captured[0].config.secret_key.get_secret_value() == V1
        finally:
            await client.artifact_storage_registry.release_provider(store1)

        resp = await client.put(f"/v1/secrets/{sid}", headers=_as("u1"), json=_secret_body(sid))
        assert resp.status_code == 200, resp.text

        store2 = await client.artifact_storage_registry.get_provider("as1")
        try:
            # The drop evicted the cached store, so this access rebuilt against the rotated value.
            assert client.art_captured[-1].config.secret_key.get_secret_value() == V2
        finally:
            await client.artifact_storage_registry.release_provider(store2)


# ===========================================================================
# A referrer change drops the builds that recorded them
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

    @pytest.mark.asyncio
    async def test_a_delete_that_fails_after_the_disable_write_still_fails_closed(
        self, client, monkeypatch,
    ) -> None:
        # A partial delete leaves the account disabled with the row still present (the route's
        # documented mid-sequence failure). The disable itself is a rights change, so the builds
        # that recorded the user must fail closed then, not wait for the retry or a cache expiry.
        await client.provider_registry.get_toolset("ts1")
        assert client.ts_captured[0].config.config.headers["Authorization"].get_secret_value() == V1

        async def _planted_failure(*_args, **_kwargs):
            raise RuntimeError("planted hand_over failure")

        # The route imports hand_over at call time, so the module attribute is the seam. The
        # ASGI test transport has no server-error middleware, so the planted failure surfaces
        # to the client as the exception itself (the real server answers it with a 500).
        monkeypatch.setattr("primer.access.lifecycle.hand_over", _planted_failure)
        with pytest.raises(RuntimeError, match="planted hand_over failure"):
            await client.delete("/v1/admin/users/u1", headers=_as("a1"))
        assert (await client.sp.get_storage(User).get("u1")).disabled is True

        with pytest.raises(ConfigError) as exc:
            await client.provider_registry.get_toolset("ts1")
        assert "MINE_KEY" in str(exc.value)
        assert "disabled" in str(exc.value)


# ===========================================================================
# The search and speech kinds, recorded against an admin
# ===========================================================================


class TestTheSearchAndSpeechKindsDropToo:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("change", ["rotate", "delete"])
    async def test_a_secret_change_refreshes_the_build(self, client, kind: str, change: str) -> None:
        await _build_of(client.admin_rows, kind)
        assert credential_of(client.built[-1]) == V1
        sid = await _secret_id(client.sp)

        if change == "rotate":
            resp = await client.put(f"/v1/secrets/{sid}", headers=_as("u1"), json=_secret_body(sid))
            assert resp.status_code == 200, resp.text
            await _build_of(client.admin_rows, kind)
            assert credential_of(client.built[-1]) == V2
        else:
            resp = await client.delete(f"/v1/secrets/{sid}", headers=_as("u1"))
            assert resp.status_code == 204, resp.text
            with pytest.raises(ConfigError, match="MINE_KEY"):
                await _build_of(client.admin_rows, kind)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("change", ["disable", "demote", "delete"])
    async def test_a_referrer_change_drops_the_build(self, client, kind: str, change: str) -> None:
        await _build_of(client.admin_rows, kind)

        if change == "delete":
            resp = await client.delete("/v1/admin/users/a2", headers=_as("a1"))
            assert resp.status_code == 204, resp.text
        else:
            body = {"disabled": True} if change == "disable" else {"role": "user"}
            resp = await client.patch("/v1/admin/users/a2", headers=_as("a1"), json=body)
            assert resp.status_code == 200, resp.text

        with pytest.raises(ConfigError, match="MINE_KEY"):
            await _build_of(client.admin_rows, kind)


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

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", KINDS)
    async def test_the_update_secret_tool_refreshes_a_search_or_speech_build(self, kind: str) -> None:
        sp = _FakeStorageProvider()
        await _seed(sp)
        built: list = []
        registries = _admin_row_registries(sp, built)
        toolset = build_system_toolset(
            storage_provider=sp, provider_registry=_toolset_registry(sp, []),
            secret_provider=StoreSecretProvider(sp, BOX), secret_box=BOX, secret_registries=lambda: registries,
        )
        sid = await _secret_id(sp)
        await _build_of(registries, kind)

        result = await toolset.call(
            tool_name="update_secret",
            arguments={"id": sid, "entity": _secret_body(sid)},
            principal=None, ctx=_ctx_as("u1", "user"),
        )
        assert not result.is_error, result.output

        await _build_of(registries, kind)
        assert credential_of(built[-1]) == V2
