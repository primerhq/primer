"""What a page never does, whatever its viewer allowed: decide about its own limits, about who gets in, or about the server.

A page may read how the install is set up and never change it: what stands there works on after the page is closed, for everybody,
and without the page's limits. The lists hold for the calls of a page (:mod:`primer.api.middleware.artifact_gate`) and for the tools of every run a page
started. A route is judged by its tags, so a new router is refused until it stands in one of the lists; a test says so.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from primer.common.toolset_ids import canonical_toolset_id

if TYPE_CHECKING:
    from primer.model.principal import PrincipalRef

#: Tags whose routes a page may use, with the item for them.
OPEN_TAGS = frozenset({
    "agents", "audio", "canvas", "capabilities", "collections", "documents", "external-tools", "graphs", "health", "sessions",
    "stored files", "tools", "waits", "workspace-access", "workspace-events", "workspace-files", "workspace-log",
    "workspace-sessions", "workspace-tap", "workspace-yields", "workspaces", "yields",
})

#: Tags of what the install is set up with. A page may use the routes that read, with the item for them, and no other.
SETUP_TAGS = frozenset({
    "channel_providers", "channels", "cross-encoder-providers", "cross_encoder_providers", "embedding-providers",
    "embedding_providers", "event-subscriptions", "events", "internal-collections", "llm-providers", "llm_providers",
    "model-profiles", "model_profiles", "providers", "secrets", "semantic-search-providers", "speech", "ssp", "toolsets",
    "triggers", "web-fetch", "web-search", "workers", "workspace-providers", "workspace-templates", "workspace_providers",
    "artifacts",    # a page made by a page would open for others under the name of whoever looked at the first
})

#: Tags whose routes are never a page's.
NEVER_TAGS = frozenset({
    "admin", "admin-users", "auth", "oidc-providers", "sso", "sso-settings", "tokens", "users",    # who gets in
    "tool_approval_policies",       # what has to be asked, and the answers
    "egress", "mcp", "object-store-providers", "setup",     # settings of the whole install
    "artifact-settings",    # what people allowed pages, and which other sites a page may use
    "remote-machines", "toolset OAuth", "webhooks",     # each hands out, or is opened by, a credential
    "self-repair",      # changes primer's own code
})

#: Single routes that are never a page's, below a tag that is open.
NEVER_ROUTES = frozenset({
    ("PUT", "/v1/canvas_settings"),     # which sites a canvas trusts
    # What others start again later, as themselves and without the page's limits. A new one is started by nobody yet.
    ("DELETE", "/v1/agents/{entity_id}"),
    ("DELETE", "/v1/graphs/{entity_id}"),
    ("PUT", "/v1/agents/{entity_id}"),
    ("PUT", "/v1/graphs/{entity_id}"),
    # The next turn of the session is its starter's own, whoever these come from.
    ("POST", "/v1/workspaces/{workspace_id}/main_session"),
    ("POST", "/v1/workspaces/{workspace_id}/sessions/{session_id}/binding"),
    ("POST", "/v1/workspaces/{workspace_id}/sessions/{session_id}/resume"),
    # Who gets in: what is given here stays given when the page is taken back.
    ("PUT", "/v1/agents/{entity_id}/access"),
    ("PUT", "/v1/collections/{entity_id}/access"),
    ("PUT", "/v1/graphs/{entity_id}/access"),
    ("PUT", "/v1/workspaces/{entity_id}/access"),
    ("PUT", "/v1/workspaces/{workspace_id}/terminal_access"),
    # Where the approvals of a workspace's runs are asked and answered.
    ("PUT", "/v1/workspaces/{workspace_id}/reply_binding"),
    ("DELETE", "/v1/workspaces/{workspace_id}/reply_binding"),
    # What a person answers or presses, in a session that may be their own.
    ("POST", "/v1/sessions/{session_id}/ask_user/respond"),
    ("POST", "/v1/workspaces/{workspace_id}/sessions/{session_id}/canvas/events"),
    # Ends what waits, a question to an approver too.
    ("POST", "/v1/sessions/{session_id}/waits/{wait_id}/cancel"),
    ("POST", "/v1/sessions/{session_id}/yields/{tool_call_id}/cancel"),
})

#: The one thing a page may do with the setup besides reading it: a trigger that is fired does what its owner wrote, as its owner. That
#: holds because no page changes an agent or a graph, and a page brings nothing into the fire.
OPEN_SETUP_ROUTES = frozenset({("POST", "/v1/triggers/{trigger_id}/fire_now")})

#: Routes without a tag that are open.
OPEN_ROUTES = frozenset({
    ("GET", "/v1/tools"),
    ("GET", "/v1/toolsets/builtin"),
    ("GET", "/v1/toolsets/{toolset_id}"),
})

#: Tools that do what the routes above do without going through them. A tool made from a route meets the gate instead.
NEVER_TOOLS = frozenset({
    "system__create_object_store_provider", "system__delete_object_store_provider", "system__find_object_store_providers",
    "system__get_active_object_store", "system__get_object_store_provider", "system__list_object_store_providers",
    "system__set_active_object_store", "system__test_object_store_provider", "system__update_object_store_provider",
    "system__create_tool_approval_policy", "system__delete_tool_approval_policy", "system__find_tool_approval_policies",
    "system__get_tool_approval_policy", "system__list_tool_approval_policies", "system__update_tool_approval_policy",
    "system__get_egress_policy", "system__set_egress_policy", "system__update_canvas_settings",
    "system__get_toolset_auth_status", "system__lookup_users", "system__reset_prime_instructions",
    "workspaces__get_remote_machine",
    # Other pages.
    "artifacts__activate_version", "artifacts__create_artifact", "artifacts__delete_artifact", "artifacts__publish_artifact",
    "artifacts__set_artifact_access", "artifacts__unpublish_artifact", "artifacts__update_draft",
    # The setup.
    "crud__create_python_toolset", "crud__create_trigger", "crud__update_python_toolset_source", "crud__update_trigger",
    "system__check_huggingface_models", "system__create_channel", "system__create_channel_provider",
    "system__create_cross_encoder_provider", "system__create_embedding_provider", "system__create_llm_provider",
    "system__create_model_profile", "system__create_secret", "system__create_semantic_search_provider", "system__create_toolset",
    "system__delete_channel", "system__delete_channel_provider", "system__delete_cross_encoder_provider",
    "system__delete_embedding_provider", "system__delete_llm_provider", "system__delete_model_profile", "system__delete_secret",
    "system__delete_semantic_search_provider", "system__delete_toolset", "system__fetch_cross_encoder_provider_models",
    "system__fetch_embedding_provider_models", "system__fetch_llm_provider_models", "system__invalidate_semantic_search_provider",
    "system__set_web_fetch_active_config", "system__set_web_search_active_config", "system__test_cross_encoder_provider",
    "system__test_embedding_provider", "system__update_channel", "system__update_channel_provider",
    "system__update_cross_encoder_provider", "system__update_embedding_provider", "system__update_llm_provider",
    "system__update_model_profile", "system__update_secret", "system__update_semantic_search_provider", "system__update_toolset",
    "trigger__create", "trigger__create_subscription", "trigger__delete", "trigger__delete_subscription", "trigger__update",
    "trigger__update_subscription", "workspaces__create_workspace_provider", "workspaces__create_workspace_template",
    "workspaces__delete_workspace_provider", "workspaces__delete_workspace_template", "workspaces__update_workspace_template",
    # What others start again later, and what the next turn of a session runs.
    "crud__update_agent", "crud__update_graph", "system__delete_agent", "system__delete_graph", "system__switch_binding",
    "system__switch_to_agent", "system__update_agent", "system__update_graph", "workspaces__resume_workspace_session",
    # Who gets in, where approvals are asked, and what waits for an answer.
    "system__cancel_wait", "system__clear_reply_binding", "system__create_channel_binding", "system__delete_channel_binding",
    "system__set_entity_access", "system__set_reply_binding",
})

#: Toolsets no tool of which is a page's: these read and change the running installation.
NEVER_TOOLSETS = frozenset({"diagnostics"})


def never_route(method: str, template: str, tags: Collection[str]) -> bool:
    """Whether the route, as the API writes it, is refused to every page."""
    if (method, template) in NEVER_ROUTES or NEVER_TAGS.intersection(tags):
        return True
    if not tags:
        return (method, template) not in OPEN_ROUTES
    if not (OPEN_TAGS | SETUP_TAGS).issuperset(tags):
        return True
    reads = method == "GET" or (method == "POST" and template.endswith("/find"))
    return not SETUP_TAGS.isdisjoint(tags) and not reads and (method, template) not in OPEN_SETUP_ROUTES


def never_tool(toolset_id: str, name: str) -> bool:
    """Whether the tool is refused to every page. A toolset has old ids that still work, so its current one is asked about."""
    toolset_id = canonical_toolset_id(toolset_id)
    return toolset_id in NEVER_TOOLSETS or f"{toolset_id}__{name}" in NEVER_TOOLS


def refused_for_artifact(ref: PrincipalRef | None, toolset_id: str, name: str) -> str | None:
    """Why a run may not use the tool because a page started it, else ``None``."""
    if ref is None or ref.artifact_id is None or not never_tool(toolset_id, name):
        return None
    return f"access denied: a page started this run, and tool {name!r} is never used for a page"


__all__ = [
    "NEVER_ROUTES",
    "NEVER_TAGS",
    "NEVER_TOOLS",
    "NEVER_TOOLSETS",
    "OPEN_ROUTES",
    "OPEN_SETUP_ROUTES",
    "OPEN_TAGS",
    "SETUP_TAGS",
    "never_route",
    "never_tool",
    "refused_for_artifact",
]
