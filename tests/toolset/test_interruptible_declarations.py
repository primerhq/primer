"""Which system tools a Stop must NOT cancel, pinned in both directions.

A tool is declared ``interruptible=False`` only after its handler was READ and shown to do one of two things:
perform two or more durable writes across stores or rows with no single transaction, or write inside a lock that
outlives the await. When unsure a mutator is NOT interruptible.

The set below is what was confirmed by reading, and why.
"""
from __future__ import annotations

import pytest

from primer.api.registries import ProviderRegistry
from primer.api.registries.provider_registry import RESERVED_TOOLSET_IDS
from primer.api.route_tools import generated_route_toolset_providers
from primer.toolset._system_common import SYSTEM_TOOLSET_ID
from primer.toolset.canvas import CANVAS_TOOLSET_ID
from primer.toolset.collections import COLLECTIONS_TOOLSET_ID
from primer.toolset.crud import CRUD_TOOLSET_ID
from primer.toolset.stored_files import STORED_FILES_TOOLSET_ID
from primer.toolset.artifacts import ARTIFACTS_TOOLSET_ID
from primer.toolset.trigger import TRIGGER_TOOLSET_ID
from primer.toolset.workspace_ext import WORKSPACE_EXT_TOOLSET_ID
from primer.toolset.workspaces import WORKSPACES_TOOLSET_ID
from tests.mcp.test_required_role_completeness import reserved_provider_registry  # noqa: F401  (the fixture)

CONFIRMED_NOT_INTERRUPTIBLE = {
    (COLLECTIONS_TOOLSET_ID, "create_document"),
    (COLLECTIONS_TOOLSET_ID, "update_document"),
    (COLLECTIONS_TOOLSET_ID, "move_document"),
    (COLLECTIONS_TOOLSET_ID, "delete_document"),
    (SYSTEM_TOOLSET_ID, "put_document"),
    # deleting a collection drops its vector namespace, then deletes its documents and content rows in batches, then
    # the row; a cancel between leaves a half-deleted collection (a Stop must wait for it)
    (SYSTEM_TOOLSET_ID, "delete_collection"),
    # delete_agent left this set with the memory removal: its post-delete memory purge (the collection and its vectors, the
    # settings row, the queued jobs and their leases) is gone, so the delete is now the one row write the docstring above counts as interruptible
    # delegate to DocumentTreeService: a transaction (entity + content), then the indexer / unindexer
    (SYSTEM_TOOLSET_ID, "create_document"),
    (SYSTEM_TOOLSET_ID, "delete_document"),
    (WORKSPACES_TOOLSET_ID, "write_workspace_file"),
    (WORKSPACES_TOOLSET_ID, "delete_workspace_file"),
    # triggers (row then lease, per-subscription loops, fan-out)
    (TRIGGER_TOOLSET_ID, "create"),
    (TRIGGER_TOOLSET_ID, "update"),
    (TRIGGER_TOOLSET_ID, "delete"),
    (TRIGGER_TOOLSET_ID, "fire_now"),
    (CRUD_TOOLSET_ID, "create_trigger"),
    (CRUD_TOOLSET_ID, "update_trigger"),
    # workspace and session lifecycle (a resource and a row, or several writes)
    (WORKSPACES_TOOLSET_ID, "create_workspace"),
    (WORKSPACES_TOOLSET_ID, "delete_workspace"),
    (WORKSPACES_TOOLSET_ID, "create_workspace_session"),
    (WORKSPACES_TOOLSET_ID, "cancel_workspace_session"),
    (WORKSPACES_TOOLSET_ID, "steer_workspace_session"),
    (WORKSPACES_TOOLSET_ID, "restart_workspace_session"),
    # The row write, then the enqueue and the claim lease (the REST resume's path), with no transaction
    (WORKSPACES_TOOLSET_ID, "resume_workspace_session"),
    # with_children writes row after row, and the group can hold the caller
    (WORKSPACES_TOOLSET_ID, "pause_workspace_session"),
    (WORKSPACES_TOOLSET_ID, "interrupt_workspace_session"),
    # The delivery (the pending row, or the USER_INPUT record, the row and the claim), then the ledger row, then two
    # events, with no transaction
    (WORKSPACES_TOOLSET_ID, "message_session"),
    # entities with an invalidation hook (model_profile, object_store_provider, tool_approval_policy,
    # + secret): a row write THEN a registry cache eviction
    *{
        (SYSTEM_TOOLSET_ID, f"{verb}_{entity}")
        for verb in ("update", "delete")
        for entity in (
            "llm_provider", "embedding_provider", "cross_encoder_provider", "toolset", "semantic_search_provider",
            "model_profile", "object_store_provider", "tool_approval_policy", "secret",
        )
    },
    # the toolset row, then the registry's cached adapter evicted
    (CRUD_TOOLSET_ID, "update_python_toolset_source"),
    # The canvas snapshot row, then the canvas_op record and canvas.updated on other stores; a cancel between
    # leaves a canvas the transcript and the event feed do not show
    (CANVAS_TOOLSET_ID, "canvas_apply"),
    # revamp 09 (Tasks 4-7, active object store): the probe writes, then deletes, a temporary object on the provider's
    # store, with no transaction, so a cancel inside the put can leave a stray object; set_active runs that probe and then
    # writes the setting row
    (SYSTEM_TOOLSET_ID, "test_object_store_provider"),
    (SYSTEM_TOOLSET_ID, "set_active_object_store"),
    # Workspace.write_file of prime's agents.md, which a local workspace runs in a thread under its scope lock (the
    # hazard of write_workspace_file above)
    (SYSTEM_TOOLSET_ID, "reset_prime_instructions"),
    # A folder goes in several transactions
    (STORED_FILES_TOOLSET_ID, "delete_file"),
    # People and visibility are two writes
    (ARTIFACTS_TOOLSET_ID, "set_artifact_access"),
    # What viewers allowed the page goes after the page itself
    (ARTIFACTS_TOOLSET_ID, "delete_artifact"),
}

