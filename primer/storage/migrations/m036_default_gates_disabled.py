"""Migration 36: disable every shipped default tool approval gate.

The ruling (01a231af): no primer tool is approval-gated by default; an operator
adds or enables a policy when they want a gate, otherwise every call is approved.
The shipped rows keep their ids, gate shapes and approvers (the Rego allowlist on
the toolset writes, the admin-only approver spec on the admin tier), so an operator
who turns one on gets the tuned gate. This step turns the shipped rows OFF on an
existing install:

* a row whose id is one of the frozen shipped ids is set ``enabled=False``:
  the deterministic id ``tool-approval-policy-<toolset>-<tool>`` (underscores in
  the tool name become hyphens) of every default-gated tool as it ships today --
  the curated writes (the crud tools, their system and trigger twins, the
  admin-tier writes, the workspace publisher) and the generated route-tool
  mutators the ensure pass has seeded at app build since they joined
  ``DEFAULT_GATED_TOOLS`` -- plus the retired ``_system`` spelling of ``system``
  (a row an older boot seeded under it) and the harness lifecycle rows
  migration 16 seeded under the scoped tool names (migration 20 re-keyed the
  tool name but kept the row's id);
* a row under any other id is the operator's own policy and is never touched:
  a row that sits on a shipped id but carries a different ``(toolset_id,
  tool_name)`` key is an occupant, not the shipped row, and is left alone;
* a missing row is skipped (the ensure pass seeds it disabled on a fresh
  install; a deleted row stays deleted), and a row that is already disabled is
  a no-op, so a second run changes nothing (idempotent);
* only ``enabled`` is written: the gate shape, the approvers and every other
  field stay as stored, so a row the operator retuned stays retuned -- it is
  only switched off, the same as a row the operator turned on.

Update-only, one row at a time; a concurrent writer wins (``ConflictError`` is
skipped). The runner stamps completion only after success.
"""
from __future__ import annotations

import logging

from pydantic import ConfigDict

from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable
from primer.model.except_ import ConflictError

logger = logging.getLogger(__name__)


class ToolApprovalPolicy(Identifiable):  # noqa: N801 - name selects the existing table
    """Migration-local view: the key, the flag this step writes, and every other stored field kept as it is."""

    model_config = ConfigDict(extra="allow")

    toolset_id: str
    tool_name: str
    enabled: bool = True


