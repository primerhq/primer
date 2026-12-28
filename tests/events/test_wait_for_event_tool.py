"""wait_for_event: park bookkeeping, resume formatting, full wake loop."""
from __future__ import annotations

import dataclasses
import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path

import pytest
import pytest_asyncio

from tests.events._users import seed_account_of
from primer.events.dispatcher import EventDispatcher
from primer.model.event import EventSubscription
from primer.model.provider import SqliteConfig
from primer.model.storage import OffsetPage
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.model.yield_ import ToolContext, Yielded, YieldTimeout
from primer.session.waits import WaitDeps, create_wait
from primer.storage.sqlite import SqliteStorageProvider
from primer.toolset.events_wait import (
    make_wait_for_event_handler,
    wait_for_event_resume,
)
from tests._support.caller import ADMIN_CALLER

# asyncio_mode = "auto" in pyproject.toml: async tests need no marker.


class _Bus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    async def publish(self, event_key, payload=None):
        self.published.append((event_key, payload or {}))


@pytest_asyncio.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=str(tmp_path / "t.sqlite")))
    await provider.initialize()
    await provider.get_event_store().ensure_schema()
    try:
        yield provider
    finally:
        await provider.aclose()


def _ctx(session_id="sess-1", tool_call_id="call-1") -> ToolContext:
    # An admin's run: these tests wait on kinds the event feed hides from a
    # non-admin (collection.*, "*"), which a non-admin run is refused (pivot
    # P1; tests/events/test_wait_for_event_kinds.py pins that rule).
    return ToolContext(
        tool_call_id=tool_call_id,
        session_id=session_id,
        workspace_id="w",
        initiated_by=ADMIN_CALLER.initiated_by,
    )


async def test_handler_creates_pinned_one_shot_and_yields(sp):
    store = sp.get_event_store()
    await store.append(event_type="session.steered")  # pre-existing history
    handler = make_wait_for_event_handler(sp)

    result = await handler(
        {"event_types": ["collection.document_pushed"],
         "timeout_seconds": 60.0},
        ctx=_ctx(),
    )
    assert isinstance(result, Yielded)
    assert result.event_key == "evwait:sess-1:call-1"
    assert result.timeout == 60.0

    sub_id = result.resume_metadata["subscription_id"]
    sub = await sp.get_storage(EventSubscription).get(sub_id)
    assert sub is not None
    assert sub.sink.kind == "session_wake"
    assert sub.sink.one_shot is True
    assert sub.filter.event_types == ["collection.document_pushed"]
    # Cursor pinned at head: pre-existing history is out of scope.
    assert await store.get_cursor(sub_id) == await store.max_id()


async def test_a_repeating_wait_keeps_its_subscription_and_has_a_key_of_its_own(sp):
    handler = make_wait_for_event_handler(sp)
    first = await handler({"event_types": ["x.y"], "repeat": True, "description": "watching"}, ctx=_ctx())
    again = await handler({"event_types": ["x.y"], "repeat": True}, ctx=_ctx())
    assert isinstance(first, Yielded) and isinstance(again, Yielded)
    # A provider reuses call ids, and two standing waits on one key would fire on each other's events.
    assert first.event_key != again.event_key and first.event_key.startswith("evwait:sess-1:call-1:")
    assert first.resume_metadata["repeat"] is True and first.resume_metadata["description"] == "watching"
    sub = await sp.get_storage(EventSubscription).get(first.resume_metadata["subscription_id"])
    assert sub.sink.one_shot is False


async def test_a_repeating_subscription_with_no_wait_left_is_collected_with_its_cursor(sp):
    result = await make_wait_for_event_handler(sp)({"event_types": ["x.y"], "repeat": True}, ctx=_ctx())
    sub_id = result.resume_metadata["subscription_id"]
    store = sp.get_event_store()
    for _ in range(2):
        await store.append(event_type="x.y")
    deps = WaitDeps(storage_provider=sp, scheduler=None, claim_engine=None, workspace_registry=None, event_bus=None)

    assert await EventDispatcher(storage_provider=sp, wait_deps=deps).drain_once() == 0

    assert await sp.get_storage(EventSubscription).get(sub_id) is None
    assert await store.get_cursor(sub_id) is None, "the pass must not write the collected cursor back"


async def test_a_wait_on_everything_is_not_woken_by_its_own_wait_change(sp):
    result = await make_wait_for_event_handler(sp)({"event_types": ["*"]}, ctx=_ctx())
    await sp.get_event_store().append(event_type="wait.changed", session_id="sess-1")

    assert await EventDispatcher(storage_provider=sp).drain_once() == 0

    assert await sp.get_storage(EventSubscription).get(result.resume_metadata["subscription_id"]) is not None


async def test_a_graph_node_cannot_repeat(sp):
    from primer.graph._node_identity import reset_current_graph_node_id, set_current_graph_node_id

    entered = set_current_graph_node_id("worker[0]")
    try:
        result = await make_wait_for_event_handler(sp)({"event_types": ["x.y"], "repeat": True}, ctx=_ctx())
    finally:
        reset_current_graph_node_id(entered)
    assert result.is_error and "graph node" in json.loads(result.output)["message"]
    assert (await sp.get_storage(EventSubscription).list(OffsetPage(length=10))).items == []


