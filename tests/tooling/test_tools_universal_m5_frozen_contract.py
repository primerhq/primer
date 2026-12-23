"""M5 frozen contract: the reviewed Tools Universal universe, digested.

The kept-workspaces change (workspaces-as-pets design, Task 1: the
``PATCH /v1/workspaces/{workspace_id}`` operation, generated onto the
``workspaces_api`` toolset as ``rename_workspace``, becomes curated onto the
new ``workspaces__update_workspace`` tool so the route can carry a purpose
and a kept flag alongside a rename) is this stamp's delta on the waits
surface: the operation identity's own operation_id changes from
``rename_workspace_v1_workspaces__workspace_id__patch`` to
``update_workspace_v1_workspaces__workspace_id__patch``, one generated tool
leaves the catalogue and one curated tool and curated pair take its place.
Reversing the rename reproduces the waits stamp. The session's waits surface
(non-blocking waits, Task 5: the
``GET /v1/sessions/{session_id}/waits`` and
``POST /v1/sessions/{session_id}/waits/{wait_id}/cancel`` operations, each
generated onto the new ``waits`` toolset, plus the two curated ``system``
tools ``system__list_waits`` and ``system__cancel_wait``) is this stamp's
delta on the egress surface: two operations, two paths, and four tools.
Removing it reproduces the egress stamp. The egress allowlist setting (the
``GET /v1/egress_policy`` and ``PUT /v1/egress_policy`` operations, each
generated onto the ``egress`` toolset, plus the two curated ``system`` tools
that run the same check and write) is the stamp before it on the node-thread
surface: two operations, one path, and four tools. Removing it reproduces the
node-thread stamp. The graph node thread read (the generated
``GET /v1/graphs/{graph_id}/runs/{run_id}/nodes/{node_id}/messages``
operation, the audit view's node-thread route) is the stamp before it on
the secret-references surface: one generated operation and one generated
tool. Removing it reproduces the secret-references stamp. The
secret-references read (the console-only ``GET /v1/secrets/{secret_id}/references`` operation,
skipped with no tool because the console reads it for the Secrets page and
there is no agent surface for it) is the stamp before it on the self-repair
surface: one operation and one console-only skip, no tools. The self-repair
restamp (plan Task 7) is the stamp before it on the Task 6 surface: the three
agent-reachable self-repair operations (preference GET/PUT, patches/{patch_id}/revert POST) are curated
onto the diagnostics toolset, the patches list and the status become
console-only skips, the built-in catalogue gains the fourteen diagnostics
tools and loses the five generated self_repair route tools. From the live
production projection and the reviewed manifest:

* 396 operation identities (operationId, method, path)
* 477 scoped tool ids (exact set, from the reviewed tool catalogue)
* 239 generated declared ids
* the 138 curated pairs (operation -> canonically sorted ids)
* the 19 skips (method, path, skip_code), cross-checked against the manifest's
  reviewed skip digest
* the aggregation set == empty
* the manifest baseline commit

Removing the kept-workspaces delta reproduces the waits surface, removing
the waits delta reproduces the egress surface, removing the egress
delta reproduces the node-thread surface, removing the node-thread operation
and tool reproduces the secret-references stamp, removing the
secret-references operation reproduces the self-repair surface, and
re-adding the five generated self-repair tools (and dropping the
diagnostics tools, the three curated pairs and the two console-only skips)
reproduces the Task 6 surface. The secrets feature (the /v1/secrets routes
and the four curated
curated
system__create_secret / system__update_secret / system__list_secrets /
system__delete_secret tools plus the four generated secrets__* route tools)
is added on the git-collections surface, so the reviewed surface is
restamped to the secrets universe. The two git-collection operations (POST
/v1/collections/{collection_id}/sync and .../push, each curated by its system
tool) are that surface's delta: removing them too reproduces the
agent-memory-removed frozen surface, and the removal-lane deltas re-added on
top of it keep their frozen digests.

Plus the reference-path freeze: every tool has exactly one
``reference/tools/<toolset>/<tool>`` path, no duplicates.
"""

from __future__ import annotations

import hashlib
import asyncio
import json
import re
from collections.abc import Sequence
from pathlib import Path

import pytest

from primer.api.app import create_app
from primer.api.config import AppConfig
from primer.api.route_tools import coverage_projection
from primer.knowledge.wiki.reference import reference_path
from scripts import tools_universal_inventory as inventory

MANIFEST_PATH = Path("scripts/data/tools_universal_m0_manifest.json")

BASE_COMMIT = "fb18c24b92bec57131bc5e49959344a4d7d97960"

