"""Model probes resolve ${secret:NAME} credentials before they reach the upstream.

Spec 2.4: a provider credential field may hold ``${secret:NAME}``. Every registry build
resolves the reference (the registry's ``get_*``, spec 5.3 as the row's recorded referrer);
the model-probe endpoints of the provider router skip the registry and sent the placeholder
literally as the bearer: the saved LLM probe answered the gateway's 401 and stamped
``last_probe_ok=false``, and the draft probes probed the upstream with ``Bearer ${secret:...}``.

The real routes, driven against stub upstreams (respx): nothing here reaches a real gateway
or the real Hugging Face Hub. The saved probe resolves the reference as the referrer the row
recorded (the registry's own shape); the draft probes resolve it as the person making the
request. A name the resolving identity may not use is the probe's own error (naming the
secret): nothing is sent upstream, and the resolved value never reaches the answer.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx
from fastapi import Depends, FastAPI, Request
from httpx import ASGITransport
from pydantic import SecretStr

from primer.api.deps import require_admin
from primer.api.errors import register_error_handlers
from primer.api.registries import ProviderRegistry
from primer.api.routers.providers import (
    cross_encoder_provider_types_router,
    embedding_provider_router,
    embedding_provider_types_router,
    llm_provider_router,
)
from primer.common.secret_box import SecretBox
from primer.model.access import Access
from primer.model.model_profile import ModelProfileConfig
from primer.model.principal import Principal
from primer.model.provider import (
    LLMProvider,
    LLMProviderType,
    Limits,
    OpenChatConfig,
    SqliteConfig,
)
from primer.model.secret import Secret
from primer.model.user import User
from primer.model_profile import ResolvedModel
from primer.secret.store import StoreSecretProvider
from primer.storage.sqlite import SqliteStorageProvider

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
KEY = "real-gateway-key-42"
REF = "${secret:GW_KEY}"
GW = "http://gw.test/v1"
ADMIN_ID = "u-admin"
EVE_ID = "u-eve"
CAROL_ID = "u-carol"
HF_HUB = "http://hub.test"
HF_MODEL = "ns/probe-model"


def _llm_row(referrer: str) -> LLMProvider:
    return LLMProvider(
        id="p-gw",
        provider=LLMProviderType.OPENCHAT,
        models=[
            ResolvedModel(
                profile_id="prof",
                provider_id="p-gw",
                model_name="gw-model-1",
                context_length=1000,
                config=ModelProfileConfig(),
            )
        ],
        config=OpenChatConfig(url=GW, api_key=SecretStr(REF)),
        limits=Limits(max_concurrency=4),
        secret_referrer=referrer,
    )


@pytest.fixture
async def probe_app(tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    """The real provider routers over real storage, with the real StoreSecretProvider wired
    (the lightweight test app leaves it unwired). ``X-Test-User: <uid>:<role>`` carries the
    actor, the way ``test_secret_reference_write_surfaces`` does."""
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "probe.sqlite"))
    await provider.initialize()
    try:
        users = provider.get_storage(User)
        for uid, name, role in (
            (ADMIN_ID, "admin", "admin"),
            (EVE_ID, "eve", "user"),
            (CAROL_ID, "carol", "user"),
        ):
            await users.create(
                User(
                    id=uid, username=name, password_hash=None,
                    created_at=datetime.now(UTC), role=role, disabled=False,
                )
            )
        secret_provider = StoreSecretProvider(provider, BOX)
        app = FastAPI()
        register_error_handlers(app)
        app.state.storage_provider = provider
        app.state.provider_registry = ProviderRegistry(
            provider, secret_provider=secret_provider,
        )
        app.state.secret_box = BOX
        app.state.secret_provider = secret_provider

        @app.middleware("http")
        async def _actor(request: Request, call_next):
            raw = request.headers.get("X-Test-User")
            if raw:
                uid, role = raw.split(":")
                request.state.user = await users.get(uid)
                request.state.actor = Principal(
                    type="user", id=uid, display=uid, role=role,
                    source="local", user_id=uid,
                )
            else:
                request.state.user = None
                request.state.actor = None
            return await call_next(request)

        for router in (
            llm_provider_router,
            embedding_provider_router,
            embedding_provider_types_router,
            cross_encoder_provider_types_router,
        ):
            app.include_router(
                router, prefix="/v1", dependencies=[Depends(require_admin)],
            )

        client = httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://t",
        )
        client.headers["X-Test-User"] = f"{ADMIN_ID}:admin"
        try:
            yield SimpleNamespace(client=client, storage=provider)
        finally:
            await client.aclose()
    finally:
        await provider.aclose()


async def _plant_secret(probe_app: SimpleNamespace, *, owner: str) -> None:
    await probe_app.storage.get_storage(Secret).create(
        Secret(
            name="GW_KEY",
            description="planted by the probe test",
            value=SecretStr(BOX.encrypt(KEY)),
            access=Access(owners=[owner]),
        )
    )


def _models_stub() -> "respx.Route":
    return respx.get(f"{GW}/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "gw-model-1"}]}),
    )


# ---- the saved LLM probe ----------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_saved_llm_probe_resolves_the_reference_and_stamps_ok(probe_app) -> None:
    await _plant_secret(probe_app, owner=EVE_ID)
    await probe_app.storage.get_storage(LLMProvider).create(_llm_row(ADMIN_ID))
    route = _models_stub()

    r = await probe_app.client.get("/v1/llm_providers/p-gw/discovered_models")

    assert r.status_code == 200, r.text
    assert r.json() == {"models": [{"name": "gw-model-1"}]}
    sent = route.calls.last.request.headers["Authorization"]
    assert sent == f"Bearer {KEY}", "the probe authenticates with the resolved key, not the placeholder"
    assert "${secret:" not in sent
    assert KEY not in r.text
    row = await probe_app.storage.get_storage(LLMProvider).get("p-gw")
    assert row.last_probe_ok is True and row.last_error is None


@pytest.mark.asyncio
@respx.mock
async def test_saved_llm_probe_a_referrer_without_access_fails_closed_naming_the_secret(probe_app) -> None:
    """The row's referrer holds no level on the secret: the probe answers the resolution's
    error (naming the secret) instead of the upstream's 401, and the upstream is never called."""
    await _plant_secret(probe_app, owner=CAROL_ID)
    await probe_app.storage.get_storage(LLMProvider).create(_llm_row(EVE_ID))
    route = _models_stub()

    r = await probe_app.client.get("/v1/llm_providers/p-gw/discovered_models")

    assert r.status_code == 503, r.text
    assert "GW_KEY" in r.text
    assert route.call_count == 0, "a refused reference never reaches the upstream"
    row = await probe_app.storage.get_storage(LLMProvider).get("p-gw")
    assert row.last_probe_ok is False
    assert "GW_KEY" in row.last_error
    assert KEY not in r.text