EXAMINED_AND_INTERRUPTIBLE = {
    (SYSTEM_TOOLSET_ID, "move_document"),
    (SYSTEM_TOOLSET_ID, "refresh_collection"),
    (COLLECTIONS_TOOLSET_ID, "read_document"),
    (WORKSPACES_TOOLSET_ID, "read_workspace_file"),
    # decided to stay interruptible, with the reason in the docstring above
    (SYSTEM_TOOLSET_ID, "invoke_agent"),
    (WORKSPACE_EXT_TOOLSET_ID, "invoke_graph"),
    (WORKSPACES_TOOLSET_ID, "workspace_tap"),
    (SYSTEM_TOOLSET_ID, "create_agent"),
    (SYSTEM_TOOLSET_ID, "delete_channel"),
    (TRIGGER_TOOLSET_ID, "create_subscription"),
    (TRIGGER_TOOLSET_ID, "delete_subscription"),
    (CRUD_TOOLSET_ID, "create_agent"),
    (CRUD_TOOLSET_ID, "create_python_toolset"),
    (WORKSPACES_TOOLSET_ID, "create_workspace_template"),
    (WORKSPACES_TOOLSET_ID, "delete_workspace_provider"),
    # A read, and a mark of the events it showed as seen (one fenced patch of one field); a cancel loses at worst the
    # mark, and the events are shown again
    (CANVAS_TOOLSET_ID, "canvas_get"),
    # A one-shot subscription and its pinned cursor (the shape of wait_for_event), then the park; a cancel leaves an
    # orphan subscription the dispatcher collects
    (CANVAS_TOOLSET_ID, "canvas_wait"),
    # One read of the caller's workspace, nothing written
    (WORKSPACES_TOOLSET_ID, "list_my_sessions"),
    # revamp 09 (Tasks 4-7): one read of the setting row
    (SYSTEM_TOOLSET_ID, "get_active_object_store"),
    # One transaction, after bytes that a sweep removes when nothing came to name them
    (STORED_FILES_TOOLSET_ID, "write_file"),
    (STORED_FILES_TOOLSET_ID, "move_file"),
    # A copy can take long, so a Stop must not wait for it: each file arrives whole or not at all, and the ones before it stay
    (STORED_FILES_TOOLSET_ID, "copy_from_workspace"),
    (STORED_FILES_TOOLSET_ID, "copy_to_workspace"),
    # One transaction, after bytes that a sweep removes when nothing came to name them
    (ARTIFACTS_TOOLSET_ID, "create_artifact"),
    (ARTIFACTS_TOOLSET_ID, "update_draft"),
    (ARTIFACTS_TOOLSET_ID, "publish_artifact"),
    (ARTIFACTS_TOOLSET_ID, "unpublish_artifact"),
    (ARTIFACTS_TOOLSET_ID, "activate_version"),
}


async def _declared(registry: ProviderRegistry) -> dict[tuple[str, str], bool]:
    out: dict[tuple[str, str], bool] = {}
    for toolset_id in RESERVED_TOOLSET_IDS:
        provider = await registry.get_toolset(toolset_id)
        async for tool in provider.list_tools():
            out[(tool.toolset_id, tool.id)] = tool.interruptible
    return out


async def _generated_mutators() -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for toolset_id, provider in generated_route_toolset_providers().items():
        async for tool in provider.list_tools():
            if not tool.read_only:
                out.add((toolset_id, tool.id))
    return out


@pytest.mark.asyncio
async def test_the_non_interruptible_system_tools_are_exactly_the_confirmed_ones(
    reserved_provider_registry: ProviderRegistry,  # noqa: F811
) -> None:
    declared = await _declared(reserved_provider_registry)

    not_interruptible = {key for key, interruptible in declared.items() if not interruptible}
    expected = CONFIRMED_NOT_INTERRUPTIBLE | await _generated_mutators()

    assert not_interruptible == expected, (
        "the set of tools a Stop must not cancel changed. Declare interruptible=False only after reading the handler "
        "(two or more durable writes with no single transaction, a write in a lock that outlives the await, or a generated "
        "REST mutator), and add curated tools to this test with the reason. "
        f"Unexpected: {sorted(not_interruptible - expected)}; missing: {sorted(expected - not_interruptible)}"
    )


@pytest.mark.asyncio
async def test_every_confirmed_tool_exists_and_the_examined_neighbours_are_interruptible(
    reserved_provider_registry: ProviderRegistry,  # noqa: F811
) -> None:
    declared = await _declared(reserved_provider_registry)

    assert CONFIRMED_NOT_INTERRUPTIBLE <= set(declared), "a confirmed tool was renamed or removed"
    assert EXAMINED_AND_INTERRUPTIBLE <= set(declared), "an examined tool was renamed or removed"
    assert all(declared[key] for key in EXAMINED_AND_INTERRUPTIBLE)
