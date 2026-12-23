"""Production lifespan handler (startup + shutdown wiring).

Extracted verbatim from :mod:`primer.api.app` as part of the app.py
decomposition. ``_make_lifespan`` builds the full provider / scheduler /
worker / channel / recovery wiring on startup and tears it down on
shutdown. Startup ordering is load-bearing and is preserved exactly as
it was inline in app.py. Re-exported from ``primer.api.app``.
"""

from __future__ import annotations

import asyncio
import logging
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
    check_filesystem_artifact_stores,
    mark_self_repair_patches_stale,
    recover_ic_bootstrap,
    recover_interrupted_indexing,
    recover_sessions,
    recover_trigger_leases,
    recover_webhook_deliveries,
    run_first_boot_bootstrap,
    sample_claim_gauges,
    seed_default_artifact_provider,
    sweep_orphaned_tool_call_tasks,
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
from primer.model.provider import SemanticSearchProvider
from primer.model.scheduler import RuntimeMode, SchedulerProviderType
from primer.toolset.misc import build_misc_toolset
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

    Called before ``tracing.setup`` wires its span processor: the buffer
    is a singleton that keeps whatever size it was first created with, so
    the ``config.self_repair.span_buffer_spans`` value must be applied here
    (at the lifespan call site) to reach it. A buffer already created (by
    an earlier reconfigure or a test) keeps its size.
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

        # --- Observability wiring ----------------------------------------
        # Import tracing here; start its owners only after storage
        # initialisation succeeds, so a refused boot cannot leak exporter
        # threads.
        from primer.observability import tracing as _tracing

        # Outbound request guard: the operator's internal-target allowlist
        # (empty by default) for the web tools.
        from primer.common.netguard import configure_egress_allow
        configure_egress_allow(config.egress_allow)

        # The git-collection cache root follows the configured home, so an e2e or
        # browser run (PRIMER_HOME_DIR) never clones into the owner's ~/.primer.
        # Installed process-wide here: the knowledge/toolset/worker callers read it
        # through default_cache_root() without a config in hand.
        from primer.knowledge.git_source import configure_git_cache_root
        configure_git_cache_root(config.home_dir)

        # The workspace-command sandbox policy (spec
        # 2026-12-09-sandboxed-workspace-exec, 5.2/5.4): computed once at boot
        # from the config and the platform, installed process-wide; the local
        # spawn points (exec, init commands, terminal) confine against it. A
        # host that cannot sandbox reports UNAVAILABLE, and the workspace
        # create refuses a non-privileged template with init commands up
        # front.
        from primer.workspace.local.confine import build_policy, configure_confine_policy

        confine_policy = build_policy(config)
        configure_confine_policy(confine_policy)
        logger.info("workspace exec isolation: %s", confine_policy.level.value)

        # When scheduler is unset, default to an in-memory scheduler
        # so the zero-config path boots. Operators running worker mode
        # in production should explicitly set a Postgres scheduler.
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

        # Resolve _build_storage_provider through the primer.api.app facade
        # at call time (rather than binding the name at import) so tests that
        # monkeypatch ``primer.api.app._build_storage_provider`` still steer
        # the provider the lifespan builds. This preserves the original
        # single-module patch seam after the app.py split.
        from primer.api import app as _app_facade
        storage_provider = _app_facade._build_storage_provider(config)
        await storage_provider.initialize()
        # Content and event schemas, then the ordered data migrations
        # (``primer init`` runs the same preamble). Runs BEFORE auto-bootstrap
        # so a migration never has to reason about whether a reserved row
        # exists yet: it only ever transforms rows that were already there. A
        # fresh install baselines straight to LATEST_VERSION instead of
        # running the chain against an empty database.
        from primer.storage.migrations import prepare_storage

        await prepare_storage(storage_provider)

        # The self-repair boot step (spec 5.4): a patch an earlier version
        # verified and applied reads stale under the running one, so a later
        # repair never reapplies it as if it were current.
        mark_self_repair_patches_stale(config)

        # The stored half of the egress allowlist (the ``EgressPolicy`` row, beside the env
        # baseline configured above): every process re-reads it every 5 seconds, so an admin's
        # PUT applies in every process within 5 s without a restart; a PUT applies to its own
        # process at once. A row that cannot be read or parsed keeps the last installed list
        # (the guard's own check logs and falls back to the baseline inside
        # ``install_stored_allow``).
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

        # The store secret backend opens sealed values with the same box the
        # MCP OAuth store uses (GS-14), so the box resolves before the
        # provider builds; the env backend ignores it.
        from primer.auth.secret import resolve_secret_box, resolve_session_secret

        # Resolved once (env var > db > generated and stored) and shared by the
        # cookie signer below, the token box and the secret box, so they never
        # disagree (GS-14).
        # Always: the tickets of the remote machines' links are signed with it, with login switched off too.
        session_secret = await resolve_session_secret(storage=storage_provider, auth_config=config.auth)
        secret_box = await resolve_secret_box(config, storage_provider, session_secret=session_secret)

        secret_provider = SecretProviderFactory.create(
            config.secrets or SecretProviderConfig(),
            storage_provider=storage_provider,
            secret_box=secret_box,
        )
        await secret_provider.initialize()

        # --- First-boot auto-bootstrap -----------------------------------
        # Run synchronously before serving so the reserved-id providers
        # are available by the time any request arrives. Cost <2s on
        # warm disk (models download lazily, not here).
        await run_first_boot_bootstrap(config, storage_provider)

        # Existing-install migration + break-glass: Layer 1 RBAC (Task 2)
        # added User.role, defaulting existing rows to "user". Promote
        # the oldest enabled, password-holding user to admin if no admin
        # exists yet — a no-op on fresh installs (register already makes
        # the first account admin) and on every subsequent boot.
        from primer.auth.bootstrap_admin import ensure_admin_exists

        await ensure_admin_exists(storage_provider)

        semantic_search_registry = SemanticSearchRegistry(
            storage=storage_provider.get_storage(SemanticSearchProvider),
        )
        app.state.semantic_search_registry = semantic_search_registry

        # The search-backfill registry the enable routes hand their backfills
        # to (one task per collection); closed first on shutdown.
        from primer.knowledge.indexing_jobs import IndexingJobs

        app.state.indexing_jobs = IndexingJobs()

        # Artifact storage (chat media bytes). Build the registry and seed the
        # reserved default DB-backed provider so media works with zero operator
        # config. Idempotent: a concurrent boot may race the create.
        from primer.api.registries.artifact_storage_registry import (
            ArtifactStorageRegistry,
        )
        from primer.model.provider import ArtifactStorageProvider
        _asp_storage = storage_provider.get_storage(ArtifactStorageProvider)
        artifact_storage_registry = ArtifactStorageRegistry(
            storage=_asp_storage,
            storage_provider=storage_provider,
            secret_provider=secret_provider,
        )
        app.state.artifact_storage_registry = artifact_storage_registry
        await seed_default_artifact_provider(_asp_storage)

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
            # 01a0518f: lets handle_response look up a park's OWN stored
            # event_key instead of reconstructing it - required now that
            # a graph park's key can be node-qualified.
            storage_provider=storage_provider,
        )
        # Only a process that OWNS inbound may open channel gateways. Warming a
        # chat adapter opens its inbound listener (Telegram long-poll / Slack
        # socket / Discord gateway); doing that in a worker-only process would
        # be a SECOND inbound connection competing with the API's (Telegram 409
        # Conflict; duplicate Slack/Discord deliveries). A worker-only process
        # posts over outbound-only connections and never warms (W7).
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
            artifact_registry=artifact_storage_registry,
            secret_provider=secret_provider,
        )
        channel_dispatcher = ChannelDispatcher(registry=channel_registry)
        app.state.channel_inbox = channel_inbox
        app.state.channel_registry = channel_registry
        app.state.channel_dispatcher = channel_dispatcher
        # The chat-channel warm task is deferred until AFTER the claim engine is
        # built (~app.state.claim_engine below) so warmed adapters receive it and
        # can wake the worker on inbound chat messages.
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
            ),
        )
        from primer.toolset.oauth.service import ToolsetOAuthService

        mcp_oauth = ToolsetOAuthService(
            storage_provider=storage_provider,
            secret_box=secret_box,
            public_url=config.public_url,
            auth_enabled=config.auth.enabled,
        )
        # Bootstrap the system toolset before constructing the
        # ProviderRegistry so the registry can short-circuit
        # ``get_toolset('system')`` to it.
        # Resolve the MCP stdio allowlist from AppConfig and bake it into
        # the toolset factory so every MCP provider built from a row is
        # consistently constrained.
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
                # Python toolsets resolve the CALLING workspace's runner:
                # a call from a container/k8s workspace runs in that
                # workspace's sandbox (isolation "container"); every other
                # call runs on the local hardened runner.
                workspace_registry=workspace_registry,
            ),
            trace_llm_io=config.observability.trace_llm_io,
            secret_provider=secret_provider,
        )
        system_toolset = build_system_toolset(
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            semantic_search_registry=semantic_search_registry,
            indexing_jobs=app.state.indexing_jobs,
            channel_registry=channel_registry,
            # A secret write through a tool drops the web kinds' cached builds too. The web
            # registries are constructed further down this lifespan, so the getter reads
            # app.state at hook time, not at toolset build.
            web_registries=lambda: (
                getattr(app.state, "web_search_registry", None),
                getattr(app.state, "web_fetch_registry", None),
            ),
            workspace_registry=workspace_registry,
            # Share the app-level resolver (01a06610): the
            # /tool_approval_policies/invalidate endpoint clears THIS
            # instance, and call_tool's meta-dispatch gate must see that
            # immediately rather than serving stale verdicts until TTL.
            approval_resolver=approval_resolver,
            # An update or a delete of an artifact-storage provider through a
            # tool evicts the cached store in every process: the registry
            # publishes on the invalidation bus bound below (01a11358).
            artifact_storage_registry=artifact_storage_registry,
            mcp_oauth=mcp_oauth,
            # The git collection sync/push tools resolve source.secret_id through it,
            # like the REST sync/push doors.
            secret_provider=secret_provider,
            # The system secret tools seal a written value with this box (the app's,
            # so the store backend opens it again on a later resolution).
            secret_box=secret_box,
        )
        provider_registry._system_toolset_provider = system_toolset  # noqa: SLF001
        # NOTE: the always-on _workspaces toolset is built later in this
        # lifespan (after the scheduler/claim_engine/event_bus exist) so its
        # session tools can capture those deps. See the build below.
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
        # Self-repair (spec 5.5/5.9): the remote-action preference singleton
        # and the patch store that holds the patches applied to the
        # installed code, under <data dir>/self-repair/patches.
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
        )
        tts_registry = SpeechRegistry(
            storage=storage_provider.get_storage(_TTS),
            factory=default_tts_factory,
            label="tts",
        )
        app.state.stt_registry = stt_registry
        app.state.tts_registry = tts_registry
        logger.info("lifespan: speech registries constructed")

        logger.info("lifespan: web-fetch registry + service constructed")
        # Build the always-on `web` toolset (web-search dispatching via
        # the WebSearchService + http-request primitives). Reserved id
        # without underscore.
        logger.info("lifespan: building web toolset")
        web_toolset = build_web_toolset(
            web_search_service=web_search_service,
            web_fetch_service=web_fetch_service,
            workspace_registry=workspace_registry,
        )
        logger.info("lifespan: web toolset built")
        provider_registry._web_toolset_provider = web_toolset  # noqa: SLF001
        # Build the always-on `diagnostics` toolset (the self-repair
        # surface, spec 5.1 to 5.5): the installation facts, the in-memory
        # buffers, the patch store the lifespan constructed above, and the
        # GitHub remote actions. Admin-only; its write tools ship approval
        # gates (primer.toolset.admin_gates).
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
        # this box, the same one the store backend and the MCP OAuth store use (GS-14).
        app.state.secret_box = secret_box
        app.state.provider_registry = provider_registry
        app.state.mcp_oauth = mcp_oauth
        app.state.workspace_registry = workspace_registry
        # The remote machines' connections to this process.
        app.state.machine_hub = MachineHub(
            storage_provider, owner_url=lambda: resolved_advertise_url(config), secret=session_secret,
        )
        app.state.system_toolset = system_toolset
        app.state.misc_toolset = misc_toolset
        app.state.web_toolset = web_toolset
        app.state.diagnostics_toolset = diagnostics_toolset
        app.state.config = config
        # The session log settings apply to this process whether or not it runs a worker: a steer is committed here.
        from primer.workspace.message_log import apply_worker_config

        apply_worker_config(config.worker)

        # The cookie-signing secret resolved above. Stashed on app.state so
        # the auth router + middleware can sign / verify session cookies
        # without re-reading from storage on every request.
        if config.auth.enabled:
            app.state.session_secret = session_secret
            logger.info("auth: session secret resolved")
        else:
            app.state.session_secret = None
            logger.warning("auth: disabled via config; running unauthenticated")

        # Graph router registry — singleton consumed by the worker
        # pool's _build_graph_executor when a graph has callable-router
        # edges (`_CallableRouter` discriminator). Empty at startup;
        # operators register callables via a startup hook or a future
        # POST /v1/_graph_routers/{id} endpoint. Graphs with only
        # static + json_path edges work fine without any registration.
        from primer.graph.router import RouterRegistry

        router_registry = RouterRegistry()
        app.state.router_registry = router_registry

        # --- Scheduler + worker pool wiring (Task 23) ----------------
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
            # An in-memory scheduler keeps its claim engine in this process, so
            # it is only correct when this process is the only one that claims
            # or resumes a session. runtime_mode=api+worker (the default
            # install) is exactly that: the API and the worker pool share the
            # one scheduler, every lease and every resumable park is made and
            # seen by the same engine, so there is nothing to be unsynchronised
            # and the wiring is healthy (C-036). runtime_mode=worker is the
            # unsafe one: a worker-only process has a peer API process with its
            # own engine, so a lease armed in one is invisible to the other and
            # parked rows flipped to 'resumable' in shared storage are never
            # re-claimed (sessions are double-claimed or silently stranded).
            # runtime_mode=api runs no worker here, so it claims nothing.
            # Production topologies beyond one process use the Postgres
            # scheduler; running several replicas of an api+worker process over
            # the in-memory scheduler is unsupported, but one process cannot
            # see its replicas, so that stays an operator rule (docs), not a
            # signal. We log AND surface the unsafe case on /v1/health
            # (SchedulerHealth.degraded) so a misconfigured deployment is
            # observable, not just buried in boot logs. There is no
            # strict/fail-fast config knob today, so this stays a degraded
            # signal rather than a hard ConfigError; add one here if a strict
            # mode is introduced. See spec §9.1.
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

        # --- Event bus + yield background tasks (M2/M3) -------------
        # Bus drives the yielding-tool wake path: tool endpoints
        # publish; the listener mark_resumable()s parked rows; the
        # timer scheduler republishes due timer:* parks; the sweeper
        # catches expired non-timer parks. All bound to the same bus.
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
        task_ask_reconciler = None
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

            # Pair the bus to the scheduler flavour: postgres scheduler
            # → LISTEN/NOTIFY bus (cross-app delivery); in-memory
            # scheduler → in-process bus.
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
            # The artifact-storage registry is a second cache on the same bus: an edit of a provider row in ANY process (a REST edit on the API, a tool
            # in a worker) drops this process's cached store too.
            await artifact_storage_registry.bind_invalidation_bus(coordinator.invalidation_bus)
            # The semantic-search, web-search, web-fetch, speech and workspace-provider caches are per process too: an edit of a row in the API must
            # reach the worker that runs the agent turns, and one made by a tool in a worker must reach the API (GX-3).
            for _registry in (
                semantic_search_registry, web_search_registry, web_fetch_registry, stt_registry, tts_registry, workspace_registry,
            ):
                await _registry.bind_invalidation_bus(coordinator.invalidation_bus)
            # The approval gate caches its policy lookups per process: an edit in any process must reach every gate (GS-28).
            await approval_resolver.bind_invalidation_bus(coordinator.invalidation_bus)
            await provider_registry.bind_rate_limiter(coordinator.rate_limiter)
            stt_registry.bind_rate_limiter(coordinator.rate_limiter)
            tts_registry.bind_rate_limiter(coordinator.rate_limiter)
            # Re-bind the channel inbox now that the event bus exists.
            # ChannelInbox was constructed earlier (lines 102-104) with
            # event_bus=None because the bus is built later in the
            # lifespan (the bus depends on the scheduler, which depends
            # on the storage layer). Without this re-bind, the inbox's
            # publish path crashes with AttributeError on .publish.
            channel_inbox._event_bus = event_bus
            channel_registry.set_event_bus(event_bus)
            logger.info("lifespan: starting yield listener / timer / sweeper")
            from primer.model.workspace_session import (
                WorkspaceSession as _WorkspaceSession,
            )
            # One set of wake collaborators for every route that fires a stored
            # wait (non-blocking waits, Task 3): the listener, the dispatcher's
            # sinks and the sweeper. The provider resolver is the registry's
            # own get_toolset, the way the worker's resume path reaches it
            # (primer/worker/graph_resume.py).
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
                scheduler=scheduler,
                workspace_registry=workspace_registry,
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
                storage_provider=storage_provider,
                retention_days=config.webhook_delivery_retention_days,
            )
            webhook_delivery_retention_pruner.start(coordinator.leader_elector)

            # Runs maintain_indexes on each semantic-search provider's reindex_cron (Lance: nightly), on the leader only (GI-28).
            from primer.model.providers.vector import SemanticSearchProvider as _SemanticSearchProvider
            from primer.vector.maintenance import VectorMaintenance
            vector_maintenance = VectorMaintenance(
                storage=storage_provider.get_storage(_SemanticSearchProvider),
                registry=semantic_search_registry,
            )
            vector_maintenance.start(coordinator.leader_elector)

            # Ends sessions whose first turn never ran. Without this a lost claim leaves a
            # non-terminal row forever, and a `parallelism="skip"` subscription will not fire
            # while one exists — so a single stuck session silently halts its trigger.
            from primer.bus.scheduler_tasks import StuckSessionSweeper
            stuck_session_sweeper = StuckSessionSweeper(
                session_storage=storage_provider.get_storage(_WorkspaceSession),
                # Without the engine the sweeper cannot tell a session whose first turn
                # is still running from one that never started, and defaults to reaping
                # neither. Passing it is what keeps the sweeper both safe and useful.
                claim_engine=claim_engine,
            )
            stuck_session_sweeper.start(coordinator.leader_elector)

            # Delivers the queued messages of a session at rest that no turn boundary will come to (audit G7-14): a worker that died
            # between a turn's terminal write and its drain, a realize whose wake failed. Leader-elected, so one process sweeps; its
            # first tick runs when it takes the role (at boot on the first process to win it), then every poll.
            from primer.bus.scheduler_tasks import SessionMessagingSweeper
            session_messaging_sweeper = SessionMessagingSweeper(
                storage_provider=storage_provider,
                scheduler=scheduler,
                claim_engine=claim_engine,
                workspace_registry=workspace_registry,
                event_bus=event_bus,
            )
            session_messaging_sweeper.start(coordinator.leader_elector)

            # watch_files watcher manager — resolves workspace_id →
            # WatchProbe via the workspace registry.
            # Local workspaces expose a `root` Path → HostInotifyProbe.
            # Container / k8s workspaces expose `_sandbox` (a WSSandbox with
            # a RuntimeClient) + `_workspace_root` → WSWatchProbe.
            # Unknown / destroyed workspaces → None (manager skips).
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

            # Workspace lifecycle events (wave-2 spec Part 3): one
            # runtime stream per opted-in workspace, emitted onto the
            # platform event log by the leader.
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

            # MCP task bridge — polls parked mcp_task:* sessions
            # and republishes results onto the bus. The bridge looks
            # up the right MCP provider via the provider_registry, so
            # task-style tools across many MCP servers all funnel
            # through one bridge.
            mcp_task_bridge = McpTaskBridge(
                bus=event_bus,
                scheduler=scheduler,
                provider_registry=provider_registry,
                storage_provider=storage_provider,
            )
            mcp_task_bridge.start(coordinator.leader_elector)
            logger.info("lifespan: mcp task bridge started")

            # The waits' expiries and delivery retries (non-blocking waits,
            # Task 3): a timer: wait fires on its event, every other due
            # wait times out, and a fired wait whose delivery never lands
            # is retried (a gone session ends it cancelled with a note).
            wait_sweeper = WaitSweeper(wait_deps=wait_deps)
            wait_sweeper.start(coordinator.leader_elector)
            logger.info("lifespan: wait sweeper started")

            # CoordinatorSweeper only runs against a Postgres-backed
            # storage provider — it issues SQL DELETEs through the
            # asyncpg pool. With InMemoryEventBus the storage is
            # SQLite (no .pool) so the sweep would crash every 30s.
            if isinstance(event_bus, PostgresEventBus):
                from primer.coordinator.sweeper import CoordinatorSweeper

                coordinator_sweeper = CoordinatorSweeper(storage_provider=storage_provider)
                coordinator_sweeper.start(coordinator.leader_elector)
                app.state.coordinator_sweeper = coordinator_sweeper
        app.state.event_bus = event_bus
        app.state.claim_engine = claim_engine
        # A machine that connects again resumes the sessions it left paused (spec 5.9).
        if scheduler is not None:
            app.state.machine_hub.on_connected = partial(
                resume_after_outage, storage_provider=storage_provider, scheduler=scheduler, claim_engine=claim_engine,
            )
        # Action-event recorder: every non-CRUD emission site goes
        # through this. bus=None (scheduler disabled) still records;
        # the dispatcher then relies on its poll interval.
        from primer.events.recorder import EventRecorder as _EventRecorder
        app.state.event_recorder = _EventRecorder(
            storage_provider.get_event_store(), event_bus,
        )

        # Now that the claim engine exists, hand it to the channel registry so
        # warmed (and lazily built) adapters can wake the worker via
        # claim_engine.upsert on inbound chat messages. Then bring chat-driven
        # bots online: session channels start on the first outbound park, but a
        # chat is user-initiated and has no other start trigger, so warm the
        # enabled chat-channel adapters. Run it in the BACKGROUND so server
        # readiness is not gated on bot gateway connects (a Discord gateway can
        # take seconds to reach READY).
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

        # Name every filesystem artifact store this process cannot use (a pod without the shared volume) in the log, in the BACKGROUND: a root
        # on a slow or hung mount never holds the boot, and the check never raises. It runs after the invalidation bus is bound, so a store it
        # caches is evicted by a later edit made in any process.
        app.state.artifact_store_check_task = asyncio.create_task(
            check_filesystem_artifact_stores(artifact_storage_registry, _asp_storage),
        )

        # Process-local fan-out of session ticks to per-workspace tap
        # subscribers (the workspace dimension of the tick router). Owns
        # its own bus subscription — a second broadcast subscription
        # alongside the session-tick forwarder keeps the tap decoupled.
        # Built BEFORE the workspaces toolset so the ``workspace_tap``
        # drain tool can capture it for its bounded long-poll.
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

        # Build the always-on _workspaces toolset now that the scheduler,
        # claim engine, and event bus exist (any may be None when no
        # scheduler is configured; the session tools degrade to an
        # ``unavailable`` error in that case).
        ws_toolset = build_workspaces_toolset(
            storage_provider=storage_provider,
            workspace_registry=workspace_registry,
            scheduler=scheduler,
            claim_engine=claim_engine,
            event_bus=event_bus,
            tap_router=workspace_tap_router,
            secret_provider=secret_provider,
        )
        provider_registry._workspaces_toolset_provider = ws_toolset  # noqa: SLF001
        app.state.workspaces_toolset = ws_toolset

        # --- Session recovery on startup -----------------------------------
        # The claim engine + scheduler are in-memory; their state does NOT
        # survive a process restart. Persisted WorkspaceSession rows DO.
        # Scan for non-ENDED rows and re-arm the engine so workers can
        # claim them again. Without this, a session created in the
        # previous process sits at status=RUNNING forever with no owner
        # — the diagnostic-report Bug 1.
        # A search backfill interrupted by a restart resumes now through the app's IndexingJobs: the row goes to "indexing" and the boot does not wait for it (KN-13).
        await recover_interrupted_indexing(
            storage_provider, provider_registry, semantic_search_registry, app.state.indexing_jobs,
        )
        if claim_engine is not None:
            await recover_sessions(claim_engine, scheduler, storage_provider)
            # The in-memory engine loses its TRIGGER leases on a restart
            # (the SESSION leases were just re-armed above): re-arm them
            # idempotently from the persisted rows so a cron trigger keeps
            # firing. (Review 2026-11-23 finding 1.2.)
            await recover_trigger_leases(
                claim_engine, storage_provider,
            )
            # The executor's boot sweep (BPF wave 1, its step 9): void the
            # orphaned ToolCallTask rows and delete their leases BEFORE the
            # pool starts, so a reclaimed task is never an orphan and the
            # pool's first claim cycle sees a clean task table. Shares the
            # executor's own liveness predicate, so the two cannot drift.
            await sweep_orphaned_tool_call_tasks(claim_engine, storage_provider)
            from primer.bus.scheduler_tasks import (
                TaskAskDecisionReconciler,
                ToolWaitWakeReconciler,
            )
            from primer.claim.task_ask_reconcile import (
                reconcile_staged_task_asks,
            )
            from primer.claim.tool_wait_reconcile import (
                reconcile_terminal_tool_wait_parks,
            )

            # Repair accepted task-ask decisions before terminal tool-wait
            # wake repair: a quarantine may make the task the final sibling.
            await reconcile_staged_task_asks(
                storage_provider, claim_engine, source="boot",
            )
            await reconcile_terminal_tool_wait_parks(
                storage_provider, claim_engine, source="boot",
            )
            task_ask_reconciler = TaskAskDecisionReconciler(
                storage_provider=storage_provider,
                claim_engine=claim_engine,
            )
            tool_wait_reconciler = ToolWaitWakeReconciler(
                storage_provider=storage_provider,
                claim_engine=claim_engine,
            )
            task_ask_reconciler.start(coordinator.leader_elector)
            tool_wait_reconciler.start(coordinator.leader_elector)

        # --- Chat recovery on startup --------------------------------------
        # Same shape as session recovery above but for the chat surface.
        # A chat row at turn_status='claimable' or 'running' with no
        # lease (because the worker died between writing a chat message
        # and releasing) would otherwise sit stuck forever — see
        # bug-2026-06-02T192011Z-8feeba2a. ChatClaimAdapter's
        # eligibility predicate requires turn_status in {claimable,
        # running} and chat.status='active', so we only re-arm rows
        # that match.
        # --- Webhook delivery recovery on startup --------------------------
        # The webhook endpoint persists a pending WebhookDelivery row before
        # its fire-and-forget BackgroundTask dispatches. A crash between the
        # 202 and dispatch completion leaves the row 'pending' and the
        # delivery lost (senders never retry a 202). Re-dispatch stale
        # pending rows via the same _dispatch_webhook path. Runs regardless
        # of claim_engine (fresh-session subs need it, but plain webhook
        # subs do not); the dispatcher tolerates a None claim_engine.
        # The sweep is one-shot, so rows still inside the grace window when it
        # runs would otherwise wait for the NEXT boot (possibly never). It
        # hands back a single task that re-checks exactly those ids once they
        # clear the window; we own it and cancel it on teardown so it cannot
        # outlive the app.
        _webhook_recheck_task = await recover_webhook_deliveries(
            storage_provider,
            event_bus,
            claim_engine,
            scheduler,
            workspace_registry,
        )
        app.state.webhook_recovery_recheck_task = _webhook_recheck_task

        # --- Observability: claim gauges sampler (queue depth + active) ----
        # Runs every 10s when the claim engine is Postgres-backed and
        # metrics are enabled.  In-memory engine doesn't need it (the
        # metrics would always be 0 outside tests).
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

        # Build the always-on ``trigger`` toolset (Phase 8). It tolerates a
        # None event_bus / claim_engine: the service
        # layer treats those collaborators as best-effort. fire_now
        # dispatches, so it gets what the REST fire_now route reads from
        # app.state: the scheduler and the workspace registry too.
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

        # Build the always-on ``workspace_ext`` toolset (workspace-only
        # yielding tools: sleep, watch_files, invoke_graph,
        # subscribe_to_trigger). Its tools are filtered out of chat tool
        # contexts at the ToolExecutionManager resolution choke point.
        workspace_ext_toolset = build_workspace_ext_toolset(
            storage_provider=storage_provider,
        )
        provider_registry._workspace_ext_toolset_provider = (  # noqa: SLF001
            workspace_ext_toolset
        )
        app.state.workspace_ext_toolset = workspace_ext_toolset

        # Build the always-on ``crud`` toolset (S5): agent/graph/trigger
        # construction plus python-toolset management, all behind the
        # seeded approval policies. Needs claim_engine/event_bus for the
        # trigger handlers, so it is built alongside the trigger toolset.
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

        # Build the always-on ``canvas`` toolset (pivot P5): the agent's door to the session canvas. The bus publishes the canvas frame
        # and the record ticks, the workspace registry lets an operator's batch write its record; both tolerate being absent.
        canvas_toolset = build_canvas_toolset(
            storage_provider=storage_provider,
            event_bus=event_bus,
            workspace_registry=workspace_registry,
        )
        provider_registry._canvas_toolset_provider = canvas_toolset  # noqa: SLF001
        app.state.canvas_toolset = canvas_toolset

        # M5: every reserved provider is on the registry by this point, so the
        # curated-route liveness guard (each declared curated id must be a live
        # tool) can fail the boot on drift before the first request.
        await validate_curated_route_declarations(app)

        from primer.bootstrap.seed import builtin_toolset_providers, run_ensure_pass
        from primer.workspace.local_policy import validate_default_template

        # Fail the boot, loudly, when the default workspace would be seeded on a provider this
        # deployment refuses (the ensure pass below swallows a step's error and would only log it).
        await validate_default_template(
            local_workspace_policy, storage_provider, config.default_workspace_template,
        )

        # Every built-in toolset, from the live registry (seed.py): all the
        # reserved providers are on it by this point (built above). A
        # hand-written map here used to drift from the seed route's, and so did
        # the internal-collections subsystem's (this lifespan's lacked ``crud``,
        # the bootstrap route's also ``collections``): the ensure pass and that
        # subsystem take this one map now.
        builtin_providers = (
            await builtin_toolset_providers(provider_registry)
            if seed_system_collection else {}
        )

        # The callable a wiki-layout git sync injects into its syncer (task 3.2 step B):
        # the boot's own regeneration, run strict on the wiki part over the materialized
        # fetch, so a sync that cannot apply the fetched tree fails instead of recording
        # a state it did not apply. With the seed opt-out the map is empty and such a sync
        # fails the same way, loudly.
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
        # (The workspace tap router is constructed earlier, before the
        # workspaces toolset, so the ``workspace_tap`` drain tool can
        # capture it. See above.)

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
                artifact_storage_registry=artifact_storage_registry,
                secret_provider=secret_provider,
                engine=claim_engine,
            )
            logger.info("lifespan: worker_pool.start() begin")
            await worker_pool.start()
            logger.info("lifespan: worker_pool.start() done")
        app.state.worker_pool = worker_pool

        # --- MCP server mount (/v1/mcp) ----------------------------------
        # Spec §4-5: StreamableHTTP MCP transport exposed at /v1/mcp,
        # gated by AuthMiddleware-populated scope state. The session
        # manager's run() is an async context that owns an anyio task
        # group; we enter it here and tear it down in the finally
        # block alongside the other long-lived services. Late mount
        # (after _mount_routers ran during create_app) is fine —
        # Starlette permits mid-lifespan mounts and the gate looks up
        # the session manager off app.state at request time.
        mcp_teardown = await _start_mcp_mount(
            app,
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            approval_resolver=approval_resolver,
        )
        logger.info("lifespan: MCP /v1/mcp mounted")

        # Workspace health-probe loop. Pings each running/failed workspace
        # at ``workspace_probe_interval_seconds`` cadence, flips phase on
        # three-strike misses/hits. Started here — AFTER recover_sessions
        # and worker_pool.start() above, immediately before the app
        # declares itself ready — not up near workspace_registry's own
        # construction, so a booting pod structurally cannot probe before
        # it can actually serve: a freshly-started replacement pod used to
        # begin ticking (with a clean, in-process 0-miss streak) hundreds
        # of lines before the app had settled, so its first few pings
        # raced the app's own startup rather than reflecting real
        # workspace health, and three strikes (default 90s) was enough to
        # flip a perfectly healthy workspace to failed (01a0533c, live
        # SEV). WorkspaceProbeTask also waits one interval before its own
        # first tick (defense-in-depth for any other construction site).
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
            # Stop the search backfills first, so their shielded terminal
            # writes land while storage is still open, and the boot reset
            # is only the backstop for a process that dies first.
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
            # Order matters: drain the pool first so in-flight turns get
            # a chance to settle while the scheduler is still alive,
            # then close the scheduler, then the rest of the
            # subsystems. Each step is guarded so a teardown failure
            # downstream still runs the others.
            # Stop the workspace probe early — independent of the
            # scheduler/bus, but it touches the workspace_registry
            # so it must finish before workspace_registry.aclose().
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
                (
                    webhook_delivery_retention_pruner,
                    "webhook_delivery_retention_pruner",
                ),
                (vector_maintenance, "vector_maintenance"),
                (event_dispatcher, "event_dispatcher"),
                (timeout_sweeper, "timeout_sweeper"),
                (wait_sweeper, "wait_sweeper"),
                (stuck_session_sweeper, "stuck_session_sweeper"),
                (session_messaging_sweeper, "session_messaging_sweeper"),
                (task_ask_reconciler, "task_ask_reconciler"),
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
            # The bounded default-workspace retry (primer.bootstrap.seed): a boot
            # that deferred the default workspace's create because another boot
            # held the claim to it. Anything it had not ensured yet falls to the
            # next boot's ensure pass, or to POST /v1/setup/seed, once the claim
            # is stale.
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
            store_check = getattr(app.state, "artifact_store_check_task", None)
            if store_check is not None and not store_check.done():
                store_check.cancel()
            try:
                asr = getattr(app.state, "artifact_storage_registry", None)
                if asr is not None:
                    await asr.aclose()
            except Exception:
                logger.exception("artifact_storage_registry.aclose failed")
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