@pytest.mark.asyncio
@respx.mock
async def test_saved_llm_probe_a_disabled_referrer_fails_closed_naming_the_secret(probe_app) -> None:
    """The referrer wrote the row and was disabled after: the LIVE user row decides (spec
    5.3), so the probe fails closed even though the referrer owned the secret."""
    await _plant_secret(probe_app, owner=EVE_ID)
    await probe_app.storage.get_storage(LLMProvider).create(_llm_row(EVE_ID))
    users = probe_app.storage.get_storage(User)
    eve = await users.get(EVE_ID)
    await users.update(eve.model_copy(update={"disabled": True}))
    route = _models_stub()

    r = await probe_app.client.get("/v1/llm_providers/p-gw/discovered_models")

    assert r.status_code == 503, r.text
    assert "disabled" in r.text and "GW_KEY" in r.text
    assert route.call_count == 0
    row = await probe_app.storage.get_storage(LLMProvider).get("p-gw")
    assert row.last_probe_ok is False and "GW_KEY" in row.last_error


# ---- the draft LLM probe ----------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_draft_llm_probe_resolves_with_the_caller(probe_app) -> None:
    await _plant_secret(probe_app, owner=EVE_ID)
    route = _models_stub()

    r = await probe_app.client.post(
        "/v1/llm_providers/_discover_models",
        json={"provider": "openchat", "config": {"url": GW, "api_key": REF}},
    )

    assert r.status_code == 200, r.text
    assert r.json() == {"models": [{"name": "gw-model-1"}]}
    sent = route.calls.last.request.headers["Authorization"]
    assert sent == f"Bearer {KEY}", "the draft resolves the reference as the caller, not a literal send"
    assert "${secret:" not in sent
    assert KEY not in r.text


