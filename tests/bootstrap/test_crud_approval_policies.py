"""S5 P1: every crud tool, and every other door to the same writes (audit G6-1), ships an approval gate seeded disabled, and stays operator-editable."""
from __future__ import annotations

from primer.agent.approval import ApprovalResolver
from primer.api.app import create_app
from primer.api.config import AppConfig
from primer.bootstrap.seed import crud_policy_id, default_policy_id, ensure_crud_approval_policies
from primer.model.tool_approval import PolicyApprovalConfig, RequiredApprovalConfig, ToolApprovalPolicy
from primer.session.approvers import ADMIN_ONLY_SPEC
from primer.toolset.admin_gates import ADMIN_GATES, HOST_CODE_TOOLSET_POLICY
from primer.toolset.crud import CRUD_GATED_TOOL_NAMES, CRUD_TWINS, DEFAULT_GATED_TOOLS


async def test_seeds_one_policy_per_default_gated_tool(fake_storage_provider):
    """Pin the complete production gate universe, including generated REST mutators."""
    app = create_app(AppConfig())
    generated_mutators = {
        (operation.tool.toolset_id, operation.tool.id)
        for operation in app.state.generated_route_toolsets.operations
        if not operation.tool.read_only
    }
    curated_gates = {
        *(("crud", name) for name in CRUD_GATED_TOOL_NAMES),
        *CRUD_TWINS,
        *ADMIN_GATES,
    }

    created = await ensure_crud_approval_policies(fake_storage_provider)
    assert set(created) == {default_policy_id(t, n) for t, n in DEFAULT_GATED_TOOLS}
    parked_priority = ("sessions", "set_parked_session_priority")
    assert parked_priority in generated_mutators
    # 110: 124 after the console-only skips (the four console-only mutators,
    # files dir/move, session attach/detach, left the generated set when their
    # routes were skipped for the agent catalogue), 118 after the services
    # removal, 115 after the memory removal (the three memory mutators), 108
    # after the harnesses removal (the seven generated harness mutators), 109
    # after the secrets addition (the generated secrets put_access mutator),
    # 111 after the self-repair routes (the put_preference and revert_patch
    # mutators), 109 after the self-repair routes became curated (the two
    # self_repair mutators, put_preference and revert_patch, left the
    # generated set), 110 after the egress allowlist setting (the generated
    # egress put_policy mutator), 111 after the waits routes (the generated
    # waits post_cancel_wait mutator), 110 after PATCH
    # /v1/workspaces/{workspace_id} became curated onto
    # workspaces__update_workspace (the generated rename_workspace mutator
    # left the generated set; workspaces-as-pets design, Task 1).
    assert len(generated_mutators - {parked_priority}) == 110
    assert {("auth", "acknowledge_welcome"), ("auth", "reopen_welcome")} <= generated_mutators
    # 32: 29 after the console-only skips, 28 after the services removal (the
    # workspace-service admin gate went with the feature), 25 after the
    # harnesses removal (the install, sync and uninstall harness gates), 32
    # after the diagnostics write gates (the seven self-repair write tools).
    assert len(curated_gates) == 32
    assert set(DEFAULT_GATED_TOOLS) == generated_mutators | curated_gates
    assert {crud_policy_id(n) for n in CRUD_GATED_TOOL_NAMES} <= set(created), "the crud rows keep their ids"
    store = fake_storage_provider.get_storage(ToolApprovalPolicy)
    parked_gate = await store.get(default_policy_id(*parked_priority))
    assert (parked_gate.toolset_id, parked_gate.tool_name) == parked_priority
    assert parked_gate.enabled is False and parked_gate.approval.type.value == "required"
    assert parked_gate.approvers is None
    for name in ("acknowledge_welcome", "reopen_welcome"):
        welcome_gate = await store.get(default_policy_id("auth", name))
        assert welcome_gate.enabled is False
        assert welcome_gate.approval.type.value == "required"
        assert welcome_gate.approvers is None, "a user's own welcome uses the ordinary user-tier gate"
    twin = await store.get(default_policy_id("system", "update_agent"))
    assert (twin.toolset_id, twin.tool_name, twin.enabled, twin.approval.type.value) == ("system", "update_agent", False, "required")
    assert len(CRUD_GATED_TOOL_NAMES) == 8
    assert len(CRUD_TWINS) == 9
    # 15: 11 before the harnesses removal (the three harness lifecycle gates
    # went with the feature), 15 after the diagnostics write gates.
    assert len(ADMIN_GATES) == 15
    # 140: 151 after the console-only skips (155 before, minus the four skipped
    # mutators above), 144 after the services removal, 141 after the memory
    # removal, 131 after the harnesses removal (the seven generated harness
    # mutators and the three curated harness gates), 132 after the secrets
    # 132 after the secrets addition, 134 after the self-repair routes (the
    # two generated self_repair mutators), 139 after the self-repair routes
    # became curated (the seven diagnostics write gates join the curated set
    # and the two generated self_repair mutators leave it), 140 after the
    # egress allowlist setting (the generated egress put_policy mutator),
    # 141 after the waits routes (the generated waits post_cancel_wait
    # mutator), 140 after PATCH /v1/workspaces/{workspace_id} became curated
    # onto workspaces__update_workspace (the generated rename_workspace
    # mutator left the generated set; workspaces-as-pets design, Task 1).
    assert len(DEFAULT_GATED_TOOLS) == len(set(created)) == 140
    for (toolset_id, tool_name), shipped in ADMIN_GATES.items():
        row = await store.get(default_policy_id(toolset_id, tool_name))
        assert (row.toolset_id, row.tool_name, row.enabled, row.approval) == (toolset_id, tool_name, False, shipped)
        assert row.approvers is not None and row.approvers.model_dump() == ADMIN_ONLY_SPEC, "an admin-tier gate is decided by an admin only"
    for toolset_id, tool_name in (*(("crud", n) for n in CRUD_GATED_TOOL_NAMES), *CRUD_TWINS):
        row = await store.get(default_policy_id(toolset_id, tool_name))
        assert row.enabled is False, "a fresh seed leaves every construction gate disabled"
        assert row.approvers is None, "the construction gates keep anyone"
    toolset_gate = await store.get(default_policy_id("system", "create_toolset"))
    assert toolset_gate.approval == PolicyApprovalConfig(policy=HOST_CODE_TOOLSET_POLICY)
    store = fake_storage_provider.get_storage(ToolApprovalPolicy)
    row = await store.get(crud_policy_id("create_agent"))
    assert row.toolset_id == "crud"
    assert row.tool_name == "create_agent"
    assert row.enabled is False
    assert row.approval.type.value == "required"


