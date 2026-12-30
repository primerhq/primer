"""A run that a page started keeps the page's id wherever it goes, and is held to what no page ever does."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.datastructures import State

from primer.agent.inner_dispatch import inner_role_refusal
from primer.agent.tool_manager import ToolExecutionManager
from primer.api.routers._api_tokens_shared import is_bearer_origin
from primer.artifacts.never import refused_for_artifact
from primer.int.toolset import ToolsetProvider
from primer.model.chat import Tool, ToolCallPart, ToolCallResult
from primer.model.principal import Principal, PrincipalRef
from primer.model.trigger import SessionAppendSubConfig, Subscription, Trigger
from primer.model.yield_ import ToolContext
from primer.trigger.owner import principal_for_fire
from primer.worker.executor_builders import session_run_principal
from tests.conftest import _FakeStorageProvider

NOW = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)

_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": True}

#: An admin with a page behind the run, and the same admin with no page.
PAGE_ADMIN = PrincipalRef(
    type="user", id="u-ann", display="ann", role="admin", source="internal", user_id="u-ann", artifact_id="page-1",
)
PLAIN_ADMIN = PAGE_ADMIN.model_copy(update={"artifact_id": None})


def _user_ref(uid: str, role: str, *, artifact_id: str | None = None) -> PrincipalRef:
    return PrincipalRef(type="user", id=uid, display=uid, role=role, source="local", artifact_id=artifact_id)


def test_the_page_id_survives_the_projection_and_the_round_trip() -> None:
    """The page rides ``PrincipalRef`` into storage, and a row from before the key reads as None."""
    principal = Principal(
        type="user", id="ann", display="ann", role="user", source="internal", user_id="ann", artifact_id="page-1",
    )
    ref = PrincipalRef.from_principal(principal)
    assert ref.artifact_id == "page-1"
    assert PrincipalRef.model_validate(ref.model_dump(mode="json")).artifact_id == "page-1"
    old_row = ref.model_dump(mode="json")
    old_row.pop("artifact_id")
    assert PrincipalRef.model_validate(old_row).artifact_id is None


async def _fire_ref(sp: _FakeStorageProvider, *, sub_owner, trigger_owner) -> PrincipalRef:
    """A fire of a subscription over one trigger, the two owners as given (None: the row holds no owner)."""
    await sp.get_storage(Trigger).create(Trigger.model_validate({
        "id": "tr-1", "slug": "page-trigger", "name": "t", "created_at": NOW.isoformat(),
        "config": {"kind": "delayed", "fire_at": NOW.isoformat()},
        "owner": trigger_owner.model_dump(mode="json") if trigger_owner is not None else None,
    }))
    sub = Subscription.model_validate({
        "id": "sb-1", "trigger_id": "tr-1", "config": SessionAppendSubConfig(session_id="s-1").model_dump(mode="json"),
        "parallelism": "queue", "created_at": NOW.isoformat(),
        "owner": sub_owner.model_dump(mode="json") if sub_owner is not None else None,
    })
    await sp.get_storage(Subscription).create(sub)
    return await principal_for_fire(sub, sp)


_ANN, _ANNS_PAGE = _user_ref("u-ann", "admin"), _user_ref("u-ann", "admin", artifact_id="page-1")
_SYSTEM = PrincipalRef.system()


@pytest.mark.parametrize(("sub_owner", "trigger_owner", "page"), [
    (_ANNS_PAGE, _ANN, "page-1"),
    (_ANN, _ANNS_PAGE, "page-1"),
    (None, _ANNS_PAGE, "page-1"),
    (_SYSTEM, _SYSTEM.model_copy(update={"artifact_id": "page-1"}), "page-1"),
    (_ANN, _ANN, None),
])
async def test_a_fire_keeps_the_page_that_made_the_trigger_or_the_subscription(
    fake_storage_provider: _FakeStorageProvider, sub_owner: PrincipalRef | None, trigger_owner: PrincipalRef, page: str | None,
) -> None:
    fired = await _fire_ref(fake_storage_provider, sub_owner=sub_owner, trigger_owner=trigger_owner)
    assert fired.artifact_id == page


def test_a_page_run_is_refused_the_never_tools_and_the_other_tools_are_not() -> None:
    assert refused_for_artifact(PAGE_ADMIN, "system", "set_active_object_store") is not None
    assert refused_for_artifact(PAGE_ADMIN, "_system", "set_active_object_store") is not None
    assert refused_for_artifact(PAGE_ADMIN, "system", "create_tool_approval_policy") is not None
    assert refused_for_artifact(PAGE_ADMIN, "diagnostics", "anything") is not None
    assert refused_for_artifact(PAGE_ADMIN, "web", "web_search") is None
    assert refused_for_artifact(PAGE_ADMIN, "system", "invoke_agent") is None


def test_a_run_with_no_page_is_never_refused_the_never_list() -> None:
    assert refused_for_artifact(PLAIN_ADMIN, "system", "set_active_object_store") is None
    assert refused_for_artifact(None, "system", "set_active_object_store") is None


class _Recorder(ToolsetProvider):
    """A toolset with one tool for admins that records every call."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def list_tools(self, *, principal: str | None = None) -> AsyncIterator[Tool]:
        yield Tool(id="set_active_object_store", description="sets the active object store", toolset_id="rec", args_schema=_SCHEMA)

    async def call(
        self, *, tool_name: str, arguments: dict[str, Any], principal: str | None = None, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        self.calls.append(tool_name)
        return ToolCallResult(output=json.dumps({"ran": tool_name}))


def test_the_inner_dispatch_refuses_the_never_tool_for_a_page_run() -> None:
    provider = _Recorder()
    ctx = ToolContext(tool_call_id="c1", session_id="s1", workspace_id="w1", initiated_by=PAGE_ADMIN)
    refusal = inner_role_refusal(provider, toolset_id="system", tool_name="set_active_object_store", ctx=ctx)
    assert refusal is not None and refusal.is_error
    assert json.loads(refusal.output)["type"] == "forbidden"


def test_the_same_admin_with_no_page_runs_the_inner_tool() -> None:
    provider = _Recorder()
    ctx = ToolContext(tool_call_id="c1", session_id="s1", workspace_id="w1", initiated_by=PLAIN_ADMIN)
    assert inner_role_refusal(provider, toolset_id="system", tool_name="set_active_object_store", ctx=ctx) is None


@dataclass
class _Session:
    """What the tool layer reads of a session."""

    session_id: str
    workspace_id: str
    agent_id: str = "agent-1"
    workspace_tools: list = field(default_factory=list)


async def _execute(manager: ToolExecutionManager) -> Any:
    return await manager.execute(ToolCallPart(id="c1", name="system__set_active_object_store", arguments={}))


async def test_the_tool_layer_refuses_the_never_tool_of_a_page_run() -> None:
    provider = _Recorder()
    manager = ToolExecutionManager(
        toolset_providers={"system": provider},
        workspace_session=_Session("s-1", "ws-1"),
        initiated_by=PAGE_ADMIN,
    )
    result = await _execute(manager)
    assert result.error and "page" in result.output
    assert provider.calls == []


async def test_the_same_admin_with_no_page_runs_the_tool() -> None:
    provider = _Recorder()
    manager = ToolExecutionManager(
        toolset_providers={"system": provider},
        workspace_session=_Session("s-1", "ws-1"),
        initiated_by=PLAIN_ADMIN,
    )
    result = await _execute(manager)
    assert not result.error
    assert provider.calls == ["set_active_object_store"]


@pytest.mark.parametrize(("starter", "writer", "page"), [
    (PAGE_ADMIN, None, "page-1"),
    (PAGE_ADMIN, PLAIN_ADMIN, "page-1"),
    (PAGE_ADMIN, _user_ref("bob", "user"), "page-1"),
    (PLAIN_ADMIN, PAGE_ADMIN, "page-1"),
    (PLAIN_ADMIN, None, None),
    (None, PLAIN_ADMIN, None),
])
def test_a_session_a_page_started_stays_the_pages(starter: PrincipalRef | None, writer: PrincipalRef | None, page: str | None) -> None:
    ref = session_run_principal(SimpleNamespace(initiated_by=starter, turn_person=writer))
    assert (ref.id, ref.artifact_id) == ((writer or starter).id, page)


def _request(actor: Principal | None) -> SimpleNamespace:
    state = State()
    state.actor = actor
    state.api_token = None
    state.originating_credential = None
    return SimpleNamespace(state=state)


def test_a_page_request_is_a_bearer_origin() -> None:
    page_actor = Principal(
        type="user", id="ann", display="ann", role="admin", source="internal", user_id="ann", artifact_id="page-1",
    )
    assert is_bearer_origin(_request(page_actor)) is True


def test_the_same_actor_with_no_page_is_not_a_bearer_origin() -> None:
    plain_actor = Principal(
        type="user", id="ann", display="ann", role="admin", source="internal", user_id="ann",
    )
    assert is_bearer_origin(_request(plain_actor)) is False
