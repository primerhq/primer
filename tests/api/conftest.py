"""Shared fixtures for the FastAPI test suite."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from functools import partial

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport

from primer.api.registries import ProviderRegistry
from primer.api.routers import auth as auth_router
from primer.auth.throttle import LoginThrottle
from tests._support.app import create_test_app

# Re-export the shared storage helpers so existing imports from this
# module continue to work.
from tests.conftest import (  # noqa: F401
    _FakeStorageProvider,
    _InMemoryStorage,
)


@pytest.fixture
def fake_provider_registry(
    fake_storage_provider: _FakeStorageProvider,
) -> ProviderRegistry:
    return ProviderRegistry(
        fake_storage_provider,  # type: ignore[arg-type]
        llm_factory=lambda p: object(),  # type: ignore[arg-type]
        embedder_factory=lambda p: object(),  # type: ignore[arg-type]
        cross_encoder_factory=lambda p: object(),  # type: ignore[arg-type]
        toolset_factory=lambda p: object(),  # type: ignore[arg-type]
    )


@pytest_asyncio.fixture
async def app(
    fake_storage_provider: _FakeStorageProvider,
    fake_provider_registry: ProviderRegistry,
) -> AsyncIterator[FastAPI]:
    _app = create_test_app(
        storage_provider=fake_storage_provider,  # type: ignore[arg-type]
        provider_registry=fake_provider_registry,
    )
    # Seed the reserved default object store provider (parity with the lifespan).
    if getattr(_app.state, "seed_artifact_default", None) is not None:
        await _app.state.seed_artifact_default()

    # Bootstrap web-search reserved rows (DDG provider + active config
    # singleton) at test startup. Matches the production lifespan.
    from primer.api.app import _bootstrap_web_search
    await _bootstrap_web_search(fake_storage_provider)

    # Construct the web-search registry + service from the bootstrapped rows.
    from primer.api.registries.web_search_registry import (
        WebSearchRegistry,
        default_web_search_factory,
    )
    from primer.model.web_search import (
        ActiveWebSearchConfig,
        WebSearchProvider,
    )
    from primer.web_search.service import WebSearchService

    ws_registry = WebSearchRegistry(
        storage=fake_storage_provider.get_storage(WebSearchProvider),
        factory=default_web_search_factory,
    )
    ws_service = WebSearchService(
        registry=ws_registry,
        active_config_storage=fake_storage_provider.get_storage(
            ActiveWebSearchConfig
        ),
    )
    _app.state.web_search_registry = ws_registry
    _app.state.web_search_service = ws_service

    # Bootstrap web-fetch reserved rows (LOCAL provider + active config
    # singleton) at test startup. Matches the production lifespan.
    from primer.api.app import _bootstrap_web_fetch
    await _bootstrap_web_fetch(fake_storage_provider)

    # Run the S5 ensure pass (parity with the lifespan). Supersedes the
    # standalone system-collection regeneration: the pass ends with it.
    from primer.bootstrap.seed import run_ensure_pass
    await run_ensure_pass(
        fake_storage_provider,
        workspace_registry=_app.state.workspace_registry,
        toolset_providers={
            "system": _app.state.system_toolset,
            "crud": _app.state.crud_toolset,
        },
    )

    # Construct the web-fetch registry + service from the bootstrapped rows.
    from primer.api.registries.web_fetch_registry import (
        WebFetchRegistry,
        default_web_fetch_factory,
    )
    from primer.model.web_fetch import (
        ActiveWebFetchConfig,
        WebFetchProvider,
    )
    from primer.web_fetch.service import WebFetchService

    wf_registry = WebFetchRegistry(
        storage=fake_storage_provider.get_storage(WebFetchProvider),
        factory=default_web_fetch_factory,
    )
    wf_service = WebFetchService(
        registry=wf_registry,
        active_config_storage=fake_storage_provider.get_storage(
            ActiveWebFetchConfig
        ),
    )
    _app.state.web_fetch_registry = wf_registry
    _app.state.web_fetch_service = wf_service
    from primer.api.registries.speech_registry import (
        SpeechRegistry,
        default_stt_factory,
        default_tts_factory,
    )
    from primer.model.provider import (
        SpeechToTextProvider as _STT,
        TextToSpeechProvider as _TTS,
    )

    _app.state.stt_registry = SpeechRegistry(
        storage=fake_storage_provider.get_storage(_STT),
        factory=default_stt_factory,
        label="stt",
    )
    _app.state.tts_registry = SpeechRegistry(
        storage=fake_storage_provider.get_storage(_TTS),
        factory=default_tts_factory,
        label="tts",
    )

    # Start the worker pool if the app was built with one.
    if getattr(_app.state, "start_worker_pool", None) is not None:
        await _app.state.start_worker_pool()

    # Start the MCP /v1/mcp mount so tests that hit the endpoint
    # see the real auth gate + session manager surface.
    if getattr(_app.state, "start_mcp_mount", None) is not None:
        await _app.state.start_mcp_mount()

    try:
        yield _app
    finally:
        # Stop the MCP mount first - its anyio task group depends on
        # the asyncio loop being alive. Both stops are always attempted,
        # but a failure is RAISED, never swallowed: a swallowed MCP
        # teardown error hid a cross-task anyio exit that pinned every
        # finished app for the life of the process (see
        # test_app_fixture_does_not_pin_apps.py).
        teardown_errors: list[Exception] = []
        for stop_name in ("stop_mcp_mount", "stop_worker_pool"):
            stop = getattr(_app.state, stop_name, None)
            if stop is None:
                continue
            try:
                await stop()
            except Exception as exc:
                teardown_errors.append(exc)
        if teardown_errors:
            raise teardown_errors[0]


@pytest.fixture
async def raw_client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """Plain HTTP client with no auto-authentication.

    Use this from auth-focused tests that need to exercise the
    unauthenticated and first-boot code paths.
    """
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client with an auto-registered + logged-in test user.

    Almost every existing test pre-dates auth; rather than make each
    one log in, the fixture registers a default user and yields a
    client that already carries the signed session cookie. Auth-
    focused tests should depend on ``raw_client`` instead.
    """
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        # Best-effort register; ignore 409 if a prior test already
        # created the user (per-test storage reset means this is
        # almost always the first call).
        try:
            await c.post(
                "/v1/auth/register",
                json={"username": "testuser", "password": "testpassword"},
            )
        except Exception:
            pass
        yield c


@pytest.fixture
def still_login_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sign-in limits run on a clock that stands still, so a 2 second lock cannot run out on a slow machine."""
    monkeypatch.setattr(auth_router, "LoginThrottle", partial(LoginThrottle, clock=lambda: 100.0))


__all__ = [
    "_FakeStorageProvider",
    "_InMemoryStorage",
]


@pytest.fixture
def pr(sp) -> ProviderRegistry:
    return ProviderRegistry(
        sp,  # type: ignore[arg-type]
        llm_factory=lambda p: object(),
        embedder_factory=lambda p: object(),
        cross_encoder_factory=lambda p: object(),
        toolset_factory=lambda t: object(),
    )
