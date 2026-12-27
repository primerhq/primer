"""The ``system__list_waits`` and ``system__cancel_wait`` tools.

The tool twins of the waits routes: the same rule (full on the session's
workspace, the yields cancel gate) and the same answers (a session the caller
may not read is not-found, a level below full is forbidden, a wait that is not
the session's is not-found, a wait that is not waiting is a conflict).
``list_waits`` reads the calling session's waits by default and names another
session's with ``session_id``; ``cancel_wait`` acts on the calling session's
waits only - it takes no session argument, as the route's URL scopes it.

Runs the real toolset over the fakes of tests/toolset/test_system.py (the
``_SP`` storage provider and its ``_Storage`` twin), the way that file drives
the other system tools.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from primer.api.registries import ProviderRegistry
from primer.model.access import Access
from primer.model.session_wait import SessionWait
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from pydantic import SecretStr
from primer.toolset.system import build_system_toolset
from tests._support.caller import ADMIN_CALLER
from tests.toolset.test_system import _SP

NOW = datetime(2026, 12, 11, 9, 0, 0, tzinfo=UTC)
WS = "ws-1"


async def _seed(sp: _SP, *, session_id: str = "sess-1", owner_id: str | None = None,
                grants: dict[str, str] | None = None,
                waits: list[SessionWait] | None = None) -> None:
    """The workspace row the gate reads, the session row, and the waits."""
    await sp.get_storage(Workspace).create(Workspace(
        id=WS, template_id="tpl-1", provider_id="local-1", created_at=NOW,
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token=SecretStr("stub-token")),
        access=Access(owners=[owner_id] if owner_id else [], grants=grants or {}),
    ))
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id=session_id, workspace_id=WS, binding=AgentSessionBinding(agent_id="operator"),
        status=SessionStatus.RUNNING, turn_no=1, created_at=NOW,
    ))
    for wait in waits or []:
        await sp.get_storage(SessionWait).create(wait)


def _wait(wait_id: str, *, session_id: str = "sess-1", state: str = "waiting",
          created_at: datetime = NOW, end_note: str | None = None) -> SessionWait:
    return SessionWait(
        id=wait_id, session_id=session_id, workspace_id=WS,
        tool_name="sleep", tool_call_id="tc-" + wait_id,
        event_keys=["timer:" + session_id + ":" + wait_id],
        resume_metadata={"duration_s": 600},
        on="waiting for a timer (sleep)",
        deadline=NOW + timedelta(seconds=3600),
        created_at=created_at, state=state, end_note=end_note,
    )


def _as(caller, session_id: str = "sess-1"):
    from primer.model.principal import PrincipalRef
    from primer.model.yield_ import ToolContext

    return ToolContext(
        tool_call_id="tc-1", session_id=session_id, workspace_id=WS,
        initiated_by=caller if isinstance(caller, PrincipalRef) else caller.initiated_by,
    )


def _ctx_user(user_id: str, session_id: str = "sess-1"):
    from primer.model.principal import PrincipalRef
    from primer.model.yield_ import ToolContext

    return ToolContext(
        tool_call_id="tc-1", session_id=session_id, workspace_id=WS,
        initiated_by=PrincipalRef(type="user", id=user_id, display=user_id, role="user", source="local"),
    )


@pytest.fixture
def sp() -> _SP:
    return _SP()


@pytest.fixture
def toolset(sp: _SP):
    provider = build_system_toolset(
        storage_provider=sp,  # type: ignore[arg-type]
        provider_registry=ProviderRegistry(sp),  # type: ignore[arg-type]
    )
    return provider


def _payload(result) -> dict[str, Any]:
    import json

    return json.loads(result.output)


# ===========================================================================
# list_waits
# ===========================================================================


@pytest.mark.asyncio
async def test_list_waits_reads_the_calling_sessions_waiting_waits(sp, toolset) -> None:
    """The default read is the calling session's waiting waits, oldest first."""
    await _seed(sp, owner_id="admin-1", waits=[
        _wait("wait-b", created_at=NOW + timedelta(seconds=1)),
        _wait("wait-a", created_at=NOW),
        _wait("wait-f", created_at=NOW, state="fired"),
    ])
    result = await toolset.call(tool_name="list_waits", arguments={}, ctx=_as(ADMIN_CALLER))
    assert result.is_error is False, result.output
    items = _payload(result)["items"]
    assert [w["id"] for w in items] == ["wait-a", "wait-b"]
    assert all(w["state"] == "waiting" for w in items)
    assert items[0]["on"] == "waiting for a timer (sleep)"


@pytest.mark.asyncio
async def test_list_waits_names_another_session(sp, toolset) -> None:
    """``session_id`` names another session the caller may read (full)."""
    await _seed(sp, owner_id="admin-1", session_id="sess-2", waits=[_wait("wait-2", session_id="sess-2")])
    result = await toolset.call(
        tool_name="list_waits", arguments={"session_id": "sess-2"}, ctx=_as(ADMIN_CALLER),
    )
    assert result.is_error is False, result.output
    assert [w["id"] for w in _payload(result)["items"]] == ["wait-2"]