PARKED_TOOL = "sessions__set_parked_session_priority"
MODEL_SETTINGS_TOOL = "llm_providers__get_llm_provider_model_settings"
SEARCH_TOOL = "system__search_tools"
READ_DOC_TOOL = "system__read_doc_content"
#: This branch's delta: the two git-collection route operations and the two
#: curated system tools bound to them.
SYNC_COLLECTION_TOOL = "system__sync_collection"
SYNC_COLLECTION_OP = "sync_collection_git_v1_collections__collection_id__sync_post"
PUSH_COLLECTION_TOOL = "system__push_collection"
PUSH_COLLECTION_OP = "push_collection_git_v1_collections__collection_id__push_post"
GIT_OPS = frozenset(
    {
        (SYNC_COLLECTION_OP, "POST", "/v1/collections/{collection_id}/sync"),
        (PUSH_COLLECTION_OP, "POST", "/v1/collections/{collection_id}/push"),
    }
)
GIT_TOOL_IDS = frozenset({SYNC_COLLECTION_TOOL, PUSH_COLLECTION_TOOL})
#: The eight console-only workspace tools that left the agent catalogue with
#: their routes' skip classification (the REST routes themselves are unchanged).
CONSOLE_TOOL_IDS = frozenset(
    {
        "workspace_files__download_file",
        "workspace_files__file_tree",
        "workspace_files__make_dir",
        "workspace_files__move_file",
        "workspace_log__workspace_log",
        "workspace_log__workspace_show_commit",
        "workspace_sessions__attach_session",
        "workspace_sessions__detach_session",
    }
)
#: The memory removal's delta: the nine removed route operations (the
#: /v1/agents/{agent_id}/memory CRUD, activity, purge and settings routes) as
#: (operationId, method, path).
#: The ten removed tool ids: the six generated agent_memory route tools plus
#: the four curated agent-memory tools.
MEMORY_TOOL_IDS = frozenset(
    {
        "agent_memory__get_memory_entry",
        "agent_memory__get_memory_settings",
        "agent_memory__memory_activity",
        "agent_memory__patch_memory_entry",
        "agent_memory__purge_memory",
        "agent_memory__put_memory_settings",
        "system__approve_agent_memory_entry",
        "system__archive_agent_memory_entry",
        "system__edit_agent_memory_entry",
        "system__list_agent_memory",
    }
)
#: The harness removal's delta: the fifteen removed /v1/harnesses route
#: operations as (operationId, method, path).
HARNESS_OPS = frozenset(
    {
        ("_get_access_v1_harnesses__entity_id__access_get", "GET", "/v1/harnesses/{entity_id}/access"),
        ("_put_access_v1_harnesses__entity_id__access_put", "PUT", "/v1/harnesses/{entity_id}/access"),
        ("build_harness_v1_harnesses__harness_id__build_post", "POST", "/v1/harnesses/{harness_id}/build"),
        ("create_harness_v1_harnesses_post", "POST", "/v1/harnesses"),
        ("delete_harness_v1_harnesses__harness_id__delete", "DELETE", "/v1/harnesses/{harness_id}"),
        ("download_harness_bundle_v1_harnesses__harness_id__bundle_tar_gz_get", "GET", "/v1/harnesses/{harness_id}/bundle.tar.gz"),
        ("fetch_harness_v1_harnesses__harness_id__fetch_post", "POST", "/v1/harnesses/{harness_id}/fetch"),
        ("get_harness_v1_harnesses__harness_id__get", "GET", "/v1/harnesses/{harness_id}"),
        ("install_harness_v1_harnesses__harness_id__install_post", "POST", "/v1/harnesses/{harness_id}/install"),
        ("list_harnesses_v1_harnesses_get", "GET", "/v1/harnesses"),
        ("push_harness_v1_harnesses__harness_id__push_post", "POST", "/v1/harnesses/{harness_id}/push"),
        ("put_harness_overrides_v1_harnesses__harness_id__overrides_put", "PUT", "/v1/harnesses/{harness_id}/overrides"),
        ("put_tracked_entities_v1_harnesses__harness_id__tracked_entities_put", "PUT", "/v1/harnesses/{harness_id}/tracked_entities"),
        ("sync_harness_v1_harnesses__harness_id__sync_post", "POST", "/v1/harnesses/{harness_id}/sync"),
        ("update_harness_v1_harnesses__harness_id__put", "PUT", "/v1/harnesses/{harness_id}"),
    }
)
#: The nineteen removed tool ids: the ten generated harnesses__* route tools,
#: the five curated harness tools bound to the remaining routes, and the four
#: curated tools that left the catalogue with no live route binding
#: (harness__get, harness__register, harness__uninstall,
#: harness__update_overrides).
HARNESS_TOOL_IDS = frozenset(
    {
        "harness__fetch",
        "harness__get",
        "harness__install",
        "harness__list",
        "harness__register",
        "harness__sync",
        "harness__uninstall",
        "harness__update",
        "harness__update_overrides",
        "harnesses__build_harness",
        "harnesses__create_harness",
        "harnesses__delete_harness",
        "harnesses__download_harness_bundle",
        "harnesses__get_access",
        "harnesses__get_harness",
        "harnesses__push_harness",
        "harnesses__put_access",
        "harnesses__put_harness_overrides",
        "harnesses__put_tracked_entities",
    }
)
HARNESS_GENERATED_IDS = frozenset(item for item in HARNESS_TOOL_IDS if item.startswith("harnesses__"))
#: The five removed curated pairs (operation -> canonically sorted ids).
HARNESS_CURATED_PAIRS = frozenset(
    {
        ("fetch_harness_v1_harnesses__harness_id__fetch_post", "harness__fetch"),
        ("install_harness_v1_harnesses__harness_id__install_post", "harness__install"),
        ("list_harnesses_v1_harnesses_get", "harness__list"),
        ("sync_harness_v1_harnesses__harness_id__sync_post", "harness__sync"),
        ("update_harness_v1_harnesses__harness_id__put", "harness__update"),
    }
)

