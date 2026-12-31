"""Walking the session tree: ``descendants`` and ``resolve_child``, on SQLite and Postgres."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio

from primer.model.provider import SqliteConfig
from primer.model.workspace_session import AgentSessionBinding, GraphSessionBinding, SessionStatus, WorkspaceSession
from primer.session.children import NotAChildError, descendants, live_parent_id, resolve_child
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import postgres_marks, require_postgres_url


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks("the session tree tests"))])
async def sp(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "sqlite":
        provider: Any = SqliteStorageProvider(SqliteConfig(path=tmp_path / "children.sqlite"))
    else:
        from tests.storage.test_system_state import _parse_postgres_url

        provider = PostgresStorageProvider(_parse_postgres_url(require_postgres_url("the session tree tests")))
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


class Tree:
    """Rows with ids of their own, so a shared database holds no other test's sessions below them."""

    def __init__(self, sp: Any) -> None:
        self.sp = sp
        self.prefix = f"ses-tree-{uuid4().hex[:10]}-"

    def id(self, name: str) -> str:
        return self.prefix + name

    async def add(self, name: str, parent: str | None = None, *, graph: bool = False) -> None:
        await self.sp.get_storage(WorkspaceSession).create(WorkspaceSession(
            id=self.id(name), workspace_id="ws-1",
            binding=GraphSessionBinding(graph_id="graph-1") if graph else AgentSessionBinding(agent_id="agent-1"),
            status=SessionStatus.WAITING, created_at=datetime.now(UTC),
            parent_session_id=None if parent is None else self.id(parent),
        ))


async def _family(sp: Any) -> Tree:
    """root -> a, b; a -> a1 -> a1x; and a stranger with a child of its own."""
    tree = Tree(sp)
    for name, parent in [
        ("root", None), ("a", "root"), ("b", "root"), ("a1", "a"), ("a1x", "a1"),
        ("stranger", None), ("other", "stranger"),
    ]:
        await tree.add(name, parent)
    return tree


@pytest.mark.asyncio
async def test_descendants_lists_every_level_a_parent_before_its_children(sp: Any) -> None:
    tree = await _family(sp)

    found = [row.id for row in await descendants(sp, tree.id("root"))]

    assert sorted(found[:2]) == [tree.id("a"), tree.id("b")]
    assert found[2:] == [tree.id("a1"), tree.id("a1x")]


@pytest.mark.asyncio
async def test_descendants_reads_every_page_and_every_parent(sp: Any) -> None:
    """201 children are two pages, and the next level asks for 201 parents in two queries."""
    tree = Tree(sp)
    await tree.add("root")
    names = [f"c{i:03d}" for i in range(201)]
    for name in names:
        await tree.add(name, "root")
    await tree.add("grandchild", names[-1])

    found = [row.id for row in await descendants(sp, tree.id("root"))]

    assert sorted(found[:201]) == [tree.id(name) for name in names]
    assert found[201:] == [tree.id("grandchild")]


@pytest.mark.asyncio
async def test_a_loop_of_parents_ends_both_walks(sp: Any) -> None:
    tree = Tree(sp)
    await tree.add("x", "y")
    await tree.add("y", "x")

    assert [row.id for row in await descendants(sp, tree.id("x"))] == [tree.id("y")]
    assert (await resolve_child(sp, caller_id=tree.id("x"), session_id=tree.id("y"))).id == tree.id("y")
    with pytest.raises(NotAChildError):
        await resolve_child(sp, caller_id=tree.id("nobody"), session_id=tree.id("x"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "is_child"),
    [("a", True), ("a1x", True), ("other", False), ("missing", False), ("root", False)],
)
async def test_resolve_child_answers_for_any_depth_and_refuses_the_rest(sp: Any, name: str, is_child: bool) -> None:
    tree = await _family(sp)
    caller, target = tree.id("root"), tree.id(name)

    if is_child:
        assert (await resolve_child(sp, caller_id=caller, session_id=target)).id == target
    else:
        with pytest.raises(NotAChildError):
            await resolve_child(sp, caller_id=caller, session_id=target)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "parent"), [("a", "root"), ("root", None), ("lost", None), ("step", None)])
async def test_a_parent_that_cannot_answer_reads_as_no_parent(sp: Any, name: str, parent: str | None) -> None:
    tree = await _family(sp)
    await tree.add("lost", "deleted")
    await tree.add("run", graph=True)
    await tree.add("step", "run")
    row = await sp.get_storage(WorkspaceSession).get(tree.id(name))

    assert await live_parent_id(sp, row) == (None if parent is None else tree.id(parent))