def _on(session_id: str, path: str = "session_id") -> list[dict]:
    return [{"path": path, "op": "eq", "value": session_id}]


_LEAD_ON_WORKER = ("lead", _on("worker"))
_WORKER_ON_LEAD = ("worker", _on("lead"))
_LEAD_ON_CHILDREN = ("lead", _on("lead", "payload.parent_session_id"))


@pytest.mark.parametrize(
    ("first", "first_repeats", "second", "second_repeats", "refused"),
    [
        (_LEAD_ON_WORKER, True, _WORKER_ON_LEAD, True, True),
        (_WORKER_ON_LEAD, True, _LEAD_ON_WORKER, True, True),
        (_LEAD_ON_CHILDREN, True, _WORKER_ON_LEAD, True, True),
        (_WORKER_ON_LEAD, True, _LEAD_ON_CHILDREN, True, True),
        (_LEAD_ON_WORKER, True, _WORKER_ON_LEAD, False, False),
        (_LEAD_ON_WORKER, False, _WORKER_ON_LEAD, True, False),
        (_LEAD_ON_WORKER, True, ("worker", _on("other")), True, False),
    ],
    ids=["pair", "pair-reversed", "children-first", "children-second", "answer-once", "standing-once", "one-sided"],
)
async def test_two_sessions_may_not_each_hold_a_repeating_wait_on_the_other(
    sp, first, first_repeats, second, second_repeats, refused,
):
    for session_id, parent in (("lead", None), ("worker", "lead"), ("other", None)):
        await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
            id=session_id, workspace_id="w", parent_session_id=parent,
            binding=AgentSessionBinding(agent_id="agent-a"),
            status=SessionStatus.WAITING, created_at=datetime.now(timezone.utc),
        ))
    handler = make_wait_for_event_handler(sp)

    async def _wait(session_id: str, fields: list[dict], repeat: bool):
        arguments = {"event_types": ["session.replied"], "fields": fields, "repeat": repeat}
        return await handler(arguments, ctx=_ctx(session_id))

    made = await _wait(*first, first_repeats)
    await create_wait(
        sp, session_id=first[0], workspace_id="w", tool_call_id="call-1",
        yielded=dataclasses.replace(made, tool_name="wait_for_event"),
    )

    result = await _wait(*second, second_repeats)

    if refused:
        assert result.is_error and json.loads(result.output)["type"] == "conflict", result
        assert first[0] in json.loads(result.output)["message"]
    else:
        assert isinstance(result, Yielded), result
    subscriptions = (await sp.get_storage(EventSubscription).list(OffsetPage(length=10))).items
    assert len(subscriptions) == (1 if refused else 2), "a refused wait stores nothing"


async def test_handler_rejects_chat_surface_and_bad_regex(sp):
    handler = make_wait_for_event_handler(sp)
    no_session = await handler(
        {"event_types": ["*"]},
        ctx=ToolContext(tool_call_id="c", session_id=None,
                        workspace_id=None, chat_id="chat-1"),
    )
    assert no_session.is_error

    bad_regex = await handler(
        {"event_types": ["*"],
         "fields": [{"path": "payload.x", "op": "regex",
                     "value": "([unclosed"}]},
        ctx=_ctx(),
    )
    assert bad_regex.is_error
    assert json.loads(bad_regex.output)["type"] == "validation-error"
    # Nothing half-created.
    page = await sp.get_storage(EventSubscription).list(OffsetPage(length=10))
    assert page.items == []


async def test_resume_formats_event_timeout(sp):
    envelope = {"event_type": "collection.document_pushed", "id": 7}
    out = wait_for_event_resume({}, envelope, None)
    assert not out.is_error
    assert '"event"' in out.output

    timed = wait_for_event_resume(
        {"event_types": ["*"]}, YieldTimeout(elapsed_seconds=5.0), None,
    )
    assert not timed.is_error
    assert "timed_out" in timed.output


async def test_full_wake_loop_through_the_dispatcher(sp):
    """Handler-created subscription + parked row + dispatcher = wake."""
    handler = make_wait_for_event_handler(sp)
    yielded = await handler(
        {"event_types": ["collection.document_pushed"],
         "fields": [{"path": "payload.collection_id", "op": "eq",
                     "value": "kb"}]},
        ctx=_ctx(),
    )
    assert isinstance(yielded, Yielded)

    # The worker would write this park after the tool returns.
    await seed_account_of(sp, ADMIN_CALLER.initiated_by)
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id="sess-1", workspace_id="w",
        binding=AgentSessionBinding(agent_id="agent-a"),
        status=SessionStatus.WAITING,
        created_at=datetime.now(timezone.utc),
        initiated_by=ADMIN_CALLER.initiated_by,
        parked_status="parked",
        parked_event_key=yielded.event_key,
    ))

    bus = _Bus()
    dispatcher = EventDispatcher(storage_provider=sp, event_bus=bus)
    store = sp.get_event_store()

    # A non-matching collection does not wake it.
    await store.append(
        event_type="collection.document_pushed",
        payload={"collection_id": "other", "path": "p"},
    )
    assert await dispatcher.drain_once() == 0
    assert bus.published == []

    # The matching one does, delivering the envelope on the park key.
    await store.append(
        event_type="collection.document_pushed",
        payload={"collection_id": "kb", "path": "guides/x"},
    )
    assert await dispatcher.drain_once() == 1
    [(key, payload)] = bus.published
    assert key == yielded.event_key
    assert payload["payload"]["collection_id"] == "kb"
    sub_id = yielded.resume_metadata["subscription_id"]
    assert await sp.get_storage(EventSubscription).get(sub_id) is None


