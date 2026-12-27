"""The write-time reference check at every REST write surface.

One minimal app mounts the real router of every row kind. The admin-tier rows are pinned on the EXISTENCE half of the
check: an unknown name is refused 422 ``secret_not_usable``. The owned rows any user writes are pinned on the ACCESS
half.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from pydantic import SecretStr

from primer.api.errors import register_error_handlers
from primer.api.routers.artifact_storage import artifact_storage_router
from primer.api.routers.channels import make_channel_provider_router, make_channel_router
from primer.api.routers.oidc_providers import oidc_providers_router
from primer.api.routers.semantic_search import semantic_search_router
from primer.api.routers.speech import stt_providers_router, tts_providers_router
from primer.api.routers.providers import (
    cross_encoder_provider_router,
    embedding_provider_router,
    llm_provider_router,
    toolset_router,
)
from primer.api.routers.triggers import triggers_router
from primer.api.routers.web_fetch import web_fetch_providers_router
from primer.api.routers.web_search import web_search_providers_router
from primer.api.routers.workspaces import provider_router, template_router, workspace_router
from primer.common.secret_box import SecretBox
from primer.model.access import Access
from primer.model.oidc import OidcProvider
from primer.model.principal import Principal
from primer.model.provider import SqliteConfig, Toolset
from primer.model.secret import Secret
from primer.model.workspace import WorkspaceProvider, WorkspaceTemplate
from primer.model.user import User
from primer.secret.store import StoreSecretProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests._support.api_users import as_user as _as

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
REF = "${secret:OTHER_KEY}"

#: The RFC 7807 type URI a refused reference answers with (primer/api/errors.py).
TYPE_URI = "/errors/secret-not-usable"


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "refs.sqlite"))
    await provider.initialize()
    try:
        users = provider.get_storage(User)
        for uid, name, role in [("a1", "admin", "admin"), ("u1", "alice", "user"), ("u2", "bob", "user")]:
            await users.create(
                User(id=uid, username=name, password_hash=None, created_at=datetime.now(UTC), role=role, disabled=False)
            )
        secrets = provider.get_storage(Secret)
        for name, owner in [("OTHER_KEY", "u2"), ("MINE_KEY", "u1")]:
            await secrets.create(
                Secret(name=name, description="A planted dummy secret",
                       value=SecretStr(BOX.encrypt("planted-dummy-value")), access=Access(owners=[owner]))
            )
        # The workspace rows the template and the create route name.
        await provider.get_storage(WorkspaceProvider).create(
            WorkspaceProvider.model_validate({"id": "wp1", "provider": "local", "config": {"kind": "local"},
                                               "access": Access(public=True)})
        )
        await provider.get_storage(WorkspaceTemplate).create(
            WorkspaceTemplate.model_validate({"id": "tpl1", "description": "t", "provider_id": "wp1",
                                              "backend": {"kind": "local"}, "env": {"BASE": "1"},
                                              "access": Access(owners=["u1"])})
        )

        app = FastAPI()
        register_error_handlers(app)
        app.state.storage_provider = provider
        app.state.provider_registry = object()
        app.state.secret_box = BOX
        app.state.secret_provider = StoreSecretProvider(provider, BOX)
        # The create route and the triggers endpoints resolve these from app.state; the refused writes
        # die at the check, before any of them is used.
        app.state.scheduler = object()
        app.state.event_bus = object()
        app.state.workspace_registry = object()

        @app.middleware("http")
        async def _actor(request: Request, call_next):
            raw = request.headers.get("X-Test-User")
            if raw:
                uid, role = raw.split(":")
                # The tier deps (require_user / require_admin) read the User, the checks read the actor.
                request.state.user = await provider.get_storage(User).get(uid)
                request.state.actor = Principal(type="user", id=uid, display=uid, role=role, source="local", user_id=uid)
            else:
                request.state.user = None
                request.state.actor = None
            return await call_next(request)

        for router in (
            llm_provider_router, embedding_provider_router, cross_encoder_provider_router, toolset_router,
            make_channel_provider_router(), make_channel_router(), web_search_providers_router,
            web_fetch_providers_router, artifact_storage_router, oidc_providers_router,
            provider_router, template_router, workspace_router,
            semantic_search_router, stt_providers_router, tts_providers_router,
        ):
            app.include_router(router, prefix="/v1")
        # The triggers router carries its own /v1/triggers prefix.
        app.include_router(triggers_router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            c.provider = provider
            yield c
    finally:
        await provider.aclose()


def _refused(resp: httpx.Response, *, field: str, name: str) -> None:
    """The 422 the spec pins: the RFC 7807 type, the dotted field path and the secret name in the detail."""
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["type"] == TYPE_URI, body
    assert field in body["detail"], body
    assert name in body["detail"], body


async def _not_stored(client, path: str, row_id: str) -> None:
    # An admin sees every row of these kinds: a 404 proves the write stored nothing.
    assert (await client.get(f"/v1/{path}/{row_id}", headers=_as("a1", "admin"))).status_code == 404


# ---- the admin-tier rows: an unknown name is refused at save, nothing stored -------------------------


@pytest.mark.asyncio
async def test_an_llm_provider_naming_an_unknown_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/llm_providers", headers=_as("a1", "admin"),
        json={"id": "prov1", "provider": "openresponses",
              "config": {"url": "http://localhost:9/v1", "api_key": "${secret:NO_SUCH_NAME}"},
              "limits": {"max_concurrency": 1}},
    )
    _refused(resp, field="config.api_key", name="NO_SUCH_NAME")
    await _not_stored(client, "llm_providers", "prov1")


@pytest.mark.asyncio
async def test_an_embedding_provider_naming_an_unknown_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/embedding_providers", headers=_as("a1", "admin"),
        json={"id": "emb1", "provider": "openai", "models": [{"name": "m"}],
              "config": {"url": "http://localhost:9/v1", "api_key": "${secret:NO_SUCH_NAME}"},
              "limits": {"max_concurrency": 1}},
    )
    _refused(resp, field="config.api_key", name="NO_SUCH_NAME")
    await _not_stored(client, "embedding_providers", "emb1")


@pytest.mark.asyncio
async def test_a_cross_encoder_provider_naming_an_unknown_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/cross_encoder_providers", headers=_as("a1", "admin"),
        json={"id": "ce1", "provider": "huggingface", "models": [{"name": "m"}],
              "config": {"token": "${secret:NO_SUCH_NAME}"}, "limits": {"max_concurrency": 1}},
    )
    _refused(resp, field="config.token", name="NO_SUCH_NAME")
    await _not_stored(client, "cross_encoder_providers", "ce1")


@pytest.mark.asyncio
async def test_a_channel_provider_naming_an_unknown_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/channel_providers", headers=_as("a1", "admin"),
        json={"id": "cp1", "provider": "slack",
              "config": {"app_token": "xapp-1", "bot_token": "${secret:NO_SUCH_NAME}"}},
    )
    _refused(resp, field="config.bot_token", name="NO_SUCH_NAME")
    await _not_stored(client, "channel_providers", "cp1")


@pytest.mark.asyncio
async def test_a_web_search_provider_naming_an_unknown_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/web_search_providers", headers=_as("a1", "admin"),
        json={"id": "ws1", "provider_type": "tavily", "config": {"type": "tavily", "api_key": "${secret:NO_SUCH_NAME}"}},
    )
    _refused(resp, field="config.api_key", name="NO_SUCH_NAME")
    await _not_stored(client, "web_search_providers", "ws1")


@pytest.mark.asyncio
async def test_a_web_fetch_provider_naming_an_unknown_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/web_fetch_providers", headers=_as("a1", "admin"),
        json={"id": "wf1", "provider_type": "exa", "config": {"type": "exa", "api_key": "${secret:NO_SUCH_NAME}"}},
    )
    _refused(resp, field="config.api_key", name="NO_SUCH_NAME")
    await _not_stored(client, "web_fetch_providers", "wf1")


@pytest.mark.asyncio
async def test_an_artifact_storage_provider_naming_an_unknown_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/artifact_storage_providers", headers=_as("a1", "admin"),
        json={"id": "art1", "provider": "s3",
              "config": {"bucket": "b", "region": "r", "access_key": "AKIA", "secret_key": "${secret:NO_SUCH_NAME}"}},
    )
    _refused(resp, field="config.secret_key", name="NO_SUCH_NAME")
    await _not_stored(client, "artifact_storage_providers", "art1")


@pytest.mark.asyncio
async def test_an_oidc_provider_naming_an_unknown_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/admin/oidc-providers", headers=_as("a1", "admin"),
        json={"id": "oidc1", "name": "idp",
              "discovery_url": "https://idp.example.com/.well-known/openid-configuration",
              "client_id": "cid", "client_secret": "${secret:NO_SUCH_NAME}", "enabled": False},
    )
    _refused(resp, field="client_secret", name="NO_SUCH_NAME")
    await _not_stored(client, "admin/oidc-providers", "oidc1")


@pytest.mark.asyncio
async def test_a_workspace_provider_naming_an_unknown_secret_is_refused(client) -> None:
    # The amendment surface: a Kubernetes connection's service-account token is a SecretStr credential field.
    resp = await client.post(
        "/v1/workspace_providers", headers=_as("a1", "admin"),
        json={"id": "wp2", "provider": "kubernetes",
              "config": {"kind": "kubernetes",
                         "connection": {"kind": "service_account_token",
                                        "apiserver_url": "https://127.0.0.1:6443",
                                        "ca_data": "FAKE-CA-PEM",
                                        "token": "${secret:NO_SUCH_NAME}", "namespace": "ns"},
                         "namespace": "ns", "reachability": {"kind": "in_cluster"}}},
    )
    _refused(resp, field="config.connection.token", name="NO_SUCH_NAME")
    await _not_stored(client, "workspace_providers", "wp2")


# ---- the owned rows: another user's private secret is refused -----------------------


def _search_body(ref: str) -> dict:
    return {"id": "x1", "provider": "pgvector",
            "config": {"hostname": "localhost", "database": "d", "username": "u", "password": ref}}


def _speech_body(ref: str, **extra) -> dict:
    return {"id": "x1", "provider": "openai", "default_model": "m", "limits": {"max_concurrency": 1},
            "config": {"url": "http://localhost:9/v1", "api_key": ref}, **extra}


#: path -> (the credential's dotted path, the body naming ``ref`` in it)
_ADMIN_WRITTEN = {
    "ssp": ("config.password", _search_body),
    "stt_providers": ("config.api_key", _speech_body),
    "tts_providers": ("config.api_key", lambda ref: _speech_body(ref, default_voice="v")),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(_ADMIN_WRITTEN))
async def test_a_search_or_speech_provider_write_is_checked_and_stamped(client, path: str) -> None:
    field, body = _ADMIN_WRITTEN[path]
    admin = _as("a1", "admin")
    refused = await client.post(f"/v1/{path}", headers=admin, json=body("${secret:NO_SUCH_NAME}"))
    _refused(refused, field=field, name="NO_SUCH_NAME")
    await _not_stored(client, path, "x1")

    created = await client.post(f"/v1/{path}", headers=admin, json=body("literal-value"))
    assert created.status_code == 201, created.text
    assert created.json()["secret_referrer"] is None

    refused = await client.put(f"/v1/{path}/x1", headers=admin, json=body("${secret:NO_SUCH_NAME}"))
    _refused(refused, field=field, name="NO_SUCH_NAME")

    written = await client.put(f"/v1/{path}/x1", headers=admin, json=body("${secret:MINE_KEY}"))
    assert written.status_code == 200, written.text
    assert written.json()["secret_referrer"] == "a1"


@pytest.mark.asyncio
async def test_a_toolset_referencing_another_users_private_secret_is_refused(client) -> None:
    # A public URL: below admin, an http toolset whose URL is a literal internal address is admin-only
    # (the egress door), so the reference door is the one under test here.
    resp = await client.post(
        "/v1/toolsets", headers=_as("u1"),
        json={"id": "ts1", "provider": "mcp",
              "config": {"transport": "http",
                         "config": {"url": "http://mcp.example.com/mcp",
                                    "headers": {"Authorization": REF}}}},
    )
    _refused(resp, field="config.config.headers.Authorization", name="OTHER_KEY")
    await _not_stored(client, "toolsets", "ts1")


@pytest.mark.asyncio
async def test_a_workspace_template_referencing_another_users_private_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/workspace_templates", headers=_as("u1"),
        json={"id": "tpl2", "description": "t", "provider_id": "wp1", "backend": {"kind": "local"},
              "env": {"API_KEY": REF}},
    )
    _refused(resp, field="env.API_KEY", name="OTHER_KEY")
    await _not_stored(client, "workspace_templates", "tpl2")


@pytest.mark.asyncio
async def test_a_workspace_override_referencing_another_users_private_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/workspaces", headers=_as("u1"),
        json={"id": "ws1", "template_id": "tpl1", "overrides": {"env": {"API_KEY": REF}}},
    )
    _refused(resp, field="overrides.env.API_KEY", name="OTHER_KEY")
    await _not_stored(client, "workspaces", "ws1")


@pytest.mark.asyncio
async def test_a_webhook_trigger_referencing_another_users_private_secret_is_refused(client) -> None:
    resp = await client.post(
        "/v1/triggers", headers=_as("u1"),
        json={"slug": "wh-test", "name": "Webhook", "config": {"kind": "webhook", "hmac_secret": REF}},
    )
    _refused(resp, field="config.hmac_secret", name="OTHER_KEY")
    await _not_stored(client, "triggers", "wh-test")


# ---- a usable reference is stored, not resolved ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_toolset_referencing_the_writers_own_secret_is_stored(client) -> None:
    resp = await client.post(
        "/v1/toolsets", headers=_as("a1", "admin"),
        json={"id": "ts2", "provider": "mcp",
              "config": {"transport": "stdio",
                         "config": {"command": ["python", "-m", "example"],
                                    "env": {"API_KEY": "${secret:MINE_KEY}"}}}},
    )
    assert resp.status_code == 201, resp.text
    row = await client.provider.get_storage(Toolset).get("ts2")
    assert row.config.config.env["API_KEY"].get_secret_value() == "${secret:MINE_KEY}"


@pytest.mark.asyncio
async def test_a_workspace_template_referencing_the_writers_own_secret_is_stored(client) -> None:
    resp = await client.post(
        "/v1/workspace_templates", headers=_as("u1"),
        json={"id": "tpl3", "description": "t", "provider_id": "wp1", "backend": {"kind": "local"},
              "env": {"API_KEY": "${secret:MINE_KEY}"}},
    )
    assert resp.status_code == 201, resp.text
    row = await client.provider.get_storage(WorkspaceTemplate).get("tpl3")
    assert row.env["API_KEY"].get_secret_value() == "${secret:MINE_KEY}"


@pytest.mark.asyncio
async def test_a_webhook_trigger_referencing_the_writers_own_secret_is_stored(client) -> None:
    resp = await client.post(
        "/v1/triggers", headers=_as("u1"),
        json={"slug": "wh-own", "name": "Webhook", "config": {"kind": "webhook", "hmac_secret": "${secret:MINE_KEY}"}},
    )
    assert resp.status_code == 201, resp.text
