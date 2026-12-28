"""The ``child`` flag on the session tools: the target must sit below the caller, and its workspace comes from its row.

The caller ``ses-a`` has a child ``ses-b`` (ws-2), a grandchild ``ses-c`` (ws-3) and a child in a workspace its person
holds nothing on. ``ses-x`` is a stranger.
"""

from __future__ import annotations

import json

import pytest

from primer.model.principal import PrincipalRef
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.model.yield_ import ToolContext
from primer.toolset.workspaces import build_workspaces_toolset
from tests.session._peer_fakes import make_world, seed_session, seed_workspace

USER = PrincipalRef(type="user", id="u1", display="u1", role="user", source="local")
CTX = ToolContext(tool_call_id="call_1", session_id="ses-a", workspace_id="ws-1", initiated_by=USER)

#: Every tool that takes ``child`` and names one session, with the other arguments it needs.
ONE_SESSION = {
    "get_workspace_session": {},
    "read_workspace_session_messages": {},
    "message_session": {"text": "stop"},
    "steer_workspace_session": {"instruction": "stop"},
    "interrupt_workspace_session": {},
    "pause_workspace_session": {},
    "resume_workspace_session": {},
    "cancel_workspace_session": {},
    "restart_workspace_session": {"input": "again"},
}


async def _world():
    world = make_world(with_bus=True)
    for workspace_id, owners in (("ws-1", ["u1"]), ("ws-2", ["u1"]), ("ws-3", ["u1"]), ("ws-9", [])):
        await seed_workspace(world, workspace_id, owners=owners)
    for sid, workspace_id, parent in (
        ("ses-a", "ws-1", None), ("ses-b", "ws-2", "ses-a"), ("ses-c", "ws-3", "ses-b"), ("ses-h", "ws-9", "ses-a"),
        ("ses-x", "ws-1", None),
    ):
        await seed_session(world, sid=sid, workspace_id=workspace_id, parent_session_id=parent, initiated_by=USER)
    return world


async def _call(world, tool: str, arguments: dict, ctx: ToolContext | None = CTX):
    toolset = build_workspaces_toolset(
        storage_provider=world.sp, workspace_registry=world.registry, scheduler=world.scheduler,
        claim_engine=world.engine, event_bus=world.bus,
    )
    result = await toolset.call(tool_name=tool, arguments=arguments, ctx=ctx)
    return result, json.loads(result.output)


@pytest.mark.parametrize("tool", sorted(ONE_SESSION))
async def test_child_true_refuses_a_session_that_is_not_below_the_caller(tool: str) -> None:
    world = await _world()

    result, body = await _call(world, tool, {"session_id": "ses-x", "child": True, **ONE_SESSION[tool]})

    assert result.is_error and body["type"] == "not-a-child", body
    assert world.scheduler.enqueued == []


@pytest.mark.parametrize("tool", sorted(ONE_SESSION))
async def test_child_true_does_not_name_a_workspace_the_person_cannot_read(tool: str) -> None:
    world = await _world()

    result, body = await _call(world, tool, {"session_id": "ses-h", "child": True, **ONE_SESSION[tool]})

    assert result.is_error and body == {"type": "not-found", "message": "Session 'ses-h' does not exist"}


async def test_child_true_reaches_a_grandchild_without_its_workspace_id() -> None:
    world = await _world()

    result, body = await _call(world, "pause_workspace_session", {"session_id": "ses-c", "child": True})

    assert not result.is_error, body
    assert (await world.sp.get_storage(WorkspaceSession).get("ses-c")).status == SessionStatus.PAUSED


@pytest.mark.parametrize(
    ("tool", "arguments"), [("get_workspace_session", {"session_id": "ses-b"}), ("find_sessions", {})],
)
async def test_child_true_needs_a_calling_session(tool: str, arguments: dict) -> None:
    world = await _world()

    result, body = await _call(world, tool, {**arguments, "child": True}, ctx=None)

    assert result.is_error and body["type"] == "bad-request", body


async def test_without_child_the_workspace_id_is_still_required() -> None:
    world = await _world()

    result, body = await _call(world, "get_workspace_session", {"session_id": "ses-b"})

    assert result.is_error and body["type"] == "validation-error", body
    assert '"loc": ["workspace_id"]' in body["message"] and "Field required" in body["message"]


@pytest.mark.parametrize("tool", ["list_my_sessions", "find_sessions"])
async def test_child_true_lists_the_callers_own_readable_children_and_counts_theirs(tool: str) -> None:
    """``ses-h`` is a child the person cannot read; ``ses-c`` is a grandchild, so it is only counted on ``ses-b``."""
    world = await _world()

    result, body = await _call(world, tool, {"child": True})

    assert not result.is_error, body
    assert [(item["id"], item["workspace_id"], item["child_count"]) for item in body["items"]] == [("ses-b", "ws-2", 1)]
    assert body["total"] == 1
