"""Migration 16: an upgraded install gets the shipped gates of the admin-tier writes (ticket 01a16a29).

Run on SQLite through the live policy model, so a row the migration writes is read back the way the gate reads it. These tests pin WHAT the
migration writes and leaves; the runner is pinned by ``tests/storage/test_migrations.py`` and the gates themselves, through every door and for an
admin-role run, by ``tests/toolset/test_admin_run_gates.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from primer.bootstrap.seed import default_policy_id
from primer.model.provider import SqliteConfig
from primer.model.storage import OffsetPage
from primer.model.tool_approval import ApproverSpec, PolicyApprovalConfig, RequiredApprovalConfig, ToolApprovalPolicy
from primer.session.approvers import ADMIN_ONLY_SPEC
from primer.storage.migrations import MIGRATIONS
from primer.storage.migrations.m016_admin_run_gates import M016AdminRunGates
from primer.storage.sqlite import SqliteStorageProvider
from primer.toolset.admin_gates import (
    ADMIN_GATES,
    DIAGNOSTICS_WRITES,
    HOST_CODE_TOOLSET_POLICY,
    HOST_CODE_TOOLSET_WRITES,
    INTERNAL_COLLECTIONS_WRITES,
)

_REGO = "package primer.tool_approval\ndefault required := false\n"

# The frozen m016 step still seeds these harness lifecycle gates (inert rows on an upgraded install; a fresh
# install baselines past the migration). The live ADMIN_GATES lost them with the harnesses removal, so the two
# table comparisons below subtract them instead of asserting the tables are equal.
_REMOVED_WITH_HARNESSES = {("harness", "harness__install"), ("harness", "harness__sync"), ("harness", "harness__uninstall")}


@pytest_asyncio.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "m016.sqlite"))
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


async def _rows(sp) -> dict[str, ToolApprovalPolicy]:
    page = await sp.get_storage(ToolApprovalPolicy).list(OffsetPage(offset=0, length=100))
    return {row.id: row for row in page.items}


def test_it_is_registered_as_version_16():
    assert any(isinstance(m, M016AdminRunGates) and m.version == 16 for m in MIGRATIONS)


async def test_an_untouched_install_gets_the_shipped_gate_on_every_admin_tier_write(sp):
    from primer.storage.migrations import m020_harness_policy_rekey as m020

    await M016AdminRunGates().apply(sp)

    rows = await _rows(sp)
    # The step writes what it shipped: the harness lifecycle rows are stored under the scoped tool name; migration 20
    # strips that prefix. Undoing that move, the row set is the legacy (pre-M4) gate set under the live shipped gates:
    # M033 carries the three internal-collections writes, not M016, and the diagnostics writes (self-repair Task 7)
    # reach an existing install through the ensure pass, not a migration (below).
    def frozen(toolset_id: str, tool_name: str) -> str:
        return m020._PREFIX + tool_name if toolset_id == "harness" else tool_name

    beyond = set(INTERNAL_COLLECTIONS_WRITES) | set(DIAGNOSTICS_WRITES)
    legacy = {key: shipped for key, shipped in ADMIN_GATES.items() if key not in beyond}
    expected = {
        default_policy_id(toolset_id, frozen(toolset_id, tool_name)): (
            toolset_id, frozen(toolset_id, tool_name), shipped,
        )
        for (toolset_id, tool_name), shipped in legacy.items()
    }
    # Beyond M016: the exact M033 writes, plus the ensure-pass diagnostics writes.
    assert set(ADMIN_GATES) - set(legacy) == set(beyond)
    assert set(rows) - {default_policy_id(t, n) for t, n in _REMOVED_WITH_HARNESSES} == set(expected)
    for policy_id, (toolset_id, tool_name, shipped) in expected.items():
        row = rows[policy_id]
        assert (row.toolset_id, row.tool_name, row.enabled) == (toolset_id, tool_name, True)
        assert row.approval == shipped, (toolset_id, tool_name)
        assert row.approvers == ApproverSpec.model_validate(ADMIN_ONLY_SPEC), "an admin-tier gate is decided by an admin only"
        assert row.timeout_seconds is None and row.preview_args is None
    assert {rows[default_policy_id(t, frozen(t, n))].approval.type.value for t, n in HOST_CODE_TOOLSET_WRITES} == {"policy"}


@pytest.mark.parametrize("spelling", ["system", "_system"])
async def test_a_tool_that_already_has_a_policy_is_left_alone(sp, spelling):
    """A row the operator wrote, under any id, either spelling of the system toolset, enabled or not, is the tool's gate: no second row is written
    beside it, and the operator's row is kept as it is."""
    store = sp.get_storage(ToolApprovalPolicy)
    await store.create(ToolApprovalPolicy(id="mine-policies", toolset_id=spelling, tool_name="delete_tool_approval_policy", enabled=False,
                                          approval=RequiredApprovalConfig()))
    await store.create(ToolApprovalPolicy(id="mine-toolsets", toolset_id=spelling, tool_name="create_toolset", approval=PolicyApprovalConfig(policy=_REGO)))
    await store.create(ToolApprovalPolicy(id="mine-harness", toolset_id="harness", tool_name="harness__install", enabled=False,
                                          approval=RequiredApprovalConfig()))
    before = {pid: row.model_dump() for pid, row in (await _rows(sp)).items()}

    await M016AdminRunGates().apply(sp)

    rows = await _rows(sp)
    for toolset_id, tool_name in (("system", "delete_tool_approval_policy"), ("system", "create_toolset"), ("harness", "harness__install")):
        assert default_policy_id(toolset_id, tool_name) not in rows
    assert {pid: rows[pid].model_dump() for pid in before} == before
    assert default_policy_id("system", "update_toolset") in rows, "the other tools are still gated"


