"""Router registration for the app."""

from __future__ import annotations

from fastapi import FastAPI

from primer.api.routers import (
    compute,
    health,
    internal_collections,
    knowledge,
    machines as machines_router,
    providers,
    sessions as sessions_router,
    waits as waits_router,
    workers as workers_router,
    workspaces as workspaces_router,
    yields as yields_router,
)
from primer.api.routers.auth import auth_router
from primer.api.routers.egress import egress_policy_router
from primer.api.routers.hf_hub import hf_hub_router
from primer.api.routers.semantic_search import (
    semantic_search_provider_helpers_router,
    semantic_search_router,
)
from primer.api.routers.web_fetch import (
    web_fetch_active_config_read_router,
    web_fetch_active_config_write_router,
    web_fetch_providers_helpers_read_router,
    web_fetch_providers_helpers_write_router,
    web_fetch_providers_read_router,
    web_fetch_providers_write_router,
)
from primer.api.routers.web_search import (
    web_search_active_config_read_router,
    web_search_active_config_write_router,
    web_search_providers_helpers_read_router,
    web_search_providers_helpers_write_router,
    web_search_providers_read_router,
    web_search_providers_write_router,
)
from primer.api.version import API_VERSION
from primer.model.scheduler import RuntimeMode


def _mount_routers(
    app: FastAPI,
    runtime_mode: RuntimeMode = RuntimeMode.API_PLUS_WORKER,
) -> None:
    """Mount routers under the API version prefix; in WORKER mode only health and workers."""
    from fastapi import Depends
    from primer.api.deps import require_admin, require_user, serve_global_settings

    prefix = f"/{API_VERSION}"
    # Always-on routers — health probes + worker observability/drain.
    # Public: no auth dep so liveness/readiness probes work pre-login.
    app.include_router(health.router, prefix=prefix)
    app.include_router(workers_router.router, prefix=prefix)
    # Auth router: public by design, in every runtime mode; it enforces single-user-v1 itself.
    app.include_router(auth_router, prefix=prefix)
    # SSO login and callback: public by design, in every runtime mode.
    from primer.api.routers.sso import sso_router
    app.include_router(sso_router, prefix=prefix)
    from primer.api.routers.mcp_oauth import mcp_oauth_public_router
    app.include_router(mcp_oauth_public_router, prefix=prefix)

    if runtime_mode == RuntimeMode.WORKER:
        return
    # The canvas frame's public routes: OUTSIDE /v1 with no auth dependency, as the sandboxed (opaque-origin) frame
    # sends no cookie, so a file URL is its own credential. Never in WORKER.
    from primer.api.routers.canvas import canvas_public_router
    app.include_router(canvas_public_router)
    # Links to stored files, outside /v1 too: a visitor without a session is sent to sign in, so the route checks it itself.
    from primer.api.routers.stored_files import file_links_router
    app.include_router(file_links_router)
    # Artifacts, outside /v1 as well: a public one has visitors without a session, and the frame that shows it sends no cookie.
    from primer.api.routers.artifact_pages import artifact_pages_router
    from primer.api.routers.artifact_passes import artifact_passes_router
    from primer.api.routers.page_calls import page_approvals_router, page_calls_router
    from primer.api.routers.page_runs import page_runs_router
    app.include_router(artifact_passes_router)
    app.include_router(page_approvals_router)
    app.include_router(artifact_pages_router)
    # The remote machines' routes: each checks its own credential (join token, machine key or signed ticket), so no auth dependency.
    from primer.api.routers.runners import runners_router
    app.include_router(runners_router, prefix=prefix)

    # Role gates at include time: admin_dep for provider and system config, user_dep for feature routers.
    # Global-settings routers are split by verb: reads at the user tier with secrets masked (for non-admins no key tail
    # and no URL userinfo), writes admin. Restricted users reach NO entity router. WebSocket routes are not gated here
    # (require_* get request=None), so WS handlers enforce roles themselves.
    admin_dep = [Depends(require_admin)]
    user_dep = [Depends(require_user)]
    # What a page does as its viewer: by pass only, and not in the API's description.
    for _router in (page_calls_router, page_runs_router):
        app.include_router(_router, dependencies=user_dep)
    settings_read_dep = [*user_dep, Depends(serve_global_settings)]

    # API token CRUD: cookie-only inside the router, so a bearer token cannot manage tokens; restricted users cannot.
    from primer.api.routers.api_tokens import api_tokens_router
    app.include_router(api_tokens_router, prefix=prefix, dependencies=user_dep)

    # Username-prefix lookup for the Share dialog: id + username of enabled,
    # non-restricted users only; the full user list stays admin-only.
    from primer.api.routers.access import users_lookup_router
    app.include_router(users_lookup_router, prefix=prefix, dependencies=user_dep)

    # Event log and subscriptions: reads are redacted and split by role inside the route; subscriptions stay admin.
    from primer.api.routers.events import (
        event_subscription_router,
        events_router,
    )
    app.include_router(events_router, prefix=prefix, dependencies=user_dep)
    app.include_router(
        event_subscription_router, prefix=prefix, dependencies=admin_dep,
    )

    # Which optional extras this deployment has, so the console renders capability-aware states.
    from primer.api.routers import capabilities
    app.include_router(capabilities.router, prefix=prefix, dependencies=user_dep)

    # OIDC account linking: require_user, on a router separate from the public sso_router so a gate cannot leak to (or
    # off) login.
    from primer.api.routers.sso import sso_authed_router
    app.include_router(sso_authed_router, prefix=prefix, dependencies=user_dep)

    # Providers are system configuration, so admin. Helpers before CRUD so /_types wins over /{id}; the use grants
    # (``/{plural}/{id}/access``, user tier, admin-only in the service) before every admin CRUD router.
    from primer.api.routers.infra_access import infra_access_routers
    for _router in infra_access_routers:
        app.include_router(_router, prefix=prefix, dependencies=user_dep)
    app.include_router(providers.llm_provider_types_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(providers.embedding_provider_types_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(providers.cross_encoder_provider_types_router, prefix=prefix, dependencies=admin_dep)
    # The Hugging Face Hub model check the Register overlay and the system tool ask before a Hugging Face provider is created (spends the network: admin).
    app.include_router(hf_hub_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(providers.llm_provider_router, prefix=prefix, dependencies=admin_dep)

    # First-run setup: explicit seeding + the operator/builder reset.
    # Admin-only; the wizard calls /setup/seed on completion.
    from primer.api.routers.setup import setup_router
    app.include_router(setup_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(providers.embedding_provider_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(providers.cross_encoder_provider_router, prefix=prefix, dependencies=admin_dep)
    # ModelProfile CRUD is provider configuration, so admin. The choices list is user tier (an agent names its profile)
    # and MUST come before model_profile_router, or GET /{id} reads /model_profiles/choices.
    from primer.api.routers.model_profiles import model_profile_choices_router, model_profile_router
    app.include_router(model_profile_choices_router, prefix=prefix, dependencies=user_dep)
    app.include_router(model_profile_router, prefix=prefix, dependencies=admin_dep)
    # Toolsets are authoring, so require_user. builtin_toolsets_router MUST precede toolset_router, or /toolsets/builtin
    # is read as toolset_id="builtin".
    app.include_router(providers.builtin_toolsets_router, prefix=prefix, dependencies=user_dep)
    from primer.api.routers.mcp_oauth import mcp_oauth_router
    app.include_router(mcp_oauth_router, prefix=prefix, dependencies=user_dep)
    # The toolset access sub-resource is mounted before the CRUD router
    # (route-order rule in _crud.py).
    app.include_router(providers.toolset_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(providers.toolset_router, prefix=prefix, dependencies=user_dep)
    # Flat tool catalogue for the graph editor's ToolCall picker.
    from primer.api.routers.tools import tools_router
    app.include_router(tools_router, prefix=prefix, dependencies=user_dep)
    # SemanticSearchProvider: admin. Helpers before CRUD so the literal paths win over /{id}.
    app.include_router(
        semantic_search_provider_helpers_router, prefix=prefix, dependencies=admin_dep,
    )
    app.include_router(semantic_search_router, prefix=prefix, dependencies=admin_dep)
    from primer.api.routers.object_store import (
        object_store_active_config_read_router,
        object_store_active_config_write_router,
        object_store_health_router,
        object_store_helpers_read_router,
        object_store_helpers_write_router,
        object_store_read_router,
        object_store_write_router,
    )
    # Global settings: read parts at the user tier (secrets masked), writes admin; helpers before CRUD, as above.
    app.include_router(object_store_health_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(object_store_helpers_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(object_store_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(object_store_active_config_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(object_store_helpers_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(object_store_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(object_store_active_config_write_router, prefix=prefix, dependencies=admin_dep)
    # web_search and web_fetch settings: the same split, with both helper routers before their CRUD parts.
    app.include_router(web_search_providers_helpers_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(web_search_providers_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(web_search_active_config_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(web_fetch_providers_helpers_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(web_fetch_providers_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(web_fetch_active_config_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(web_search_providers_helpers_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(web_search_providers_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(web_search_active_config_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(web_fetch_providers_helpers_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(web_fetch_providers_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(web_fetch_active_config_write_router, prefix=prefix, dependencies=admin_dep)
    # The egress allowlist setting (the stored half of the guard's allowlist, beside the
    # env baseline): the read and the write are both admin-only, so one router.
    app.include_router(egress_policy_router, prefix=prefix, dependencies=admin_dep)
    # Speech providers (ASR / TTS) - global settings, same split as above:
    # helpers BEFORE CRUD so /_test and /_types beat /{id}.
    from primer.api.routers.speech import (
        speech_active_config_read_router,
        speech_active_config_write_router,
        stt_providers_helpers_read_router,
        stt_providers_helpers_write_router,
        stt_providers_read_router,
        stt_providers_write_router,
        tts_providers_helpers_read_router,
        tts_providers_helpers_write_router,
        tts_providers_read_router,
        tts_providers_write_router,
    )
    app.include_router(stt_providers_helpers_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(stt_providers_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(tts_providers_helpers_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(tts_providers_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(speech_active_config_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(stt_providers_helpers_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(stt_providers_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(tts_providers_helpers_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(tts_providers_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(speech_active_config_write_router, prefix=prefix, dependencies=admin_dep)
    # Audio proxy. Browser-facing, so it is a FEATURE surface (require_user)
    # rather than admin: any signed-in operator may dictate or listen.
    from primer.api.routers.audio import audio_router
    app.include_router(audio_router, prefix=prefix, dependencies=user_dep)
    # Compute (Agent, Graph): authoring. Each access sub-resource mounts before its CRUD router (route order, _crud.py).
    app.include_router(compute.agent_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(compute.agent_router, prefix=prefix, dependencies=user_dep)
    app.include_router(compute.graph_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(compute.graph_router, prefix=prefix, dependencies=user_dep)
    # Knowledge (Collection, Document): the access sub-resource mounts before its CRUD router.
    app.include_router(knowledge.collection_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(knowledge.collection_router, prefix=prefix, dependencies=user_dep)
    app.include_router(knowledge.document_router, prefix=prefix, dependencies=user_dep)
    # Internal (system) collections config/bootstrap — admin only.
    app.include_router(internal_collections.router, prefix=prefix, dependencies=admin_dep)
    # Workspaces: provider CRUD is admin, the workspace feature require_user. The provider choices list is user tier and
    # MUST come before provider_router, or GET /{id} reads /workspace_providers/_choices.
    app.include_router(workspaces_router.provider_choices_router, prefix=prefix, dependencies=user_dep)
    app.include_router(workspaces_router.provider_router, prefix=prefix, dependencies=admin_dep)
    # The remote machine's admin routes (join token, status, disconnect): the same admin tier as the provider CRUD,
    # and after it so the provider rows exist first.
    app.include_router(machines_router.machines_router, prefix=prefix, dependencies=admin_dep)
    # The template access sub-resource is mounted before the CRUD router (route-order rule in _crud.py).
    app.include_router(workspaces_router.workspace_template_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(workspaces_router.template_router, prefix=prefix, dependencies=user_dep)
    # The sharing sub-resource BEFORE the workspace routes: its
    # /workspaces/{id}/access path must not fall through to the CRUD router.
    app.include_router(workspaces_router.workspace_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(workspaces_router.workspace_router, prefix=prefix, dependencies=user_dep)
    app.include_router(workspaces_router.sessions_router, prefix=prefix, dependencies=user_dep)
    app.include_router(workspaces_router.files_router, prefix=prefix, dependencies=user_dep)
    from primer.api.routers.stored_files import stored_files_router
    app.include_router(stored_files_router, prefix=prefix, dependencies=user_dep)
    from primer.api.routers.artifacts import artifacts_router
    app.include_router(artifacts_router, prefix=prefix, dependencies=user_dep)
    from primer.api.routers.artifact_settings import artifact_permissions_router, artifact_sites_router
    app.include_router(artifact_permissions_router, prefix=prefix, dependencies=user_dep)
    app.include_router(artifact_sites_router, prefix=prefix, dependencies=admin_dep)
    # Collection<->Workspace mounts — import/list/detach a collection into a
    # running workspace; a workspace sub-resource like files => require_user.
    app.include_router(workspaces_router.log_router, prefix=prefix, dependencies=user_dep)
    app.include_router(workspaces_router.yields_pending_router, prefix=prefix, dependencies=user_dep)
    # Workspace events history: a workspace sub-resource like files and log.
    app.include_router(workspaces_router.events_router, prefix=prefix, dependencies=user_dep)
    # Sessions — feature => require_user.
    app.include_router(sessions_router.nested_session_router, prefix=prefix, dependencies=user_dep)
    app.include_router(sessions_router.top_session_router, prefix=prefix, dependencies=user_dep)
    # Session canvas: read by any signed-in user, written under the steer rank rule inside the routes; settings admin.
    from primer.api.routers.canvas import (
        canvas_router,
        canvas_settings_read_router,
        canvas_settings_write_router,
    )
    app.include_router(canvas_router, prefix=prefix, dependencies=user_dep)
    # Canvas settings are global settings: read at the user tier, the PUT is admin.
    app.include_router(canvas_settings_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(canvas_settings_write_router, prefix=prefix, dependencies=admin_dep)
    # Workspace tap (read-only SSE): require_user; its WS role gate is in the handler.
    from primer.api.routers.tap import tap_router
    app.include_router(tap_router, prefix=prefix, dependencies=user_dep)
    # The same frames for a session and everything below it, across workspaces.
    from primer.api.routers.session_tap import session_tap_router
    app.include_router(session_tap_router, prefix=prefix, dependencies=user_dep)
    # Yields — session/workspace feature => require_user.
    app.include_router(yields_router.yields_router, prefix=prefix, dependencies=user_dep)
    # Waits (list and cancel): require_user, the same tier as yields.
    app.include_router(waits_router.waits_router, prefix=prefix, dependencies=user_dep)
    # External tool calls: the read surface (the write path is the invocation endpoints).
    from primer.api.routers.external_tools import external_tools_router
    app.include_router(external_tools_router, prefix=prefix, dependencies=user_dep)
    # Terminal PTY WebSocket: require_user here; the handler also requires admin or an explicit enable.
    from primer.api.routers.terminal import terminal_router
    app.include_router(terminal_router, prefix=prefix, dependencies=user_dep)
    # Approval policies are admin; pending, respond and records are user tier, and who may decide a call is judged per
    # park.
    from primer.api.routers.tool_approval import (
        make_tool_approval_ops_router,
        make_tool_approval_router,
    )
    app.include_router(make_tool_approval_router(), prefix=prefix, dependencies=admin_dep)
    app.include_router(
        make_tool_approval_ops_router(), prefix=prefix, dependencies=user_dep,
    )
    # Channels: provider CRUD is admin, channels and bindings require_user.
    from primer.api.routers.channels import (
        make_channel_access_router,
        make_channel_provider_router,
        make_channel_router,
    )
    app.include_router(make_channel_provider_router(), prefix=prefix, dependencies=admin_dep)
    # The channel access sub-resource is mounted before the CRUD router (route-order rule in _crud.py).
    app.include_router(make_channel_access_router(), prefix=prefix, dependencies=user_dep)
    app.include_router(make_channel_router(), prefix=prefix, dependencies=user_dep)
    # Secrets: user-owned rows with an access block; the value is write-only and never served back.
    from primer.api.routers.secrets import (
        make_secret_access_router,
        make_secret_references_router,
        make_secret_router,
    )

    # The access sub-resource is mounted before the CRUD router (route-order rule in _crud.py).
    app.include_router(make_secret_access_router(), prefix=prefix, dependencies=user_dep)
    # The per-secret references read is a console-only helper, also before the CRUD router.
    app.include_router(make_secret_references_router(), prefix=prefix, dependencies=user_dep)
    app.include_router(make_secret_router(), prefix=prefix, dependencies=user_dep)

    from primer.api.routers.triggers import trigger_access_router, triggers_router
    # The access sub-resource is mounted before the trigger routes (route-order rule in _crud.py).
    app.include_router(trigger_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(triggers_router, dependencies=user_dep)
    # Webhook inbound endpoint -- mounted WITHOUT auth so external callers
    # can POST to it. The token in the URL path is the capability credential.
    from primer.api.routers.webhooks import webhooks_router
    app.include_router(webhooks_router)
    # MCP exposure CRUD: admin; the PUT also has an in-router require_admin, for the bearer and MCP dispatch path.
    from primer.api.routers.mcp_exposure import (
        mcp_exposure_read_router,
        mcp_exposure_write_router,
    )
    # The exposure singleton: the row is readable at the user tier; PUT and /available (contacts every toolset) are
    # admin.
    app.include_router(mcp_exposure_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(mcp_exposure_write_router, prefix=prefix, dependencies=admin_dep)
    # Admin users: operator-only account management.
    from primer.api.routers.admin_users import admin_users_router
    from primer.api.deps import require_admin
    app.include_router(
        admin_users_router, prefix=prefix, dependencies=[Depends(require_admin)],
    )
    # Admin API-key management — view/revoke any user's tokens. Admin-only,
    # nested under the user for the console drill-down.
    from primer.api.routers.admin_tokens import admin_tokens_router
    app.include_router(
        admin_tokens_router, prefix=prefix, dependencies=[Depends(require_admin)],
    )
    # OIDC SSO providers CRUD — system configuration => admin only.
    # client_secret (SecretStr) is auto-masked by pydantic's default dump.
    from primer.api.routers.oidc_providers import oidc_providers_router
    app.include_router(
        oidc_providers_router, prefix=prefix, dependencies=[Depends(require_admin)],
    )
    # SSO JIT-provisioning settings (sso_jit_enabled / sso_default_access) —
    # sibling of oidc_providers_router; system configuration => admin only.
    from primer.api.routers.sso_settings import sso_settings_router
    app.include_router(
        sso_settings_router, prefix=prefix, dependencies=[Depends(require_admin)],
    )
    # Self-repair is admin only.
    from primer.api.routers.self_repair import self_repair_router
    app.include_router(self_repair_router, prefix=prefix, dependencies=admin_dep)
    # Test endpoints: mounted only when the env var is set, which is their only gate.
    import os as _os
    if _os.environ.get("PRIMER_ENABLE_TEST_ENDPOINTS") == "1":
        from primer.api.routers._test_endpoints import router as _test_router
        app.include_router(_test_router, prefix=prefix)
