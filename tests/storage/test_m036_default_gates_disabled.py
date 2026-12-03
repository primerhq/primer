"""Migration 36: an upgraded install's shipped default gates come off without touching an operator's rows.

Run on SQLite through the live policy model, as the m014/m016/m033/m035 tests do, so a row the migration writes is read back the way the gate reads it.
"""
from __future__ import annotations

from pathlib import Path

import pytest_asyncio

from primer.bootstrap.seed import default_policy_id, ensure_crud_approval_policies
from primer.model.provider import SqliteConfig
from primer.model.storage import OffsetPage
from primer.model.tool_approval import RequiredApprovalConfig, ToolApprovalPolicy
from primer.session.approvers import ADMIN_ONLY_SPEC
from primer.storage.migrations import LATEST_VERSION, MIGRATIONS, run_migrations
from primer.storage.migrations import m036_default_gates_disabled as migration
from primer.storage.sqlite import SqliteStorageProvider

_CRUD_CREATE_AGENT = default_policy_id("crud", "create_agent")
_SYSTEM_UPDATE_AGENT = default_policy_id("system", "update_agent")
_LEGACY_HARNESS_INSTALL = "tool-approval-policy-harness-harness--install"
_HARNESS_INSTALL = default_policy_id("harness", "install")
_PUBLISH = default_policy_id("system", "publish_service")
_SERVICES_PUBLISH_VERSION = default_policy_id("services", "publish_service_version")


@pytest_asyncio.fixture
async def sp(tmp_path: Path):
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "m036.sqlite"))
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


def _seeded(policy_id: str, toolset_id: str, tool_name: str, **fields) -> ToolApprovalPolicy:
    """A shipped row as an older boot stored it: enabled, the tuned gate, every other field the migration must keep."""
    return ToolApprovalPolicy(
        id=policy_id, toolset_id=toolset_id, tool_name=tool_name, enabled=True,
        approval=RequiredApprovalConfig(), **fields,
    )


async def test_forward_upgrade_switches_off_every_shipped_row_and_is_idempotent(sp):
    store = sp.get_storage(ToolApprovalPolicy)
    rows = {
        _CRUD_CREATE_AGENT: _seeded(_CRUD_CREATE_AGENT, "crud", "create_agent"),
        _SYSTEM_UPDATE_AGENT: _seeded(_SYSTEM_UPDATE_AGENT, "system", "update_agent"),
        # The harness row an upgraded install actually holds: migration 16's
        # scoped-name id, re-keyed tool name; and the current id a fresh boot
        # seeds, in case both ever exist.
        _LEGACY_HARNESS_INSTALL: _seeded(_LEGACY_HARNESS_INSTALL, "harness", "install"),
        _HARNESS_INSTALL: _seeded(_HARNESS_INSTALL, "harness", "install"),
        _PUBLISH: _seeded(_PUBLISH, "system", "publish_service", approvers=dict(ADMIN_ONLY_SPEC)),
        _SERVICES_PUBLISH_VERSION: _seeded(_SERVICES_PUBLISH_VERSION, "services", "publish_service_version"),
    }
    for row in rows.values():
        await store.create(row)
    # An operator's own policy for a default-gated tool, under another id: the migration must never touch it.
    operator = ToolApprovalPolicy(
        id="operator-crud-create-agent", toolset_id="crud", tool_name="create_agent",
        enabled=True, approval={"type": "policy", "policy": "package primer.tool_approval\ndefault required := false\n"},
    )
    await store.create(operator)
    await sp.set_schema_version(35)
    assert isinstance(MIGRATIONS[35], migration.M036DefaultGatesDisabled)
    assert await run_migrations(sp, is_fresh_install=False) == LATEST_VERSION

    for policy_id, expected in rows.items():
        row = await store.get(policy_id)
        assert row.enabled is False, policy_id
        kept = expected.model_dump()
        kept["enabled"] = False
        assert row.model_dump() == kept, "only enabled is written: the gate, approvers and every other field stay"
    operator_row = await store.get(operator.id)
    assert operator_row.model_dump() == operator.model_dump(), "an operator row under another id is never touched"

    before = {pid: (await store.get(pid)).model_dump() for pid in (*rows, operator.id)}
    assert await run_migrations(sp, is_fresh_install=False) == LATEST_VERSION
    for pid, dump in before.items():
        assert (await store.get(pid)).model_dump() == dump, "a re-run is a no-op"