#: The secrets addition's delta: the eight /v1/secrets route operations as
#: (operationId, method, path).
SECRETS_OPS = frozenset(
    {
        ("_create_v1_secrets_post", "POST", "/v1/secrets"),
        ("_delete_v1_secrets__entity_id__delete", "DELETE", "/v1/secrets/{entity_id}"),
        ("_find_v1_secrets_find_post", "POST", "/v1/secrets/find"),
        ("_get_access_v1_secrets__entity_id__access_get", "GET", "/v1/secrets/{entity_id}/access"),
        ("_get_v1_secrets__entity_id__get", "GET", "/v1/secrets/{entity_id}"),
        ("_list_v1_secrets_get", "GET", "/v1/secrets"),
        ("_put_access_v1_secrets__entity_id__access_put", "PUT", "/v1/secrets/{entity_id}/access"),
        ("_update_v1_secrets__entity_id__put", "PUT", "/v1/secrets/{entity_id}"),
    }
)
#: The eight added tool ids: the four curated system tools bound to the
#: secrets CRUD verbs plus the four generated secrets route tools.
SECRETS_TOOLS = frozenset(
    {
        "system__create_secret",
        "system__delete_secret",
        "system__list_secrets",
        "system__update_secret",
        "secrets__find",
        "secrets__get",
        "secrets__get_access",
        "secrets__put_access",
    }
)
#: The five self-repair operations (spec 5.5/5.9, plan Task 6): the three
#: agent-reachable ones are curated onto the diagnostics toolset, the
#: patches list and the status are console-only skips (plan Task 7).
SELF_REPAIR_OPS = frozenset(
    {
        ("get_preference_v1_self_repair_preference_get", "GET", "/v1/self_repair/preference"),
        ("list_patches_v1_self_repair_patches_get", "GET", "/v1/self_repair/patches"),
        ("put_preference_v1_self_repair_preference_put", "PUT", "/v1/self_repair/preference"),
        ("revert_patch_v1_self_repair_patches__patch_id__revert_post", "POST", "/v1/self_repair/patches/{patch_id}/revert"),
        ("status_v1_self_repair_status_get", "GET", "/v1/self_repair/status"),
    }
)
#: The three self-repair operations the restamp curated onto the diagnostics
#: toolset (plan Task 7).
SELF_REPAIR_CURATED_OPS = frozenset(
    {
        "get_preference_v1_self_repair_preference_get",
        "put_preference_v1_self_repair_preference_put",
        "revert_patch_v1_self_repair_patches__patch_id__revert_post",
    }
)
#: The two self-repair operations the restamp skipped as console-only.
SELF_REPAIR_SKIP_PATHS = frozenset({"/v1/self_repair/patches", "/v1/self_repair/status"})
#: The five self-repair route tools that the restamp removed from the agent
#: catalogue (the routes keep their operations; the tools do not).
SELF_REPAIR_TOOL_IDS = frozenset(
    {
        "self_repair__get_preference",
        "self_repair__list_patches",
        "self_repair__put_preference",
        "self_repair__revert_patch",
        "self_repair__status",
    }
)
#: The fourteen diagnostics tools the built-in catalogue gains with the
#: restamp (plan Task 7).
DIAGNOSTICS_TOOL_IDS = frozenset(
    {
        "diagnostics__apply_patch",
        "diagnostics__copy_installation",
        "diagnostics__github_status",
        "diagnostics__installation",
        "diagnostics__issue_link",
        "diagnostics__logs",
        "diagnostics__metrics",
        "diagnostics__open_issue",
        "diagnostics__open_pull_request",
        "diagnostics__remote_preference",
        "diagnostics__restart",
        "diagnostics__revert_patch",
        "diagnostics__set_remote_preference",
        "diagnostics__traces",
    }
)
#: The secret-references delta: the one console-only read operation as
#: (operationId, method, path).
SECRET_REFERENCES_OP = (
    "list_secret_references_v1_secrets__secret_id__references_get",
    "GET",
    "/v1/secrets/{secret_id}/references",
)
SECRET_REFERENCES_PATH = "/v1/secrets/{secret_id}/references"
#: The node-thread delta: the one generated graph node thread read operation
#: and its generated tool.
NODE_THREAD_OP = (
    "get_graph_node_messages_v1_graphs__graph_id__runs__run_id__nodes__node_id__messages_get",
    "GET",
    "/v1/graphs/{graph_id}/runs/{run_id}/nodes/{node_id}/messages",
)
NODE_THREAD_TOOL = "graphs__get_graph_node_messages"
#: The waits delta (non-blocking waits, Task 5): the two waits route
#: operations as (operationId, method, path).
WAITS_OPS = frozenset(
    {
        ("get_session_waits_v1_sessions__session_id__waits_get", "GET", "/v1/sessions/{session_id}/waits"),
        ("post_cancel_wait_v1_sessions__session_id__waits__wait_id__cancel_post", "POST", "/v1/sessions/{session_id}/waits/{wait_id}/cancel"),
    }
)
#: The four added tool ids: the two generated waits route tools plus the two
#: curated system tools that list and cancel the session's waits.
WAITS_TOOL_IDS = frozenset(
    {
        "waits__get_session_waits",
        "waits__post_cancel_wait",
        "system__list_waits",
        "system__cancel_wait",
    }
)
WAITS_GENERATED_IDS = frozenset(item for item in WAITS_TOOL_IDS if item.startswith("waits__"))
#: The kept-workspaces delta (workspaces-as-pets design, Task 1): the PATCH
#: /v1/workspaces/{workspace_id} operation's identity before and after it
#: becomes curated. The operation, method and path are otherwise unchanged;
#: only the operation_id and its generated-or-curated state move.
RENAME_WORKSPACE_OP = (
    "rename_workspace_v1_workspaces__workspace_id__patch",
    "PATCH",
    "/v1/workspaces/{workspace_id}",
)
UPDATE_WORKSPACE_OP = (
    "update_workspace_v1_workspaces__workspace_id__patch",
    "PATCH",
    "/v1/workspaces/{workspace_id}",
)
#: The generated tool the kept-workspaces delta removes, and the curated tool
#: it adds in its place.
RENAME_WORKSPACE_TOOL = "workspaces_api__rename_workspace"
UPDATE_WORKSPACE_TOOL = "workspaces__update_workspace"
#: The remote-machine delta (remote workspace provider, Task 9, and the leftover
#: delete): the four admin route operations as (operationId, method, path), and the
#: curated tool the GET route maps onto.
MACHINE_OPS = frozenset(
    {
        ("create_join_token_v1_workspace_providers__provider_id__join_token_post", "POST", "/v1/workspace_providers/{provider_id}/join_token"),
        ("get_machine_v1_workspace_providers__provider_id__machine_get", "GET", "/v1/workspace_providers/{provider_id}/machine"),
        ("delete_machine_v1_workspace_providers__provider_id__machine_delete", "DELETE", "/v1/workspace_providers/{provider_id}/machine"),
        ("delete_leftover_v1_workspace_providers__provider_id__machine_leftovers__workspace_id__delete", "DELETE", "/v1/workspace_providers/{provider_id}/machine/leftovers/{workspace_id}"),
    }
)
MACHINE_SKIP_PATHS = frozenset(
    {
        "/v1/workspace_providers/{provider_id}/join_token",
        "/v1/workspace_providers/{provider_id}/machine",
        "/v1/workspace_providers/{provider_id}/machine/leftovers/{workspace_id}",
    }
)
MACHINE_GET_OP = "get_machine_v1_workspace_providers__provider_id__machine_get"
GET_REMOTE_MACHINE_TOOL = "workspaces__get_remote_machine"
#: The egress allowlist delta: the two /v1/egress_policy route operations as
#: (operationId, method, path).
EGRESS_OPS = frozenset(
    {
        ("get_egress_policy_v1_egress_policy_get", "GET", "/v1/egress_policy"),
        ("put_egress_policy_v1_egress_policy_put", "PUT", "/v1/egress_policy"),
    }
)
#: The four added tool ids: the two generated egress route tools plus the two
#: curated system tools that run the PUT route's check and write.
EGRESS_TOOL_IDS = frozenset(
    {
        "egress__get_policy",
        "egress__put_policy",
        "system__get_egress_policy",
        "system__set_egress_policy",
    }
)
EGRESS_GENERATED_IDS = frozenset(item for item in EGRESS_TOOL_IDS if item.startswith("egress__"))