# Every shipped id this step may switch off: ``(policy_id, toolset_id, tool_name)``.
# Frozen here, as the ensure pass writes them today; a later change to the live
# tables (``primer.toolset.crud.DEFAULT_GATED_TOOLS``, the generated route tools)
# must not change what this step did.
_SHIPPED_ROWS: tuple[tuple[str, str, str], ...] = (
    ("tool-approval-policy-_system-create-agent", "_system", "create_agent"),
    ("tool-approval-policy-_system-create-graph", "_system", "create_graph"),
    ("tool-approval-policy-_system-create-tool-approval-policy", "_system", "create_tool_approval_policy"),
    ("tool-approval-policy-_system-create-toolset", "_system", "create_toolset"),
    ("tool-approval-policy-_system-delete-agent", "_system", "delete_agent"),
    ("tool-approval-policy-_system-delete-graph", "_system", "delete_graph"),
    ("tool-approval-policy-_system-delete-tool-approval-policy", "_system", "delete_tool_approval_policy"),
    ("tool-approval-policy-_system-publish-service", "_system", "publish_service"),
    ("tool-approval-policy-_system-update-agent", "_system", "update_agent"),
    ("tool-approval-policy-_system-update-graph", "_system", "update_graph"),
    ("tool-approval-policy-_system-update-tool-approval-policy", "_system", "update_tool_approval_policy"),
    ("tool-approval-policy-_system-update-toolset", "_system", "update_toolset"),
    ("tool-approval-policy-admin-admin-revoke-user-token", "admin", "admin_revoke_user_token"),
    ("tool-approval-policy-admin_users-create-admin-user", "admin_users", "create_admin_user"),
    ("tool-approval-policy-admin_users-delete-admin-user", "admin_users", "delete_admin_user"),
    ("tool-approval-policy-admin_users-update-admin-user", "admin_users", "update_admin_user"),
    ("tool-approval-policy-agent_memory-patch-memory-entry", "agent_memory", "patch_memory_entry"),
    ("tool-approval-policy-agent_memory-purge-memory", "agent_memory", "purge_memory"),
    ("tool-approval-policy-agent_memory-put-memory-settings", "agent_memory", "put_memory_settings"),
    ("tool-approval-policy-agents-put-access", "agents", "put_access"),
    ("tool-approval-policy-artifact_storage_providers-put-active-artifact-storage-config", "artifact_storage_providers", "put_active_artifact_storage_config"),
    ("tool-approval-policy-artifact_storage_providers-test-artifact-storage-draft", "artifact_storage_providers", "test_artifact_storage_draft"),
    ("tool-approval-policy-artifact_storage_providers-test-saved-artifact-storage-provider", "artifact_storage_providers", "test_saved_artifact_storage_provider"),
    ("tool-approval-policy-audio-synthesize-speech", "audio", "synthesize_speech"),
    ("tool-approval-policy-audio-transcribe-audio", "audio", "transcribe_audio"),
    ("tool-approval-policy-auth-acknowledge-welcome", "auth", "acknowledge_welcome"),
    ("tool-approval-policy-auth-create-api-token", "auth", "create_api_token"),
    ("tool-approval-policy-auth-rename-api-token", "auth", "rename_api_token"),
    ("tool-approval-policy-auth-reopen-welcome", "auth", "reopen_welcome"),
    ("tool-approval-policy-auth-revoke-api-token", "auth", "revoke_api_token"),
    ("tool-approval-policy-auth-unlink-sso-identity", "auth", "unlink_sso_identity"),
    ("tool-approval-policy-canvas_api-clear-canvas", "canvas_api", "clear_canvas"),
    ("tool-approval-policy-canvas_api-post-canvas-event", "canvas_api", "post_canvas_event"),
    ("tool-approval-policy-canvas_api-put-canvas-settings", "canvas_api", "put_canvas_settings"),
    ("tool-approval-policy-channel_providers-put-access", "channel_providers", "put_access"),
    ("tool-approval-policy-channels-put-access", "channels", "put_access"),
    ("tool-approval-policy-collections_api-delete-collection-document", "collections_api", "delete_collection_document"),
    ("tool-approval-policy-collections_api-disable-collection-search", "collections_api", "disable_collection_search"),
    ("tool-approval-policy-collections_api-enable-collection-search", "collections_api", "enable_collection_search"),
    ("tool-approval-policy-collections_api-import-collection-zip", "collections_api", "import_collection_zip"),
    ("tool-approval-policy-collections_api-put-access", "collections_api", "put_access"),
    ("tool-approval-policy-cross_encoder_providers-invalidate-cross-encoder-provider", "cross_encoder_providers", "invalidate_cross_encoder_provider"),
    ("tool-approval-policy-cross_encoder_providers-put-access", "cross_encoder_providers", "put_access"),
    ("tool-approval-policy-crud-create-agent", "crud", "create_agent"),
    ("tool-approval-policy-crud-create-graph", "crud", "create_graph"),
    ("tool-approval-policy-crud-create-python-toolset", "crud", "create_python_toolset"),
    ("tool-approval-policy-crud-create-trigger", "crud", "create_trigger"),
    ("tool-approval-policy-crud-update-agent", "crud", "update_agent"),
    ("tool-approval-policy-crud-update-graph", "crud", "update_graph"),
    ("tool-approval-policy-crud-update-python-toolset-source", "crud", "update_python_toolset_source"),
    ("tool-approval-policy-crud-update-trigger", "crud", "update_trigger"),
    ("tool-approval-policy-documents-update", "documents", "update"),
    ("tool-approval-policy-embedding_providers-discover-embedding-models", "embedding_providers", "discover_embedding_models"),
    ("tool-approval-policy-embedding_providers-invalidate-embedding-provider", "embedding_providers", "invalidate_embedding_provider"),
    ("tool-approval-policy-embedding_providers-put-access", "embedding_providers", "put_access"),
    ("tool-approval-policy-event_subscriptions-create", "event_subscriptions", "create"),
    ("tool-approval-policy-event_subscriptions-delete", "event_subscriptions", "delete"),
    ("tool-approval-policy-event_subscriptions-update", "event_subscriptions", "update"),
    ("tool-approval-policy-events-set-subscription-paused", "events", "set_subscription_paused"),
    ("tool-approval-policy-graphs-put-access", "graphs", "put_access"),
    ("tool-approval-policy-harness-harness--install", "harness", "install"),
    ("tool-approval-policy-harness-harness--sync", "harness", "sync"),
    ("tool-approval-policy-harness-harness--uninstall", "harness", "uninstall"),
    ("tool-approval-policy-harness-install", "harness", "install"),
    ("tool-approval-policy-harness-sync", "harness", "sync"),
    ("tool-approval-policy-harness-uninstall", "harness", "uninstall"),
    ("tool-approval-policy-harnesses-build-harness", "harnesses", "build_harness"),
    ("tool-approval-policy-harnesses-create-harness", "harnesses", "create_harness"),
    ("tool-approval-policy-harnesses-delete-harness", "harnesses", "delete_harness"),
    ("tool-approval-policy-harnesses-push-harness", "harnesses", "push_harness"),
    ("tool-approval-policy-harnesses-put-access", "harnesses", "put_access"),
    ("tool-approval-policy-harnesses-put-harness-overrides", "harnesses", "put_harness_overrides"),
    ("tool-approval-policy-harnesses-put-tracked-entities", "harnesses", "put_tracked_entities"),
    ("tool-approval-policy-internal_collections-bootstrap", "internal_collections", "bootstrap"),
    ("tool-approval-policy-internal_collections-delete-config", "internal_collections", "delete_config"),
    ("tool-approval-policy-internal_collections-put-config", "internal_collections", "put_config"),
    ("tool-approval-policy-llm_providers-discover-llm-models", "llm_providers", "discover_llm_models"),
    ("tool-approval-policy-llm_providers-invalidate-llm-provider", "llm_providers", "invalidate_llm_provider"),
    ("tool-approval-policy-llm_providers-put-access", "llm_providers", "put_access"),
    ("tool-approval-policy-mcp-update-exposure", "mcp", "update_exposure"),
    ("tool-approval-policy-model_profiles-put-access", "model_profiles", "put_access"),
    ("tool-approval-policy-oidc_providers-create", "oidc_providers", "create"),
    ("tool-approval-policy-oidc_providers-delete", "oidc_providers", "delete"),
    ("tool-approval-policy-oidc_providers-update", "oidc_providers", "update"),
    ("tool-approval-policy-providers-draft-test-cross-encoder-provider", "providers", "draft_test_cross_encoder_provider"),
    ("tool-approval-policy-providers-draft-test-embedding-provider", "providers", "draft_test_embedding_provider"),
    ("tool-approval-policy-semantic_search_providers-test-semantic-search-provider-draft", "semantic_search_providers", "test_semantic_search_provider_draft"),
    ("tool-approval-policy-services-activate-service-version", "services", "activate_service_version"),
    ("tool-approval-policy-services-create", "services", "create"),
    ("tool-approval-policy-services-delete", "services", "delete"),
    ("tool-approval-policy-services-publish-service-version", "services", "publish_service_version"),
    ("tool-approval-policy-services-update", "services", "update"),
    ("tool-approval-policy-sessions-find-sessions", "sessions", "find_sessions"),
    ("tool-approval-policy-sessions-set-parked-session-priority", "sessions", "set_parked_session_priority"),
    ("tool-approval-policy-setup-reset-agents", "setup", "reset_agents"),
    ("tool-approval-policy-setup-seed-now", "setup", "seed_now"),
    ("tool-approval-policy-speech-put-active-speech-config", "speech", "put_active_speech_config"),
    ("tool-approval-policy-speech-test-stt-provider", "speech", "test_stt_provider"),
    ("tool-approval-policy-speech-test-tts-provider", "speech", "test_tts_provider"),
    ("tool-approval-policy-sso_settings-put-sso-settings", "sso_settings", "put_sso_settings"),
    ("tool-approval-policy-ssp-put-access", "ssp", "put_access"),
    ("tool-approval-policy-stt_providers-create", "stt_providers", "create"),
    ("tool-approval-policy-stt_providers-delete", "stt_providers", "delete"),
    ("tool-approval-policy-stt_providers-update", "stt_providers", "update"),
    ("tool-approval-policy-svc-svc-gateway-function", "svc", "svc_gateway_function"),
    ("tool-approval-policy-system-create-agent", "system", "create_agent"),
    ("tool-approval-policy-system-create-graph", "system", "create_graph"),
    ("tool-approval-policy-system-create-tool-approval-policy", "system", "create_tool_approval_policy"),
    ("tool-approval-policy-system-create-toolset", "system", "create_toolset"),
    ("tool-approval-policy-system-delete-agent", "system", "delete_agent"),
    ("tool-approval-policy-system-delete-graph", "system", "delete_graph"),
    ("tool-approval-policy-system-delete-tool-approval-policy", "system", "delete_tool_approval_policy"),
    ("tool-approval-policy-system-publish-service", "system", "publish_service"),
    ("tool-approval-policy-system-update-agent", "system", "update_agent"),
    ("tool-approval-policy-system-update-graph", "system", "update_graph"),
    ("tool-approval-policy-system-update-tool-approval-policy", "system", "update_tool_approval_policy"),
    ("tool-approval-policy-system-update-toolset", "system", "update_toolset"),
    ("tool-approval-policy-tool_approval_policies-invalidate", "tool_approval_policies", "invalidate"),
    ("tool-approval-policy-tool_approval_policies-post-session-tool-approval-respond", "tool_approval_policies", "post_session_tool_approval_respond"),
    ("tool-approval-policy-toolset_oauth-disconnect-toolset-sign-in", "toolset_oauth", "disconnect_toolset_sign_in"),
    ("tool-approval-policy-toolset_oauth-start-toolset-sign-in", "toolset_oauth", "start_toolset_sign_in"),
    ("tool-approval-policy-toolsets-invalidate-toolset-provider", "toolsets", "invalidate_toolset_provider"),
    ("tool-approval-policy-toolsets-put-access", "toolsets", "put_access"),
    ("tool-approval-policy-toolsets-validate-python-source", "toolsets", "validate_python_source"),
    ("tool-approval-policy-trigger-create", "trigger", "create"),
    ("tool-approval-policy-trigger-delete", "trigger", "delete"),
    ("tool-approval-policy-trigger-update", "trigger", "update"),
    ("tool-approval-policy-triggers-put-access", "triggers", "put_access"),
    ("tool-approval-policy-triggers-rotate-token", "triggers", "rotate_token"),
    ("tool-approval-policy-tts_providers-create", "tts_providers", "create"),
    ("tool-approval-policy-tts_providers-delete", "tts_providers", "delete"),
    ("tool-approval-policy-tts_providers-update", "tts_providers", "update"),
    ("tool-approval-policy-web_fetch-put-active-config", "web_fetch", "put_active_config"),
    ("tool-approval-policy-web_fetch-test-provider", "web_fetch", "test_provider"),
    ("tool-approval-policy-web_fetch_providers-create", "web_fetch_providers", "create"),
    ("tool-approval-policy-web_fetch_providers-delete", "web_fetch_providers", "delete"),
    ("tool-approval-policy-web_fetch_providers-update", "web_fetch_providers", "update"),
    ("tool-approval-policy-web_search-put-active-config", "web_search", "put_active_config"),
    ("tool-approval-policy-web_search-test-provider", "web_search", "test_provider"),
    ("tool-approval-policy-web_search_providers-create", "web_search_providers", "create"),
    ("tool-approval-policy-web_search_providers-delete", "web_search_providers", "delete"),
    ("tool-approval-policy-web_search_providers-update", "web_search_providers", "update"),
    ("tool-approval-policy-webhooks-receive-webhook", "webhooks", "receive_webhook"),
    ("tool-approval-policy-workers-delete-worker", "workers", "delete_worker"),
    ("tool-approval-policy-workers-drain-worker", "workers", "drain_worker"),
    ("tool-approval-policy-workers-purge-dead-workers", "workers", "purge_dead_workers"),
    ("tool-approval-policy-workspace_access-put-access", "workspace_access", "put_access"),
    ("tool-approval-policy-workspace_files-make-dir", "workspace_files", "make_dir"),
    ("tool-approval-policy-workspace_files-move-file", "workspace_files", "move_file"),
    ("tool-approval-policy-workspace_providers-put-access", "workspace_providers", "put_access"),
    ("tool-approval-policy-workspace_providers-update", "workspace_providers", "update"),
    ("tool-approval-policy-workspace_sessions-attach-session", "workspace_sessions", "attach_session"),
    ("tool-approval-policy-workspace_sessions-compact-session", "workspace_sessions", "compact_session"),
    ("tool-approval-policy-workspace_sessions-delete-session", "workspace_sessions", "delete_session"),
    ("tool-approval-policy-workspace_sessions-detach-session", "workspace_sessions", "detach_session"),
    ("tool-approval-policy-workspace_sessions-dismiss-pending-message", "workspace_sessions", "dismiss_pending_message"),
    ("tool-approval-policy-workspace_sessions-ensure-main-session", "workspace_sessions", "ensure_main_session"),
    ("tool-approval-policy-workspace_sessions-rename-session", "workspace_sessions", "rename_session"),
    ("tool-approval-policy-workspace_sessions-restart-session", "workspace_sessions", "restart_session"),
    ("tool-approval-policy-workspace_sessions-rewind-session", "workspace_sessions", "rewind_session"),
    ("tool-approval-policy-workspace_sessions-set-session-response-format", "workspace_sessions", "set_session_response_format"),
    ("tool-approval-policy-workspace_sessions-switch-session-binding", "workspace_sessions", "switch_session_binding"),
    ("tool-approval-policy-workspace_templates-put-access", "workspace_templates", "put_access"),
    ("tool-approval-policy-workspaces_api-diagnostic-workspace", "workspaces_api", "diagnostic_workspace"),
    ("tool-approval-policy-workspaces_api-find-workspaces", "workspaces_api", "find_workspaces"),
    ("tool-approval-policy-workspaces_api-rename-workspace", "workspaces_api", "rename_workspace"),
    ("tool-approval-policy-workspaces_api-set-workspace-events", "workspaces_api", "set_workspace_events"),
    ("tool-approval-policy-workspaces_api-set-workspace-terminal-access", "workspaces_api", "set_workspace_terminal_access"),
    ("tool-approval-policy-yields-post-ask-user-respond", "yields", "post_ask_user_respond"),
    ("tool-approval-policy-yields-post-cancel-yielded-tool", "yields", "post_cancel_yielded_tool"),
)


