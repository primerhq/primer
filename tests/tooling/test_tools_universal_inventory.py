"""Focused contract tests for the Tools Universal M0 inventory."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest

from scripts import tools_universal_inventory as inventory


MANIFEST_PATH = Path("scripts/data/tools_universal_m0_manifest.json")


@pytest.fixture(scope="module")
def current_inventory():
    """Build the app and reserved provider catalogue exactly once."""
    operations, path_count = inventory.build_openapi_inventory()
    tools = asyncio.run(inventory.build_builtin_catalogue())
    manifest = json.loads(MANIFEST_PATH.read_text())
    rows = inventory.validate_manifest(manifest, operations, path_count, tools)
    return manifest, operations, path_count, tools, rows


def test_baseline_pins_the_complete_reviewed_operation_universe(
    current_inventory,
) -> None:
    manifest, operations, path_count, tools, rows = current_inventory

    # 385/260/454: 410/279/486 after the console-only skips, 399/272/473
    # after the services removal, 390/265/463 after the memory removal,
    # 375/254/444 after the harnesses removal, 377/256/446 after the
    # git-collection sync and push routes (two operations, two paths, two tools),
    # 385/260/454 after the secrets routes (eight operations, four paths, eight tools),
    # 390/264/459 after the self-repair routes (five operations, four paths, five tools),
    # 390/264/468 after the self-repair routes became curated and console-only
    # (the built-in catalogue gains fourteen diagnostics tools and drops the
    # five generated self_repair tools; the operations and paths are unchanged),
    # 391/265/468 after the per-secret references read (GET /v1/secrets/{secret_id}/references),
    # a console-only skip: one operation and one path, no tool (secret references, Task 5).
    # 394/267/473 after the graph node thread read (GET /v1/graphs/{graph_id}/runs/{run_id}/nodes/{node_id}/messages),
    # a generated route tool: one operation, one path, one tool (session audit view, Task 1),
    # and the egress policy routes (GET /v1/egress_policy, PUT
    # /v1/egress_policy): two operations, one path, two generated egress route
    # tools and two curated system tools (egress allowlist setting, Task 1).
    # 396/269/477 after the waits routes (GET /v1/sessions/{session_id}/waits,
    # POST /v1/sessions/{session_id}/waits/{wait_id}/cancel): two operations,
    # two paths, two generated waits route tools and two curated system tools
    # (non-blocking waits, Task 5).
    # 396/269/477 after the kept-workspaces change (PATCH
    # /v1/workspaces/{workspace_id} becomes curated onto
    # workspaces__update_workspace, workspaces-as-pets design, Task 1): the
    # same operation and path, one tool swapped for another, so the counts
    # are unchanged.
    # 399/271/478 after the three remote-machine admin routes (POST .../join_token
    # a console-only skip, GET .../machine curated onto workspaces__get_remote_machine,
    # DELETE .../machine a console-only skip; remote workspace provider, Task 9):
    # three operations, two paths, one tool.
    # 400/272/478 after DELETE .../machine/leftovers/{workspace_id}, a console-only skip.
    assert path_count == inventory.EXPECTED_PATH_COUNT == 272
    assert len(operations) == len(rows) == inventory.EXPECTED_OPERATION_COUNT == 400
    assert len({row["operation_id"] for row in rows}) == 400
    assert len({inventory._identity(row) for row in rows}) == 400
    assert len(tools) == len({tool.scoped_id for tool in tools}) == 478
    assert {row["state"] for row in rows} == {"curated", "generated", "skip"}
    assert manifest["base_commit"] == inventory.BASE_COMMIT


def test_generated_and_skip_sets_are_exactly_reviewed(current_inventory) -> None:
    manifest, _operations, _path_count, _tools, rows = current_inventory
    gaps = [row for row in rows if row["state"] == "gap"]
    generated = [row for row in rows if row["state"] == "generated"]
    skips = [row for row in rows if row["state"] == "skip"]

    assert gaps == []
    # 239: 258 after the console-only skips, 247 after the services removal,
    # 241 after the memory removal, 231 after the harnesses removal, 235
    # after the secrets addition (the four generated secrets route tools),
    # 240 after the self-repair routes (five generated route tools), 235 after
    # the self-repair routes became curated and console-only (the five
    # generated self_repair route tools left the catalogue), 236 after the
    # graph node thread read (session audit view, Task 1), 238 after the
    # egress policy routes (two generated egress route tools; the two
    # curated system tools are not generated, so they are not counted here),
    # 240 after the waits routes (two generated waits route tools; the two
    # curated system tools are not generated, so they are not counted here),
    # 239 after the kept-workspaces change (workspaces-as-pets design, Task 1:
    # PATCH /v1/workspaces/{workspace_id} becomes curated onto
    # workspaces__update_workspace, so its one generated route tool leaves
    # the catalogue).
    assert len(generated) == 239
    # 18: 19 after the per-secret references read became a console-only skip
    # (secret references, Task 5); 21 after the two remote-machine admin routes
    # became console-only skips (remote workspace provider, Task 9); 22 after the
    # leftover delete became one.
    assert len(skips) == 22
    assert inventory._digest_identities(gaps) == manifest["reviewed_gap_sha256"]
    assert inventory._digest_identities(skips) == manifest["reviewed_skip_sha256"]
    assert {
        (row["method"], row["path"]) for row in skips
    } == inventory.HUMAN_SIGN_IN_PATHS | inventory.CONSOLE_ONLY_PATHS
    assert {row["skip_code"] for row in skips} == {"human_sign_in", "console_only"}
    assert all(row["source"] == "DESIGN.md#approved-decisions-2" for row in skips)
    assert all(row["tool_ids"] == [row["declared_generated_tool_id"]] for row in generated)
    assert {row["tool_ids"][0] for row in generated} <= {
        tool.scoped_id for tool in _tools
    }

    fixed_provider_ids = {
        "system",
        "workspaces",
        "misc",
        "web",
        "harness",
        "trigger",
        "workspace_ext",
        "collections",
        "crud",
        "canvas",
        "diagnostics",
    }
    generated_provider_ids = {row["tool_ids"][0].split("__", 1)[0] for row in generated}
    assert generated_provider_ids.isdisjoint(fixed_provider_ids)
    from primer.api.registries.provider_registry import (
        RESERVED_TOOLSET_IDS,
        RESERVED_TOOLSET_ROW_IDS,
    )

    assert generated_provider_ids <= set(RESERVED_TOOLSET_IDS)
    assert generated_provider_ids <= set(RESERVED_TOOLSET_ROW_IDS)
    catalogue = {tool.scoped_id: tool for tool in _tools}
    assert all(catalogue[row["tool_ids"][0]].exposable for row in generated)

    internal_collection_tools = {
        row["tool_ids"][0]
        for row in generated
        if row["path"].startswith("/v1/internal_collections")
    }
    assert internal_collection_tools == {
        "internal_collections__bootstrap_status",
        "internal_collections__bootstrap",
        "internal_collections__delete_config",
        "internal_collections__get_config",
        "internal_collections__put_config",
    }


def test_strict_mode_is_green_at_zero_gaps(current_inventory) -> None:
    _manifest, _operations, _path_count, _tools, rows = current_inventory
    assert inventory.strict_gap_error(rows) is None


def test_evidence_rendering_is_deterministic(current_inventory, tmp_path: Path) -> None:
    _manifest, _operations, _path_count, tools, rows = current_inventory
    first = tmp_path / "first"
    second = tmp_path / "second"

    inventory.write_evidence(first, rows, tools)
    inventory.write_evidence(second, rows, tools)

    for name in ("inventory.json", "inventory.csv", "inventory.md"):
        assert (first / name).read_bytes() == (second / name).read_bytes()
        assert (first / name).stat().st_size > 100


def test_full_app_generated_build_is_stable_across_runtime_modes(current_inventory) -> None:
    del current_inventory  # its module fixture built the default app first
    from primer.api.app import create_app
    from primer.api.config import AppConfig
    from primer.api.route_tools import generated_route_toolset_providers
    from primer.model.scheduler import RuntimeMode

    first_ids = set(generated_route_toolset_providers())
    api_app = create_app(AppConfig(runtime_mode=RuntimeMode.API))
    second_ids = set(api_app.state.generated_route_toolsets.providers)
    assert first_ids == second_ids
    assert len(api_app.state.generated_route_toolsets.operations) == 239
    assert all(
        operation.metadata.scoped_id is not None
        or (
            operation.metadata.resource_id is not None
            and operation.metadata.tool_id is not None
        )
        for operation in api_app.state.generated_route_toolsets.operations
    ), "every published id comes from explicit route or factory metadata"
    assert all(
        not operation.tool.interruptible
        for operation in api_app.state.generated_route_toolsets.operations
        if not operation.tool.read_only
    ), "generated mutators are not cancellable halfway through a REST write"


@pytest.mark.parametrize(
    "mutator, expected",
    [
        (lambda manifest: manifest.update({"rows": []}), "missing or vacuous"),
        (
            lambda manifest: manifest["rows"].append(
                copy.deepcopy(manifest["rows"][0])
            ),
            "manifest contains duplicate",
        ),
        (
            lambda manifest: manifest["rows"][0].update(
                {"route_source": "drifted:handler"}
            ),
            "route metadata drift",
        ),
        (
            lambda manifest: manifest["rows"][0].update(
                {"state": "curated", "tool_ids": ["unknown__tool"]}
            ),
            "unknown tool ids",
        ),
        (
            lambda manifest: manifest["rows"][0].update(
                {"state": "skip", "skip_code": "maintenance"}
            ),
            "unsupported skip classification",
        ),
    ],
)
def test_baseline_rejects_vacuity_duplicates_unknown_ids_and_drift(
    current_inventory,
    mutator,
    expected: str,
) -> None:
    manifest, operations, path_count, tools, _rows = current_inventory
    changed = copy.deepcopy(manifest)
    mutator(changed)

    with pytest.raises(inventory.InventoryError, match=expected):
        inventory.validate_manifest(changed, operations, path_count, tools)


def test_unreviewed_new_gap_fails_the_pinned_digest(current_inventory) -> None:
    manifest, operations, path_count, tools, _rows = current_inventory
    changed = copy.deepcopy(manifest)
    curated = next(row for row in changed["rows"] if row["state"] == "curated")
    curated.update(
        {
            "aggregation_id": None,
            "reason": "newly unreviewed gap",
            "skip_code": None,
            "source": "reviewed-gap:test",
            "state": "gap",
            "tool_ids": [],
        }
    )

    with pytest.raises(
        inventory.InventoryError, match="reviewed GAP manifest digest drift"
    ):
        inventory.validate_manifest(changed, operations, path_count, tools)


def test_many_operations_to_one_tool_requires_explicit_aggregation(
    current_inventory,
) -> None:
    manifest, operations, path_count, tools, _rows = current_inventory
    changed = copy.deepcopy(manifest)
    unique_mapping = next(
        row
        for row in changed["rows"]
        if row["state"] == "curated"
        and row["aggregation_id"] is None
        and len(row["tool_ids"]) == 1
    )
    other = next(
        row
        for row in changed["rows"]
        if row["state"] == "curated"
        and row is not unique_mapping
        and row["aggregation_id"] is None
    )
    other["tool_ids"].append(unique_mapping["tool_ids"][0])

    with pytest.raises(
        inventory.InventoryError, match="without one explicit aggregation_id"
    ):
        inventory.validate_manifest(changed, operations, path_count, tools)


def test_refresh_preserves_reviewed_rows_and_never_infers_by_name(
    current_inventory,
) -> None:
    manifest, operations, path_count, tools, rows = current_inventory
    refreshed = inventory.bootstrap_manifest(operations, path_count, tools, manifest)
    coverage_fields = {
        "aggregation_id",
        "reason",
        "skip_code",
        "source",
        "state",
        "tool_ids",
    }
    assert [
        {field: row[field] for field in coverage_fields} for row in refreshed["rows"]
    ] == [{field: row[field] for field in coverage_fields} for row in rows]

    similar_unseen = {
        **operations[0],
        "operation_id": "create_document_similar_but_unreviewed",
        "method": "POST",
        "path": "/v1/review-probe/documents",
        "declared_generated_tool_id": None,
    }
    unseen = inventory.bootstrap_manifest([similar_unseen], 1, tools)
    assert unseen["rows"][0]["state"] == "gap"
    assert unseen["rows"][0]["tool_ids"] == []


def test_semantic_corrections_and_remaining_multi_tool_rows_are_pinned(
    current_inventory,
) -> None:
    _manifest, _operations, _path_count, _tools, rows = current_inventory
    by_id = {row["operation_id"]: row for row in rows}
    expected_tools = {
        "_create_v1_documents_post": ["system__create_document"],
        "_delete_v1_documents__entity_id__delete": ["system__delete_document"],
        "_update_v1_documents__entity_id__put": ["documents__update"],
        "_list_v1_documents_get": ["documents__list"],
        "create_doc_v1_collections__collection_id__docs_post": [
            "collections__create_document"
        ],
        "delete_doc_v1_collections__collection_id__docs_delete": [
            "collections__delete_document"
        ],
        "find_sessions_v1_sessions_find_post": ["sessions__find_sessions"],
        "find_workspaces_v1_workspaces_find_post": ["workspaces_api__find_workspaces"],
        "get_session_by_id_v1_sessions__session_id__get": ["sessions__get_session_by_id"],
        "list_files_v1_workspaces__workspace_id__files_get": [
            "workspaces__list_workspace_files"
        ],
        "list_sessions_v1_sessions_get": ["sessions__list_sessions"],
        "patch_doc_v1_collections__collection_id__docs_patch": [
            "collections__update_document"
        ],
        "put_collection_document_v1_collections__collection_id__documents_put": [
            "system__put_document"
        ],
        "move_collection_document_v1_collections__collection_id__documents_move_post": [
            "system__move_document"
        ],
        "move_doc_v1_collections__collection_id__docs_move_post": [
            "collections__move_document"
        ],
        "get_or_list_collection_documents_v1_collections__collection_id__documents_get": [
            "system__get_document_content",
            "system__list_documents",
        ],
        "get_or_list_docs_v1_collections__collection_id__docs_get": [
            "collections__collection_tree",
            "collections__read_document",
        ],
        "search_collection_v1_collections__collection_id__search_post": [
            "collections__search",
            "system__search_collection",
        ],
    }
    assert {
        operation_id: by_id[operation_id]["tool_ids"] for operation_id in expected_tools
    } == expected_tools

    assert {row["operation_id"] for row in rows if len(row["tool_ids"]) > 1} == {
        "_create_v1_agents_post",
        "_create_v1_graphs_post",
        "_update_v1_agents__entity_id__put",
        "_update_v1_graphs__entity_id__put",
        "create_trigger_endpoint_v1_triggers_post",
        "get_or_list_collection_documents_v1_collections__collection_id__documents_get",
        "get_or_list_docs_v1_collections__collection_id__docs_get",
        "search_collection_v1_collections__collection_id__search_post",
        "update_trigger_endpoint_v1_triggers__trigger_id__put",
    }
    assert all(row["aggregation_id"] is None for row in rows)
