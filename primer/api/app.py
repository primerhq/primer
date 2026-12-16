"""FastAPI app factory + lifespan handler.

This module is a thin facade over the focused submodules the app was
split into for maintainability:

* :mod:`primer.api._app_bootstrap` - first-boot bootstrap helpers +
  storage-provider construction.
* :mod:`primer.api._app_lifespan` - the production lifespan handler.
* :mod:`primer.api._app_routes` - router registration.
* :mod:`primer.api._app_middleware` - middleware, static mounts, and
  route-installer helpers.
* :mod:`primer.api._app_mcp` - the /v1/mcp mount + auth gate.

The factories (:func:`create_app`, :func:`create_test_app`) live here.
Every symbol previously importable from ``primer.api.app`` is re-exported
below so external call sites keep working unchanged.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from fastapi import FastAPI

from primer.api.config import AppConfig, RequestLimitsConfig
from primer.api.errors import register_error_handlers
from primer.api.registries import (
    ProviderRegistry,
    SemanticSearchRegistry,
    WorkspaceRegistry,
)
from primer.api.version import API_VERSION, APP_VERSION
from primer.api.route_tools import build_generated_route_toolsets
from primer.api.registries.provider_registry import register_generated_api_toolset_ids

# Importing these modules registers each channel adapter factory with
# primer.channel.factory. Each platform SDK ships in the optional
# ``channels`` extra, so a slim install may not have it; when a platform
# package is absent we skip registering it, and ``build_adapter`` raises a
# clear ConfigError if a Channel row later names that uninstalled provider.
for _channel_factory_mod in (
    "primer.channel.slack.factory",
    "primer.channel.telegram.factory",
    "primer.channel.discord.factory",
):
    try:
        importlib.import_module(_channel_factory_mod)
    except ModuleNotFoundError:
        logging.getLogger(__name__).debug(
            "channel platform not installed; skipping registration: %s",
            _channel_factory_mod,
        )
from primer.model.scheduler import RuntimeMode
from primer.toolset.misc import build_misc_toolset
from primer.toolset.system import build_system_toolset
from primer.toolset.canvas import build_canvas_toolset
from primer.toolset.crud import build_crud_toolset
from primer.toolset.workspace_ext import build_workspace_ext_toolset
from primer.toolset.web import build_web_toolset
from primer.toolset.workspaces import build_workspaces_toolset
from primer.toolset.collections import build_collections_toolset
from primer.toolset.trigger import build_trigger_toolset_provider

# --- Facade re-exports -------------------------------------------------
# Everything below was previously defined inline in this module. The
# definitions moved into focused submodules; re-exporting them here keeps
# the public ``from primer.api.app import X`` surface byte-stable.
from primer.api._app_bootstrap import (
    _bootstrap_web_fetch,
    _bootstrap_web_search,
    _build_storage_provider,
)
from primer.api._app_lifespan import _make_lifespan
from primer.api._app_mcp import (
    _make_mcp_auth_gate,
    _mcp_send_simple_response,
    _start_mcp_mount,
)
from primer.api._app_middleware import (
    _CachingStaticFiles,
    _CONSOLE_CSP,
    _CONSOLE_NEXT_CSP,
    _GZipExceptMcp,
    _UI_DIR,
    _resolve_ui_dir,
    _resolve_ui_next_dir,
    _install_auth_middleware,
    _install_console_csp,
    _install_jsx_bundle,
    _install_request_id,
    _install_root_redirect,
    _install_security_headers,
    _mount_console,
    _mount_console_next,
    _mount_metrics,
)
from primer.api._app_routes import _mount_routers
from primer.api.middleware.body_limit import BodySizeLimitMiddleware, body_limit_options


if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)


def create_app(config: AppConfig) -> FastAPI:
    """Production factory: builds the app + wires the lifespan handler."""
    # The API and the worker both boot through here: the message writers' write bound is a deployment setting (ticket 01a11b58).
    from primer.session.persistence import configure_write_timeout

    configure_write_timeout(config.session_message_write_timeout_seconds)

    # Disable Swagger / ReDoc UIs unless the operator opts back in via
    # the log_level=debug setting; the OpenAPI JSON stays under the
    # /v1/ prefix to match the rest of the versioned API surface.
    # Swagger + ReDoc are always mounted: the API itself is exposed
    # regardless of log_level, so hiding the doc surface is security
    # theater and breaks the console's "View OpenAPI" affordance.
    app = FastAPI(
        title="Primer Microagents Framework API",
        version=APP_VERSION,
        lifespan=_make_lifespan(config),
        contact={"name": "primer"},
        openapi_url=f"/{API_VERSION}/openapi.json",
        docs_url=f"/{API_VERSION}/docs",
        redoc_url=f"/{API_VERSION}/redoc",
    )
    # Gzip body for >=1KB responses. Negligible CPU for static UI
    # assets (~700 KB total → ~120 KB on the wire), bypasses tiny
    # JSON envelopes, and skips WebSockets entirely (different ASGI
    # scope). Binary downloads (application/octet-stream) pass through
    # with a small CPU hit but no corruption.
    app.add_middleware(_GZipExceptMcp, minimum_size=1024)
    # Inside the security-header and request-id middleware, so a 413 for an oversized body (FS-05)
    # still carries both; outside the routes, so it runs before FastAPI buffers the body.
    app.add_middleware(BodySizeLimitMiddleware, **body_limit_options(config.limits))
    _install_security_headers(app)
    _install_console_csp(app)
    _install_request_id(app)
    _install_auth_middleware(app)
    _mount_routers(app, runtime_mode=config.runtime_mode)
    # JSX bundle route MUST be registered before the /console static
    # mount so it wins the route match for /console/_app.js.
    _install_jsx_bundle(app, docs_url=config.docs_url)
    _mount_console(app)
    # The console-next SPA is mounted in parallel with the legacy /console;
    # its config.json route must be registered before the static mount so it
    # wins the match for /console-next/config.json.
    _mount_console_next(app, docs_url=config.docs_url)
    _mount_metrics(app, config)
    _install_root_redirect(app)
    register_error_handlers(app)
    generated = build_generated_route_toolsets(
        app,
        publish_default_gates=True,
        _stable_route_graph=True,
    )
    register_generated_api_toolset_ids(set(generated.providers))
    app.state.generated_route_toolsets = generated
    return app


def create_test_app(
    *,
    storage_provider: "StorageProvider",
    provider_registry: ProviderRegistry,
    workspace_registry: WorkspaceRegistry | None = None,
    system_toolset=None,
    workspaces_toolset=None,
    misc_toolset=None,
    web_toolset=None,
    start_chat_worker: bool = False,
) -> FastAPI:
    """Test factory: skips the lifespan; stashes pre-built dependencies.

    If any of ``system_toolset``, ``workspace_registry``,
    ``workspaces_toolset``, or ``misc_toolset`` is omitted the factory
    builds one against the supplied registries — the same wiring the
    production lifespan performs. Pass an explicit instance to inject
    a stub.
    """
    app = FastAPI(
        title="Primer Microagents Framework API (test)",
        version=APP_VERSION,
        contact={"name": "primer"},
    )
    app.add_middleware(BodySizeLimitMiddleware, **body_limit_options(RequestLimitsConfig()))
    _install_request_id(app)
    _install_auth_middleware(app)
    from primer.common.secret_box import SecretBox
    from primer.toolset.oauth.service import ToolsetOAuthService

    # The secrets write surfaces seal with this box; the test key material matches
    # the box the model and store tests use.
    test_secret_box = SecretBox.from_key_material("test-encryption-key-0123456789")
    app.state.secret_box = test_secret_box
    mcp_oauth = ToolsetOAuthService(
        storage_provider=storage_provider,
        secret_box=test_secret_box,
    )
    # secret_provider omitted: this lightweight app path does not wire
    # secret-sourced file mounts (they raise a clear error if declared).
    if workspace_registry is None:
        workspace_registry = WorkspaceRegistry(storage_provider)
    # Wire the SemanticSearchRegistry so /v1/ssp endpoints work in tests.
    from primer.model.provider import SemanticSearchProvider
    _test_ssp_registry = SemanticSearchRegistry(
        storage=storage_provider.get_storage(SemanticSearchProvider),
        factory=lambda row: object(),  # type: ignore[arg-type]
    )
    from primer.agent.approval import ApprovalResolver as _AR
    from primer.model.tool_approval import ToolApprovalPolicy as _TAP
    _test_approval_resolver = _AR(
        storage=storage_provider.get_storage(_TAP),
    )
    app.state.approval_resolver = _test_approval_resolver
    # Artifact storage registry (parity with the lifespan, which builds it before the system toolset too): the toolset takes it so a tool edit of an
    # artifact-storage provider evicts the cached store. The reserved default is seeded below.
    from primer.api.registries.artifact_storage_registry import (
        DEFAULT_ARTIFACT_PROVIDER_ID as _ART_DEFAULT,
        ArtifactStorageRegistry as _ArtReg,
    )
    from primer.model.provider import ArtifactStorageProvider as _ASP
    _art_storage = storage_provider.get_storage(_ASP)
    _test_artifact_registry = _ArtReg(storage=_art_storage, storage_provider=storage_provider)
    # Channel subsystem — registry + dispatcher for test fixtures.
    from primer.api.registries.channel_registry import ChannelRegistry as _CR
    from primer.channel.dispatcher import ChannelDispatcher as _CD
    from primer.channel.inbox import ChannelInbox as _CI
    from primer.model.channel import (
        Channel as _Channel,
        ChannelProvider as _ChannelProvider,
    )
    _test_channel_inbox = _CI(event_bus=None)
    _test_channel_registry = _CR(
        channel_storage=storage_provider.get_storage(_Channel),
        channel_provider_storage=storage_provider.get_storage(_ChannelProvider),
        inbox=_test_channel_inbox,
        storage_provider=storage_provider,
    )
    _test_channel_dispatcher = _CD(registry=_test_channel_registry)
    app.state.channel_inbox = _test_channel_inbox
    app.state.channel_registry = _test_channel_registry
    app.state.channel_dispatcher = _test_channel_dispatcher
    from primer.knowledge.indexing_jobs import IndexingJobs

    # One registry shared by the enable routes and the system toolset (parity with the lifespan).
    _test_indexing_jobs = IndexingJobs()
    if system_toolset is None:
        system_toolset = build_system_toolset(
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            semantic_search_registry=_test_ssp_registry,
            indexing_jobs=_test_indexing_jobs,
            workspace_registry=workspace_registry,
            # Same sharing invariant as the real lifespan (01a06610).
            approval_resolver=_test_approval_resolver,
            artifact_storage_registry=_test_artifact_registry,
            channel_registry=_test_channel_registry,
            mcp_oauth=mcp_oauth,
            secret_box=test_secret_box,
        )
    if workspaces_toolset is None:
        # The test factory builds its scheduler/event_bus/claim_engine
        # later (and only conditionally), so the session tools degrade to
        # an ``unavailable`` error here. Tests that exercise them inject a
        # pre-built ``workspaces_toolset`` instead.
        workspaces_toolset = build_workspaces_toolset(
            storage_provider=storage_provider,
            workspace_registry=workspace_registry,
            scheduler=None,
            claim_engine=None,
            event_bus=None,
        )
    if misc_toolset is None:
        misc_toolset = build_misc_toolset()
    if web_toolset is None:
        # Build a real WebSearchService over the test storage so the
        # web-search tool can dispatch in tests. Note: tests that
        # exercise the tool end-to-end must seed the active-config row
        # and at least one provider; tests that don't will see
        # WebSearchProviderError surfaced as a tool error envelope.
        from primer.api.registries.web_search_registry import (
            WebSearchRegistry as _WSR,
            default_web_search_factory as _default_factory,
        )
        from primer.model.web_search import (
            ActiveWebSearchConfig as _ActiveCfg,
            WebSearchProvider as _WSP,
        )
        from primer.web_search.service import WebSearchService as _WSS
        _test_ws_registry = _WSR(
            storage=storage_provider.get_storage(_WSP),
            factory=_default_factory,
        )
        _test_ws_service = _WSS(
            registry=_test_ws_registry,
            active_config_storage=storage_provider.get_storage(_ActiveCfg),
        )
        app.state.web_search_registry = _test_ws_registry
        app.state.web_search_service = _test_ws_service
        from primer.api.registries.web_fetch_registry import (
            WebFetchRegistry as _WFR,
            default_web_fetch_factory as _default_wf_factory,
        )
        from primer.model.web_fetch import (
            ActiveWebFetchConfig as _ActiveWFCfg,
            WebFetchProvider as _WFP,
        )
        from primer.web_fetch.service import WebFetchService as _WFS
        _test_wf_registry = _WFR(
            storage=storage_provider.get_storage(_WFP),
            factory=_default_wf_factory,
        )
        _test_wf_service = _WFS(
            registry=_test_wf_registry,
            active_config_storage=storage_provider.get_storage(_ActiveWFCfg),
        )
        app.state.web_fetch_registry = _test_wf_registry
        app.state.web_fetch_service = _test_wf_service
        from primer.api.registries.speech_registry import (
            SpeechRegistry,
            default_stt_factory,
            default_tts_factory,
        )
        from primer.model.provider import (
            SpeechToTextProvider as _STT,
            TextToSpeechProvider as _TTS,
        )

        app.state.stt_registry = SpeechRegistry(
            storage=storage_provider.get_storage(_STT),
            factory=default_stt_factory,
            label="stt",
        )
        app.state.tts_registry = SpeechRegistry(
            storage=storage_provider.get_storage(_TTS),
            factory=default_tts_factory,
            label="tts",
        )
        web_toolset = build_web_toolset(
            web_search_service=_test_ws_service,
            web_fetch_service=_test_wf_service,
            workspace_registry=workspace_registry,
        )
    # Always-on workspace_ext toolset (workspace-only yielding tools).
    workspace_ext_toolset = build_workspace_ext_toolset(
        storage_provider=storage_provider,
    )
    # Always-on crud toolset (platform construction). No claim engine or
    # event bus in the test app, matching how build_workspaces_toolset
    # degrades here.
    crud_toolset = build_crud_toolset(
        storage_provider=storage_provider,
        claim_engine=None,
        event_bus=None,
        provider_registry=provider_registry,
    )
    # Always-on canvas toolset (pivot P5): the agent's door to the session canvas. No event bus in the test app (the canvas frame and the
    # record ticks are skipped; the canvas itself, its events and its records work the same).
    canvas_toolset = build_canvas_toolset(
        storage_provider=storage_provider,
        event_bus=None,
        workspace_registry=workspace_registry,
    )
    # Always-on diagnostics toolset (self-repair, spec 5.1 to 5.5): the same
    # wiring the lifespan performs, over the test app's default config. The
    # patch store gets the lifespan's default (a real store over this
    # process's data dir) so the self_repair routes and the tools agree;
    # tests that need their own store swap app.state.self_repair_patch_store.
    from primer.api.config import AppConfig as _DiagAppConfig
    from primer.diagnostics.installation import data_dir as _data_dir
    from primer.diagnostics.patches import PatchStore as _PatchStore
    from primer.toolset.diagnostics import build_diagnostics_toolset

    import primer as _primer
    from pathlib import Path as _Path

    _diagnostics_config = _DiagAppConfig()
    app.state.self_repair_patch_store = _PatchStore(
        _Path(_primer.__file__).parent,
        _data_dir(_diagnostics_config) / "self-repair" / "patches",
    )
    diagnostics_toolset = build_diagnostics_toolset(
        config=_diagnostics_config,
        storage_provider=storage_provider,
        workspace_registry=workspace_registry,
        patch_store=app.state.self_repair_patch_store,
    )
    # Always-on collections toolset (document-tree navigation): the test
    # ssp registry's stub factory degrades indexing, like the web
    # toolset's stub above. Guarded because build_collections_toolset
    # calls get_content_store() at build time, which the _SP stubs passed
    # into create_test_app lack; left unregistered, the seed helper
    # (builtin_toolset_providers) logs and skips the id.
    if hasattr(storage_provider, "get_content_store"):
        collections_toolset = build_collections_toolset(
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            semantic_search_registry=_test_ssp_registry,
        )
        provider_registry._collections_toolset_provider = collections_toolset  # noqa: SLF001
    # Always-on trigger toolset. No event bus or claim
    # engine in the test app; it tolerates that (the lifespan builds
    # it after the bus exists, so its session tools capture it).
    # The in-memory scheduler, event bus and (with a worker) claim engine that app.state carries below: trigger__fire_now dispatches with the
    # same collaborators as the REST fire_now route, which reads them from app.state.
    from primer.bus.in_memory import InMemoryEventBus
    from primer.scheduler.in_memory import InMemoryScheduler
    _test_scheduler = InMemoryScheduler(storage_provider=storage_provider)
    _test_event_bus = InMemoryEventBus()
    _claim_engine = None
    if start_chat_worker:
        from primer.claim.factory import ClaimEngineFactory as _CEF
        _claim_engine = _CEF.create(
            storage_provider=storage_provider,
            event_bus=_test_event_bus,
            workspace_registry=workspace_registry,
        )
    trigger_toolset = build_trigger_toolset_provider(
        storage_provider=storage_provider,
        claim_engine=_claim_engine,
        event_bus=_test_event_bus,
        scheduler=_test_scheduler,
        workspace_registry=workspace_registry,
    )
    provider_registry._system_toolset_provider = system_toolset  # noqa: SLF001
    provider_registry._workspaces_toolset_provider = workspaces_toolset  # noqa: SLF001
    provider_registry._misc_toolset_provider = misc_toolset  # noqa: SLF001
    provider_registry._web_toolset_provider = web_toolset  # noqa: SLF001
    provider_registry._trigger_toolset_provider = trigger_toolset  # noqa: SLF001
    provider_registry._workspace_ext_toolset_provider = (  # noqa: SLF001
        workspace_ext_toolset
    )
    provider_registry._crud_toolset_provider = crud_toolset  # noqa: SLF001
    provider_registry._canvas_toolset_provider = canvas_toolset  # noqa: SLF001
    provider_registry._diagnostics_toolset_provider = diagnostics_toolset  # noqa: SLF001
    app.state.storage_provider = storage_provider
    app.state.provider_registry = provider_registry
    app.state.mcp_oauth = mcp_oauth
    app.state.workspace_registry = workspace_registry
    app.state.system_toolset = system_toolset
    app.state.workspaces_toolset = workspaces_toolset
    app.state.misc_toolset = misc_toolset
    app.state.web_toolset = web_toolset
    app.state.workspace_ext_toolset = workspace_ext_toolset
    app.state.crud_toolset = crud_toolset
    app.state.canvas_toolset = canvas_toolset
    app.state.semantic_search_registry = _test_ssp_registry
    # Parity with the lifespan; the enable routes and the system toolset share this registry.
    app.state.indexing_jobs = _test_indexing_jobs
    # Artifact storage registry + reserved default (parity with the lifespan); the registry was built above, before the system toolset.
    app.state.artifact_storage_registry = _test_artifact_registry

    async def _seed_artifact_default() -> None:
        try:
            if await _art_storage.get(_ART_DEFAULT) is None:
                await _art_storage.create(_ASP(id=_ART_DEFAULT, provider="db"))
        except Exception:
            logger.exception("test app: seeding default artifact provider failed")

    app.state.seed_artifact_default = _seed_artifact_default
    # Auth: tests get a fixed test secret so cookies are deterministic
    # across the suite. Real lifespan uses resolve_session_secret().
    from primer.api.config import AppConfig
    app.state.config = AppConfig()
    app.state.session_secret = "test-session-secret-32-bytes-aaaaaaa"
    # The in-memory scheduler built above, so the /workers router has something to depend on.
    app.state.scheduler = _test_scheduler
    app.state.worker_pool = None
    # Attach the in-memory event bus built above so yielding-tool endpoints (ask_user,
    # tool_approval respond) can publish without raising ConfigError.
    # Tests that need to inspect published events may monkey-patch
    # app.state.event_bus.publish before sending their request.
    app.state.event_bus = _test_event_bus
    # Optional worker pool for integration tests that need a live claim
    # loop (start_chat_worker=True).
    if start_chat_worker:
        from primer.model.scheduler import WorkerConfig as _WorkerConfig
        from primer.worker.pool import WorkerPool as _WorkerPool

        _pool_config = _WorkerConfig(
            concurrency=4,
            claim_batch_size=2,
            heartbeat_interval_seconds=5,
            lease_ttl_seconds=15,
            poll_interval_seconds=0.1,
            drain_timeout_seconds=5,
        )
        # _claim_engine was built above, with the trigger toolset.
        _pool = _WorkerPool(
            config=_pool_config,
            scheduler=_test_scheduler,
            storage=storage_provider,
            workspace_registry=workspace_registry,
            provider_registry=provider_registry,
            semantic_search_registry=_test_ssp_registry,
            event_bus=_test_event_bus,
            artifact_storage_registry=app.state.artifact_storage_registry,
            engine=_claim_engine,
        )
        app.state.worker_pool = _pool
        app.state.claim_engine = _claim_engine

        async def _start_worker_pool() -> None:
            await _pool.start()

        async def _stop_worker_pool() -> None:
            await _pool.drain_and_stop(timeout=2.0)

        app.state.start_worker_pool = _start_worker_pool
        app.state.stop_worker_pool = _stop_worker_pool
    else:
        app.state.start_worker_pool = None
        app.state.stop_worker_pool = None

    _mount_routers(app)
    register_error_handlers(app)
    generated = build_generated_route_toolsets(
        app,
        publish_default_gates=True,
        _stable_route_graph=True,
    )
    register_generated_api_toolset_ids(set(generated.providers))
    app.state.generated_route_toolsets = generated
    provider_registry.install_generated_api_toolsets(generated.providers)

    # MCP mount helpers. ASGITransport doesn't drive the lifespan, so
    # we expose explicit start/stop coroutines and let the test
    # fixture call them around the yield. Mirrors the
    # start_worker_pool pattern above.
    #
    # The mount's session manager runs an anyio task group, and anyio
    # requires a cancel scope to be EXITED BY THE TASK THAT ENTERED IT.
    # An async-generator fixture's setup and teardown run in different
    # tasks, so entering in _start_mcp and exiting in _stop_mcp directly
    # raised "Attempted to exit cancel scope in a different task" on every
    # app, and anyio's module-level _task_states then pinned each finished
    # setup task, and with it the whole app, for the life of the process.
    # So one dedicated task owns the entire enter..exit span; _start_mcp
    # waits until the mount is live and _stop_mcp releases the task and
    # awaits it, which re-raises a failed teardown in the caller.
    app.state.mcp_session_manager = None
    _mcp_runner: dict[str, object] = {"task": None, "release": None}

    async def _start_mcp() -> None:
        if _mcp_runner["task"] is not None:
            return
        live = asyncio.Event()
        release = asyncio.Event()
        start_error: list[Exception] = []

        async def _own_mount() -> None:
            try:
                teardown = await _start_mcp_mount(
                    app,
                    storage_provider=storage_provider,
                    provider_registry=provider_registry,
                    approval_resolver=_test_approval_resolver,
                )
            except Exception as exc:
                start_error.append(exc)
                return
            finally:
                live.set()
            try:
                await release.wait()
            finally:
                await teardown()

        task = asyncio.create_task(_own_mount(), name="test-app-mcp-mount")
        await live.wait()
        if start_error:
            raise start_error[0]
        _mcp_runner["task"] = task
        _mcp_runner["release"] = release

    async def _stop_mcp() -> None:
        task = _mcp_runner["task"]
        if task is None:
            return
        release = _mcp_runner["release"]
        _mcp_runner["task"] = None
        _mcp_runner["release"] = None
        release.set()  # type: ignore[union-attr]
        await task  # type: ignore[misc]

    app.state.start_mcp_mount = _start_mcp
    app.state.stop_mcp_mount = _stop_mcp

    # When start_chat_worker=True, attach a lifespan so SyncTestClient
    # (which drives the ASGI lifespan) starts the worker pool in the same
    # event loop as the app, preventing cross-loop asyncio.Queue issues.
    if start_chat_worker:
        @asynccontextmanager
        async def _test_lifespan(_a: FastAPI) -> AsyncIterator[None]:
            await _a.state.start_worker_pool()
            try:
                yield
            finally:
                try:
                    await _a.state.stop_worker_pool()
                except Exception:
                    pass

        app.router.lifespan_context = _test_lifespan  # type: ignore[assignment]

    return app


__all__ = ["create_app", "create_test_app"]
