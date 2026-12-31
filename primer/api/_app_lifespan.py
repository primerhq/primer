"""Production lifespan: startup wiring and teardown.

Startup order is load-bearing. Re-exported from ``primer.api.app``.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import uuid as _uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial

from fastapi import FastAPI

from primer.api._app_bootstrap import (
    _bootstrap_self_repair,
    _bootstrap_web_fetch,
    _bootstrap_web_search,
)
from primer.api._app_lifespan_phases import (
    mark_self_repair_patches_stale,
    recover_ic_bootstrap,
    recover_interrupted_indexing,
    recover_sessions,
    recover_trigger_leases,
    recover_webhook_deliveries,
    run_first_boot_bootstrap,
    sample_claim_gauges,
    seed_default_object_store_provider,
    sweep_orphaned_tool_call_tasks,
    watch_filesystem_object_stores,
)
from primer.api._app_mcp import _start_mcp_mount
from primer.api.config import AppConfig, local_url, resolved_advertise_url
from primer.api.registries import (
    ProviderRegistry,
    SemanticSearchRegistry,
    WorkspaceRegistry,
)
from primer.api.route_tools import validate_curated_route_declarations
from primer.api.version import APP_VERSION
from primer.common.tls import POST_QUANTUM_TLS, trusting
from primer.model.provider import SemanticSearchProvider
from primer.model.scheduler import RuntimeMode, SchedulerProviderType
from primer.secret.invalidation import registries_of
from primer.toolset.artifacts import build_artifacts_toolset
from primer.toolset.misc import build_misc_toolset
from primer.toolset.stored_files import build_stored_files_toolset
from primer.toolset.system import build_system_toolset
from primer.toolset.trigger import build_trigger_toolset_provider
from primer.toolset.web import build_web_toolset
from primer.toolset.canvas import build_canvas_toolset
from primer.toolset.crud import build_crud_toolset
from primer.toolset.workspace_ext import build_workspace_ext_toolset
from primer.toolset.workspaces import build_workspaces_toolset
from primer.workspace.probe import WorkspaceProbeTask
from primer.workspace.remote.hub import MachineHub
from primer.workspace.remote.resume import resume_after_outage, resume_workspace_after_outage


logger = logging.getLogger(__name__)


def _size_span_buffer(config: AppConfig) -> None:
    """Create the process-wide span buffer at its configured size.

    Call before ``tracing.setup``: the buffer is a singleton that keeps its first size.
    """
    from primer.observability.span_buffer import get_span_buffer

    get_span_buffer(config.self_repair.span_buffer_spans)


def _make_lifespan(config: AppConfig):
    # Only the full API route graph is authoritative for the shared wiki: a
    # worker's reduced surface must not publish or republish it.
    seed_system_collection = config.runtime_mode != RuntimeMode.WORKER

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        # A python tool runs as this process's user: non-dumpable keeps it from reading /proc/<pid>/environ (the DSN and provider keys).
        from primer.common.hardening import make_non_dumpable
        from primer.toolset.python_runner.runners import detect_local_isolation, warn_if_unconfined
        make_non_dumpable()
        warn_if_unconfined(detect_local_isolation())

        # Tracing is imported here, but its owners start only after storage initialisation succeeds, so a refused boot
        # cannot leak exporter threads.
        from primer.observability import tracing as _tracing

        # Outbound request guard: the operator's internal-target allowlist
        # (empty by default) for the web tools.
        from primer.common.netguard import configure_egress_allow
        configure_egress_allow(config.egress_allow)

        # The git-collection cache root follows the configured home, so an e2e or browser run (PRIMER_HOME_DIR) never
        # clones into the owner's ~/.primer. Process-wide: callers read it with no config in hand.
        from primer.knowledge.git_source import configure_git_cache_root
        configure_git_cache_root(config.home_dir)

        # The workspace-command sandbox policy, computed once at boot and installed process-wide; the local spawn points
        # confine against it. A host that cannot sandbox reports UNAVAILABLE, and workspace create then refuses a
        # non-privileged template with init commands.
        from primer.workspace.local.confine import build_policy, configure_confine_policy

        confine_policy = build_policy(config)
        configure_confine_policy(confine_policy)
        logger.info("workspace exec isolation: %s", confine_policy.level.value)
        logger.info("%s: post-quantum key exchange %s", ssl.OPENSSL_VERSION, "offered" if POST_QUANTUM_TLS else "needs OpenSSL 3.5")

        # No scheduler configured: default to in-memory so a zero-config install boots.
        scheduler_config = config.scheduler
        if scheduler_config is None and config.runtime_mode in (
            RuntimeMode.WORKER, RuntimeMode.API_PLUS_WORKER,
        ):
            from primer.model.scheduler import (
                InMemorySchedulerConfig,
                SchedulerProviderConfig as _SchedulerProviderConfig,
                SchedulerProviderType as _SchedulerProviderType,
            )
            scheduler_config = _SchedulerProviderConfig(
                provider=_SchedulerProviderType.IN_MEMORY,
                config=InMemorySchedulerConfig(),
            )

        # Resolved through the primer.api.app facade at call time, so tests that monkeypatch
        # ``primer.api.app._build_storage_provider`` still steer this.
        from primer.api import app as _app_facade
        storage_provider = _app_facade._build_storage_provider(config)
        await storage_provider.initialize()
        # Schemas, then data migrations, BEFORE auto-bootstrap: a migration only ever transforms rows that already
        # exist.
        from primer.storage.migrations import prepare_storage

        await prepare_storage(storage_provider)

        # A patch an earlier version applied reads stale under this one, so a later repair never reapplies it.
        mark_self_repair_patches_stale(config)

        # The stored half of the egress allowlist (``EgressPolicy`` row): every process re-reads it every 5 s, so an
        # admin's PUT applies without a restart. A row that cannot be read or parsed keeps the last installed list.
        from primer.common import netguard as _netguard
        from primer.model.egress import EGRESS_POLICY_ID, EgressPolicy as _EgressPolicy

        async def _refresh_stored_egress_allow() -> None:
            while True:
                try:
                    row = await storage_provider.get_storage(_EgressPolicy).get(EGRESS_POLICY_ID)
                    _netguard.install_stored_allow(row.allow if row is not None else [])
                except Exception:
                    logger.warning(
                        "egress: the stored allowlist could not be read; the guard keeps the last installed list",
                        exc_info=True,
                    )
                await asyncio.sleep(5.0)

        egress_refresh_task = asyncio.create_task(_refresh_stored_egress_allow(), name="egress-allowlist-refresh")

        _size_span_buffer(config)

        _tracing.setup(config.observability)
        if config.observability.enabled:
            from primer.observability import logging_integration as _log_integration
            _log_integration.install_log_correlation()

        from primer.model.provider import SecretProviderConfig
        from primer.secret.factory import SecretProviderFactory

        # The secret box resolves before the provider builds: the store secret backend opens sealed values with it.
        from primer.auth.secret import resolve_secret_box, resolve_session_secret

        # Resolved once (env var > db > generated and stored) and shared by the cookie signer, token box and secret box
        # so they never disagree. Resolved with login off too: machine-link tickets are signed with it.
        session_secret = await resolve_session_secret(storage=storage_provider, auth_config=config.auth)
        secret_box = await resolve_secret_box(config, storage_provider, session_secret=session_secret)

        secret_provider = SecretProviderFactory.create(
            config.secrets or SecretProviderConfig(),
            storage_provider=storage_provider,
            secret_box=secret_box,
        )
        await secret_provider.initialize()

        # First-boot auto-bootstrap, before serving, so the reserved-id providers exist for the first request.
        await run_first_boot_bootstrap(config, storage_provider)

        # Break-glass for installs that predate User.role: promote the oldest enabled password-holding user to admin if
        # there is none. A no-op otherwise.
        from primer.auth.bootstrap_admin import ensure_admin_exists

        await ensure_admin_exists(storage_provider)

        semantic_search_registry = SemanticSearchRegistry(
            storage=storage_provider.get_storage(SemanticSearchProvider),
            secret_provider=secret_provider,
            storage_provider=storage_provider,
        )
        app.state.semantic_search_registry = semantic_search_registry

        # The search-backfill registry the enable routes hand their backfills
        # to (one task per collection); closed first on shutdown.
        from primer.knowledge.indexing_jobs import IndexingJobs

        app.state.indexing_jobs = IndexingJobs()

        # Object store: seed the reserved DB-backed provider so media works with no operator config. Idempotent.
        from primer.api.registries.object_store_registry import (
            ObjectStoreRegistry,
        )
        from primer.model.provider import ObjectStoreProvider
        _asp_storage = storage_provider.get_storage(ObjectStoreProvider)
        object_store_registry = ObjectStoreRegistry(
            storage=_asp_storage,
            storage_provider=storage_provider,
            secret_provider=secret_provider,
        )
        app.state.object_store_registry = object_store_registry
        await seed_default_object_store_provider(_asp_storage)

        from primer.agent.approval import ApprovalResolver
        from primer.model.tool_approval import ToolApprovalPolicy

        approval_resolver = ApprovalResolver(
            storage=storage_provider.get_storage(ToolApprovalPolicy),
        )
        app.state.approval_resolver = approval_resolver

        from primer.api.registries.channel_registry import ChannelRegistry
        from primer.channel.dispatcher import ChannelDispatcher
        from primer.channel.inbox import ChannelInbox
        from primer.model.channel import (
            Channel, ChannelProvider,
        )

        channel_inbox = ChannelInbox(
            event_bus=getattr(app.state, "event_bus", None),
            # So a park's OWN stored event_key is looked up, not rebuilt: a graph park's key can be node-qualified.
            storage_provider=storage_provider,
        )
        # Only a process that owns inbound may open channel gateways: warming a chat adapter opens a listener, and a
        # second one in a worker-only process would compete (Telegram 409, duplicate Slack/Discord deliveries).
        inbound_eligible = config.runtime_mode in (
            RuntimeMode.API, RuntimeMode.API_PLUS_WORKER,
        )
        channel_registry = ChannelRegistry(
            owns_inbound=False,
            channel_storage=storage_provider.get_storage(Channel),
            channel_provider_storage=storage_provider.get_storage(ChannelProvider),
            inbox=channel_inbox,
            storage_provider=storage_provider,
            event_bus=getattr(app.state, "event_bus", None),
            artifact_registry=object_store_registry,
            secret_provider=secret_provider,
        )
        channel_dispatcher = ChannelDispatcher(registry=channel_registry)
        app.state.channel_inbox = channel_inbox
        app.state.channel_registry = channel_registry
        app.state.channel_dispatcher = channel_dispatcher
        # The warm task starts after the claim engine is built, so warmed adapters can wake the worker.
        local_workspace_policy = config.local_workspace_policy()
        local_workspace_policy.log_boot()
        from primer.common.ssrf import configure_allow_private_destinations
        configure_allow_private_destinations(config.workspace_allow_private_url_sources)
        if config.workspace_allow_private_url_sources:
            logger.warning(
                "workspace_allow_private_url_sources is on: url file sources, and the OAuth endpoints an MCP server names on another "
                "host, may reach private and loopback addresses"
            )
        from primer.workspace.factory import RemoteDeps

        process_tls = trusting(config.tls_ca_file)

        workspace_registry = WorkspaceRegistry(
            storage_provider,
            subprocess_timeout_seconds=config.subprocess_timeout_seconds,
            secret_provider=secret_provider,
            local_policy=local_workspace_policy,
            remote=RemoteDeps(
                storage_provider=storage_provider,
                secret=session_secret,
                owner_url=lambda: resolved_advertise_url(config),
                # A worker-only process holds no machine's connection, so it never dials itself.
                local_url=None if config.runtime_mode == RuntimeMode.WORKER else local_url(config),
                tls=process_tls,
            ),
        )
        from primer.toolset.oauth.service import ToolsetOAuthService

        mcp_oauth = ToolsetOAuthService(
            storage_provider=storage_provider,
            secret_box=secret_box,
            public_url=config.public_url,
            auth_enabled=config.auth.enabled,
        )
        # The system toolset first, so the ProviderRegistry can short-circuit ``get_toolset('system')`` to it. The MCP
        # stdio allowlist is baked into the toolset factory so every MCP provider built from a row obeys it.
        from primer.api.registries.provider_registry import (
            _build_default_toolset_factory,
        )
        allowlist: frozenset[str] | None = (
            frozenset(config.mcp_stdio_allowed_commands)
            if config.mcp_stdio_allowed_commands is not None
            else None
        )
        provider_registry = ProviderRegistry(
            storage_provider,
            generated_api_toolset_providers=app.state.generated_route_toolsets.providers,
            toolset_factory=_build_default_toolset_factory(
                allowed_stdio_commands=allowlist,
                oauth=mcp_oauth,
                storage_provider=storage_provider,
                # Python toolsets run in the CALLING workspace's sandbox when it has one, else on the local hardened
                # runner.
                workspace_registry=workspace_registry,
            ),
            trace_llm_io=config.observability.trace_llm_io,
            secret_provider=secret_provider,
        )
        from primer.trigger.service import ServiceDeps

        system_toolset = build_system_toolset(
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            semantic_search_registry=semantic_search_registry,
            indexing_jobs=app.state.indexing_jobs,
            channel_registry=channel_registry,
            # A secret write through a tool drops the web kinds' cached builds. Those registries are built later, so the
            # getter reads app.state at hook time.
            secret_registries=lambda: registries_of(app.state),
            workspace_registry=workspace_registry,
            # The shared app-level resolver: the policy invalidate endpoint clears THIS instance.
            approval_resolver=approval_resolver,
            # A tool's update or delete of an object-store provider evicts the cached store in every process.
            object_store_registry=object_store_registry,
            mcp_oauth=mcp_oauth,
            # The git collection sync/push tools resolve source.secret_id through it,
            # like the REST sync/push doors.
            secret_provider=secret_provider,
            # The system secret tools seal a written value with this box (the app's,
            # so the store backend opens it again on a later resolution).
            secret_box=secret_box,
            # A binding delete wakes the sessions waiting on it; claim engine and bus are built later.
            binding_deps=lambda: ServiceDeps(
                storage_provider=storage_provider,
                claim_engine=app.state.claim_engine,
                event_bus=app.state.event_bus,
                scheduler=app.state.scheduler,
                workspace_registry=workspace_registry,
            ),
        )
        provider_registry._system_toolset_provider = system_toolset  # noqa: SLF001
        # The _workspaces toolset is built later, once scheduler, claim_engine and event_bus exist.
        # Build the always-on _misc toolset (stateless utilities).
        misc_toolset = build_misc_toolset()
        provider_registry._misc_toolset_provider = misc_toolset  # noqa: SLF001
        from primer.toolset.collections import build_collections_toolset
        collections_toolset = build_collections_toolset(
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            semantic_search_registry=semantic_search_registry,
        )
        provider_registry._collections_toolset_provider = collections_toolset  # noqa: SLF001
        # Bootstrap web-search reserved rows BEFORE building the toolset.
        await _bootstrap_web_search(storage_provider)
        logger.info("bootstrap: web-search rows materialised")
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

        web_search_registry = WebSearchRegistry(
            storage=storage_provider.get_storage(WebSearchProvider),
            factory=default_web_search_factory,
            secret_provider=secret_provider,
            storage_provider=storage_provider,
        )
        web_search_service = WebSearchService(
            registry=web_search_registry,
            active_config_storage=storage_provider.get_storage(
                ActiveWebSearchConfig,
            ),
        )
        app.state.web_search_registry = web_search_registry
        app.state.web_search_service = web_search_service
        logger.info("lifespan: web-search registry + service constructed")
        await _bootstrap_web_fetch(storage_provider)
        logger.info("bootstrap: web-fetch rows materialised")
        # Self-repair: the remote-action preference singleton and the patch store.
        await _bootstrap_self_repair(storage_provider)
        logger.info("bootstrap: self-repair preference materialised")
        from pathlib import Path as _Path

        import primer as _primer
        from primer.diagnostics.installation import data_dir
        from primer.diagnostics.patches import PatchStore

        app.state.self_repair_patch_store = PatchStore(
            _Path(_primer.__file__).parent,
            data_dir(config) / "self-repair" / "patches",
        )
        from primer.api.registries.web_fetch_registry import (
            WebFetchRegistry, default_web_fetch_factory,
        )
        from primer.model.web_fetch import ActiveWebFetchConfig, WebFetchProvider
        from primer.web_fetch.service import WebFetchService

        web_fetch_registry = WebFetchRegistry(
            storage=storage_provider.get_storage(WebFetchProvider),
            factory=default_web_fetch_factory,
            secret_provider=secret_provider,
            storage_provider=storage_provider,
        )
        web_fetch_service = WebFetchService(
            registry=web_fetch_registry,
            active_config_storage=storage_provider.get_storage(ActiveWebFetchConfig),
        )
        app.state.web_fetch_registry = web_fetch_registry
        app.state.web_fetch_service = web_fetch_service
        from primer.api.registries.speech_registry import (
            SpeechRegistry,
            default_stt_factory,
            default_tts_factory,
        )
        from primer.model.provider import (
            SpeechToTextProvider as _STT,
            TextToSpeechProvider as _TTS,
        )

        stt_registry = SpeechRegistry(
            storage=storage_provider.get_storage(_STT),
            factory=default_stt_factory,
            label="stt",
            secret_provider=secret_provider,
            storage_provider=storage_provider,
        )
        tts_registry = SpeechRegistry(
            storage=storage_provider.get_storage(_TTS),
            factory=default_tts_factory,
            label="tts",
            secret_provider=secret_provider,
            storage_provider=storage_provider,
        )
        app.state.stt_registry = stt_registry
        app.state.tts_registry = tts_registry
        logger.info("lifespan: speech registries constructed")

        logger.info("lifespan: web-fetch registry + service constructed")
        # The always-on ``web`` toolset: web search plus http-request primitives. The reserved id has no underscore.
        logger.info("lifespan: building web toolset")
        web_toolset = build_web_toolset(
            web_search_service=web_search_service,
            web_fetch_service=web_fetch_service,
            workspace_registry=workspace_registry,
        )
        logger.info("lifespan: web toolset built")
        provider_registry._web_toolset_provider = web_toolset  # noqa: SLF001
        # The always-on ``diagnostics`` toolset (the self-repair surface). Admin-only; its write tools ship approval
        # gates.
        logger.info("lifespan: building diagnostics toolset")
        from primer.toolset.diagnostics import build_diagnostics_toolset

        diagnostics_toolset = build_diagnostics_toolset(
            config=config,
            storage_provider=storage_provider,
            workspace_registry=workspace_registry,
            patch_store=app.state.self_repair_patch_store,
        )
        logger.info("lifespan: diagnostics toolset built")
        provider_registry._diagnostics_toolset_provider = diagnostics_toolset  # noqa: SLF001
        app.state.storage_provider = storage_provider
        app.state.secret_provider = secret_provider
        # The secrets write surfaces (the /v1/secrets pre-write hooks) seal with
        # this box, the same one the store backend and the MCP OAuth store use.
        app.state.secret_box = secret_box
        app.state.provider_registry = provider_registry
        app.state.mcp_oauth = mcp_oauth
        app.state.workspace_registry = workspace_registry
        # The remote machines' connections to this process.
        app.state.machine_hub = MachineHub(
            storage_provider, owner_url=lambda: resolved_advertise_url(config), secret=session_secret, tls=process_tls,
        )
        app.state.system_toolset = system_toolset
        app.state.misc_toolset = misc_toolset
        app.state.web_toolset = web_toolset
        app.state.diagnostics_toolset = diagnostics_toolset
        app.state.config = config
        # The session log settings apply to this process whether or not it runs a worker: a steer is committed here.
        from primer.workspace.message_log import apply_worker_config

        apply_worker_config(config.worker)

        # Stashed so the auth router and middleware sign and verify cookies without reading storage per request.
        if config.auth.enabled:
            app.state.session_secret = session_secret
            logger.info("auth: session secret resolved")
        else:
            app.state.session_secret = None
            logger.warning("auth: disabled via config; running unauthenticated")

        # Graph router registry for callable-router edges; empty at startup, static and json_path edges need nothing.
        from primer.graph.router import RouterRegistry

        router_registry = RouterRegistry()
        app.state.router_registry = router_registry

        # --- Scheduler + worker pool wiring ----------------
        scheduler = None
        # Set when the wired scheduler/runtime-mode combination is unsafe
        # (surfaced on /v1/health as SchedulerHealth.degraded). None = healthy.
        app.state.scheduler_degraded_reason = None
        # What a healthy wiring is, in words (SchedulerHealth.detail); None
        # when there is nothing worth saying.
        app.state.scheduler_detail = None
        if scheduler_config is not None:
            from primer.scheduler.factory import SchedulerFactory

            logger.info("lifespan: creating scheduler")
            scheduler = SchedulerFactory.create(
                scheduler_config, storage_provider=storage_provider,
            )
            logger.info("lifespan: scheduler.initialize() begin")
            await scheduler.initialize()
            logger.info("lifespan: scheduler.initialize() done")
            # An in-memory scheduler keeps its claim engine in this process, so it is correct only if this process is
            # the only one that claims or resumes sessions (api+worker, the default). runtime_mode=worker has a peer API
            # with its own engine, so leases are invisible and parked rows are stranded or double-claimed: log it and
            # report SchedulerHealth.degraded. Several api+worker replicas over it are unsupported and cannot be
            # detected.
            if scheduler_config.provider == SchedulerProviderType.IN_MEMORY:
                if config.runtime_mode == RuntimeMode.WORKER:
                    degraded_reason = (
                        "in-memory scheduler with runtime_mode="
                        f"{config.runtime_mode.value} is not safe for multi-process "
                        "or external-worker deployment: each process has its own "
                        "claim engine, so leases and resumable parks are not shared "
                        "across processes. Switch to the Postgres scheduler for any "
                        "topology beyond a single process."
                    )
                    logger.warning("scheduler degraded: %s", degraded_reason)
                    app.state.scheduler_degraded_reason = degraded_reason
                elif config.runtime_mode == RuntimeMode.API_PLUS_WORKER:
                    app.state.scheduler_detail = "in-memory scheduler (single process assumed)"
        app.state.scheduler = scheduler

        # The bus drives the yielding-tool wake path: endpoints publish, the listener mark_resumable()s, the timer
        # scheduler republishes due timers and the sweeper catches expired parks.
        event_bus = None
        claim_engine = None
        yield_listener = None
        timer_scheduler = None
        timeout_sweeper = None
        event_dispatcher = None
        event_retention_pruner = None
        session_retention_sweeper = None
        webhook_delivery_retention_pruner = None
        vector_maintenance = None
        workspace_event_bridge = None
        stuck_session_sweeper = None
        session_messaging_sweeper = None
        tool_wait_reconciler = None
        watcher_manager = None
        mcp_task_bridge = None
        wait_sweeper = None
        app.state.coordinator_sweeper = None
        app.state.event_dispatcher = None
        if scheduler is not None:
            from primer.bus.in_memory import InMemoryEventBus
            from primer.bus.listener import YieldEventListener
            from primer.bus.mcp_tasks import McpTaskBridge
            from primer.bus.postgres import PostgresEventBus
            from primer.bus.scheduler_tasks import (
                TimeoutSweeper, TimerScheduler, WaitSweeper,
            )
            from primer.bus.watcher import WatcherManager
            from primer.scheduler.postgres import PostgresScheduler

            # Pair the bus to the scheduler: postgres gets LISTEN/NOTIFY, in-memory an in-process bus.
            if isinstance(scheduler, PostgresScheduler):
                event_bus = PostgresEventBus(scheduler._storage)
            else:
                event_bus = InMemoryEventBus()
            logger.info("lifespan: event bus initialise")
            await event_bus.initialize()
            from primer.coordinator.factory import CoordinatorFactory as _CoordinatorFactory
            _owner_id = f"api-{_uuid.uuid4().hex[:12]}"
            coordinator = _CoordinatorFactory.create(
                storage_provider=storage_provider,
                event_bus=event_bus,
                owner_id=_owner_id,
            )
            app.state.coordinator = coordinator
            logger.info("lifespan: coordinator constructed")
            from primer.claim.factory import ClaimEngineFactory as _ClaimEngineFactory
            claim_engine = _ClaimEngineFactory.create(
                storage_provider=storage_provider,
                event_bus=event_bus,
                workspace_registry=workspace_registry,
            )
            logger.info("lifespan: claim engine constructed (%s)", type(claim_engine).__name__)
            await provider_registry.bind_invalidation_bus(coordinator.invalidation_bus)
            # The object-store registry is a second cache on the same bus: an edit of a provider row in ANY process (a REST edit on the API, a tool
            # in a worker) drops this process's cached store too.
            await object_store_registry.bind_invalidation_bus(coordinator.invalidation_bus)
            # The provider caches are per process: a row edited in the API must reach the worker, and a worker tool's
            # the API.
            for _registry in (
                semantic_search_registry, web_search_registry, web_fetch_registry, stt_registry, tts_registry, workspace_registry,
            ):
                await _registry.bind_invalidation_bus(coordinator.invalidation_bus)
            # The approval gate caches its policy lookups per process: an edit in any process must reach every gate.
            await approval_resolver.bind_invalidation_bus(coordinator.invalidation_bus)
            await provider_registry.bind_rate_limiter(coordinator.rate_limiter)
            stt_registry.bind_rate_limiter(coordinator.rate_limiter)
            tts_registry.bind_rate_limiter(coordinator.rate_limiter)
            # The bus is built after the inbox (it depends on the scheduler and storage), so bind it here; without it
            # the inbox's publish path raises AttributeError.
            channel_inbox._event_bus = event_bus
            channel_registry.set_event_bus(event_bus)
            logger.info("lifespan: starting yield listener / timer / sweeper")
            from primer.model.workspace_session import (
                WorkspaceSession as _WorkspaceSession,
            )
            # One set of wake collaborators for every route that fires a stored wait: listener, dispatcher sinks,
            # sweeper. The provider resolver is the registry's own get_toolset, as on the worker's resume path.
            from primer.session.waits import WaitDeps

            wait_deps = WaitDeps(
                storage_provider=storage_provider,
                scheduler=scheduler,
                claim_engine=claim_engine,
                workspace_registry=workspace_registry,
                event_bus=event_bus,
                resolve_provider=provider_registry.get_toolset,
            )
            yield_listener = YieldEventListener(
                bus=event_bus,
                session_storage=storage_provider.get_storage(_WorkspaceSession),
                engine=claim_engine,
                wait_deps=wait_deps,
            )
            yield_listener.start()
            timer_scheduler = TimerScheduler(
                bus=event_bus,
                session_storage=storage_provider.get_storage(_WorkspaceSession),
                storage_provider=storage_provider,
            )
            timer_scheduler.start(coordinator.leader_elector)
            timeout_sweeper = TimeoutSweeper(
                bus=event_bus,
                session_storage=storage_provider.get_storage(_WorkspaceSession),
                storage_provider=storage_provider,
            )
            timeout_sweeper.start(coordinator.leader_elector)
            from primer.events.dispatcher import (
                EventDispatcher, EventRetentionPruner,
            )
            event_dispatcher = EventDispatcher(
                storage_provider=storage_provider,
                event_bus=event_bus,
                provider_registry=provider_registry,
                semantic_search_registry=semantic_search_registry,
                claim_engine=claim_engine,
                poll_seconds=config.event_dispatch_poll_seconds,
                batch=config.event_dispatch_batch,
                max_failures=config.event_sink_max_failures,
                wait_deps=wait_deps,
            )
            event_dispatcher.start(coordinator.leader_elector)
            event_retention_pruner = EventRetentionPruner(
                storage_provider=storage_provider,
                retention_days=config.event_retention_days,
            )
            event_retention_pruner.start(coordinator.leader_elector)
            app.state.event_dispatcher = event_dispatcher
            # Off unless session_retention_days is set: then ENDED sessions past the window are deleted in bounded batches, on the leader only (GR-6).
            session_retention_sweeper = None
            if config.session_retention_days is not None:
                from primer.bus.scheduler_tasks import SessionRetentionSweeper
                session_retention_sweeper = SessionRetentionSweeper(
                    storage_provider=storage_provider, retention_days=config.session_retention_days, workspace_registry=workspace_registry,
                )
                session_retention_sweeper.start(coordinator.leader_elector)
            from primer.bus.scheduler_tasks import WebhookDeliveryRetentionPruner
            webhook_delivery_retention_pruner = WebhookDeliveryRetentionPruner(
                storage_provider=storage_provider, retention_days=config.webhook_delivery_retention_days,
            )
            webhook_delivery_retention_pruner.start(coordinator.leader_elector)

            # Runs maintain_indexes on each semantic-search provider's reindex_cron (Lance: nightly), on the leader only.
            from primer.model.providers.vector import SemanticSearchProvider as _SemanticSearchProvider
            from primer.vector.maintenance import VectorMaintenance
            vector_maintenance = VectorMaintenance(
                storage=storage_provider.get_storage(_SemanticSearchProvider),
                registry=semantic_search_registry,
            )
            vector_maintenance.start(coordinator.leader_elector)

            # Ends sessions whose first turn never ran: a lost claim leaves a non-terminal row, and a
            # ``parallelism="skip"`` subscription will not fire while one exists.
            from primer.bus.scheduler_tasks import StuckSessionSweeper
            stuck_session_sweeper = StuckSessionSweeper(
                session_storage=storage_provider.get_storage(_WorkspaceSession),
                # Without the engine the sweeper cannot tell a running first turn from one that never started, and reaps
                # neither.
                claim_engine=claim_engine,
            )
            stuck_session_sweeper.start(coordinator.leader_elector)

            # Delivers queued messages of a session at rest that no turn boundary will reach (a worker died mid-way, a
            # realize wake failed). Leader-elected: one process sweeps.
            from primer.bus.scheduler_tasks import SessionMessagingSweeper
            session_messaging_sweeper = SessionMessagingSweeper(
                storage_provider=storage_provider,
                scheduler=scheduler,
                claim_engine=claim_engine,
                workspace_registry=workspace_registry,
                event_bus=event_bus,
            )
            session_messaging_sweeper.start(coordinator.leader_elector)

            # watch_files: resolves a workspace to a WatchProbe (None for an unknown or destroyed one, which is
            # skipped).
            async def _resolve_probe(workspace_id: str):
                from primer.bus.host_inotify_probe import HostInotifyProbe
                from primer.bus.ws_watch_probe import WSWatchProbe
                from primer.workspace.runtime.ws_sandbox import WSSandbox
                try:
                    ws = await workspace_registry.get_workspace(workspace_id)
                except Exception:
                    return None
                # Local workspace exposes `root` (a Path).
                root = getattr(ws, "root", None)
                if root is not None:
                    return HostInotifyProbe(root=str(root))
                # Sandbox workspace (container / k8s) exposes a WSSandbox +
                # workspace_root.
                sandbox = getattr(ws, "_sandbox", None)
                workspace_root = getattr(ws, "_workspace_root", None)
                if isinstance(sandbox, WSSandbox) and workspace_root is not None:
                    return WSWatchProbe(
                        runtime_client=sandbox._client,
                        workspace_root=workspace_root,
                    )
                return None
            watcher_manager = WatcherManager(
                bus=event_bus,
                scheduler=scheduler,
                workspace_root_resolver=_resolve_probe,
                storage_provider=storage_provider,
            )
            watcher_manager.start(coordinator.leader_elector)
            logger.info("lifespan: watcher manager started")

            # Workspace lifecycle events: one runtime stream per opted-in workspace, emitted to the event log by the
            # leader.
            from primer.events.workspace_bridge import WorkspaceEventBridge

            async def _resolve_events_stream(workspace_id: str, config):
                from primer.workspace.runtime.ws_sandbox import WSSandbox
                try:
                    ws = await workspace_registry.get_workspace(workspace_id)
                except Exception:  # noqa: BLE001
                    return None
                sandbox = getattr(ws, "_sandbox", None)
                if isinstance(sandbox, WSSandbox):
                    return sandbox._client.events_subscribe(
                        kinds=list(config.kinds),
                        path_prefixes=config.path_prefixes,
                    )
                # Local workspace: host-side inotify serves the file
                # kind; there is no runtime to observe execs.
                root = getattr(ws, "root", None)
                if root is not None and "file_changed" in config.kinds:
                    from primer.bus.host_inotify_probe import HostInotifyProbe

                    async def _file_stream():
                        probe = HostInotifyProbe(root=str(root))
                        async for change in probe.watch(
                            list(config.path_prefixes or ["."]),
                        ):
                            yield {
                                "kind": "file_changed",
                                "path": change.path,
                                "mtime": change.mtime,
                                "size": change.size,
                            }

                    return _file_stream()
                return None

            workspace_event_bridge = WorkspaceEventBridge(
                storage_provider=storage_provider,
                stream_resolver=_resolve_events_stream,
                event_bus=event_bus,
            )
            workspace_event_bridge.start(coordinator.leader_elector)

            # MCP task bridge: polls parked mcp_task:* sessions and republishes results on the bus, one bridge for all
            # servers.
            mcp_task_bridge = McpTaskBridge(
                bus=event_bus,
                scheduler=scheduler,
                provider_registry=provider_registry,
                storage_provider=storage_provider,
            )
            mcp_task_bridge.start(coordinator.leader_elector)
            logger.info("lifespan: mcp task bridge started")

            # The waits' expiries and delivery retries: a timer: wait fires on its event, other due waits time out, and
            # a fired wait whose delivery never lands is retried.
            wait_sweeper = WaitSweeper(wait_deps=wait_deps)
            wait_sweeper.start(coordinator.leader_elector)
            logger.info("lifespan: wait sweeper started")

            # CoordinatorSweeper issues SQL through the asyncpg pool, so it runs only with Postgres (SQLite has no
            # pool).
            if isinstance(event_bus, PostgresEventBus):
                from primer.coordinator.sweeper import CoordinatorSweeper

                coordinator_sweeper = CoordinatorSweeper(storage_provider=storage_provider)
                coordinator_sweeper.start(coordinator.leader_elector)
                app.state.coordinator_sweeper = coordinator_sweeper
        app.state.event_bus = event_bus
        app.state.claim_engine = claim_engine
        # A machine that connects again resumes the sessions it left paused.
        if scheduler is not None:
            app.state.machine_hub.on_connected = partial(
                resume_after_outage, storage_provider=storage_provider, scheduler=scheduler, claim_engine=claim_engine,
            )
        # Every non-CRUD action event goes through this. With no bus it still records and the dispatcher polls.
        from primer.events.recorder import EventRecorder as _EventRecorder
        app.state.event_recorder = _EventRecorder(
            storage_provider.get_event_store(), event_bus,
        )

        # Hand the claim engine to the channel registry so adapters can wake the worker, then warm the enabled chat
        # adapters (a user-initiated chat has no other start trigger) in the BACKGROUND: a gateway connect can take
        # seconds and must not gate readiness.
        channel_registry.set_claim_engine(claim_engine)
        channel_registry.set_session_wiring(
            workspace_registry=workspace_registry, scheduler=scheduler,
            stt_registry=getattr(app.state, "stt_registry", None),
        )

        from primer.channel.listener_owner import ChannelListenerOwner

        if scheduler is not None:
            await channel_registry.bind_invalidation_bus(coordinator.invalidation_bus)
        channel_cache_task = asyncio.create_task(channel_registry.watch(inbound=False), name="channel-cache")
        listener_owner = None
        if inbound_eligible:
            listener_owner = ChannelListenerOwner(channel_registry)
            listener_owner.start(coordinator.leader_elector if scheduler is not None else None)
        app.state.chat_channel_warm_task = listener_owner

        # Report every filesystem object store this process cannot use, in the BACKGROUND (a hung mount must not hold
        # the boot), every hour, after the invalidation bus is bound so a later edit evicts what it caches.
        app.state.object_store_check_task = asyncio.create_task(
            watch_filesystem_object_stores(object_store_registry, _asp_storage, storage_provider),
        )
        from primer.object_store.sweep import StoredObjectSweeper
        stored_object_sweeper = StoredObjectSweeper(storage_provider=storage_provider, stores=object_store_registry)
        stored_object_sweeper.start(coordinator.leader_elector if scheduler is not None else None)

        # Fans session ticks out to per-workspace tap subscribers on its own bus subscription. Built before the
        # workspaces toolset so ``workspace_tap`` can capture it.
        workspace_tap_router = None
        if event_bus is not None:
            from primer.model.workspace_session import (
                WorkspaceSession as _WorkspaceSession,
            )
            from primer.tap.router import WorkspaceTapRouter

            workspace_tap_router = WorkspaceTapRouter(
                event_bus,
                storage_provider.get_storage(_WorkspaceSession),
            )
            await workspace_tap_router.start()
        app.state.workspace_tap_router = workspace_tap_router

        # Built now that scheduler, claim engine and event bus exist; any may be None, and the session tools then answer
        # ``unavailable``.
        ws_toolset = build_workspaces_toolset(
            storage_provider=storage_provider,
            workspace_registry=workspace_registry,
            scheduler=scheduler,
            claim_engine=claim_engine,
            event_bus=event_bus,
            tap_router=workspace_tap_router,
            secret_provider=secret_provider,
            resolve_provider=provider_registry.get_toolset,
        )
        provider_registry._workspaces_toolset_provider = ws_toolset  # noqa: SLF001
        app.state.workspaces_toolset = ws_toolset

        # Claim engine and scheduler state do not survive a restart but WorkspaceSession rows do: re-arm the sessions
        # that need a worker.
        # A search backfill a restart interrupted resumes through IndexingJobs; the boot does not wait for it.
        await recover_interrupted_indexing(
            storage_provider, provider_registry, semantic_search_registry, app.state.indexing_jobs,
        )
        if claim_engine is not None:
            await recover_sessions(claim_engine, scheduler, storage_provider)
            # The in-memory engine loses its TRIGGER leases on a restart: re-arm them so cron triggers keep firing.
            await recover_trigger_leases(
                claim_engine, storage_provider,
            )
            # Void orphaned ToolCallTask rows and their leases BEFORE the pool starts, so its first claim cycle sees a
            # clean table.
            await sweep_orphaned_tool_call_tasks(claim_engine, storage_provider)
            from primer.bus.scheduler_tasks import ToolWaitWakeReconciler
            from primer.claim.tool_wait_reconcile import (
                reconcile_terminal_tool_wait_parks,
            )

            await reconcile_terminal_tool_wait_parks(
                storage_provider, claim_engine, source="boot",
            )
            tool_wait_reconciler = ToolWaitWakeReconciler(
                storage_provider=storage_provider,
                claim_engine=claim_engine,
            )
            tool_wait_reconciler.start(coordinator.leader_elector)

        # Re-dispatch the webhook deliveries a crash left ``pending`` (senders never retry a 202). Runs with no claim
        # engine too. The returned task re-checks rows still inside the grace window: own it and cancel it on teardown.
        _webhook_recheck_task = await recover_webhook_deliveries(
            storage_provider,
            event_bus,
            claim_engine,
            scheduler,
            workspace_registry,
        )
        app.state.webhook_recovery_recheck_task = _webhook_recheck_task

        # Claim gauges every 10 s, for a Postgres-backed claim engine only (in-memory gauges would read 0).
        _claim_depth_task: asyncio.Task | None = None
        if (
            config.observability.enabled
            and config.observability.metrics_enabled
            and claim_engine is not None
        ):
            from primer.claim.postgres import PostgresClaimEngine as _PGClaimEngine
            if isinstance(claim_engine, _PGClaimEngine):
                _claim_depth_task = asyncio.ensure_future(
                    sample_claim_gauges(claim_engine)
                )
                logger.info("lifespan: claim gauges sampler started")

        # The always-on ``trigger`` toolset. It tolerates a None event_bus or claim_engine; fire_now dispatches, so it
        # also gets the scheduler and workspace registry, as the REST route does.
        trigger_toolset = build_trigger_toolset_provider(
            storage_provider=storage_provider,
            claim_engine=claim_engine,
            event_bus=event_bus,
            scheduler=scheduler,
            workspace_registry=workspace_registry,
            secret_provider=secret_provider,
        )
        provider_registry._trigger_toolset_provider = trigger_toolset  # noqa: SLF001
        app.state.trigger_toolset = trigger_toolset

        # The ``workspace_ext`` toolset (workspace-only yielding tools); ToolExecutionManager filters it out of chats.
        workspace_ext_toolset = build_workspace_ext_toolset(
            storage_provider=storage_provider,
        )
        provider_registry._workspace_ext_toolset_provider = (  # noqa: SLF001
            workspace_ext_toolset
        )
        app.state.workspace_ext_toolset = workspace_ext_toolset

        # The ``crud`` toolset (agent, graph and trigger construction, python toolsets), behind seeded approval
        # policies.
        crud_toolset = build_crud_toolset(
            storage_provider=storage_provider,
            claim_engine=claim_engine,
            event_bus=event_bus,
            # update_python_toolset_source evicts the registry's cached adapter, as the toolset router does.
            provider_registry=provider_registry,
            secret_provider=secret_provider,
        )
        provider_registry._crud_toolset_provider = crud_toolset  # noqa: SLF001
        app.state.crud_toolset = crud_toolset

        # The ``canvas`` toolset, the agent's door to the session canvas; the bus and workspace registry may be absent.
        canvas_toolset = build_canvas_toolset(
            storage_provider=storage_provider,
            event_bus=event_bus,
            workspace_registry=workspace_registry,
        )
        provider_registry._canvas_toolset_provider = canvas_toolset  # noqa: SLF001
        app.state.canvas_toolset = canvas_toolset

        provider_registry._stored_files_toolset_provider = build_stored_files_toolset(  # noqa: SLF001
            storage_provider=storage_provider, object_store_registry=object_store_registry, workspace_registry=workspace_registry,
            scheduler=scheduler, event_bus=event_bus,
        )

        provider_registry._artifacts_toolset_provider = build_artifacts_toolset(  # noqa: SLF001
            storage_provider=storage_provider, object_store_registry=object_store_registry,
            provider_registry=provider_registry, workspace_registry=workspace_registry,
        )

        # Every reserved provider is registered by now, so the curated-route guard can fail the boot on drift.
        await validate_curated_route_declarations(app)

        from primer.bootstrap.seed import builtin_toolset_providers, run_ensure_pass
        from primer.workspace.local_policy import validate_default_template

        # Fail the boot, loudly, when the default workspace would be seeded on a provider this
        # deployment refuses (the ensure pass below swallows a step's error and would only log it).
        await validate_default_template(
            local_workspace_policy, storage_provider, config.default_workspace_template,
        )

        # Every built-in toolset, from the live registry (seed.py), never a hand-written map, which drifts. The ensure
        # pass and the internal-collections subsystem take this one.
        builtin_providers = (
            await builtin_toolset_providers(provider_registry)
            if seed_system_collection else {}
        )

        # The wiki-layout git sync's rebuilder: the boot regeneration, strict on the wiki part, so a sync that cannot
        # apply the fetched tree fails rather than recording a state it did not apply.
        from primer.knowledge.system_collection import make_wiki_rebuilder

        app.state.wiki_rebuilder = make_wiki_rebuilder(
            storage_provider, builtin_providers,
            provider_registry=provider_registry,
            semantic_search_registry=semantic_search_registry,
        )

        _ensure = await run_ensure_pass(
            storage_provider,
            workspace_registry=workspace_registry,
            toolset_providers=builtin_providers,
            provider_registry=provider_registry,
            semantic_search_registry=semantic_search_registry,
            default_workspace_template=config.default_workspace_template,
            seed_system_collection=seed_system_collection,
        )
        if _ensure.errors:
            logger.warning("seed: ensure pass finished with errors", extra={
                "seed_errors": _ensure.errors,
            })

        worker_pool = None
        if config.runtime_mode in (
            RuntimeMode.WORKER, RuntimeMode.API_PLUS_WORKER,
        ):
            from primer.worker.pool import WorkerPool

            worker_pool = WorkerPool(
                config=config.worker,
                scheduler=scheduler,
                storage=storage_provider,
                workspace_registry=workspace_registry,
                provider_registry=provider_registry,
                semantic_search_registry=semantic_search_registry,
                router_registry=router_registry,
                approval_resolver=approval_resolver,
                channel_dispatcher=channel_dispatcher,
                event_bus=event_bus,
                object_store_registry=object_store_registry,
                secret_provider=secret_provider,
                engine=claim_engine,
            )
            logger.info("lifespan: worker_pool.start() begin")
            await worker_pool.start()
            logger.info("lifespan: worker_pool.start() done")
        app.state.worker_pool = worker_pool

        # MCP server mount (/v1/mcp): the session manager's run() owns an anyio task group, entered here and torn down
        # in the finally block. Mounting late is fine: the gate reads it off app.state per request.
        mcp_teardown = await _start_mcp_mount(
            app,
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            approval_resolver=approval_resolver,
        )
        logger.info("lifespan: MCP /v1/mcp mounted")

        # Health-probe loop, started after session recovery and the worker pool so a booting pod cannot probe before it
        # can serve: early pings race startup, and three misses flip a healthy workspace to failed.
        workspace_probe = WorkspaceProbeTask(
            storage_provider=storage_provider,
            registry=workspace_registry,
            interval_seconds=config.workspace_probe_interval_seconds,
            on_remote_answered=None if scheduler is None else partial(
                resume_workspace_after_outage,
                storage_provider=storage_provider, scheduler=scheduler, claim_engine=claim_engine,
            ),
        )
        app.state.workspace_probe = workspace_probe
        workspace_probe_runner = asyncio.create_task(
            workspace_probe.start(), name="workspace-probe",
        )
        app.state.workspace_probe_runner = workspace_probe_runner

        logger.info(
            "primer API ready",
            extra={"version": APP_VERSION, "host": config.host, "port": config.port},
        )
        try:
            yield
        finally:
            # Stop the search backfills first: their shielded terminal writes need open storage.
            try:
                await app.state.indexing_jobs.aclose()
            except Exception:
                logger.exception("indexing jobs close failed")
            # Drain the MCP session manager early — its anyio task
            # group depends on the asyncio loop being alive.
            try:
                await mcp_teardown()
            except Exception:
                logger.exception("mcp session manager teardown failed")
            # Order matters: drain the pool first so in-flight turns settle while the scheduler lives, then close the
            # scheduler, then the rest; each step is guarded. The workspace probe touches workspace_registry, so it
            # stops before workspace_registry.aclose().
            try:
                workspace_probe.stop()
                try:
                    await asyncio.wait_for(
                        workspace_probe_runner, timeout=2.0,
                    )
                except (TimeoutError, asyncio.CancelledError):
                    pass
            except Exception:
                logger.exception("workspace_probe stop failed")
            if worker_pool is not None:
                try:
                    await worker_pool.drain_and_stop()
                except Exception:
                    logger.exception("worker_pool.drain_and_stop failed")
            channel_cache_task.cancel()
            await asyncio.gather(channel_cache_task, return_exceptions=True)
            egress_refresh_task.cancel()
            await asyncio.gather(egress_refresh_task, return_exceptions=True)
            if listener_owner is not None:
                await listener_owner.stop()
            try:
                await channel_registry.aclose()
            except Exception:
                logger.exception("channel_registry.aclose failed")
            # Stop yield background tasks BEFORE the scheduler / bus
            # close so an in-flight tick doesn't race a closing bus.
            if getattr(app.state, "coordinator_sweeper", None) is not None:
                try:
                    await app.state.coordinator_sweeper.stop()
                except Exception:
                    logger.exception("coordinator_sweeper stop failed")
            for task, name in (
                (mcp_task_bridge, "mcp_task_bridge"),
                (watcher_manager, "watcher_manager"),
                (workspace_event_bridge, "workspace_event_bridge"),
                (event_retention_pruner, "event_retention_pruner"),
                (session_retention_sweeper, "session_retention_sweeper"),
                (webhook_delivery_retention_pruner, "webhook_delivery_retention_pruner"),
                (stored_object_sweeper, "stored_object_sweeper"),
                (vector_maintenance, "vector_maintenance"),
                (event_dispatcher, "event_dispatcher"),
                (timeout_sweeper, "timeout_sweeper"),
                (wait_sweeper, "wait_sweeper"),
                (stuck_session_sweeper, "stuck_session_sweeper"),
                (session_messaging_sweeper, "session_messaging_sweeper"),
                (tool_wait_reconciler, "tool_wait_reconciler"),
                (timer_scheduler, "timer_scheduler"),
                (yield_listener, "yield_listener"),
            ):
                if task is not None:
                    try:
                        await task.stop()
                    except Exception:
                        logger.exception("%s.stop failed", name)
            try:
                from primer.knowledge.system_collection import settle as settle_live_map

                await settle_live_map()                  # the live map's deferred index rebuilds run before the storage closes
            except Exception:
                logger.exception("live map flush failed")
            if workspace_tap_router is not None:
                try:
                    await workspace_tap_router.aclose()
                except Exception:
                    logger.exception("workspace_tap_router teardown failed")
            if _claim_depth_task is not None:
                try:
                    _claim_depth_task.cancel()
                    try:
                        await _claim_depth_task
                    except asyncio.CancelledError:
                        pass
                except Exception:
                    logger.exception("claim_depth_task teardown failed")
            # Sleeping until its grace-skipped ids clear the window. Anything
            # it had not re-fired yet stays pending for the next boot's sweep.
            if _webhook_recheck_task is not None:
                try:
                    _webhook_recheck_task.cancel()
                    try:
                        await _webhook_recheck_task
                    except asyncio.CancelledError:
                        pass
                except Exception:
                    logger.exception(
                        "webhook_recheck_task teardown failed"
                    )
            # Cancel the bounded default-workspace retry; what it has not ensured falls to the next boot or POST
            # /v1/setup/seed.
            try:
                from primer.bootstrap.seed import cancel_default_workspace_retries

                await cancel_default_workspace_retries()
            except Exception:
                logger.exception("default_workspace_retries teardown failed")
            if event_bus is not None:
                try:
                    await event_bus.aclose()
                except Exception:
                    logger.exception("event_bus.aclose failed")
            if scheduler is not None:
                try:
                    await scheduler.aclose()
                except Exception:
                    logger.exception("scheduler.aclose failed")
            try:
                await web_search_registry.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning("lifespan: web_search_registry aclose failed: %s", exc)
            try:
                await web_fetch_registry.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning("lifespan: web_fetch_registry aclose failed: %s", exc)
            try:
                await stt_registry.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning("lifespan: stt_registry aclose failed: %s", exc)
            try:
                await tts_registry.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning("lifespan: tts_registry aclose failed: %s", exc)
            try:
                await provider_registry.aclose()
            except Exception:
                logger.exception("provider_registry.aclose failed")
            try:
                await mcp_oauth.aclose()
            except Exception:
                logger.exception("mcp_oauth.aclose failed")
            try:
                # The token-counter threads (a no-op when no count ever ran).
                from primer.llm._tokenizer._executor import shutdown_counter_executor

                shutdown_counter_executor()
            except Exception:
                logger.exception("counter executor shutdown failed")
            try:
                await semantic_search_registry.aclose()
            except Exception:
                logger.exception("semantic_search_registry.aclose failed")
            store_check = getattr(app.state, "object_store_check_task", None)
            if store_check is not None and not store_check.done():
                store_check.cancel()
            try:
                asr = getattr(app.state, "object_store_registry", None)
                if asr is not None:
                    await asr.aclose()
            except Exception:
                logger.exception("object_store_registry.aclose failed")
            try:
                await workspace_registry.aclose()
            except Exception:
                logger.exception("workspace_registry.aclose failed")
            try:
                await app.state.machine_hub.aclose()
            except Exception:
                logger.exception("machine_hub.aclose failed")
            try:
                await secret_provider.aclose()
            except Exception:
                logger.warning("lifespan: secret_provider.aclose() failed", exc_info=True)
            try:
                await storage_provider.aclose()
            except Exception:
                logger.exception("storage_provider.aclose failed")

    return _lifespan
