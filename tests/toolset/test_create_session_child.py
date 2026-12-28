"""The ``child`` argument of ``create_workspace_session``: a session started from inside a session records its parent."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from primer.mcp.server import current_actor
from primer.model.principal import Principal, PrincipalRef
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.toolset.workspaces import build_workspaces_toolset

from tests.toolset.test_workspaces import (
    _FakeClaimEngine,
    _FakeScheduler,
    _StubBackend,
    _provider,
    _seed_agent,
    _sessionless_admin,
    _template_body,
)

WORKSPACE = "ws-stub"
CALLER = "ses-parent"


@pytest.fixture(autouse=True)
def _actor():
    """No calling session by default: the calls of this file act as the MCP endpoint's admin actor (this file tests the
    tool's mechanics, not access; the access rules are pinned by ``test_workspace_tools_access.py``)."""
    token = current_actor.set(
        Principal(type="user", id="u-root", display="root", role="admin", source="local", user_id="u-root"),
    )
    try:
        yield
    finally:
        current_actor.reset(token)


@pytest.fixture
def workspace_registry(sp):
    from primer.api.registries import WorkspaceRegistry

    return WorkspaceRegistry(sp, factory=_StubBackend)


@pytest.fixture
def session_toolset(sp, workspace_registry):
    return build_workspaces_toolset(
        storage_provider=sp,
        workspace_registry=workspace_registry,
        scheduler=_FakeScheduler(),
        claim_engine=_FakeClaimEngine(),
        event_bus=None,
    )


async def _seed_world(session_toolset, sp) -> None:
    """Provider + template + workspace (through the tools, as the module's own ``seeded`` fixture does, so the live backend handle
    exists) + a live parent session the caller stands for."""
    for tool_name, arguments in (
        ("create_workspace_provider", {"entity": _provider().model_dump(mode="json")}),
        ("create_workspace_template", {"entity": _template_body()}),
    ):
        result = await session_toolset.call(tool_name=tool_name, arguments=arguments, ctx=_sessionless_admin())
        assert not result.is_error, result.output
    create = await session_toolset.call(
        tool_name="create_workspace",
        arguments={"id": WORKSPACE, "template_id": "tpl-1"},
        ctx=_sessionless_admin(),
    )
    assert not create.is_error, create.output
    await sp.get_storage(WorkspaceSession).create(
        WorkspaceSession(
            id=CALLER,
            workspace_id=WORKSPACE,
            binding=AgentSessionBinding(agent_id="code-reviewer"),
            status=SessionStatus.RUNNING,
            turn_status="running",
            turn_no=1,
            created_at=datetime.now(UTC),
            initiated_by=PrincipalRef.system(),
        ),
    )


def _ctx(session_id: str | None):
    from primer.model.yield_ import ToolContext

    return ToolContext(
        tool_call_id="tc1",
        session_id=session_id,
        workspace_id=WORKSPACE,
        initiated_by=PrincipalRef.system(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "ctx_session", "parent"),
    [({}, CALLER, CALLER), ({"child": False}, CALLER, None), ({}, None, None)],
    ids=["from-a-session", "child-false", "from-outside-a-session"],
)
async def test_the_new_session_is_the_callers_child_unless_told_not(
    session_toolset, sp, arguments: dict[str, Any], ctx_session: str | None, parent: str | None,
) -> None:
    _seed_agent(sp)
    await _seed_world(session_toolset, sp)

    result = await session_toolset.call(
        tool_name="create_workspace_session",
        arguments={
            "workspace_id": WORKSPACE, "binding": {"kind": "agent", "agent_id": "code-reviewer"},
            "initial_instructions": "go", "auto_start": True, **arguments,
        },
        ctx=_ctx(ctx_session),
    )

    assert not result.is_error, result.output
    row = await sp.get_storage(WorkspaceSession).get(json.loads(result.output)["id"])
    assert row.parent_session_id == parent


@pytest.mark.asyncio
async def test_report_back_is_refused_and_not_ignored(session_toolset) -> None:
    """An agent with old instructions would otherwise wait for ever for a report nothing sends."""
    result = await session_toolset.call(
        tool_name="create_workspace_session",
        arguments={"workspace_id": WORKSPACE, "binding": {"kind": "agent", "agent_id": "code-reviewer"}, "report_back": True},
        ctx=_ctx(CALLER),
    )

    assert result.is_error and "report_back no longer exists" in result.output