# This stamp (the remote-machine admin routes, remote workspace provider): four
# operations and three paths added (POST .../join_token a console-only skip, GET
# .../machine curated onto the new workspaces__get_remote_machine tool, DELETE
# .../machine and DELETE .../machine/leftovers/{workspace_id} console-only skips),
# one tool added. Removing the four machine operations reproduces the
# kept-workspaces stamp.
IDENTITIES_400_MACHINES_SHA256 = "7c2c9c82b77090f1407cc2de610bf98d9884026b6fe3bf59ad3ee228be95c434"
TOOLS_478_MACHINES_SHA256 = "e590730c9f0ada80841ba1f3f06d201b4f35a92e96ba5c81823da2b9d0b5a362"
GENERATED_239_KEPT_WORKSPACES_SHA256 = "24a32b00502799f4265201eddfa0c75d5cf6d9751da2c171b89422c33aaad85d"
CURATED_PAIRS_139_MACHINES_SHA256 = "9f09b064cdbc1c7a55e3efca407877e9f4bc05616c5bc54e0e461560254e2d6b"
SKIPS_22_MACHINES_SHA256 = "25f37224d29116b51466cb1ab023e07da76a6a46339e22b6da3e786b79fab57f"
REVIEWED_SKIP_22_MACHINES_SHA256 = "924682c954ad6e3739ee75d37a1554b9a1cdfbbf78731a192150657a014f11ec"
# The machine delta's three skip rows are the join-token, machine-disconnect and
# leftover-delete console-only skips; removing them reproduces the kept-workspaces stamp's
# skip digests (unchanged since the secret-references stamp).
# The stamp before this one (the kept-workspaces reclassification plus the
# egress allowlist surface and the session's waits surface): one operation
# renamed from rename_workspace to update_workspace and reclassified from
# generated to curated, no path added or removed.
IDENTITIES_396_KEPT_WORKSPACES_SHA256 = "1cc03d9c5d738a2c57428ce6fede56245aae45779e73b01709ffe34cb2c2c3da"
TOOLS_477_KEPT_WORKSPACES_SHA256 = "c0b97280ba6e915522b7f42855c32d8d19eee64bebad6e9405a8da2e72fb13d6"
CURATED_PAIRS_138_KEPT_WORKSPACES_SHA256 = "75fdc7ab3df7e6c57f57f4604f5b948c0d8c4d0dee29b9e28e0e658c0401a8d0"
# The kept-workspaces delta touches no skip, so the stamp shares the waits
# stamp's skip digest. The stamp before this one (the egress allowlist
# surface plus the session's waits surface): two waits operations, two
# generated waits route tools and two curated system tools on the egress
# stamp; reversing the rename reproduces it.
IDENTITIES_396_WAITS_SHA256 = "63c95ba9ce056b808ea79e880440a12ba8badbb2db52c0ed28ef1512a62b71d9"
TOOLS_477_WAITS_SHA256 = "9853bf25d5d456c4861679615e9a9b8e24df12708ef0cd9a27cf943d6d242416"
GENERATED_240_WAITS_SHA256 = "df0b302c4d0a3c03b2d0917f44ac6d1c6d884400c5e64494e7f800adb109bd22"
# The waits delta touches no curated pair and no skip, so the stamp shares
# the egress stamp's curated-pair and skip digests.
# The stamp before this one (the node-thread surface plus the egress
# allowlist setting): two operations, one path, two generated egress route
# tools and two curated system tools; removing the waits delta reproduces it.
IDENTITIES_394_EGRESS_SHA256 = "786de929dc93a3cf7e4073ef3a8e7efcbe341132a86b6d6b0cfa8838cb682b72"
TOOLS_473_EGRESS_SHA256 = "a113a1765d344beb07c6939cfb38fc0ab762cf7343dbfad4998e88b0a34a3d5e"
GENERATED_238_SHA256 = "b548b60a6f8b7669cf14b4e18c691480a0d0dc594d8132e53c9d32d447f869e5"
# The egress delta touches no curated pair and no skip, so the stamp
# shares the node-thread stamp's curated-pair and skip digests.
# The stamp before this one (the secret-references surface plus the graph
# node thread read): one generated operation and one generated tool;
# removing the node-thread delta reproduces the secret-references stamp.
IDENTITIES_392_NODE_THREAD_SHA256 = "3864f20b5961568e729acad4f7d6cfd2be4df7e1e2d0ce9870c860ce5772cdfe"
TOOLS_469_SHA256 = "d0e92b1bda7c6943fe55124aad88e08358b520c988103a6d00b91ac389467e26"
GENERATED_236_SHA256 = "bf126411bc7f48347bccc40e097ea6dc001f33957f7df12560f8db3c0d337898"
# The node-thread delta adds no curated pairs and no skips, so the stamp
# shares the secret-references stamp's curated-pair and skip digests.
CURATED_PAIRS_137_SHA256 = "d4a8909ab38f6e53f7dbd621d594104abdb5acfdc57abf92773e639f9cc3a43f"
SKIPS_19_SHA256 = "d0d0d1a4ff496f246325fa795a25483343b71b2f33fa666af0e091a5b573aaba"
REVIEWED_SKIP_19_SHA256 = "a1c05e2310663c4617787ec078285da698a905637a86f44114d3389e8aeaa171"
# The secret-references surface (the self-repair surface plus the
# secret-references read): one operation and one console-only skip, no
# tools; removing the node-thread delta reproduces it.
IDENTITIES_391_SECRET_REFERENCES_SHA256 = "813f926cf0f195a52579836906882b272165133b8d0f1a3842c83319af730670"
# The secret-references delta adds no tools, so the stamp shares the
# self-repair stamp's tool, generated and curated-pair digests.
GENERATED_235_SHA256 = "d30677c2a7907940f47c79349f765e58ec60ea5304395b0eb9f8a9f68d3548c0"
# The self-repair surface (the Task 6 surface restamped: the three
# agent-reachable self-repair operations curated onto the diagnostics
# toolset, the patches list and the status console-only, fourteen diagnostics
# tools in, the five generated self_repair tools out): removing the
# secret-references delta reproduces it.
IDENTITIES_390_SELF_REPAIR_SHA256 = "f72d0693a4c0e77cc8a7c0d097473f724554b53df4bcde261d933ed6120193a7"
SKIPS_18_SHA256 = "de8b4dad4f70714a1e4d1ca37cf1111c1d491bbbcd872317fd32070ff9b7b978"
REVIEWED_SKIP_18_SHA256 = "0d4f653ff70f3f2481e4f3e3ec40eb034f784025a6f5855e83908a688a73fda8"
# The Task 6 stamp (the secrets surface plus the five generated self-repair
# route tools): re-adding those tools reproduces it.
TOOLS_459_SHA256 = "f33c34331c778471c5285818edfe3f6c8a75837b3ea01cb9e9699260c7a14bd4"
GENERATED_240_SHA256 = "ca629633116cc699408aaec929c3b970514a68598591d8cc19edb9ac63742fe8"
# The Task 6 stamp's curated pairs: the restamp's curated delta is exactly
# the three new self-repair pairs.
CURATED_PAIRS_134_SHA256 = "9469a123a9feb0ba6f12656c7a3ba06d0716624989d56b2c0933913fa682b326"
# The secrets surface (the git-collections surface plus the secrets routes):
# removing the diagnostics delta reproduces it.
IDENTITIES_385_SHA256 = "5418dd06989800e72990a15543181c088cd3b88675763f6bab61418dc4863089"
TOOLS_454_SHA256 = "ce1194ae88f012a0dab756133daddf2bfeb47de1d60eadf5972d719c570c162b"
# The git-collections surface (the agent-memory-removed surface plus the two
# git-collection routes, each curated by its system tool): removing the
# secrets delta reproduces it.
IDENTITIES_377_SHA256 = "af81f541fd4372e364378c6af17e7eb0ca80d3783ab5748d1e99660abfdf564c"
TOOLS_446_SHA256 = "6f659a7d89b5122aa37be8cc37a446fb8d1c3e5e38d259819311c54e63a188e6"
GENERATED_231_SHA256 = "a9a2aea807c01a04aae0e5df6040f3988d93f6941df08aca5da1ba8a00250d07"
CURATED_PAIRS_130_SHA256 = "03e6caece75a715ccd30e367b938a957a6b25aa5a5324e78db2cfaab0a0b04fa"
# The agent-memory-removed surface's frozen digests (this branch's base after
# the rebase): removing this branch's two git-collection operations
# reproduces them.
IDENTITIES_375_SHA256 = "c8d245ee951a4a216d9c29b1229ebd783a97484e7f940b2e36765304daec7242"
TOOLS_444_SHA256 = "3da6b2658648456775ff81c39abf3d7df89778d412002a069a6cf9f18f8b8fcf"
CURATED_PAIRS_128_SHA256 = "2aa20525f81a19c3de789ce4ffe9e770a2c257b4e111d006d8259072fa397e5b"
# The memory-removed surface's frozen digests: re-adding the harness
# removal's delta reproduces them.
IDENTITIES_390_SHA256 = "3cc6d203056e138154f9777db979a8d944af72b8b5c8bd25c92bdfd90c6a2bb5"
TOOLS_463_SHA256 = "5d2c4e3e3cd0969566fa140db3535fa92b339f199adeca335ccb5a69e1c15cc5"
GENERATED_241_SHA256 = "d4fb040db61dba85db1b7dd5daf59a29e608729730f395148b6d90c558069074"
CURATED_PAIRS_133_SHA256 = "cd76b8e913213fb122cb527fbc67856bf5d8c308b1761b3561a6265e35624cbe"
# The services-removed surface's frozen digests: re-adding the memory
# removal's delta reproduces them.
# Frozen digests (sha256 over canonical JSON of the sorted values).
# The Task 6 stamp's skip set: the restamp's skip delta is exactly the two
# self-repair console-only skips.
SKIPS_16_SHA256 = "17eed349d375dc7687e244806731e1dddd5522f6967ecf6b738aaa0cc39f6662"
SKIPS_8_SHA256 = "48dce3e34e1e74800dfba42fb9130d43d0bc0b75d0387c7bd252ef7622099abf"
EMPTY_SET_SHA256 = "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
# The Task 6 stamp's reviewed skip digest.
REVIEWED_SKIP_16_SHA256 = "776e519fee02ba5a8196f7eeb75dd8c26054a64acc701786d31b6f1ca8906d4c"
REVIEWED_SKIP_SHA256 = "1db0ea6f6f63eb30bd781f84e212dd9c3829fe48af05fbecde59ad80f288ffe1"


