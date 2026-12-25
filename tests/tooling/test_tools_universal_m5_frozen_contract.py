"""Every tool the app serves is in the reviewed manifest, names its own route and has one reference page.

The manifest's operation rows are compared one by one in ``test_tools_universal_m5_coverage_projection.py``.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from primer.api.app import create_app
from primer.api.config import AppConfig
from primer.api.route_tools import coverage_projection
from primer.knowledge.wiki.reference import reference_path
from scripts import tools_universal_inventory as inventory

MANIFEST_PATH = Path("scripts/data/tools_universal_m0_manifest.json")


@pytest.fixture(scope="module")
def built_app():
    return create_app(AppConfig())


@pytest.fixture(scope="module")
def live_catalogue(built_app):
    # Build first so inventory enumerates this app's generated providers.
    assert len(built_app.state.generated_route_toolsets.operations) == inventory.EXPECTED_STATE_COUNTS["generated"]
    return asyncio.run(inventory.build_builtin_catalogue())


def test_the_served_tools_are_exactly_the_reviewed_ones(live_catalogue) -> None:
    ids = [tool.scoped_id for tool in live_catalogue]
    assert len(ids) == len(set(ids)) == inventory.EXPECTED_TOOL_COUNT
    assert all(item.count("__") == 1 for item in ids)
    assert set(ids) == {tool["scoped_id"] for tool in json.loads(MANIFEST_PATH.read_text())["tool_catalogue"]}


def test_a_generated_tool_names_the_operation_it_was_made_from(built_app) -> None:
    by_operation = {row.operation_id: row for row in coverage_projection(built_app) if row.state == "generated"}
    for operation in built_app.state.generated_route_toolsets.operations:
        row = by_operation[operation.operation_id]
        assert operation.tool.origin == f"{row.method} {row.path}"
        assert operation.tool.operation == row.operation_id


def test_every_tool_has_exactly_one_reference_path(live_catalogue) -> None:
    paths = set()
    for tool in live_catalogue:
        path = reference_path(tool.toolset_id, tool.bare_id)
        assert re.fullmatch(r"reference/tools/[^/]+/[^/]+", path)
        assert tool.scoped_id == f"{tool.toolset_id}__{tool.bare_id}"
        paths.add(path)
    assert len(paths) == inventory.EXPECTED_TOOL_COUNT