async def test_second_pass_creates_nothing(fake_storage_provider):
    await ensure_crud_approval_policies(fake_storage_provider)
    assert await ensure_crud_approval_policies(fake_storage_provider) == []


async def test_an_operator_relaxation_survives_the_next_pass(fake_storage_provider):
    await ensure_crud_approval_policies(fake_storage_provider)
    store = fake_storage_provider.get_storage(ToolApprovalPolicy)
    row = await store.get(crud_policy_id("create_agent"))
    row.enabled = False
    await store.update(row)
    await ensure_crud_approval_policies(fake_storage_provider)
    assert (await store.get(crud_policy_id("create_agent"))).enabled is False


async def test_the_resolver_skips_the_seeded_gate_until_an_operator_enables_it(fake_storage_provider):
    """A shipped row seeds disabled: the resolver finds no gate until an operator turns the row on, and then the tuned gate is what parks."""
    store = fake_storage_provider.get_storage(ToolApprovalPolicy)
    await ensure_crud_approval_policies(fake_storage_provider)
    resolver = ApprovalResolver(
        storage=store,
        cache_ttl_seconds=0.0,
    )
    assert await resolver.find(toolset_id="crud", tool_name="create_agent") is None, "a disabled shipped row parks nothing"
    row = await store.get(crud_policy_id("create_agent"))
    row.enabled = True
    await store.update(row)
    found = await ApprovalResolver(storage=store, cache_ttl_seconds=0.0).find(toolset_id="crud", tool_name="create_agent")
    assert found is not None and found.approval.type.value == "required"


async def test_a_tool_that_already_has_a_policy_under_another_id_gets_no_second_one(fake_storage_provider):
    """An operator's own policy for a default-gated tool, under any id and either spelling of the toolset, is that tool's gate: a seeded row beside it
    would be a duplicate, which the gate settles as unconditional and decided by an admin only."""
    store = fake_storage_provider.get_storage(ToolApprovalPolicy)
    rego = PolicyApprovalConfig(policy="package primer.tool_approval\ndefault required := false\n")
    await store.create(ToolApprovalPolicy(id="mine-1", toolset_id="_system", tool_name="update_agent", approval=rego))
    await store.create(ToolApprovalPolicy(id="mine-2", toolset_id="crud", tool_name="create_agent", enabled=False, approval=RequiredApprovalConfig()))

    created = await ensure_crud_approval_policies(fake_storage_provider)

    assert default_policy_id("system", "update_agent") not in created and crud_policy_id("create_agent") not in created
    assert await store.get(default_policy_id("system", "update_agent")) is None
    assert await store.get(crud_policy_id("create_agent")) is None
    assert default_policy_id("system", "create_agent") in created, "other tools are still seeded"


async def test_a_fresh_install_does_not_gate_the_read_only_list_python_tools(fake_storage_provider):
    """Ticket 01a16f1d ruling 4: ``crud__list_python_tools`` only reads (it derives a Python toolset's tools from the stored source and writes
    nothing), so no shipped gate parks it. The seed gated it ``required`` only because it gated every tool of the crud toolset, whose gates are for
    the builder's platform writes; the two Python toolset writes beside it stay gated."""
    from primer.bootstrap.seed import policy_rows_for
    from primer.toolset.crud import shipped_gate
    from primer.toolset.tool_catalog import default_gate

    created = await ensure_crud_approval_policies(fake_storage_provider)

    assert ("crud", "list_python_tools") not in DEFAULT_GATED_TOOLS
    assert shipped_gate("crud", "list_python_tools") is None and default_gate("crud", "list_python_tools") is None
    assert await policy_rows_for(fake_storage_provider.get_storage(ToolApprovalPolicy), "crud", "list_python_tools") == []
    assert crud_policy_id("list_python_tools") not in created
    assert {crud_policy_id("create_python_toolset"), crud_policy_id("update_python_toolset_source")} <= set(created)