def _digest(items: Sequence[object]) -> str:
    return hashlib.sha256(
        json.dumps(sorted(items), separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text())


@pytest.fixture(scope="module")
def built_app():
    return create_app(AppConfig())


@pytest.fixture(scope="module")
def projection(built_app) -> tuple:
    return coverage_projection(built_app)


@pytest.fixture(scope="module")
def live_catalogue(built_app):
    # Build first so inventory enumerates this app's generated providers.
    assert len(built_app.state.generated_route_toolsets.operations) == inventory.EXPECTED_STATE_COUNTS["generated"]
    return asyncio.run(inventory.build_builtin_catalogue())


def test_operation_identity_is_frozen(projection) -> None:
    rows = list(projection)
    assert len(rows) == inventory.EXPECTED_OPERATION_COUNT
    assert len({(row.operation_id, row.method, row.path) for row in rows}) == inventory.EXPECTED_OPERATION_COUNT
    identities = [[row.operation_id, row.method, row.path] for row in rows]
    assert _digest(identities) == IDENTITIES_400_MACHINES_SHA256
    assert UPDATE_WORKSPACE_OP in {tuple(item) for item in identities}
    assert RENAME_WORKSPACE_OP not in {tuple(item) for item in identities}
    # Removing the four remote-machine operations reproduces the kept-workspaces stamp.
    pre_machines = [item for item in identities if tuple(item) not in MACHINE_OPS]
    assert len(pre_machines) == 396
    assert _digest(pre_machines) == IDENTITIES_396_KEPT_WORKSPACES_SHA256
    # Reversing the kept-workspaces rename reproduces the waits stamp.
    pre_kept = [item for item in pre_machines if tuple(item) != UPDATE_WORKSPACE_OP] + [list(RENAME_WORKSPACE_OP)]
    assert len(pre_kept) == 396
    assert _digest(pre_kept) == IDENTITIES_396_WAITS_SHA256
    # Removing the waits delta reproduces the egress stamp.
    pre_waits = [item for item in pre_kept if tuple(item) not in WAITS_OPS]
    assert len(pre_waits) == 394
    assert _digest(pre_waits) == IDENTITIES_394_EGRESS_SHA256
    # Removing the egress delta reproduces the node-thread stamp.
    pre_egress = [item for item in pre_waits if tuple(item) not in EGRESS_OPS]
    assert len(pre_egress) == 392
    assert _digest(pre_egress) == IDENTITIES_392_NODE_THREAD_SHA256
    # Removing the node-thread delta reproduces the secret-references stamp.
    pre_node_thread = [item for item in pre_egress if tuple(item) != NODE_THREAD_OP]
    assert len(pre_node_thread) == 391
    assert _digest(pre_node_thread) == IDENTITIES_391_SECRET_REFERENCES_SHA256
    # Removing the secret-references delta reproduces the self-repair
    # surface.
    pre_secret_references = [item for item in pre_node_thread if tuple(item) != SECRET_REFERENCES_OP]
    assert len(pre_secret_references) == 390
    assert _digest(pre_secret_references) == IDENTITIES_390_SELF_REPAIR_SHA256
    # Removing the self-repair delta reproduces the secrets surface.
    pre_self_repair = [item for item in pre_secret_references if tuple(item) not in SELF_REPAIR_OPS]
    assert len(pre_self_repair) == 385
    assert _digest(pre_self_repair) == IDENTITIES_385_SHA256
    # Removing the secrets delta reproduces the git-collections surface.
    pre_secrets = [item for item in pre_self_repair if tuple(item) not in SECRETS_OPS]
    assert len(pre_secrets) == 377
    assert _digest(pre_secrets) == IDENTITIES_377_SHA256
    # Removing the two git-collection operations too reproduces the
    # agent-memory-removed frozen surface.
    previous = [item for item in pre_secrets if tuple(item) not in GIT_OPS]
    assert len(previous) == 375
    assert _digest(previous) == IDENTITIES_375_SHA256
    # Re-adding the harness removal's delta reproduces the memory-removed
    # frozen universe.
    with_harness = previous + [list(op) for op in HARNESS_OPS]
    assert len(with_harness) == 390
    assert _digest(with_harness) == IDENTITIES_390_SHA256


def test_the_stable_tool_id_set_is_frozen(manifest, live_catalogue) -> None:
    ids = [tool.scoped_id for tool in live_catalogue]
    assert len(ids) == len(set(ids)) == inventory.EXPECTED_TOOL_COUNT
    assert all(item.count("__") == 1 for item in ids)
    assert _digest(ids) == TOOLS_478_MACHINES_SHA256
    assert SECRETS_TOOLS <= set(ids)
    assert DIAGNOSTICS_TOOL_IDS <= set(ids)
    assert {PARKED_TOOL, MODEL_SETTINGS_TOOL, SEARCH_TOOL} <= set(ids)
    assert not (set(ids) & (CONSOLE_TOOL_IDS | {READ_DOC_TOOL} | MEMORY_TOOL_IDS | HARNESS_TOOL_IDS | SELF_REPAIR_TOOL_IDS))
    assert NODE_THREAD_TOOL in set(ids)
    assert EGRESS_TOOL_IDS <= set(ids)
    assert WAITS_TOOL_IDS <= set(ids)
    assert UPDATE_WORKSPACE_TOOL in set(ids)
    assert RENAME_WORKSPACE_TOOL not in set(ids)
    assert GET_REMOTE_MACHINE_TOOL in set(ids)
    # Removing the remote-machine tool reproduces the kept-workspaces catalogue.
    pre_machines = sorted(set(ids) - {GET_REMOTE_MACHINE_TOOL})
    assert len(pre_machines) == 477
    assert _digest(pre_machines) == TOOLS_477_KEPT_WORKSPACES_SHA256
    # Swapping the curated update_workspace tool back for the generated
    # rename_workspace tool reproduces the waits catalogue.
    pre_kept = sorted((set(pre_machines) - {UPDATE_WORKSPACE_TOOL}) | {RENAME_WORKSPACE_TOOL})
    assert len(pre_kept) == 477
    assert _digest(pre_kept) == TOOLS_477_WAITS_SHA256
    # Removing the waits delta reproduces the egress catalogue.
    pre_waits = [item for item in pre_kept if item not in WAITS_TOOL_IDS]
    assert len(pre_waits) == 473
    assert _digest(pre_waits) == TOOLS_473_EGRESS_SHA256
    # Removing the egress delta reproduces the node-thread catalogue.
    pre_egress = [item for item in pre_waits if item not in EGRESS_TOOL_IDS]
    assert len(pre_egress) == 469
    assert _digest(pre_egress) == TOOLS_469_SHA256
    # Removing the node-thread tool, the diagnostics delta and re-adding the
    # five self-repair tools reproduces the Task 6 stamp (secrets surface
    # plus the generated self-repair tools).
    task6 = sorted(
        [item for item in pre_egress if item not in DIAGNOSTICS_TOOL_IDS and item != NODE_THREAD_TOOL]
        + sorted(SELF_REPAIR_TOOL_IDS)
    )
    assert len(task6) == 459
    assert _digest(task6) == TOOLS_459_SHA256
    # Removing the diagnostics delta reproduces the secrets catalogue.
    pre_self_repair = [item for item in pre_egress if item not in DIAGNOSTICS_TOOL_IDS and item != NODE_THREAD_TOOL]
    assert len(pre_self_repair) == 454
    assert _digest(pre_self_repair) == TOOLS_454_SHA256
    # Removing the secrets delta reproduces the git-collections catalogue.
    pre_secrets = [item for item in pre_self_repair if item not in SECRETS_TOOLS]
    assert len(pre_secrets) == 446
    assert _digest(pre_secrets) == TOOLS_446_SHA256
    # Removing the two git-collection tools too reproduces the
    # agent-memory-removed frozen catalogue.
    previous = [item for item in pre_secrets if item not in GIT_TOOL_IDS]
    assert len(previous) == 444
    assert _digest(previous) == TOOLS_444_SHA256
    # Re-adding the removed harness tools reproduces the memory-removed
    # frozen catalogue.
    with_harness = previous + sorted(HARNESS_TOOL_IDS)
    assert len(with_harness) == 463
    assert _digest(with_harness) == TOOLS_463_SHA256
    assert set(ids) == {tool["scoped_id"] for tool in manifest["tool_catalogue"]}


def test_the_generated_declared_ids_are_frozen(projection, built_app) -> None:
    generated = [row for row in projection if row.state == "generated"]
    assert len(generated) == inventory.EXPECTED_STATE_COUNTS["generated"]
    ids = [row.tool_ids[0] for row in generated]
    assert len(set(ids)) == inventory.EXPECTED_STATE_COUNTS["generated"]
    assert NODE_THREAD_TOOL in set(ids)
    assert EGRESS_GENERATED_IDS <= set(ids)
    assert WAITS_GENERATED_IDS <= set(ids)
    assert RENAME_WORKSPACE_TOOL not in set(ids)
    assert _digest(ids) == GENERATED_239_KEPT_WORKSPACES_SHA256
    # Re-adding the rename_workspace tool the kept-workspaces delta curated
    # away reproduces the waits stamp's generated set.
    pre_kept = sorted(set(ids) | {RENAME_WORKSPACE_TOOL})
    assert len(pre_kept) == 240
    assert _digest(pre_kept) == GENERATED_240_WAITS_SHA256
    # Removing the waits delta reproduces the egress stamp's generated set.
    pre_waits = sorted(set(pre_kept) - WAITS_GENERATED_IDS)
    assert len(pre_waits) == 238
    assert _digest(pre_waits) == GENERATED_238_SHA256
    # Removing the egress delta reproduces the node-thread stamp's
    # generated set.
    pre_egress = sorted(set(pre_waits) - EGRESS_GENERATED_IDS)
    assert len(pre_egress) == 236
    assert _digest(pre_egress) == GENERATED_236_SHA256
    # Removing the node-thread tool reproduces the secret-references stamp's
    # generated set.
    pre_node_thread = sorted(set(pre_egress) - {NODE_THREAD_TOOL})
    assert len(pre_node_thread) == 235
    assert _digest(pre_node_thread) == GENERATED_235_SHA256
    # Re-adding the five self-repair tools reproduces the Task 6 stamp.
    with_self_repair = sorted(set(pre_node_thread) | SELF_REPAIR_TOOL_IDS)
    assert len(with_self_repair) == 240
    assert _digest(with_self_repair) == GENERATED_240_SHA256
    # Removing the secrets delta reproduces the git-collections generated set
    # (the git routes are curated, so it is also the harness-free set).
    pre_secrets = sorted(set(pre_node_thread) - SECRETS_TOOLS)
    assert len(pre_secrets) == 231
    assert _digest(pre_secrets) == GENERATED_231_SHA256
    # Re-adding the removed harness route tools reproduces the memory-removed
    # frozen generated set.
    previous = sorted(set(pre_secrets) | HARNESS_GENERATED_IDS)
    assert len(previous) == 241
    assert _digest(previous) == GENERATED_241_SHA256
    # Origin is descriptor-owned and must retain the same operation coordinates.
    by_operation = {row.operation_id: row for row in generated}
    for operation in built_app.state.generated_route_toolsets.operations:
        row = by_operation[operation.operation_id]
        assert operation.tool.origin == f"{row.method} {row.path}"
        assert operation.tool.operation == row.operation_id


def test_the_curated_pairs_are_frozen(projection) -> None:
    curated = [row for row in projection if row.state == "curated"]
    assert len(curated) == inventory.EXPECTED_STATE_COUNTS["curated"]
    pairs = [[row.operation_id, list(row.tool_ids)] for row in curated]
    # 148 id declarations: 139 single + 9 one-to-many. The harness removal
    # drops the five curated harness pairs; the two git-collection pairs,
    # the four secrets CRUD verbs, the three self-repair restamp pairs,
    # the one kept-workspaces pair and the one remote-machine pair are
    # single-id pairs.
    assert sum(len(pair[1]) for pair in pairs) == 148
    assert sum(1 for pair in pairs if len(pair[1]) == 2) == 9
    assert _digest(pairs) == CURATED_PAIRS_139_MACHINES_SHA256
    # Removing the remote-machine pair reproduces the kept-workspaces stamp's
    # curated pairs.
    pre_machines = [pair for pair in pairs if pair[0] != MACHINE_GET_OP]
    assert len(pre_machines) == 138
    assert sum(len(pair[1]) for pair in pre_machines) == 147
    assert _digest(pre_machines) == CURATED_PAIRS_138_KEPT_WORKSPACES_SHA256
    # Removing the kept-workspaces pair reproduces the waits stamp's curated
    # pairs (unchanged since the node-thread stamp).
    pre_kept = [pair for pair in pre_machines if pair[0] != UPDATE_WORKSPACE_OP[0]]
    assert len(pre_kept) == 137
    assert sum(len(pair[1]) for pair in pre_kept) == 146
    assert _digest(pre_kept) == CURATED_PAIRS_137_SHA256
    # Removing the three self-repair restamp pairs reproduces the Task 6
    # stamp's curated pairs.
    pre_self_repair = [pair for pair in pre_kept if pair[0] not in SELF_REPAIR_CURATED_OPS]
    assert len(pre_self_repair) == 134
    assert _digest(pre_self_repair) == CURATED_PAIRS_134_SHA256
    # Removing the secrets delta reproduces the git-collections curated pairs.
    pre_secrets = [pair for pair in pre_self_repair if pair[0] not in {op for op, _, _ in SECRETS_OPS}]
    assert len(pre_secrets) == 130
    assert _digest(pre_secrets) == CURATED_PAIRS_130_SHA256
    # Removing the two curated git-collection pairs too reproduces the
    # agent-memory-removed frozen curated pairs.
    previous = [pair for pair in pre_secrets if pair[0] not in {SYNC_COLLECTION_OP, PUSH_COLLECTION_OP}]
    assert len(previous) == 128
    assert _digest(previous) == CURATED_PAIRS_128_SHA256
    # Re-adding the removed harness pairs reproduces the memory-removed
    # frozen curated pairs.
    with_harness = previous + [[op, [tool]] for op, tool in HARNESS_CURATED_PAIRS]
    assert _digest(with_harness) == CURATED_PAIRS_133_SHA256


def test_the_skip_set_and_its_reviewed_digest_are_frozen(projection, manifest) -> None:
    skips = [row for row in projection if row.state == "skip"]
    assert len(skips) == 22
    assert {row.skip_code for row in skips} == {"human_sign_in", "console_only"}
    human = [row for row in skips if row.skip_code == "human_sign_in"]
    console = [row for row in skips if row.skip_code == "console_only"]
    assert len(human) == 8 and len(console) == 14
    assert _digest([[row.method, row.path, row.skip_code] for row in skips]) == SKIPS_22_MACHINES_SHA256
    # Removing the three remote-machine skips reproduces the kept-workspaces
    # stamp's skip set.
    pre_machines = [row for row in skips if row.path not in MACHINE_SKIP_PATHS]
    assert len(pre_machines) == 19
    assert _digest([[row.method, row.path, row.skip_code] for row in pre_machines]) == SKIPS_19_SHA256
    # Removing the secret-references delta reproduces the self-repair
    # surface's skip set.
    pre_secret_references = [row for row in pre_machines if row.path != SECRET_REFERENCES_PATH]
    assert len(pre_secret_references) == 18
    assert _digest([[row.method, row.path, row.skip_code] for row in pre_secret_references]) == SKIPS_18_SHA256
    # Removing the two self-repair restamp skips reproduces the Task 6
    # stamp's skip set.
    pre_self_repair = [row for row in pre_secret_references if row.path not in SELF_REPAIR_SKIP_PATHS]
    assert len(pre_self_repair) == 16
    assert _digest([[row.method, row.path, row.skip_code] for row in pre_self_repair]) == SKIPS_16_SHA256
    # The eleven console-only routes (the eight workspace routes, the two
    # self-repair routes and the secret-references read) carry the console-only
    # skips; the human sign-in rows are byte-identical to the long-frozen skip
    # set.
    assert _digest([[row.method, row.path, row.skip_code] for row in human]) == SKIPS_8_SHA256
    # The manifest's reviewed digest is recomputed over the same identities.
    manifest_skips = [row for row in manifest["rows"] if row["state"] == "skip"]
    assert inventory._digest_identities(manifest_skips) == REVIEWED_SKIP_22_MACHINES_SHA256
    assert manifest["reviewed_skip_sha256"] == REVIEWED_SKIP_22_MACHINES_SHA256
    # Removing the three remote-machine rows reproduces the kept-workspaces
    # stamp's reviewed skip digest.
    manifest_pre_machines = [row for row in manifest_skips if row["path"] not in MACHINE_SKIP_PATHS]
    assert inventory._digest_identities(manifest_pre_machines) == REVIEWED_SKIP_19_SHA256
    # Removing the secret-references row reproduces the self-repair surface's
    # reviewed skip digest.
    manifest_pre_secret_references = [row for row in manifest_pre_machines if row["path"] != SECRET_REFERENCES_PATH]
    assert inventory._digest_identities(manifest_pre_secret_references) == REVIEWED_SKIP_18_SHA256
    # Removing the two self-repair rows too reproduces the Task 6 stamp's
    # reviewed skip digest.
    manifest_pre_self_repair = [row for row in manifest_pre_secret_references if row["path"] not in SELF_REPAIR_SKIP_PATHS]
    assert inventory._digest_identities(manifest_pre_self_repair) == REVIEWED_SKIP_16_SHA256
    # The unchanged human rows still digest to the previously frozen reviewed value.
    manifest_human = [row for row in manifest_skips if row["skip_code"] == "human_sign_in"]
    assert inventory._digest_identities(manifest_human) == REVIEWED_SKIP_SHA256
    # The projection's skip identities are the reviewed ones.
    assert {
        (row.operation_id, row.method, row.path) for row in skips
    } == {
        (row["operation_id"], row["method"], row["path"]) for row in manifest_skips
    }


def test_the_aggregation_set_is_frozen_empty(projection) -> None:
    """No tool maps more than one operation: the aggregation set stays the empty set."""
    aggregations = {row.aggregation_id for row in projection if row.aggregation_id is not None}
    assert aggregations == frozenset()
    assert _digest(list(aggregations)) == EMPTY_SET_SHA256


def test_the_manifest_baseline_is_frozen(manifest) -> None:
    assert manifest["schema_version"] == 1
    assert manifest["base_commit"] == BASE_COMMIT
    # The restamp keeps the removal-lane revision name (the branch's own
    # naming) and restamps it over the harness-free surface plus the two
    # git-collection routes and the secrets routes.
    assert manifest["reviewed_surface_revision"] == "agent-memory-removed-v1"
    assert manifest["expected_operation_count"] == inventory.EXPECTED_OPERATION_COUNT
    assert manifest["expected_path_count"] == inventory.EXPECTED_PATH_COUNT


def test_every_tool_has_exactly_one_reference_path(live_catalogue) -> None:
    """Reference-path freeze: unique reference/tools/<toolset>/<tool> for all 478."""
    paths = []
    for tool in live_catalogue:
        path = reference_path(tool.toolset_id, tool.bare_id)
        assert re.fullmatch(r"reference/tools/[^/]+/[^/]+", path)
        assert tool.scoped_id == f"{tool.toolset_id}__{tool.bare_id}"
        paths.append(path)
    assert len(set(paths)) == 478
