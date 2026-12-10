"""The ``report_back`` argument of ``create_workspace_session`` (report-back design 3.1).

Target resolution (the explicit ``parent_session_id`` wins, the calling session
is the default), the bad-request that names the field when there is neither, and
the one-shot ``SessionReportSink`` subscription the create writes beside the row.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from primer.mcp.server import current_actor
from primer.model.event import EventSubscription, FieldMatcher
from primer.model.principal import Principal, PrincipalRef
from primer.model.storage import OffsetPage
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
def sp(fake_storage_provider):
    return fake_storage_provider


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


async def _create(
    session_toolset, sp, *, report_back: bool, parent: str | None = None, ctx_session: str | None = CALLER,
):
    _seed_agent(sp)
    await _seed_world(session_toolset, sp)
    arguments: dict[str, Any] = {
        "workspace_id": WORKSPACE,
        "binding": {"kind": "agent", "agent_id": "code-reviewer"},
        "initial_instructions": "go",
        "auto_start": True,
        "report_back": report_back,
    }
    if parent is not None:
        arguments["parent_session_id"] = parent
    return await session_toolset.call(
        tool_name="create_workspace_session", arguments=arguments, ctx=_ctx(ctx_session),
    )


async def _report_subscriptions(sp) -> list[EventSubscription]:
    return list((await sp.get_storage(EventSubscription).find(None, OffsetPage(offset=0, length=100))).items)


class TestCreateSessionReportBack:
    @pytest.mark.asyncio
    async def test_report_back_defaults_target_to_the_calling_session(
        self, session_toolset, sp
    ) -> None:
        """Without a ``parent_session_id`` the report target is the calling session, and the row records it as the
        parent (the Audit list nests on it)."""
        result = await _create(session_toolset, sp, report_back=True)
        assert not result.is_error, result.output
        body = json.loads(result.output)
        row = await sp.get_storage(WorkspaceSession).get(body["id"])
        assert row.parent_session_id == CALLER

    @pytest.mark.asyncio
    async def test_report_back_without_a_session_or_parent_is_bad_request(
        self, session_toolset, sp
    ) -> None:
        """``report_back`` with no calling session and no ``parent_session_id`` is a bad-request that names the field, and
        writes nothing (not even the child row)."""
        result = await _create(session_toolset, sp, report_back=True, ctx_session=None)
        assert result.is_error is True
        body = json.loads(result.output)
        assert body["type"] == "bad-request"
        assert "report_back" in body["message"]
        assert "parent_session_id" in body["message"]
        rows = (await sp.get_storage(WorkspaceSession).find(None, OffsetPage(offset=0, length=100))).items
        assert [r.id for r in rows] == [CALLER], "a refusal writes no child row"
        assert await _report_subscriptions(sp) == []

    @pytest.mark.asyncio
    async def test_create_writes_one_report_subscription(self, session_toolset, sp) -> None:
        """One one-shot ``SessionReportSink`` subscription, filtered on the child's ``session.ended``, with a pinned cursor;
        the explicit ``parent_session_id`` beats the calling session for the target."""
        result = await _create(
            session_toolset, sp, report_back=True, parent="ses-grandparent",
        )
        assert not result.is_error, result.output
        child_id = json.loads(result.output)["id"]

        subs = await _report_subscriptions(sp)
        assert len(subs) == 1
        sub = subs[0]
        sink = sub.sink
        assert sink.kind == "session_report"
        assert sink.source_session_id == child_id
        assert sink.target_session_id == "ses-grandparent"
        assert sink.one_shot is True
        assert sub.filter.event_types == ["session.ended"]
        assert sub.filter.fields == [FieldMatcher(path="session_id", op="eq", value=child_id)]
        # A fresh subscription with no stored cursor would start at the dispatcher's current max id and skip an end event
        # that landed before the first drain: the create pins it at the stable head instead.
        cursors = await sp.get_event_store().get_cursors([sub.id])
        assert cursors.get(sub.id) is not None

    @pytest.mark.asyncio
    async def test_without_report_back_the_create_writes_no_subscription(
        self, session_toolset, sp
    ) -> None:
        """The default create is unchanged: no report subscription, and no parent recorded from the calling session."""
        result = await _create(session_toolset, sp, report_back=False)
        assert not result.is_error, result.output
        body = json.loads(result.output)
        row = await sp.get_storage(WorkspaceSession).get(body["id"])
        assert row.parent_session_id is None
        assert await _report_subscriptions(sp) == []
