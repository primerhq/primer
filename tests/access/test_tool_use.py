"""``toolset_use`` and ``catalogue_predicate``: which tools of which toolsets a person may use.

A matrix of owner, grantee, public row, public tool only, stranger, restricted, admin and built-in.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from primer.access.person import Person
from primer.access.policy import catalogue_predicate
from primer.access.tools import toolset_use
from primer.agent.agent_checks import _unreadable_toolset_ids
from primer.model.access import Access
from primer.model.provider import SqliteConfig, Toolset, ToolsetProviderType
from primer.model.storage import OffsetPage
from primer.storage.sqlite import SqliteStorageProvider

OWNER = Person("u-owner", "user")
GRANTEE = Person("u-grantee", "user")
STRANGER = Person("u-stranger", "user")
RESTRICTED = Person("u-restricted", "restricted")
ADMIN = Person("u-admin", "admin")


@pytest.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "t.sqlite"))
    await provider.initialize()
    store = provider.get_storage(Toolset)
    for tid, access in {
        "private": Access(owners=["u-owner"], grants={"u-grantee": "read"}),
        "public-row": Access(owners=["u-owner"], public=True),
        "one-tool": Access(owners=["u-owner"], public_tools=["t1"]),
        # Both from before primer took the name: nothing runs the first any more, the second still runs from its row.
        "artifacts": Access(owners=["u-owner"]),
        "workspace": Access(owners=["u-owner"]),
    }.items():
        await store.create(Toolset(id=tid, provider=ToolsetProviderType.INTERNAL, access=access))
    try:
        yield provider
    finally:
        await provider.aclose()


def _fields() -> dict:
    return {}


_FIELDS: dict = _fields()

IDS = ["private", "public-row", "one-tool", "system", "artifacts", "workspace"]      # "system": a built-in, which has no row
NONE: frozenset[str] = frozenset()
ONE = frozenset({"t1"})


@pytest.mark.parametrize(("who", "expected"), [
    (OWNER, dict.fromkeys(IDS)),
    (GRANTEE, {"private": None, "public-row": None, "one-tool": ONE, "system": None, "artifacts": None, "workspace": NONE}),
    (STRANGER, {"private": NONE, "public-row": None, "one-tool": ONE, "system": None, "artifacts": None, "workspace": NONE}),
    (RESTRICTED, {i: frozenset() for i in IDS}),
    (ADMIN, dict.fromkeys(IDS)),
], ids=["owner", "grantee", "stranger", "restricted", "admin"])
async def test_toolset_use_matrix(sp, who, expected) -> None:
    assert await toolset_use(sp, who, IDS) == expected


async def test_an_agent_may_name_a_built_in_tool_whatever_an_old_row_says(sp) -> None:
    named = ["artifacts__list_artifacts", "workspace__x", "private__x", "one-tool__t1"]
    assert await _unreadable_toolset_ids(named, storage_provider=sp, person=STRANGER) == ["workspace", "private"]


@pytest.mark.parametrize("who", [OWNER, GRANTEE, STRANGER], ids=["owner", "grantee", "stranger"])
async def test_a_toolset_whose_row_is_gone_is_not_available_never_built_in(sp, who) -> None:
    """GX-2: a deleted toolset (its row was removed out of band) answers "no tools", not "every tool"; a built-in or scope id keeps none-means-all."""
    got = await toolset_use(sp, who, ["deleted-by-uninstall", "acme__gone", "system", "workspaces", "client", "external"])
    assert got["deleted-by-uninstall"] == frozenset() and got["acme__gone"] == frozenset()
    assert got["system"] is None and got["workspaces"] is None and got["client"] is None and got["external"] is None


async def test_admin_short_circuits_with_no_read() -> None:
    class _Boom:
        def get_storage(self, model):
            raise AssertionError("an admin must not read the toolset rows")

    assert await toolset_use(_Boom(), ADMIN, ["a", "b"]) == {"a": None, "b": None}


async def test_one_batched_read_for_many_toolsets(sp) -> None:
    reads: list[int] = []
    real = sp.get_storage

    class _Counting:
        def __init__(self, inner) -> None:
            self._inner = inner

        async def find(self, *a, **k):
            reads.append(1)
            return await self._inner.find(*a, **k)

    class _SP:
        def get_storage(self, model):
            return _Counting(real(model))

    await toolset_use(_SP(), STRANGER, IDS + [f"x{i}" for i in range(50)])
    assert len(reads) == 1


def test_the_row_with_public_tools_carries_the_catalogue_token_only() -> None:
    access = Access(owners=["u-owner"], public_tools=["t1"])
    assert "tools:public" in access.members and "public" not in access.members
    assert "tools:public" not in Access(owners=["u-owner"]).members


def test_catalogue_predicate_is_none_for_admins() -> None:
    assert catalogue_predicate(ADMIN) is None
    assert catalogue_predicate(STRANGER) is not None


async def test_catalogue_predicate_lists_the_row_with_public_tools(sp) -> None:
    page = await sp.get_storage(Toolset).find(catalogue_predicate(STRANGER), OffsetPage(offset=0, length=50))
    assert {r.id for r in page.items} == {"public-row", "one-tool"}