@pytest.mark.asyncio
@respx.mock
async def test_draft_llm_probe_a_refused_reference_names_the_secret_and_sends_nothing(probe_app) -> None:
    route = _models_stub()

    r = await probe_app.client.post(
        "/v1/llm_providers/_discover_models",
        json={"provider": "openchat", "config": {"url": GW, "api_key": "${secret:NOPE}"}},
    )

    assert r.status_code == 503, r.text
    assert "NOPE" in r.text
    assert route.call_count == 0, "a refused reference never reaches the upstream"


# ---- the draft embedding probe ----------------------------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_draft_embedding_probe_resolves_with_the_caller(probe_app) -> None:
    await _plant_secret(probe_app, owner=EVE_ID)
    route = _models_stub()

    r = await probe_app.client.post(
        "/v1/embedding_providers/_test",
        json={"provider": "openai", "config": {"url": GW, "api_key": REF}},
    )

    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "models": ["gw-model-1"]}
    sent = route.calls.last.request.headers["Authorization"]
    assert sent == f"Bearer {KEY}"
    assert "${secret:" not in sent
    assert KEY not in r.text


@pytest.mark.asyncio
@respx.mock
async def test_draft_embedding_probe_a_refused_reference_names_the_secret_and_sends_nothing(probe_app) -> None:
    route = _models_stub()

    r = await probe_app.client.post(
        "/v1/embedding_providers/_test",
        json={"provider": "openai", "config": {"url": GW, "api_key": "${secret:NOPE}"}},
    )

    assert r.status_code == 503, r.text
    assert "NOPE" in r.text
    assert route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_draft_embedding_discover_models_resolves_with_the_caller(probe_app) -> None:
    """The ``_discover_models`` mirror (the console's Fetch Models before
    saving) resolves the typed reference as the caller too, not a literal send."""
    await _plant_secret(probe_app, owner=EVE_ID)
    route = _models_stub()

    r = await probe_app.client.post(
        "/v1/embedding_providers/_discover_models",
        json={"provider": "openai", "config": {"url": GW, "api_key": REF}},
    )

    assert r.status_code == 200, r.text
    assert r.json() == {"models": [{"name": "gw-model-1"}]}
    sent = route.calls.last.request.headers["Authorization"]
    assert sent == f"Bearer {KEY}"
    assert "${secret:" not in sent
    assert KEY not in r.text


# ---- the draft cross-encoder probe (the Hub check's token is a real upstream send) --------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_draft_cross_encoder_probe_resolves_the_hub_token(probe_app, monkeypatch) -> None:
    monkeypatch.setenv("HF_ENDPOINT", HF_HUB)
    await _plant_secret(probe_app, owner=EVE_ID)
    route = respx.get(f"{HF_HUB}/api/models/{HF_MODEL}/auth-check").mock(
        return_value=httpx.Response(200),
    )

    r = await probe_app.client.post(
        "/v1/cross_encoder_providers/_test",
        json={
            "provider": "huggingface",
            "config": {"token": REF},
            "models": [{"name": HF_MODEL}],
        },
    )

    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    sent = route.calls.last.request.headers["Authorization"]
    assert sent == f"Bearer {KEY}", "the Hub check authenticates with the resolved token, not the placeholder"
    assert "${secret:" not in sent
    assert KEY not in r.text