# --- A woken wait never hands the agent a stored secret ---------

_SECRETS = ("Bearer HDR-SECRET-1", "OAUTH-CLIENT-SECRET-2", "ENV-SECRET-3")


def _toolset_payloads() -> list[dict]:
    """Two toolset rows dumped the way storage writes CRUD event payloads
    (dump_for_storage unwraps SecretStr to plaintext)."""
    from pydantic import SecretStr

    from primer.model.common import dump_for_storage
    from primer.model.providers.toolset import (
        HttpConfig,
        McpConfig,
        OAuthClientCredentials,
        OAuthConfig,
        StdioConfig,
        Toolset,
        ToolsetProviderType,
        TransportType,
    )

    http = Toolset(
        id="toolset-http", provider=ToolsetProviderType.MCP,
        config=McpConfig(
            transport=TransportType.HTTP,
            config=HttpConfig(
                url="https://mcp.example.com/mcp",
                headers={"Authorization": SecretStr(_SECRETS[0])},
                oauth=OAuthConfig(
                    redirect_uri="https://primer.example.com/cb",
                    static_client=OAuthClientCredentials(
                        client_id="client-a",
                        client_secret=SecretStr(_SECRETS[1]),
                    ),
                ),
            ),
        ),
    )
    stdio = Toolset(
        id="toolset-stdio", provider=ToolsetProviderType.MCP,
        config=McpConfig(
            transport=TransportType.STDIO,
            config=StdioConfig(
                command=["mcp-server"],
                env={"UPSTREAM_VALUE": SecretStr(_SECRETS[2])},
            ),
        ),
    )
    return [dump_for_storage(http), dump_for_storage(stdio)]


def _assert_no_secret(text: str) -> None:
    for secret in _SECRETS:
        assert secret not in text, f"{secret!r} leaked: {text[:400]}"


async def test_resume_masks_toolset_secrets_in_the_event_payload():
    """The tool result is what lands in the agent's transcript."""
    for payload in _toolset_payloads():
        assert any(s in json.dumps(payload) for s in _SECRETS)  # premise
        envelope = {"id": 9, "event_type": "toolset.updated",
                    "entity_kind": "toolset", "payload": payload}
        out = wait_for_event_resume({}, envelope, None)
        assert not out.is_error
        _assert_no_secret(out.output)
        # The non-secret shape stays readable for the agent.
        assert payload["id"] in out.output


async def test_a_toolset_event_reaches_the_bus_and_the_agent_masked(sp):
    """End to end: a toolset CRUD event woken through the dispatcher
    carries no plaintext MCP header, OAuth client_secret or env value,
    on the wake bus or in the tool result."""
    handler = make_wait_for_event_handler(sp)
    yielded = await handler({"event_types": ["toolset.*"]}, ctx=_ctx())
    assert isinstance(yielded, Yielded)
    await seed_account_of(sp, ADMIN_CALLER.initiated_by)
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id="sess-1", workspace_id="w",
        binding=AgentSessionBinding(agent_id="agent-a"),
        status=SessionStatus.WAITING,
        created_at=datetime.now(timezone.utc),
        initiated_by=ADMIN_CALLER.initiated_by,
        parked_status="parked",
        parked_event_key=yielded.event_key,
    ))
    bus = _Bus()
    dispatcher = EventDispatcher(storage_provider=sp, event_bus=bus)
    http_payload, _ = _toolset_payloads()
    await sp.get_event_store().append(
        event_type="toolset.updated", entity_kind="toolset",
        entity_id="toolset-http", payload=http_payload,
    )
    assert await dispatcher.drain_once() == 1
    [(_key, published)] = bus.published
    _assert_no_secret(json.dumps(published))
    http_cfg = published["payload"]["config"]["config"]
    assert http_cfg["url"] == "https://mcp.example.com/mcp"
    # Header NAMES are config, not secrets: they stay visible.
    assert "Authorization" in http_cfg["headers"]
    assert http_cfg["oauth"]["static_client"]["client_id"] == "client-a"
    out = wait_for_event_resume(yielded.resume_metadata, published, None)
    _assert_no_secret(out.output)


def test_secret_field_names_covers_model_subpackages():
    """The toolset model lives in primer.model.providers; its SecretStr
    fields (headers, env, client_secret) must be in the registry."""
    from primer.events.redaction import secret_field_names

    assert {"headers", "env", "client_secret"} <= secret_field_names()
