"""``system__get_egress_policy`` / ``system__set_egress_policy``: the tool twins of GET / PUT /v1/egress_policy.

Admin-only, as the route (``primer/api/_app_routes.py`` mounts it behind the admin dependency).
A set runs the PUT route's own check and write (``primer/common/egress_policy.py``), so a set
refuses what the route refuses, in the route's words, and stores nothing then. A user-role run
is refused by the existing role floor and nothing is written.

The set does not refresh the guard at once (the guard's state is process-wide and a tool may
run in another process), so its description promises the change within the refresh task's 5
seconds, as the web active-config tools do.
"""

from __future__ import annotations

import json

from primer.agent.inner_dispatch import dispatch_inner_tool
from primer.mcp.safety import is_exposable
from primer.model.egress import EGRESS_POLICY_ID, EgressPolicy
from tests._support.caller import caller
from tests.toolset.test_system_crud_guards import _call, world  # noqa: F401  (world is a fixture)

TOOLS = ("get_egress_policy", "set_egress_policy")


async def test_the_tools_are_admin_tools_that_conform(world) -> None:
    _, toolset, _ = world
    tools = {tool.id: tool async for tool in toolset.list_tools()}

    for tid in TOOLS:
        assert tid in tools, f"{tid} is not in the system toolset"
        assert toolset.required_role(tid) == "admin"
        assert is_exposable(tools[tid], provider=toolset) == (True, None), f"{tid} is not reachable over POST /v1/mcp"
    assert tools["set_egress_policy"].preview_args == ("allow",)
    assert "5 seconds" in tools["set_egress_policy"].description


async def test_an_admin_get_reads_and_sets(world) -> None:
    sp, toolset, _ = world

    is_error, body = await _call(toolset, "get_egress_policy")
    assert not is_error and body == {"allow": []}
    assert await sp.get_storage(EgressPolicy).get(EGRESS_POLICY_ID) is None, "a get stores nothing"

    is_error, body = await _call(toolset, "set_egress_policy", allow=["100.64.0.0/10", "127.0.0.1"])
    assert not is_error, body
    assert body == {"allow": ["100.64.0.0/10", "127.0.0.1"]}
    row = await sp.get_storage(EgressPolicy).get(EGRESS_POLICY_ID)
    assert row.allow == ["100.64.0.0/10", "127.0.0.1"]

    is_error, body = await _call(toolset, "get_egress_policy")
    assert not is_error and body == {"allow": ["100.64.0.0/10", "127.0.0.1"]}

    # A set replaces the whole stored list.
    is_error, body = await _call(toolset, "set_egress_policy", allow=[])
    assert not is_error and body == {"allow": []}


async def test_a_floor_entry_is_refused_in_the_routes_words_and_stores_nothing(world) -> None:
    sp, toolset, _ = world
    await _call(toolset, "set_egress_policy", allow=["10.0.0.0/8"])

    for bad in ("169.0.0.0/8", "0.0.0.0/0", "::/0", "metadata.google.internal"):
        is_error, body = await _call(toolset, "set_egress_policy", allow=["10.0.0.0/8", bad])
        assert is_error and body["type"] == "validation-error", (bad, body)
        assert bad in body["message"], (bad, body)

    row = await sp.get_storage(EgressPolicy).get(EGRESS_POLICY_ID)
    assert row.allow == ["10.0.0.0/8"], "the refused writes stored nothing"


async def test_a_user_role_is_refused_by_the_role_floor_and_nothing_is_written(world) -> None:
    # Through the dispatch every tool call takes (``system__call_tool`` and the agent loop),
    # which enforces the declared role.
    sp, toolset, _ = world
    user = caller("user")
    for name, args in (
        ("get_egress_policy", {}),
        ("set_egress_policy", {"allow": ["10.0.0.0/8"]}),
    ):
        result = await dispatch_inner_tool(
            provider=toolset, toolset_id="system", tool_name=name, arguments=args, ctx=user,
        )
        assert result.is_error and json.loads(result.output)["type"] == "forbidden", (name, result.output)
    assert await sp.get_storage(EgressPolicy).get(EGRESS_POLICY_ID) is None
