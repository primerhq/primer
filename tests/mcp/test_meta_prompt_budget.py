"""M5 non-vacuous schema/core-kit prompt budget.

Measured in-test from the live objects (never hardcoded copies): the three
fixed MCP meta-tools' outer schemas + descriptions, and the five
``CORE_KIT_TOOLS`` descriptors through the ``tool_catalog`` entry seam. The
caps are ``ceil(measured_at_head * 1.2 / 256) * 256`` pinned as literals at
implementation, so a descriptor growth beyond the reviewed head is a
budget breach, not a silent re-derivation.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import pytest_asyncio

from primer.api.app import create_test_app
from primer.api.registries import ProviderRegistry
from primer.mcp.meta_tools import META_TOOL_DESCRIPTIONS, META_TOOL_SCHEMAS
from primer.model.provider import SqliteConfig
from primer.storage.sqlite import SqliteStorageProvider
from primer.toolset.core_kit import CORE_KIT_TOOLS
from primer.toolset.tool_catalog import collect_tool_entries

# Pinned at implementation (head of feat/tools-universal-m5):
# measured meta_bytes = 1316, kit_bytes = 6447.
# Re-pinned at batch 7 (the three core-kit system tools and the three MCP
# meta tools moved to their registry docs), then at the batch 7 fix round
# (the review trims and the tool-call-error/invalid_cursor error lines):
# measured meta_bytes = 5729, kit_bytes = 8313.
# Re-pinned at the integration stack (batch 2's registry docs for the two
# core-kit tools ask_user and inform_user), then at the ask_user choices
# follow-up: measured meta_bytes = 5729, kit_bytes = 11337.
META_BUDGET = 6912  # ceil(5729 * 1.2 / 256) * 256
KIT_BUDGET = 13824  # ceil(11323 * 1.2 / 256) * 256
KIT_FLOOR = 2048
META_TOOL_NAMES = ("list_tools", "find_tools", "call_tool")


@pytest_asyncio.fixture
async def kit_entries() -> AsyncIterator[dict[str, object]]:
    with TemporaryDirectory() as temporary:
        storage = SqliteStorageProvider(SqliteConfig(path=Path(temporary) / "budget.sqlite"))
        await storage.initialize()
        registry = ProviderRegistry(
            storage,
            llm_factory=lambda provider: object(),
            embedder_factory=lambda provider: object(),
            cross_encoder_factory=lambda provider: object(),
            toolset_factory=lambda provider: object(),
        )
        try:
            app = create_test_app(storage_provider=storage, provider_registry=registry)
            entries = await collect_tool_entries(
                app.state.provider_registry.builtin_toolset_providers()
            )
            yield {entry.scoped_id: entry for entry in entries}
        finally:
            await storage.aclose()


def test_the_mcp_wire_advertises_exactly_the_three_meta_tools() -> None:
    assert tuple(sorted(META_TOOL_SCHEMAS)) == tuple(sorted(META_TOOL_NAMES))
    assert tuple(sorted(META_TOOL_DESCRIPTIONS)) == tuple(sorted(META_TOOL_NAMES))
    # The meta tools carry fixed outer schemas: call_tool takes the scoped id + arguments only.
    assert META_TOOL_SCHEMAS["call_tool"]["required"] == ["scoped_id"]
    assert set(META_TOOL_SCHEMAS["call_tool"]["properties"]) == {"scoped_id", "arguments"}


def test_the_meta_tool_prompt_bytes_are_within_the_pinned_budget() -> None:
    meta_bytes = (
        len(json.dumps(META_TOOL_SCHEMAS, sort_keys=True).encode())
        + sum(len(description.encode()) for description in META_TOOL_DESCRIPTIONS.values())
    )
    assert meta_bytes > 0, "a gutted meta-tool surface cannot pass the budget"
    assert meta_bytes <= META_BUDGET, f"meta prompt bytes {meta_bytes} exceed the pinned budget {META_BUDGET}"


def test_the_core_kit_prompt_bytes_are_within_the_pinned_budget(kit_entries) -> None:
    kit_bytes = 0
    for scoped_id in CORE_KIT_TOOLS:
        entry = kit_entries[scoped_id]
        kit_bytes += len(entry.tool.description.encode())
        kit_bytes += len(json.dumps(entry.tool.args_schema, sort_keys=True).encode())
    assert kit_bytes > 0
    assert kit_bytes >= KIT_FLOOR, f"kit prompt bytes {kit_bytes} below the non-vacuity floor {KIT_FLOOR}"
    assert kit_bytes <= KIT_BUDGET, f"kit prompt bytes {kit_bytes} exceed the pinned budget {KIT_BUDGET}"


def test_the_core_kit_is_exactly_five_tools_spanning_system_and_misc(kit_entries) -> None:
    assert len(CORE_KIT_TOOLS) == 5
    assert len(set(CORE_KIT_TOOLS)) == 5
    toolsets = {scoped_id.split("__", 1)[0] for scoped_id in CORE_KIT_TOOLS}
    assert toolsets == {"system", "misc"}
    for scoped_id in CORE_KIT_TOOLS:
        assert scoped_id in kit_entries, f"{scoped_id} is not a live tool"


def test_generated_route_tools_never_enter_the_core_kit(kit_entries) -> None:
    """Discoverability of the other tools is through the meta-tools only, never the kit."""
    from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES

    generated_ids = {
        scoped_id for scoped_id, entry in kit_entries.items()
        if entry.tool.operation is not None
    }
    # 235: 258 after the console-only skips (the eight console-only routes
    # left the agent catalogue as tool-surface skips), 247 after the
    # services removal, 241 after the memory removal, 231 after the
    # harnesses removal, 235 after the secrets addition (the four generated
    # secrets route tools are in), 236 after the graph node thread read
    # (graphs__get_graph_node_messages), 238 after the egress policy routes
    # (the two generated egress route tools), 240 after the waits routes (the
    # two generated waits route tools; non-blocking waits, Task 5), 239 after
    # kept workspaces: the generated rename route tool became the curated
    # update tool.
    assert len(generated_ids) == 239
    assert set(CORE_KIT_TOOLS).isdisjoint(generated_ids)
    for factory in SEEDED_AGENT_FACTORIES.values():
        assert set(factory("p").tools).isdisjoint(generated_ids)