@pytest.mark.asyncio
async def test_list_waits_an_unknown_session_is_not_found(sp, toolset) -> None:
    await _seed(sp, owner_id="admin-1")
    result = await toolset.call(
        tool_name="list_waits", arguments={"session_id": "sess-none"}, ctx=_as(ADMIN_CALLER),
    )
    assert result.is_error is True
    assert _payload(result)["type"] == "not-found"


@pytest.mark.asyncio
async def test_list_waits_a_reader_sees_the_list_and_may_cancel_nothing(sp, toolset) -> None:
    """bob holds read on the workspace: the list of another session is served, with nothing to cancel."""
    await _seed(sp, session_id="sess-2", owner_id="admin-1", grants={"bob": "read"},
                waits=[_wait("wait-2", session_id="sess-2")])
    result = await toolset.call(
        tool_name="list_waits", arguments={"session_id": "sess-2"}, ctx=_ctx_user("bob", "sess-1"),
    )
    assert result.is_error is False, result.output
    assert [(w["id"], w["can_cancel"]) for w in _payload(result)["items"]] == [("wait-2", False)]


@pytest.mark.asyncio
async def test_list_waits_without_a_session_and_not_from_one_is_bad_request(sp, toolset) -> None:
    """No session named and no calling session: the call says so, before any read."""
    result = await toolset.call(tool_name="list_waits", arguments={})
    assert result.is_error is True
    assert _payload(result)["type"] == "bad-request"


# ===========================================================================
# cancel_wait
# ===========================================================================


@pytest.mark.asyncio
async def test_cancel_wait_ends_a_waiting_wait_of_the_calling_session(sp, toolset) -> None:
    """The answer is the wait's record: state cancelled, the reason as its end note."""
    await _seed(sp, owner_id="admin-1", waits=[_wait("wait-1")])
    result = await toolset.call(
        tool_name="cancel_wait",
        arguments={"wait_id": "wait-1", "reason": "the event is no longer of interest"},
        ctx=_as(ADMIN_CALLER),
    )
    assert result.is_error is False, result.output
    body = _payload(result)
    assert body["id"] == "wait-1" and body["state"] == "cancelled"
    assert body["end_note"] == "the event is no longer of interest"
    # The row the next read sees.
    fresh = await sp.get_storage(SessionWait).get("wait-1")
    assert fresh.state == "cancelled"


@pytest.mark.asyncio
async def test_cancel_wait_a_wait_of_another_session_is_not_found(sp, toolset) -> None:
    """The tool acts on the calling session's waits only: the other session's wait is not the session's."""
    await _seed(sp, owner_id="admin-1", waits=[_wait("wait-x", session_id="sess-other")])
    result = await toolset.call(tool_name="cancel_wait", arguments={"wait_id": "wait-x"}, ctx=_as(ADMIN_CALLER))
    assert result.is_error is True
    assert _payload(result)["type"] == "not-found"


@pytest.mark.asyncio
async def test_cancel_wait_an_unknown_wait_is_not_found(sp, toolset) -> None:
    await _seed(sp, owner_id="admin-1")
    result = await toolset.call(tool_name="cancel_wait", arguments={"wait_id": "wait-none"}, ctx=_as(ADMIN_CALLER))
    assert result.is_error is True
    assert _payload(result)["type"] == "not-found"


@pytest.mark.asyncio
async def test_cancel_wait_a_wait_that_is_not_waiting_is_a_conflict(sp, toolset) -> None:
    """A fired (or timed out, or already cancelled) wait answers conflict."""
    await _seed(sp, owner_id="admin-1", waits=[_wait("wait-f", state="fired")])
    result = await toolset.call(tool_name="cancel_wait", arguments={"wait_id": "wait-f"}, ctx=_as(ADMIN_CALLER))
    assert result.is_error is True
    assert _payload(result)["type"] == "conflict"


@pytest.mark.asyncio
async def test_cancel_wait_a_level_below_full_is_forbidden(sp, toolset) -> None:
    """bob holds read: his own session's waits are still his to stop only with full."""
    await _seed(sp, owner_id="admin-1", grants={"bob": "read"}, waits=[_wait("wait-1")])
    result = await toolset.call(tool_name="cancel_wait", arguments={"wait_id": "wait-1"}, ctx=_ctx_user("bob"))
    assert result.is_error is True
    assert _payload(result)["type"] == "forbidden"


@pytest.mark.asyncio
async def test_cancel_wait_not_from_a_session_is_bad_request(sp, toolset) -> None:
    """The tool scopes itself to the calling session: a call with no session refuses."""
    result = await toolset.call(tool_name="cancel_wait", arguments={"wait_id": "wait-1"})
    assert result.is_error is True
    assert _payload(result)["type"] == "bad-request"