class M036DefaultGatesDisabled:
    """Switch off every shipped default approval gate (the rows keep their ids, gate shapes and approvers)."""

    version = 36
    description = "Disable every shipped default tool approval gate"

    async def apply(self, sp: StorageProvider) -> None:
        store = sp.get_storage(ToolApprovalPolicy)
        disabled = 0
        for policy_id, toolset_id, tool_name in _SHIPPED_ROWS:
            row = await store.get(policy_id)
            if row is None:
                continue  # a deleted shipped row stays deleted; the ensure pass seeds nothing beside it
            if (row.toolset_id, row.tool_name) != (toolset_id, tool_name):
                # An unrelated row on the deterministic id is an occupant, not the
                # shipped row: never overwritten or switched (m035's caution).
                logger.info(
                    "left the occupant of shipped approval id %r as it is (it is not the %s::%s gate)",
                    policy_id, toolset_id, tool_name, extra={"policy": policy_id},
                )
                continue
            if not row.enabled:
                continue  # already off: a re-run is a no-op
            try:
                await store.update(row.model_copy(update={"enabled": False}))
            except ConflictError:
                continue  # a concurrent writer wins
            disabled += 1
        if disabled:
            logger.info("disabled the shipped default approval gates", extra={"policies": disabled})


__all__ = ["M036DefaultGatesDisabled"]