async def test_a_seeded_row_already_there_is_not_rewritten(sp):
    """A boot that crashed after the ensure pass seeded a row (or an operator who retuned it) keeps it as it is."""
    store = sp.get_storage(ToolApprovalPolicy)
    pid = default_policy_id("harness", "harness__sync")
    await store.create(ToolApprovalPolicy(id=pid, toolset_id="harness", tool_name="harness__sync", enabled=False, timeout_seconds=60.0,
                                          approval=RequiredApprovalConfig()))

    await M016AdminRunGates().apply(sp)

    row = (await _rows(sp))[pid]
    assert (row.enabled, row.timeout_seconds) == (False, 60.0)


async def test_a_second_run_writes_nothing(sp):
    await M016AdminRunGates().apply(sp)
    first = await _rows(sp)

    await M016AdminRunGates().apply(sp)

    assert await _rows(sp) == first


def test_the_frozen_table_is_the_live_one_today():
    """The step carries its own copy of the table, the Rego text and the policy ids (a later change to the live code must not change what it did);
    when it shipped it agreed with the live legacy subset - the live table's M4 addition (the three internal-collections
    writes) is carried by M033, and the diagnostics writes (self-repair Task 7) by the ensure pass, not M016.
    """
    from primer.storage.migrations import m016_admin_run_gates as m016
    from primer.storage.migrations import m020_harness_policy_rekey as m020

    # Migration 20 re-keys the harness names to the bare tool ids (stripping the prefix m016 stored them under); undoing
    # that move, the step's frozen table is still the live legacy one (the chain m016 + m020 reproduces the live gate set
    # minus the M033 internal-collections writes and the ensure-pass diagnostics writes).
    def frozen_name(toolset_id: str, tool_name: str) -> str:
        return m020._PREFIX + tool_name if toolset_id == "harness" else tool_name

    beyond = set(INTERNAL_COLLECTIONS_WRITES) | set(DIAGNOSTICS_WRITES)
    legacy = {key: shipped for key, shipped in ADMIN_GATES.items() if key not in beyond}
    frozen = {(t, n): approval for t, n, approval in m016._GATES}
    live = {(t, frozen_name(t, n)): shipped for (t, n), shipped in legacy.items()}
    assert set(frozen) - _REMOVED_WITH_HARNESSES == set(live)
    # Beyond M016: the exact M033 writes, plus the ensure-pass diagnostics writes.
    assert set(ADMIN_GATES) - set(legacy) == set(beyond)
    assert all(frozen[key] == shipped.model_dump(mode="json") for key, shipped in live.items())
    assert m016._HOST_CODE_TOOLSET_POLICY == HOST_CODE_TOOLSET_POLICY
    assert m016._ADMIN_ONLY == ADMIN_ONLY_SPEC
    assert all(m016._policy_id(t, n) == default_policy_id(t, n) for t, n, _ in m016._GATES)


async def test_an_upgraded_install_gets_the_diagnostics_rows_from_the_ensure_pass(sp):
    """The frozen step predates the diagnostics writes and no migration carries them: the ensure pass
    (``ensure_crud_approval_policies``, a step of ``run_ensure_pass`` on every boot) seeds the missing
    default-gate rows, so an upgraded install gets the seven rows here, disabled, with the shipped gate
    and the admin-only approvers, while the rows the migration wrote ride untouched.
    """
    from primer.bootstrap.seed import ensure_crud_approval_policies

    await M016AdminRunGates().apply(sp)
    before = await _rows(sp)

    await ensure_crud_approval_policies(sp)

    rows = await _rows(sp)
    for toolset_id, tool_name in DIAGNOSTICS_WRITES:
        row = rows[default_policy_id(toolset_id, tool_name)]
        assert (row.toolset_id, row.tool_name, row.enabled) == (toolset_id, tool_name, False)
        assert row.approval == ADMIN_GATES[(toolset_id, tool_name)]
        assert row.approvers == ApproverSpec.model_validate(ADMIN_ONLY_SPEC), "an admin-tier gate is decided by an admin only"
    for pid in before:
        assert rows[pid] == before[pid], "a row the migration wrote rides untouched"
