"""M5 frozen contract: the reviewed Tools Universal universe, digested.

The agent memory feature (its /v1/agents/{agent_id}/memory routes and the
curated system__approve_agent_memory_entry / system__archive_agent_memory_entry
/ system__edit_agent_memory_entry / system__list_agent_memory tools) is
removed from the services-removed surface, so the reviewed surface is
restamped to the memory-free universe. From the live production projection
and the reviewed manifest:

* 390 operation identities (operationId, method, path)
* 463 scoped tool ids (exact set, from the reviewed tool catalogue)
* 241 generated declared ids
* the 133 curated pairs (operation -> canonically sorted ids)
* the 16 skips (method, path, skip_code), cross-checked against the manifest's
  reviewed skip digest
* the aggregation set == empty
* the manifest baseline commit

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
MEMORY_OPS = frozenset(
    {
        ("approve_memory_entry_v1_agents__agent_id__memory_entries__name__approve_post", "POST", "/v1/agents/{agent_id}/memory/entries/{name}/approve"),
        ("archive_memory_entry_v1_agents__agent_id__memory_entries__name__archive_post", "POST", "/v1/agents/{agent_id}/memory/entries/{name}/archive"),
        ("get_memory_entry_v1_agents__agent_id__memory_entries__name__get", "GET", "/v1/agents/{agent_id}/memory/entries/{name}"),
        ("get_memory_settings_v1_agents__agent_id__memory_settings_get", "GET", "/v1/agents/{agent_id}/memory/settings"),
        ("list_memory_entries_v1_agents__agent_id__memory_entries_get", "GET", "/v1/agents/{agent_id}/memory/entries"),
        ("memory_activity_v1_agents__agent_id__memory_activity_get", "GET", "/v1/agents/{agent_id}/memory/activity"),
        ("patch_memory_entry_v1_agents__agent_id__memory_entries__name__patch", "PATCH", "/v1/agents/{agent_id}/memory/entries/{name}"),
        ("purge_memory_v1_agents__agent_id__memory_purge_post", "POST", "/v1/agents/{agent_id}/memory/purge"),
        ("put_memory_settings_v1_agents__agent_id__memory_settings_put", "PUT", "/v1/agents/{agent_id}/memory/settings"),
    }
)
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
MEMORY_GENERATED_IDS = frozenset(item for item in MEMORY_TOOL_IDS if item.startswith("agent_memory__"))

# This stamp (the services-removed surface minus the agent memory feature).
IDENTITIES_390_SHA256 = "3cc6d203056e138154f9777db979a8d944af72b8b5c8bd25c92bdfd90c6a2bb5"
TOOLS_463_SHA256 = "5d2c4e3e3cd0969566fa140db3535fa92b339f199adeca335ccb5a69e1c15cc5"
GENERATED_241_SHA256 = "d4fb040db61dba85db1b7dd5daf59a29e608729730f395148b6d90c558069074"
# The services-removed surface's frozen digests: re-adding the memory
# removal's delta reproduces them.
IDENTITIES_399_SHA256 = "f5eaf902933c4fcb69d9607e436aaa46d4555f7e6b7cf360ffe93497f28f8144"
TOOLS_473_SHA256 = "e26f3d266597d5edb2bb756cc99bc2127690009696f15d3eefa3aa7dce40619e"
GENERATED_247_SHA256 = "1b119b87fafb0801f38865e83300234f721d5f2525e4fedaa5a74bd3aa525494"
# Frozen digests (sha256 over canonical JSON of the sorted values).
CURATED_PAIRS_133_SHA256 = "cd76b8e913213fb122cb527fbc67856bf5d8c308b1761b3561a6265e35624cbe"
SKIPS_16_SHA256 = "17eed349d375dc7687e244806731e1dddd5522f6967ecf6b738aaa0cc39f6662"
SKIPS_8_SHA256 = "48dce3e34e1e74800dfba42fb9130d43d0bc0b75d0387c7bd252ef7622099abf"
EMPTY_SET_SHA256 = "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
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
    assert len(built_app.state.generated_route_toolsets.operations) == 241
    return asyncio.run(inventory.build_builtin_catalogue())


def test_operation_identity_is_frozen(projection) -> None:
    rows = list(projection)
    assert len(rows) == 390
    assert len({(row.operation_id, row.method, row.path) for row in rows}) == 390
    identities = [[row.operation_id, row.method, row.path] for row in rows]
    assert _digest(identities) == IDENTITIES_390_SHA256
    # Re-adding the memory removal's delta reproduces the services-removed
    # frozen universe.
    previous = identities + [list(op) for op in MEMORY_OPS]
    assert len(previous) == 399
    assert _digest(previous) == IDENTITIES_399_SHA256


def test_the_stable_tool_id_set_is_frozen(manifest, live_catalogue) -> None:
    ids = [tool.scoped_id for tool in live_catalogue]
    assert len(ids) == len(set(ids)) == 463
    assert all(item.count("__") == 1 for item in ids)
    assert _digest(ids) == TOOLS_463_SHA256
    assert {PARKED_TOOL, MODEL_SETTINGS_TOOL, SEARCH_TOOL} <= set(ids)
    assert not (set(ids) & (CONSOLE_TOOL_IDS | {READ_DOC_TOOL} | MEMORY_TOOL_IDS))
    # Re-adding the removed memory tools reproduces the services-removed
    # frozen catalogue.
    previous = ids + sorted(MEMORY_TOOL_IDS)
    assert len(previous) == 473
    assert _digest(previous) == TOOLS_473_SHA256
    assert set(ids) == {tool["scoped_id"] for tool in manifest["tool_catalogue"]}


def test_the_generated_declared_ids_are_frozen(projection, built_app) -> None:
    generated = [row for row in projection if row.state == "generated"]
    assert len(generated) == 241
    ids = [row.tool_ids[0] for row in generated]
    assert len(set(ids)) == 241
    assert _digest(ids) == GENERATED_241_SHA256
    # Re-adding the removed memory route tools reproduces the services-removed
    # frozen generated set.
    previous = sorted(set(ids) | MEMORY_GENERATED_IDS)
    assert len(previous) == 247
    assert _digest(previous) == GENERATED_247_SHA256
    # Origin is descriptor-owned and must retain the same operation coordinates.
    by_operation = {row.operation_id: row for row in generated}
    for operation in built_app.state.generated_route_toolsets.operations:
        row = by_operation[operation.operation_id]
        assert operation.tool.origin == f"{row.method} {row.path}"
        assert operation.tool.operation == row.operation_id


def test_the_curated_pairs_are_frozen(projection) -> None:
    curated = [row for row in projection if row.state == "curated"]
    assert len(curated) == 133
    pairs = [[row.operation_id, list(row.tool_ids)] for row in curated]
    # 142 id declarations: 124 single + 9 one-to-many. The memory removal
    # drops the three curated memory pairs (approve, archive, list).
    assert sum(len(pair[1]) for pair in pairs) == 142
    assert sum(1 for pair in pairs if len(pair[1]) == 2) == 9
    assert _digest(pairs) == CURATED_PAIRS_133_SHA256


def test_the_skip_set_and_its_reviewed_digest_are_frozen(projection, manifest) -> None:
    skips = [row for row in projection if row.state == "skip"]
    assert len(skips) == 16
    assert {row.skip_code for row in skips} == {"human_sign_in", "console_only"}
    human = [row for row in skips if row.skip_code == "human_sign_in"]
    console = [row for row in skips if row.skip_code == "console_only"]
    assert len(human) == 8 and len(console) == 8
    assert _digest([[row.method, row.path, row.skip_code] for row in skips]) == SKIPS_16_SHA256
    # The eight console-only routes went in with the console-only skips; the
    # human sign-in rows are byte-identical to the long-frozen skip set.
    assert _digest([[row.method, row.path, row.skip_code] for row in human]) == SKIPS_8_SHA256
    # The manifest's reviewed digest is recomputed over the same identities.
    manifest_skips = [row for row in manifest["rows"] if row["state"] == "skip"]
    assert inventory._digest_identities(manifest_skips) == REVIEWED_SKIP_16_SHA256
    assert manifest["reviewed_skip_sha256"] == REVIEWED_SKIP_16_SHA256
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
    # The restamp names the surface for this removal, as the branch's
    # original restamp did: the reviewed surface is the agent-memory-free one.
    assert manifest["reviewed_surface_revision"] == "agent-memory-removed-v1"
    assert manifest["expected_operation_count"] == 390
    assert manifest["expected_path_count"] == 265


def test_every_tool_has_exactly_one_reference_path(live_catalogue) -> None:
    """Reference-path freeze: unique reference/tools/<toolset>/<tool> for all 463."""
    paths = []
    for tool in live_catalogue:
        path = reference_path(tool.toolset_id, tool.bare_id)
        assert re.fullmatch(r"reference/tools/[^/]+/[^/]+", path)
        assert tool.scoped_id == f"{tool.toolset_id}__{tool.bare_id}"
        paths.append(path)
    assert len(set(paths)) == 463
