"""``create_test_app``: the app without its lifespan, over dependencies the test built."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI

# The app module goes first: importing it registers the channel adapter factories.
from primer.api.app import _install_artifact_gate, _install_auth_middleware, _install_request_id, _mount_routers
from primer.api._app_mcp import _start_mcp_mount
from primer.api.config import RequestLimitsConfig, resolved_advertise_url
from primer.api.errors import register_error_handlers
from primer.api.middleware.body_limit import BodySizeLimitMiddleware, body_limit_options
from primer.api.registries import ProviderRegistry, SemanticSearchRegistry, WorkspaceRegistry
from primer.api.registries.provider_registry import register_generated_api_toolset_ids
from primer.api.route_tools import build_generated_route_toolsets
from primer.api.version import APP_VERSION
from primer.secret.invalidation import registries_of
from primer.toolset.canvas import build_canvas_toolset
from primer.toolset.stored_files import build_stored_files_toolset
from primer.toolset.artifacts import build_artifacts_toolset
from primer.toolset.collections import build_collections_toolset
from primer.toolset.crud import build_crud_toolset
from primer.toolset.misc import build_misc_toolset
from primer.toolset.system import build_system_toolset
from primer.toolset.trigger import build_trigger_toolset_provider
from primer.toolset.web import build_web_toolset
from primer.toolset.workspace_ext import build_workspace_ext_toolset
from primer.toolset.workspaces import build_workspaces_toolset
from primer.workspace.remote.hub import MachineHub

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)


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
    """Test factory: skips the lifespan and takes pre-built dependencies, building omitted toolsets as the lifespan
    does.
    """
    app = FastAPI(
        title="Primer Microagents Framework API (test)",
        version=APP_VERSION,
        contact={"name": "primer"},
    )
    app.add_middleware(BodySizeLimitMiddleware, **body_limit_options(RequestLimitsConfig()))
    _install_artifact_gate(app)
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
    # Built before the system toolset, as in the lifespan, so a tool edit of an object store provider evicts its store.
    from primer.api.registries.object_store_registry import (
        DEFAULT_OBJECT_STORE_ID as _ART_DEFAULT,
        ObjectStoreRegistry as _ArtReg,
    )
    from primer.model.provider import ObjectStoreProvider as _ASP
    _art_storage = storage_provider.get_storage(_ASP)
    _test_artifact_registry = _ArtReg(storage=_art_storage, storage_provider=storage_provider)
    # Channel subsystem: registry + dispatcher for test fixtures.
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
            # Same sharing invariant as the real lifespan.
            approval_resolver=_test_approval_resolver,
            object_store_registry=_test_artifact_registry,
            channel_registry=_test_channel_registry,
            secret_registries=lambda: registries_of(app.state),
            mcp_oauth=mcp_oauth,
            secret_box=test_secret_box,
        )
    if workspaces_toolset is None:
        # Scheduler and bus are built later here, so these session tools answer ``unavailable``; tests inject their own.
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
        # A real WebSearchService over the test storage; using it needs the active config row and a provider seeded.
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
    # Crud toolset: the test app has no claim engine or event bus.
    crud_toolset = build_crud_toolset(
        storage_provider=storage_provider,
        claim_engine=None,
        event_bus=None,
        provider_registry=provider_registry,
    )
    # Canvas toolset: with no event bus the frame and record ticks are skipped, everything else works.
    canvas_toolset = build_canvas_toolset(
        storage_provider=storage_provider,
        event_bus=None,
        workspace_registry=workspace_registry,
    )
    # Diagnostics toolset, wired as in the lifespan over the default config; tests may swap
    # app.state.self_repair_patch_store.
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
    # Collections toolset. Guarded because building it calls get_content_store(), which the _SP stubs lack.
    if hasattr(storage_provider, "get_content_store"):
        collections_toolset = build_collections_toolset(
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            semantic_search_registry=_test_ssp_registry,
        )
        provider_registry._collections_toolset_provider = collections_toolset  # noqa: SLF001
    # Trigger toolset: no claim engine here. The scheduler, bus and claim engine below are the ones app.state carries,
    # so trigger__fire_now dispatches as the REST route does.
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
    provider_registry._stored_files_toolset_provider = build_stored_files_toolset(  # noqa: SLF001
        storage_provider=storage_provider, object_store_registry=_test_artifact_registry, workspace_registry=workspace_registry,
    )
    provider_registry._artifacts_toolset_provider = build_artifacts_toolset(  # noqa: SLF001
        storage_provider=storage_provider, object_store_registry=_test_artifact_registry,
        provider_registry=provider_registry, workspace_registry=workspace_registry,
    )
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
    # Object store registry + reserved default (parity with the lifespan); the registry was built above, before the system toolset.
    app.state.object_store_registry = _test_artifact_registry

    async def _seed_artifact_default() -> None:
        try:
            if await _art_storage.get(_ART_DEFAULT) is None:
                await _art_storage.create(_ASP(id=_ART_DEFAULT, provider="db"))
        except Exception:
            logger.exception("test app: seeding default object store provider failed")

    app.state.seed_artifact_default = _seed_artifact_default
    # Auth: tests get a fixed test secret so cookies are deterministic
    # across the suite. Real lifespan uses resolve_session_secret().
    from primer.api.config import AppConfig
    app.state.config = AppConfig()
    app.state.session_secret = "test-session-secret-32-bytes-aaaaaaa"
    app.state.machine_hub = MachineHub(
        storage_provider, owner_url=lambda: resolved_advertise_url(app.state.config), secret=app.state.session_secret,
    )
    # The in-memory scheduler built above, so the /workers router has something to depend on.
    app.state.scheduler = _test_scheduler
    app.state.worker_pool = None
    # The in-memory bus, so yielding-tool endpoints can publish; tests may patch app.state.event_bus.publish.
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
            object_store_registry=app.state.object_store_registry,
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

    # MCP mount helpers, as ASGITransport drives no lifespan. anyio needs a cancel scope exited by the task that entered
    # it, and fixture setup and teardown run in different tasks (which leaked every app), so one dedicated task owns
    # enter..exit; _stop_mcp releases and awaits it.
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

    # A lifespan so SyncTestClient starts the worker pool on the app's own event loop.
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