async def test_the_ensure_pass_that_runs_after_boot_reenables_nothing(sp):
    store = sp.get_storage(ToolApprovalPolicy)
    await store.create(_seeded(_CRUD_CREATE_AGENT, "crud", "create_agent"))
    await sp.set_schema_version(35)
    await run_migrations(sp, is_fresh_install=False)
    before = (await store.get(_CRUD_CREATE_AGENT)).model_dump()
    await ensure_crud_approval_policies(sp)
    assert (await store.get(_CRUD_CREATE_AGENT)).model_dump() == before, "boot seeding never turns a disabled shipped row back on"


async def test_missing_shipped_rows_are_skipped(sp):
    await sp.set_schema_version(35)
    assert await run_migrations(sp, is_fresh_install=False) == LATEST_VERSION
    assert len((await sp.get_storage(ToolApprovalPolicy).list(OffsetPage(offset=0, length=100))).items) == 0


async def test_every_frozen_shipped_id_is_switched_off(sp):
    """Pin the whole frozen table: a row on every id of _SHIPPED_ROWS is disabled, none other exists."""
    store = sp.get_storage(ToolApprovalPolicy)
    for policy_id, toolset_id, tool_name in migration._SHIPPED_ROWS:
        await store.create(_seeded(policy_id, toolset_id, tool_name))
    stray = ToolApprovalPolicy(id="operator-stray", toolset_id="misc", tool_name="other", enabled=True, approval=RequiredApprovalConfig())
    await store.create(stray)
    await sp.set_schema_version(35)
    await run_migrations(sp, is_fresh_install=False)
    rows = []
    offset = 0
    while True:
        page = await store.list(OffsetPage(offset=offset, length=100))
        rows.extend(page.items)
        if len(rows) >= page.total:
            break
        offset += 100
    assert len(rows) == len(migration._SHIPPED_ROWS) + 1
    for row in rows:
        if row.id == stray.id:
            assert row.enabled is True, "a row no shipped id names keeps its state"
        else:
            assert row.enabled is False, row.id
            assert (row.toolset_id, row.tool_name) in {(ts, tn) for _, ts, tn in migration._SHIPPED_ROWS}


async def test_an_already_disabled_shipped_row_is_a_noop(sp):
    store = sp.get_storage(ToolApprovalPolicy)
    row = _seeded(_CRUD_CREATE_AGENT, "crud", "create_agent")
    row.enabled = False
    await store.create(row)
    before = row.model_dump()
    await sp.set_schema_version(35)
    await run_migrations(sp, is_fresh_install=False)
    assert (await store.get(_CRUD_CREATE_AGENT)).model_dump() == before


async def test_a_retuned_shipped_row_keeps_its_retuning(sp):
    store = sp.get_storage(ToolApprovalPolicy)
    row = _seeded(_SYSTEM_UPDATE_AGENT, "system", "update_agent", timeout_seconds=90.0)
    await store.create(row)
    await sp.set_schema_version(35)
    await run_migrations(sp, is_fresh_install=False)
    current = await store.get(_SYSTEM_UPDATE_AGENT)
    assert current.enabled is False and current.timeout_seconds == 90.0, "switched off, but the operator's tuning stays"


async def test_a_shipped_id_occupied_by_another_tool_is_left_alone(sp):
    store = sp.get_storage(ToolApprovalPolicy)
    occupant = ToolApprovalPolicy(
        id=_CRUD_CREATE_AGENT, toolset_id="misc", tool_name="other", enabled=True, approval=RequiredApprovalConfig(),
    )
    await store.create(occupant)
    await sp.set_schema_version(35)
    await run_migrations(sp, is_fresh_install=False)
    assert (await store.get(_CRUD_CREATE_AGENT)).model_dump() == occupant.model_dump()
