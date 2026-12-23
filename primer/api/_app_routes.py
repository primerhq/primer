"""Router registration for the FastAPI app.

Extracted verbatim from :mod:`primer.api.app` as part of the app.py
decomposition. ``_mount_routers`` mounts every router under the API
version prefix (subject to the runtime mode), and is consumed by both
``create_app`` and ``create_test_app`` via a re-export from
``primer.api.app``.
"""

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
    """Mount routers under the API version prefix.

    In :class:`RuntimeMode.WORKER` mode only the always-on observability
    surface (``/v1/health`` and ``/v1/workers``) is mounted — entity
    routers (workspaces, sessions, providers, knowledge, internal
    collections, compute) are skipped because the worker process does
    not serve external traffic.
    """
    from fastapi import Depends
    from primer.api.deps import require_admin, require_user, serve_global_settings

    prefix = f"/{API_VERSION}"
    # Always-on routers — health probes + worker observability/drain.
    # Public: no auth dep so liveness/readiness probes work pre-login.
    app.include_router(health.router, prefix=prefix)
    app.include_router(workers_router.router, prefix=prefix)
    # Auth router — mounted unconditionally so login/register work in
    # all runtime modes. The router itself enforces single-user-v1.
    # Public by design (the endpoints ARE the auth surface).
    app.include_router(auth_router, prefix=prefix)
    # SSO login/callback — sibling of the auth router. Public by design
    # (these endpoints ARE the SSO login surface); mounted unconditionally
    # alongside auth_router so SSO login works in all runtime modes.
    from primer.api.routers.sso import sso_router
    app.include_router(sso_router, prefix=prefix)
    from primer.api.routers.mcp_oauth import mcp_oauth_public_router
    app.include_router(mcp_oauth_public_router, prefix=prefix)

    if runtime_mode == RuntimeMode.WORKER:
        return
    # The canvas frame's public routes (pivot P5): the static frame shell and the capability URLs of the workspace files a canvas shows.
    # OUTSIDE /v1 and WITHOUT an auth dependency: the frame's own navigation carries the console's Lax cookie, which they ignore, and the
    # requests made from the sandboxed (opaque-origin) frame carry none, so a file URL is its own credential. Never in WORKER (returned above).
    from primer.api.routers.canvas import canvas_public_router
    app.include_router(canvas_public_router)
    # The remote machines' routes: each checks its own credential (join token, machine key or signed ticket), so no auth dependency.
    from primer.api.routers.runners import runners_router
    app.include_router(runners_router, prefix=prefix)

    # RBAC role gates (§6.2), applied at include-router time:
    #   admin_dep -> require_admin (role == "admin")            provider/
    #                                                           system config
    #   user_dep  -> require_user  (role in {"user","admin"})   feature routers
    # The global-settings routers (web search / web fetch / speech / artifact
    # store, canvas settings, MCP exposure) are split by verb at the source
    # (read_write_routers): their read parts mount at the user tier with
    # secrets masked, their write parts stay at the admin tier (ACL-P4 Task 9).
    # settings_read_dep also serves a non-admin every key with no tail and
    # every URL with no userinfo (security review of P4, finding 6).
    # Restricted users (role == "restricted") reach NO entity router.
    # WebSocket routes are NOT gated here: FastAPI injects request=None for
    # the WS scope and require_user/require_admin short-circuit to None for
    # it, so the WS handlers enforce roles themselves (see Task 8).
    admin_dep = [Depends(require_admin)]
    user_dep = [Depends(require_user)]
    settings_read_dep = [*user_dep, Depends(serve_global_settings)]

    # API token CRUD — sibling of the auth router under /v1/auth/tokens.
    # Cookie-only by router-internal check; bearer-authenticated callers
    # are rejected so a bearer token can't mint or manage other tokens.
    # Personal per-user resource => require_user: any user/admin manages
    # their OWN tokens; restricted users are blocked from minting.
    from primer.api.routers.api_tokens import api_tokens_router
    app.include_router(api_tokens_router, prefix=prefix, dependencies=user_dep)

    # Username-prefix lookup for the Share dialog: id + username of enabled,
    # non-restricted users only; the full user list stays admin-only.
    from primer.api.routers.access import users_lookup_router
    app.include_router(users_lookup_router, prefix=prefix, dependencies=user_dep)

    # Platform event log (read window) + event subscriptions. Every
    # read is redacted (primer/events/redaction.py) and the route
    # itself splits by role: admins read the whole log, users read a
    # mandatory-workspace-filtered feed of safe lifecycle kinds (P6
    # T14). Subscriptions keep the admin gate.
    from primer.api.routers.events import (
        event_subscription_router,
        events_router,
    )
    app.include_router(events_router, prefix=prefix, dependencies=user_dep)
    app.include_router(
        event_subscription_router, prefix=prefix, dependencies=admin_dep,
    )

    # Which optional extras this deployment has. Read-only and computed
    # from importability, so the console can render capability-aware
    # states instead of failing at use time.
    from primer.api.routers import capabilities
    app.include_router(capabilities.router, prefix=prefix, dependencies=user_dep)

    # OIDC account linking + linked-identity list/unlink — sibling of the
    # (public) sso_router mounted above. Personal per-user resource, same
    # rationale as api_tokens_router: any user/admin manages their OWN
    # linked identities; require_user (not require_auth) so a restricted
    # user can't link/unlink either. Public login/callback stay untouched
    # on sso_router — this is a SEPARATE router so the auth gate can never
    # leak onto (or off of) the login surface.
    from primer.api.routers.sso import sso_authed_router
    app.include_router(sso_authed_router, prefix=prefix, dependencies=user_dep)

    # Phase 1 — providers (system configuration => admin only).
    # helpers BEFORE CRUD so the literal /_types path wins over /{id},
    # same ordering rule as web_search / web_fetch below.
    # The use grants of profiles and providers (``/{plural}/{id}/access``): user tier, the service lets only admins change them; before
    # every admin CRUD router below.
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
    # ModelProfile CRUD. A profile is provider configuration (it names a
    # provider and its API-level tunables) => admin, matching the provider
    # routers above rather than the authoring routers below.
    # The id/description/kind/context-length list of profiles is the one
    # profile read a non-admin needs (an agent names its profile, and any
    # signed-in user may write an agent), so it is user tier, and it MUST be
    # included before model_profile_router: its literal
    # /model_profiles/choices would otherwise be read by GET /{id}.
    from primer.api.routers.model_profiles import model_profile_choices_router, model_profile_router
    app.include_router(model_profile_choices_router, prefix=prefix, dependencies=user_dep)
    app.include_router(model_profile_router, prefix=prefix, dependencies=admin_dep)
    # Toolsets are an authoring feature (agents/graphs reference them) =>
    # require_user. builtin_toolsets_router MUST be registered before
    # toolset_router so GET /toolsets/builtin is matched by the literal
    # route rather than being captured as toolset_id="builtin".
    app.include_router(providers.builtin_toolsets_router, prefix=prefix, dependencies=user_dep)
    from primer.api.routers.mcp_oauth import mcp_oauth_router
    app.include_router(mcp_oauth_router, prefix=prefix, dependencies=user_dep)
    # The toolset access sub-resource is mounted before the CRUD router
    # (route-order rule in _crud.py).
    app.include_router(providers.toolset_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(providers.toolset_router, prefix=prefix, dependencies=user_dep)
    # Spec B §3.4 — flat tool catalogue for the graph editor's ToolCall
    # picker => feature => require_user.
    from primer.api.routers.tools import tools_router
    app.include_router(tools_router, prefix=prefix, dependencies=user_dep)
    # SemanticSearchProvider CRUD — a provider => admin only.
    # helpers (_types, _test) BEFORE CRUD so the literal paths win over
    # /{id}, same ordering rule as providers/web_search/web_fetch above.
    app.include_router(
        semantic_search_provider_helpers_router, prefix=prefix, dependencies=admin_dep,
    )
    app.include_router(semantic_search_router, prefix=prefix, dependencies=admin_dep)
    from primer.api.routers.artifact_storage import (
        artifact_storage_active_config_read_router,
        artifact_storage_active_config_write_router,
        artifact_storage_helpers_read_router,
        artifact_storage_helpers_write_router,
        artifact_storage_read_router,
        artifact_storage_write_router,
    )
    # Global settings readable by everyone (ACL-P4 Task 9): the read parts
    # (list/get, _types, the active-config read) mount at the user tier with
    # secrets masked; the write parts stay admin. helpers BEFORE CRUD so the
    # literal path wins over /{id}, same ordering rule as the providers above.
    app.include_router(artifact_storage_helpers_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(artifact_storage_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(artifact_storage_active_config_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(artifact_storage_helpers_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(artifact_storage_write_router, prefix=prefix, dependencies=admin_dep)
    app.include_router(artifact_storage_active_config_write_router, prefix=prefix, dependencies=admin_dep)
    # web_search / web_fetch global settings (ACL-P4 Task 9): the read parts
    # (list/get, _types, the active-config read) mount at the user tier with
    # secrets masked; the write parts stay admin. The read and write helper
    # routers MUST be registered before their CRUD parts so the literal
    # /_types + /_test routes win over the CRUD GET-by-id.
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
    # Phase 2 — compute (Agent + Graph) — authoring feature => require_user.
    # Each access sub-resource is mounted before its CRUD router (route-order rule in _crud.py).
    app.include_router(compute.agent_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(compute.agent_router, prefix=prefix, dependencies=user_dep)
    app.include_router(compute.graph_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(compute.graph_router, prefix=prefix, dependencies=user_dep)
    # Phase 3 — knowledge (Collection + Document) — feature => require_user.
    # The access sub-resource is mounted before its CRUD router (route-order rule in _crud.py).
    app.include_router(knowledge.collection_access_router, prefix=prefix, dependencies=user_dep)
    app.include_router(knowledge.collection_router, prefix=prefix, dependencies=user_dep)
    app.include_router(knowledge.document_router, prefix=prefix, dependencies=user_dep)
    # Internal (system) collections config/bootstrap — admin only.
    app.include_router(internal_collections.router, prefix=prefix, dependencies=admin_dep)
    # Workspaces. NAME-COLLISION: the workspace PROVIDER CRUD is system
    # configuration => admin; the workspace FEATURE (workspaces + their
    # session/files/log/yields/events sub-resources) is => require_user.
    # The id/kind/label list of providers is the one provider read a
    # non-admin needs (a template names its provider), so it is user tier,
    # and it MUST be included before provider_router: its literal
    # /workspace_providers/_choices would otherwise be read by GET /{id}.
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
    # Collection<->Workspace mounts — import/list/detach a collection into a
    # running workspace; a workspace sub-resource like files => require_user.
    app.include_router(workspaces_router.log_router, prefix=prefix, dependencies=user_dep)
    app.include_router(workspaces_router.yields_pending_router, prefix=prefix, dependencies=user_dep)
    # Workspace events history — bounded backfill for the Studio activity
    # stream; a workspace sub-resource like files/log/yields => require_user.
    # (Not in the original §6.2 table — added after Task 7's brief was
    # written; classified by analogy with its sibling sub-resource routers.)
    app.include_router(workspaces_router.events_router, prefix=prefix, dependencies=user_dep)
    # Sessions — feature => require_user.
    app.include_router(sessions_router.nested_session_router, prefix=prefix, dependencies=user_dep)
    app.include_router(sessions_router.top_session_router, prefix=prefix, dependencies=user_dep)
    # The session canvas (pivot P5): read by any signed-in user (the shared session read); written and clicked under the rank rule of a
    # steer, inside the routes. Its settings are system configuration => admin.
    from primer.api.routers.canvas import (
        canvas_router,
        canvas_settings_read_router,
        canvas_settings_write_router,
    )
    app.include_router(canvas_router, prefix=prefix, dependencies=user_dep)
    # Canvas settings are global settings (ACL-P4 Task 9): read at the user
    # tier, the PUT stays admin.
    app.include_router(canvas_settings_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(canvas_settings_write_router, prefix=prefix, dependencies=admin_dep)
    # Workspace tap — read-only SSE (workspace feature) => require_user.
    # (WS role gate lives in the handler — Task 8.)
    from primer.api.routers.tap import tap_router
    app.include_router(tap_router, prefix=prefix, dependencies=user_dep)
    # Yields — session/workspace feature => require_user.
    app.include_router(yields_router.yields_router, prefix=prefix, dependencies=user_dep)
    # Waits: a session's stored waits (non-blocking waits, Task 5), the list
    # and the cancel. Feature => require_user, same tier as yields.
    app.include_router(waits_router.waits_router, prefix=prefix, dependencies=user_dep)
    # External tool calls (invoker-supplied tools) — read surface for the
    # pending/audit rows; the write path is the invocation endpoints.
    # Feature => require_user, same tier as yields.
    from primer.api.routers.external_tools import external_tools_router
    app.include_router(external_tools_router, prefix=prefix, dependencies=user_dep)
    # Workspace integrated terminal — bidirectional PTY WebSocket (Studio
    # spec §6.5). Feature => require_user at include time; the WS handler
    # additionally admin-OR-explicit-enable gates (Task 8).
    from primer.api.routers.terminal import terminal_router
    app.include_router(terminal_router, prefix=prefix, dependencies=user_dep)
    # Tool approval policies — system policy => admin only. The
    # pending/respond/records OPERATOR surface is user-tier (P6):
    # deciding a gated call is ordinary operator work, and who may
    # decide a SPECIFIC call is the approver spec's business, enforced
    # per park inside the respond route.
    from primer.api.routers.tool_approval import (
        make_tool_approval_ops_router,
        make_tool_approval_router,
    )
    app.include_router(make_tool_approval_router(), prefix=prefix, dependencies=admin_dep)
    app.include_router(
        make_tool_approval_ops_router(), prefix=prefix, dependencies=user_dep,
    )
    # Channels. NAME-COLLISION: the channel PROVIDER CRUD is system
    # configuration => admin; channels + bindings (the feature) is
    # => require_user.
    from primer.api.routers.channels import (
        make_channel_access_router,
        make_channel_provider_router,
        make_channel_router,
    )
    app.include_router(make_channel_provider_router(), prefix=prefix, dependencies=admin_dep)
    # The channel access sub-resource is mounted before the CRUD router (route-order rule in _crud.py).
    app.include_router(make_channel_access_router(), prefix=prefix, dependencies=user_dep)
    app.include_router(make_channel_router(), prefix=prefix, dependencies=user_dep)
    # Secrets (spec 2.1): user-owned rows with an access block; the value is
    # write-only, sealed by the pre-write hooks, and never served back.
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
    # MCP exposure CRUD — Spec §10. Admin only (§6.2). Task 9 additionally
    # hardens the PUT handler with an in-router require_admin (defense in
    # depth for the bearer/MCP dispatch path); this include-time gate is
    # the primary control.
    from primer.api.routers.mcp_exposure import (
        mcp_exposure_read_router,
        mcp_exposure_write_router,
    )
    # The exposure singleton is global settings (ACL-P4 Task 9): its read
    # (the row) mounts at the user tier; the PUT and the /available catalogue
    # (exposure administration, it contacts every toolset) stay admin. The split routes
    # already carry the router's own /mcp_exposure prefix, so the mount
    # prefix is the API prefix alone.
    app.include_router(mcp_exposure_read_router, prefix=prefix, dependencies=settings_read_dep)
    app.include_router(mcp_exposure_write_router, prefix=prefix, dependencies=admin_dep)
    # Admin users CRUD — operator-only account management (RBAC). Mounted
    # at /v1/admin/users and gated by require_admin (stricter than the
    # require_auth applied to the routers above).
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
    # Self-repair (spec 5.5/5.9) - the remote-action preference, the applied
    # patches and the status; the platform's own diagnostics and repair
    # surface => admin only.
    from primer.api.routers.self_repair import self_repair_router
    app.include_router(self_repair_router, prefix=prefix, dependencies=admin_dep)
    # Instrumentation endpoints — only mounted when the env var is set.
    # Public to keep the distributed test harness simple; the env var
    # itself is the access gate.
    import os as _os
    if _os.environ.get("PRIMER_ENABLE_TEST_ENDPOINTS") == "1":
        from primer.api.routers._test_endpoints import router as _test_router
        app.include_router(_test_router, prefix=prefix)
