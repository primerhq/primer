"""Migration 38: the stored operator agent becomes primer (spec 5).

The reserved agent id ``operator`` ships as ``primer`` (display "Primer") from this build on.
A stored row is renamed in place, and every stored reference to the old id is rewritten:

* the ``Agent`` row itself: the row's id moves ``operator`` -> ``primer`` (a create and a delete
  inside one transaction, so a crash leaves either id, not a half-rename). A row that still
  equals a previously shipped operator definition (the freezes in
  ``primer.bootstrap.seeded_agents_v1``, including v5) also moves to the current primer
  definition (the seeded-definition carry-forward, the migration 34 rule); an edited row keeps
  its own description, prompt and tools under the new id;
* the ``WorkspaceSession`` bindings and pending binding switches (the prime main sessions and
  every other session bound to the old id);
* the graph agent nodes (``nodes`` entries with ``agent_id``);
* the triggers' agent-subscription configs (``config.agent_id``);
* the approval records' issuer (``agent_id``);
* the ``SystemState`` singleton's ``default_agent_id``.

Chat history and the on-disk session snapshots are left as they are, as migration 37 left the
chat history of a dropped tool: a past record names the actor it recorded, and the on-disk
snapshot is rebuilt from the DB binding at the next turn. A user-created agent that keeps the
id ``operator`` after the rename (the id is no longer reserved) is a different row: while a
``primer`` row already exists the rename is skipped and both rows stand.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from urllib.parse import urlparse

import pytest
import pytest_asyncio

from primer.bootstrap.primer_defaults import PRIMER_DESCRIPTION, PRIMER_PROMPT, PRIMER_TOOLS
from primer.bootstrap.seeded_agents_v1 import SEEDED_AGENTS_V5
from primer.model.provider import PoolConfig, PostgresConfig, SqliteConfig
from primer.model.storage import OffsetPage
from primer.storage.migrations import MIGRATIONS
from primer.storage.migrations.m038_rename_operator_to_primer import (
    Agent as AgentView,
)
from primer.storage.migrations.m038_rename_operator_to_primer import (
    Graph as GraphView,
)
from primer.storage.migrations.m038_rename_operator_to_primer import (
    M038RenameOperatorToPrimer,
)
from primer.storage.migrations.m038_rename_operator_to_primer import (
    ToolApprovalRecord as ApprovalView,
)
from primer.storage.migrations.m038_rename_operator_to_primer import (
    Trigger as TriggerView,
)
from primer.storage.migrations.m038_rename_operator_to_primer import (
    WorkspaceSession as SessionView,
)
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

_OLD_ID = "operator"
_NEW_ID = "primer"
_WHAT = "the operator-to-primer rename migration parity tests"


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def provider(request, tmp_path):
    """The SAME scenarios on SQLite and an isolated CI-owned Postgres schema."""
    if request.param == "sqlite":
        sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "m038.sqlite"))
    else:
        url = urlparse(require_postgres_url(_WHAT))
        sp = PostgresStorageProvider(PostgresConfig(
            hostname=url.hostname or "localhost", port=explicit_port(url),
            username=url.username or "primer", password=url.password or "",
            database=(url.path or "/").lstrip("/") or "postgres",
            db_schema=f"m038{uuid.uuid4().hex[:16]}", pool=PoolConfig(min_size=1, max_size=4),
        ))
    await sp.initialize()
    try:
        yield sp
    finally:
        if request.param == "postgres":
            async with sp.pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{sp.schema}" CASCADE')
        await sp.aclose()


async def _seed_unedited_operator(sp) -> None:
    """The row every upgraded install carries: the v5 operator definition, digest-pinned."""
    definition = SEEDED_AGENTS_V5[_OLD_ID]
    await sp.get_storage(AgentView).create(
        AgentView(
            id=_OLD_ID,
            description=definition.description,
            model={"profile_id": "custom"},
            system_prompt=list(definition.system_prompt),
            tools=list(definition.tools),
        )
    )


async def _seed_references(sp) -> None:
    sessions = sp.get_storage(SessionView)
    await sessions.create(
        SessionView(
            id="ws-s-1",
            binding={"kind": "agent", "agent_id": _OLD_ID, "profile_id": None},
            pending_binding_switch={"kind": "agent", "agent_id": _OLD_ID, "profile_id": None},
        )
    )
    # a graph binding and a graph agent node: only the node names the agent
    await sessions.create(
        SessionView(
            id="ws-s-2",
            binding={"kind": "graph", "graph_id": "g-1", "profile_id": None},
            pending_binding_switch=None,
        )
    )
    graphs = sp.get_storage(GraphView)
    await graphs.create(
        GraphView(
            id="g-1",
            nodes=[
                {"kind": "begin", "id": "begin"},
                {"kind": "agent", "id": "a1", "agent_id": _OLD_ID, "input_template": "n"},
                {"kind": "tool_call", "id": "t1", "tool_id": "system__ask_user"},
                {"kind": "end", "id": "end"},
            ],
        )
    )
    triggers = sp.get_storage(TriggerView)
    await triggers.create(
        TriggerView(
            id="trg-1",
            config={"kind": "agent_fresh_session", "workspace_id": "ws-9", "agent_id": _OLD_ID},
        )
    )
    await triggers.create(
        TriggerView(
            id="trg-2",
            config={"kind": "parked_session", "workspace_id": "ws-9"},
        )
    )
    records = sp.get_storage(ApprovalView)
    await records.create(
        ApprovalView(id="rec-1", agent_id=_OLD_ID)
    )
    await records.create(
        ApprovalView(id="rec-2", agent_id="builder")
    )
    await sp.set_default_agent_id(_OLD_ID)


async def _assert_renamed(sp, *, current: bool, renamed: bool = True) -> None:
    """The headline assertions: the row moved, the definition (only when unedited) and every reference."""
    agents = sp.get_storage(AgentView)
    old = await agents.get(_OLD_ID)
    new = await agents.get(_NEW_ID)
    assert old is None
    if renamed:
        assert new is not None
        assert new.model["profile_id"] == "custom"
        if current:
            assert new.description == PRIMER_DESCRIPTION
            assert new.system_prompt == list(PRIMER_PROMPT)
            assert new.tools == list(PRIMER_TOOLS)
    else:
        assert new is None

    sessions = sp.get_storage(SessionView)
    page = await sessions.list(OffsetPage(offset=0, length=100))
    by_id = {row.id: row for row in page.items}
    assert by_id["ws-s-1"].binding == {"kind": "agent", "agent_id": _NEW_ID, "profile_id": None}
    assert by_id["ws-s-1"].pending_binding_switch == {"kind": "agent", "agent_id": _NEW_ID, "profile_id": None}
    assert by_id["ws-s-2"].binding == {"kind": "graph", "graph_id": "g-1", "profile_id": None}

    graphs = sp.get_storage(GraphView)
    graph = await graphs.get("g-1")
    nodes = {node["id"]: node for node in graph.nodes}
    assert nodes["a1"]["agent_id"] == _NEW_ID
    assert nodes["t1"] == {"kind": "tool_call", "id": "t1", "tool_id": "system__ask_user"}

    triggers = sp.get_storage(TriggerView)
    assert (await triggers.get("trg-1")).config["agent_id"] == _NEW_ID
    assert (await triggers.get("trg-2")).config["kind"] == "parked_session"

    records = sp.get_storage(ApprovalView)
    assert (await records.get("rec-1")).agent_id == _NEW_ID
    assert (await records.get("rec-2")).agent_id == "builder"

    assert (await sp.get_system_state()).default_agent_id == _NEW_ID


async def test_an_unedited_operator_is_renamed_and_moves_to_the_current_primer_definition(provider):
    await _seed_unedited_operator(provider)
    await _seed_references(provider)

    await M038RenameOperatorToPrimer().apply(provider)

    await _assert_renamed(provider, current=True)


async def test_an_edited_operator_keeps_its_own_definition_under_the_new_id(provider):
    await _seed_unedited_operator(provider)
    agents = provider.get_storage(AgentView)
    row = await agents.get(_OLD_ID)
    await agents.update(row.model_copy(update={"system_prompt": ["mine"]}))
    await _seed_references(provider)

    await M038RenameOperatorToPrimer().apply(provider)

    old = await agents.get(_OLD_ID)
    new = await agents.get(_NEW_ID)
    assert old is None and new is not None
    assert new.system_prompt == ["mine"]  # the edit survives the rename
    assert new.description == SEEDED_AGENTS_V5[_OLD_ID].description
    assert new.tools == list(SEEDED_AGENTS_V5[_OLD_ID].tools)
    await _assert_renamed(provider, current=False)


async def test_a_missing_operator_is_a_no_op(provider):
    await _seed_references(provider)
    # no agent row at all (a user deleted it): the references and the default still move
    await M038RenameOperatorToPrimer().apply(provider)
    agents = provider.get_storage(AgentView)
    assert await agents.get(_NEW_ID) is None
    await _assert_renamed(provider, current=False, renamed=False)


async def test_an_operator_row_beside_an_existing_primer_is_left_alone(provider, caplog):
    """The id is no longer reserved: a user agent that keeps the id ``operator`` while a
    ``primer`` row exists is a different row, and the rename must not delete it."""
    await _seed_unedited_operator(provider)
    definition = SEEDED_AGENTS_V5[_OLD_ID]
    agents = provider.get_storage(AgentView)
    await agents.create(
        AgentView(
            id=_NEW_ID,
            description="primer",
            model={"profile_id": "custom"},
            system_prompt=list(definition.system_prompt),
            tools=list(definition.tools),
        )
    )

    with caplog.at_level(logging.WARNING):
        await M038RenameOperatorToPrimer().apply(provider)

    assert await agents.get(_OLD_ID) is not None
    assert await agents.get(_NEW_ID) is not None
    assert any(r.levelno == logging.WARNING and _OLD_ID in r.getMessage() for r in caplog.records)


async def test_a_second_run_changes_nothing_and_warns_nothing(provider, caplog):
    await _seed_unedited_operator(provider)
    await _seed_references(provider)
    await M038RenameOperatorToPrimer().apply(provider)

    agents = provider.get_storage(AgentView)
    before = (await agents.get(_NEW_ID)).model_dump()
    with caplog.at_level(logging.WARNING):
        await M038RenameOperatorToPrimer().apply(provider)
    after = (await agents.get(_NEW_ID)).model_dump()
    assert after == before
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_is_registered_as_version_38():
    assert isinstance(MIGRATIONS[37], M038RenameOperatorToPrimer)
    assert MIGRATIONS[37].version == 38
