"""The ``artifacts`` tools over a real SQLite database and a real local workspace."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pytest

import primer.workspace  # noqa: F401  (ToolCallContext model_rebuild)
from primer.access.person import Person
from primer.api.registries.object_store_registry import ObjectStoreRegistry
from primer.api.registries.provider_registry import ProviderRegistry
from primer.artifacts.access import MISSING
from primer.model.access import Access
from primer.model.agent import Agent, AgentModel
from primer.model.collection import Collection
from primer.model.except_ import ConfigError
from primer.model.principal import PrincipalRef
from primer.model.provider import ObjectStoreProvider, SqliteConfig
from primer.model.user import User
from primer.model.workspace import LocalTemplateConfig, Workspace, WorkspaceRuntimeMeta, WorkspaceTemplate
from primer.model.yield_ import ToolContext
from primer.object_store.stored_files import StoredFiles
from primer.storage.sqlite import SqliteStorageProvider
from primer.toolset.artifacts import build_artifacts_toolset
from primer.toolset.misc import build_misc_toolset
from primer.workspace.local.backend import LocalWorkspaceBackend
from tests.toolset.test_stored_files_toolset import Disks

SALES = "<h1>Sales</h1>"
MAY = "<h1>Sales in May</h1>"
CALCULATE = {"kind": "tool", "id": "misc__calculate"}


class World(NamedTuple):
    sp: SqliteStorageProvider
    tools: Any
    stores: ObjectStoreRegistry
    root: Path

    async def raw(self, tool: str, *, who: str = "ann", at: str | None = "ws-1", **arguments: Any) -> tuple[bool, str]:
        person = PrincipalRef(type="user", id=who, display=who, role="user", source="local")
        ctx = ToolContext(tool_call_id="call-1", session_id="s-1", workspace_id=at, initiated_by=person)
        result = await self.tools.call(tool_name=tool, arguments=arguments, ctx=ctx)
        return result.is_error, result.output

    async def ok(self, tool: str, **arguments: Any) -> dict[str, Any]:
        is_error, output = await self.raw(tool, **arguments)
        assert not is_error, output
        return json.loads(output)

    async def refused(self, tool: str, **arguments: Any) -> tuple[str, str]:
        is_error, output = await self.raw(tool, **arguments)
        assert is_error, output
        error = json.loads(output)
        return error["type"], error["message"]

    def site(self, html: str = SALES) -> None:
        (self.root / "site").mkdir(parents=True, exist_ok=True)
        (self.root / "site" / "index.html").write_text(html)

    async def page(self, **more: Any) -> dict[str, Any]:
        self.site()
        return await self.ok("create_artifact", source="disk", path="site", title="Sales", **more)


async def _add_workspace(sp: SqliteStorageProvider, workspace_id: str, owner: str, grants: dict[str, str]) -> None:
    await sp.get_storage(Workspace).create(Workspace(
        id=workspace_id, template_id="t", provider_id="p", created_at=datetime.now(UTC), phase="running",
        runtime_meta=WorkspaceRuntimeMeta(url="ws://ws", token="t"), access=Access(owners=[owner], grants=grants),
    ))


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "files.sqlite"))
    await sp.initialize()
    await _add_workspace(sp, "ws-1", "ann", {"bob": "read", "cat": "full"})
    await _add_workspace(sp, "ws-2", "zoe", {})
    backend = LocalWorkspaceBackend(root=tmp_path / "workspaces")
    disk = await backend.create(WorkspaceTemplate(description="", provider_id="p", backend=LocalTemplateConfig()), workspace_id="ws-1")
    stores = ObjectStoreRegistry(storage=sp.get_storage(ObjectStoreProvider), storage_provider=sp)
    for name in ("ann", "bob", "cat", "eve"):
        await sp.get_storage(User).create(User(id=name, username=name, password_hash=None, created_at=datetime.now(UTC), role="user"))
    await sp.get_storage(Agent).create(
        Agent(id="zoes", description="d", model=AgentModel(profile_id="mp-1"), access=Access(owners=["zoe"])),
    )
    await sp.get_storage(Collection).create(
        Collection(id="read-only", description="d", access=Access(owners=["zoe"], grants={"ann": "read"})),
    )
    registry = ProviderRegistry(sp, misc_toolset_provider=build_misc_toolset())
    tools = build_artifacts_toolset(
        storage_provider=sp, object_store_registry=stores, provider_registry=registry, workspace_registry=Disks(disk),
    )
    yield World(sp, tools, stores, disk.root)
    await backend.aclose()
    await sp.aclose()


async def test_a_page_is_made_published_taken_back_brought_back_and_deleted(world: World) -> None:
    made = await world.page()

    assert made["slug"] == "sales"
    assert made["visibility"] == "restricted"
    assert made["may"] == "owner"
    assert made["workspace_id"] == "ws-1"
    assert made["preview_url"] == f"/a/_draft/{made['id']}"
    assert made["draft"]["files"] == 1
    assert made["versions"] == []
    assert "url" not in made and "live" not in made

    shown = await world.ok("publish_artifact", artifact_id=made["id"])
    assert (shown["url"], shown["live"], shown["versions"]) == ("/a/sales", 1, [1])

    hidden = await world.ok("unpublish_artifact", artifact_id=made["id"])
    assert "url" not in hidden and "live" not in hidden
    assert hidden["versions"] == [1]

    back = await world.ok("activate_version", artifact_id=made["id"], number=1)
    assert back["live"] == 1

    assert (await world.refused("activate_version", artifact_id=made["id"], number=7))[0] == "not-found"

    assert await world.ok("delete_artifact", artifact_id=made["id"]) == {"deleted": True}
    assert await world.refused("get_artifact", artifact_id=made["id"]) == ("not-found", MISSING)


async def test_a_draft_is_a_copy_and_only_publishing_changes_what_people_see(world: World) -> None:
    made = await world.page(needs=[CALCULATE])
    assert (await world.ok("publish_artifact", artifact_id=made["id"]))["live"] == 1

    world.site(MAY)

    kept = await world.ok("get_artifact", artifact_id=made["id"])
    assert kept["draft"]["size"] == len(SALES)

    taken = await world.ok("update_draft", artifact_id=made["id"], source="disk", path="site")
    assert taken["draft"]["size"] == len(MAY)
    assert taken["draft"]["needs"] == [CALCULATE]
    assert taken["live"] == 1

    emptied = await world.ok("update_draft", artifact_id=made["id"], source="disk", path="site", needs=[])
    assert emptied["draft"]["needs"] == []

    second = await world.ok("publish_artifact", artifact_id=made["id"])
    assert (second["live"], second["versions"]) == (2, [1, 2])


async def test_the_files_of_a_page_can_come_from_the_stored_files(world: World) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield SALES.encode()

    await StoredFiles(world.sp, world.stores).write(Person("ann", "user"), "ws-1", "site/index.html", chunks())

    made = await world.ok("create_artifact", source="stored", path="site", title="Kept")

    assert made["draft"]["files"] == 1


async def test_the_run_s_workspace_is_the_default_and_a_run_without_one_must_name_one(world: World) -> None:
    assert await world.refused("create_artifact", at=None, source="disk", path="site", title="Sales") == (
        "bad-request", "this run has no workspace; pass workspace_id",
    )

    world.site()

    made = await world.ok("create_artifact", at=None, workspace_id="ws-1", source="disk", path="site", title="Sales")
    assert made["slug"] == "sales"


async def test_somebody_else_s_workspace_reads_as_missing(world: World) -> None:
    world.site()

    assert (await world.refused("create_artifact", workspace_id="ws-2", source="disk", path="site", title="Sales"))[0] == "not-found"


@pytest.mark.parametrize(("need", "quoted"), [
    ({"kind": "agent", "id": "nobody"}, "agent 'nobody'"),
    ({"kind": "agent", "id": "zoes"}, "agent 'zoes'"),
    ({"kind": "graph", "id": "none"}, "graph 'none'"),
    ({"kind": "collection", "id": "none"}, "collection 'none'"),
    ({"kind": "collection", "id": "read-only", "change": True}, "changing collection 'read-only'"),
    ({"kind": "tool", "id": "misc__nothing"}, "tool 'misc__nothing'"),
    ({"kind": "tool", "id": "nothing__here"}, "tool 'nothing__here'"),
    ({"kind": "tool", "id": "_system__call_tool"}, "tool 'system__call_tool'"),
    ({"kind": "tool", "id": "system__set_active_object_store"}, "tool 'system__set_active_object_store'"),
    ({"kind": "tool", "id": "artifacts__create_artifact"}, "tool 'artifacts__create_artifact'"),
    ({"kind": "tool", "id": "workspace__nothing"}, "tool 'workspace__nothing'"),
])
async def test_what_a_page_asks_for_has_to_be_there_and_be_the_person_s(world: World, need: dict[str, Any], quoted: str) -> None:
    world.site()

    kind, message = await world.refused("create_artifact", source="disk", path="site", title="Sales", needs=[need])

    assert kind == "bad-request"
    assert quoted in message
    assert (await world.ok("list_artifacts"))["artifacts"] == []


async def test_a_page_may_ask_to_read_what_the_person_reads(world: World) -> None:
    file_tool = {"kind": "tool", "id": "workspace__read"}
    made = await world.page(needs=[{"kind": "collection", "id": "read-only"}, CALCULATE, file_tool])

    assert made["draft"]["needs"] == [{"kind": "collection", "id": "read-only", "change": False}, CALCULATE, file_tool]


async def test_a_toolset_that_does_not_work_at_the_moment_does_not_stop_a_page(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(self: ProviderRegistry, toolset_id: str) -> None:
        raise ConfigError(f"the secret of {toolset_id} is not there")

    monkeypatch.setattr(ProviderRegistry, "get_toolset", broken)

    assert (await world.page(needs=[CALCULATE]))["draft"]["needs"] == [CALCULATE]


async def test_who_may_do_what_with_another_person_s_page(world: World) -> None:
    page = await world.page()
    await world.ok("publish_artifact", artifact_id=page["id"])

    cat = await world.ok("get_artifact", who="cat", artifact_id=page["id"])
    assert cat["may"] == "full"
    assert (await world.ok("update_draft", who="cat", artifact_id=page["id"], source="disk", path="site"))["id"] == page["id"]
    assert (await world.ok("publish_artifact", who="cat", artifact_id=page["id"]))["id"] == page["id"]
    for tool, arguments in (("set_artifact_access", {"visibility": "restricted"}), ("delete_artifact", {})):
        assert (await world.refused(tool, who="cat", artifact_id=page["id"], **arguments))[0] == "forbidden", tool

    bob = await world.ok("get_artifact", who="bob", artifact_id=page["id"])
    assert bob["may"] == "read"
    assert not ({"draft", "preview_url", "versions", "asks_public"} & set(bob))
    for tool, arguments in (
        ("update_draft", {"source": "disk", "path": "site"}), ("publish_artifact", {}), ("unpublish_artifact", {}),
        ("activate_version", {"number": 1}), ("set_artifact_access", {"visibility": "restricted"}), ("delete_artifact", {}),
    ):
        assert (await world.refused(tool, who="bob", artifact_id=page["id"], **arguments))[0] == "forbidden", tool

    for tool, arguments in (
        ("get_artifact", {}), ("update_draft", {"source": "disk", "path": "site"}), ("publish_artifact", {}),
        ("unpublish_artifact", {}), ("activate_version", {"number": 1}), ("set_artifact_access", {"visibility": "restricted"}),
        ("delete_artifact", {}),
    ):
        hers = await world.refused(tool, who="eve", artifact_id=page["id"], **arguments)
        none = await world.refused(tool, who="eve", artifact_id="no-such-page", **arguments)
        assert hers == none == ("not-found", MISSING), tool


async def test_set_artifact_access_opens_and_takes_back(world: World) -> None:
    page = await world.page()

    opened = await world.ok("set_artifact_access", artifact_id=page["id"], visibility="authenticated")
    assert opened["visibility"] == "authenticated"
    assert (await world.ok("get_artifact", who="eve", artifact_id=page["id"]))["id"] == page["id"]

    closed = await world.ok("set_artifact_access", artifact_id=page["id"], visibility="restricted")
    assert closed["visibility"] == "restricted"
    assert (await world.refused("get_artifact", who="eve", artifact_id=page["id"]))[0] == "not-found"

    assert (await world.ok("set_artifact_access", artifact_id=page["id"], people={"eve": "read"}))["visibility"] == "restricted"
    assert (await world.ok("get_artifact", who="eve", artifact_id=page["id"]))["id"] == page["id"]
    assert (await world.ok("set_artifact_access", artifact_id=page["id"], people={}))["id"] == page["id"]
    assert (await world.refused("get_artifact", who="eve", artifact_id=page["id"]))[0] == "not-found"

    assert (await world.refused("set_artifact_access", artifact_id=page["id"], people={"ghost": "read"}))[0] == "validation-error"
    assert await world.refused("set_artifact_access", artifact_id=page["id"]) == (
        "bad-request", "Say who may open it: visibility, people, or both.",
    )


async def test_asking_for_public_changes_nothing_until_the_owner_says_yes(world: World) -> None:
    page = await world.page()

    asked = await world.ok("set_artifact_access", artifact_id=page["id"], visibility="public")
    assert asked["note"] == "Waiting for the owner to confirm. The page stays restricted until then."
    assert asked["visibility"] == "restricted"
    assert asked["asks_public"]["session_id"] == "s-1"
    assert asked["asks_public"]["by"] == "ann"
    assert (await world.refused("get_artifact", who="eve", artifact_id=page["id"]))[0] == "not-found"

    dropped = await world.ok("set_artifact_access", artifact_id=page["id"], visibility="restricted")
    assert "asks_public" not in dropped and "note" not in dropped


async def test_list_artifacts_pages_newest_first_and_filters_by_workspace(world: World) -> None:
    world.site()
    for title in ("One", "Two", "Three"):
        assert (await world.ok("create_artifact", source="disk", path="site", title=title))["title"] == title

    first = await world.ok("list_artifacts", limit=2)
    assert [row["title"] for row in first["artifacts"]] == ["Three", "Two"]
    assert first["next_cursor"] is not None
    second = await world.ok("list_artifacts", limit=2, cursor=first["next_cursor"])
    assert [row["title"] for row in second["artifacts"]] == ["One"]
    assert second["next_cursor"] is None

    assert (await world.ok("list_artifacts", workspace_id="ws-2"))["artifacts"] == []
