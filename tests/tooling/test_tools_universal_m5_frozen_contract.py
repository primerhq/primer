"""M5 frozen contract: the reviewed Tools Universal universe, digested.

The service feature (its /svc and /v1/services routes and the curated
system__publish_service / system__inspect_service_bundle tools) is removed
from the console-only-skips surface, so the reviewed surface is restamped to
the service-free universe. From the live production projection and the
reviewed manifest:

* 399 operation identities (operationId, method, path)
* 473 scoped tool ids (exact set, from the reviewed tool catalogue)
* 247 generated declared ids
* the 136 curated pairs (operation -> canonically sorted ids)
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
#: The service removal's delta: the eleven generated route operations (the
#: /v1/services CRUD and version routes, plus the svc serving plane) as
#: (operationId, method, path).
SERVICES_OPS = frozenset(
    {
        ("_create_v1_services_post", "POST", "/v1/services"),
        ("_delete_v1_services__entity_id__delete", "DELETE", "/v1/services/{entity_id}"),
        ("_find_v1_services_find_post", "POST", "/v1/services/find"),
        ("_get_v1_services__entity_id__get", "GET", "/v1/services/{entity_id}"),
        ("_list_v1_services_get", "GET", "/v1/services"),
        ("_update_v1_services__entity_id__put", "PUT", "/v1/services/{entity_id}"),
        ("activate_service_version_v1_services__service_id___activate_post", "POST", "/v1/services/{service_id}/_activate"),
        ("list_service_versions_v1_services__service_id__versions_get", "GET", "/v1/services/{service_id}/versions"),
        ("publish_service_version_v1_services__service_id__versions_post", "POST", "/v1/services/{service_id}/versions"),
        ("svc_gateway_function_svc__name___gateway_functions__fn__post", "POST", "/svc/{name}/_gateway/functions/{fn}"),
        ("svc_serve_svc__name___path__get", "GET", "/svc/{name}/{path}"),
    }
)
#: The thirteen removed tool ids: the eleven generated service route tools
#: plus the two curated service tools.
SERVICES_TOOL_IDS = frozenset(
    {
        "services__activate_service_version",
        "services__create",
        "services__delete",
        "services__find",
        "services__get",
        "services__list",
        "services__list_service_versions",
        "services__publish_service_version",
        "services__update",
        "svc__svc_gateway_function",
        "svc__svc_serve",
        "system__inspect_service_bundle",
        "system__publish_service",
    }
)
SERVICES_GENERATED_IDS = frozenset(item for item in SERVICES_TOOL_IDS if item.startswith(("services__", "svc__")))

# This stamp (the console-only-skips surface minus the service feature).
IDENTITIES_399_SHA256 = "f5eaf902933c4fcb69d9607e436aaa46d4555f7e6b7cf360ffe93497f28f8144"
TOOLS_473_SHA256 = "e26f3d266597d5edb2bb756cc99bc2127690009696f15d3eefa3aa7dce40619e"
GENERATED_247_SHA256 = "1b119b87fafb0801f38865e83300234f721d5f2525e4fedaa5a74bd3aa525494"
# The pre-removal (console-only-skips surface) frozen digests: re-adding the
# service removal's delta reproduces them.
IDENTITIES_410_SHA256 = "d1a1630b9e95ae95f599bac0c76a76dc05ffd31b8144ab90c3a4466ea83fce59"
TOOLS_486_SHA256 = "a79dcd86ebebebd5923dbf942b1f27e58816d168980203eaaf2454edbc4caaa5"
GENERATED_258_SHA256 = "6c91c2f6482759df88a878e40c6e4398f76ac66f3fa35197e4d4a021344eec0f"
# Frozen digests (sha256 over canonical JSON of the sorted values).
CURATED_PAIRS_136_SHA256 = "c083915cba9e22bf10d670072f79ba3c84b457ad3e90c64f5dcba56e83f539e5"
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
    assert len(built_app.state.generated_route_toolsets.operations) == 247
    return asyncio.run(inventory.build_builtin_catalogue())


def test_operation_identity_is_frozen(projection) -> None:
    rows = list(projection)
    assert len(rows) == 399
    assert len({(row.operation_id, row.method, row.path) for row in rows}) == 399
    identities = [[row.operation_id, row.method, row.path] for row in rows]
    assert _digest(identities) == IDENTITIES_399_SHA256
    # Re-adding the service removal's delta reproduces the pre-removal
    # (console-only-skips) frozen universe.
    previous = identities + [list(op) for op in SERVICES_OPS]
    assert len(previous) == 410
    assert _digest(previous) == IDENTITIES_410_SHA256


def test_the_stable_tool_id_set_is_frozen(manifest, live_catalogue) -> None:
    ids = [tool.scoped_id for tool in live_catalogue]
    assert len(ids) == len(set(ids)) == 473
    assert all(item.count("__") == 1 for item in ids)
    assert _digest(ids) == TOOLS_473_SHA256
    assert {PARKED_TOOL, MODEL_SETTINGS_TOOL, SEARCH_TOOL} <= set(ids)
    assert not (set(ids) & (CONSOLE_TOOL_IDS | {READ_DOC_TOOL} | SERVICES_TOOL_IDS))
    # Re-adding the removed service tools reproduces the pre-removal frozen
    # catalogue.
    previous = ids + sorted(SERVICES_TOOL_IDS)
    assert len(previous) == 486
    assert _digest(previous) == TOOLS_486_SHA256
    assert set(ids) == {tool["scoped_id"] for tool in manifest["tool_catalogue"]}


def test_the_generated_declared_ids_are_frozen(projection, built_app) -> None:
    generated = [row for row in projection if row.state == "generated"]
    assert len(generated) == 247
    ids = [row.tool_ids[0] for row in generated]
    assert len(set(ids)) == 247
    assert _digest(ids) == GENERATED_247_SHA256
    # Re-adding the removed service route tools reproduces the pre-removal
    # frozen generated set.
    previous = sorted(set(ids) | SERVICES_GENERATED_IDS)
    assert len(previous) == 258
    assert _digest(previous) == GENERATED_258_SHA256
    # Origin is descriptor-owned and must retain the same operation coordinates.
    by_operation = {row.operation_id: row for row in generated}
    for operation in built_app.state.generated_route_toolsets.operations:
        row = by_operation[operation.operation_id]
        assert operation.tool.origin == f"{row.method} {row.path}"
        assert operation.tool.operation == row.operation_id


def test_the_curated_pairs_are_frozen(projection) -> None:
    curated = [row for row in projection if row.state == "curated"]
    assert len(curated) == 136
    pairs = [[row.operation_id, list(row.tool_ids)] for row in curated]
    # 145 id declarations: 127 single + 9 one-to-many. The service removal
    # touches no curated pair (the two curated service tools are not pair
    # members), so the digest is the pre-removal one.
    assert sum(len(pair[1]) for pair in pairs) == 145
    assert sum(1 for pair in pairs if len(pair[1]) == 2) == 9
    assert _digest(pairs) == CURATED_PAIRS_136_SHA256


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
    # The last revision before the services removal stays the revision: the
    # restamp rewrites the rows and counts, not the reviewed-surface name.
    assert manifest["reviewed_surface_revision"] == "console-only-workspace-skips-v1"
    assert manifest["expected_operation_count"] == 399
    assert manifest["expected_path_count"] == 272


def test_every_tool_has_exactly_one_reference_path(live_catalogue) -> None:
    """Reference-path freeze: unique reference/tools/<toolset>/<tool> for all 473."""
    paths = []
    for tool in live_catalogue:
        path = reference_path(tool.toolset_id, tool.bare_id)
        assert re.fullmatch(r"reference/tools/[^/]+/[^/]+", path)
        assert tool.scoped_id == f"{tool.toolset_id}__{tool.bare_id}"
        paths.append(path)
    assert len(set(paths)) == 473
