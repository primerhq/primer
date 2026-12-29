"""The ``stored_files`` tools over a real SQLite database and a real local workspace."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pytest

import primer.workspace  # noqa: F401  (ToolCallContext model_rebuild)
from primer.api.registries.object_store_registry import ObjectStoreRegistry
from primer.model.access import Access
from primer.model.except_ import ConfigError, PrimerError, WorkspaceUnreachableError
from primer.model.principal import PrincipalRef
from primer.model.provider import ObjectStoreProvider, SqliteConfig
from primer.model.workspace import ContainerTemplateConfig, LocalTemplateConfig, Workspace, WorkspaceRuntimeMeta, WorkspaceTemplate
from primer.model.workspace_refusal import MachineOfflineError
from primer.model.yield_ import ToolContext
from primer.storage.sqlite import SqliteStorageProvider
from primer.toolset import stored_files
from primer.toolset.stored_files import MAX_FAILED, MAX_TEXT, build_stored_files_toolset
from primer.workspace.local.backend import LocalWorkspaceBackend
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError
from primer.workspace.sandbox.workspace import SandboxWorkspace
from tests._support.fake_sandbox import FakeSandbox


class Disks:
    """The registry of the live workspaces: every id has the same local one."""

    def __init__(self, workspace: Any) -> None:
        self.workspace = workspace

    async def get_workspace(self, _workspace_id: str) -> Any:
        return self.workspace


class World(NamedTuple):
    sp: SqliteStorageProvider
    tools: Any
    disks: Disks
    disk: Any
    root: Path

    async def raw(self, tool: str, *, who: str = "ann", at: str | None = "ws-1", **arguments: Any) -> tuple[bool, str]:
        ctx = ToolContext(
            tool_call_id="call-1", session_id="s-1", workspace_id=at, initiated_by=PrincipalRef(type="user", id=who, display=who, role="user", source="local"),
        )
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


async def _add_workspace(sp: SqliteStorageProvider, workspace_id: str, owner: str) -> None:
    await sp.get_storage(Workspace).create(Workspace(
        id=workspace_id, template_id="t", provider_id="p", created_at=datetime.now(UTC), phase="running",
        runtime_meta=WorkspaceRuntimeMeta(url="ws://ws", token="t"), access=Access(owners=[owner], grants={"bob": "read"}),
    ))


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "files.sqlite"))
    await sp.initialize()
    await _add_workspace(sp, "ws-1", "ann")
    await _add_workspace(sp, "ws-2", "zoe")
    backend = LocalWorkspaceBackend(root=tmp_path / "workspaces")
    disk = await backend.create(WorkspaceTemplate(description="", provider_id="p", backend=LocalTemplateConfig()), workspace_id="ws-1")
    stores = ObjectStoreRegistry(storage=sp.get_storage(ObjectStoreProvider), storage_provider=sp)
    disks = Disks(disk)
    tools = build_stored_files_toolset(storage_provider=sp, object_store_registry=stores, workspace_registry=disks)
    yield World(sp, tools, disks, disk, disk.root)
    await backend.aclose()
    await sp.aclose()


async def test_an_agent_keeps_a_text_reads_it_moves_it_and_deletes_it(world: World) -> None:
    kept = await world.ok("write_file", path="notes/plan.md", content="# Plan\n\nShip it.\n")
    assert set(kept) == {"path", "size", "mime_type", "updated_at", "link"}
    assert (kept["path"], kept["size"], kept["mime_type"], kept["link"]) == ("notes/plan.md", 17, "text/markdown", "/files/ws-1/notes/plan.md")

    assert await world.ok("list_files") == {"folders": ["notes"], "files": [], "next_cursor": None}
    assert await world.ok("list_files", under="notes/") == {"folders": [], "files": [kept], "next_cursor": None}
    assert (await world.ok("list_files", recursive=True))["files"] == [kept]
    assert await world.ok("get_file_link", path="notes/plan.md") == {"path": "notes/plan.md", "link": kept["link"]}
    assert (await world.ok("read_file", path="notes/plan.md"))["content"] == "# Plan\n\nShip it.\n"

    assert await world.ok("move_file", src="notes/", dst="old/notes") == {"moved": 1}
    assert (await world.refused("get_file_link", path="notes/plan.md"))[0] == "not-found"
    assert (await world.refused("delete_file", path="old"))[0] == "bad-request"
    assert await world.ok("delete_file", path="old", recursive=True) == {"deleted": 1}


async def test_the_run_s_workspace_is_the_default_and_a_run_without_one_must_name_one(world: World) -> None:
    await world.ok("write_file", at=None, workspace_id="ws-1", path="a.txt", content="x")

    assert (await world.ok("get_file_link", path="a.txt"))["link"] == "/files/ws-1/a.txt"
    for tool, arguments in (("list_files", {}), ("copy_from_workspace", {"src": "a", "dst": "a"})):
        assert await world.refused(tool, at=None, **arguments) == ("bad-request", "this run has no workspace; pass workspace_id")


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("list_files", {}), ("read_file", {"path": "a"}), ("get_file_link", {"path": "a"}), ("write_file", {"path": "a", "content": "x"}),
        ("copy_from_workspace", {"src": "a", "dst": "a"}), ("copy_to_workspace", {"src": "a", "dst": "a"}),
        ("move_file", {"src": "a", "dst": "b"}), ("delete_file", {"path": "a"}),
    ],
)
async def test_another_person_s_workspace_reads_as_missing(world: World, tool: str, arguments: dict[str, Any]) -> None:
    theirs = await world.refused(tool, workspace_id="ws-2", **arguments)
    missing = await world.refused(tool, workspace_id="ws-9", **arguments)

    assert theirs[0] == missing[0] == "not-found"
    assert theirs[1] == missing[1].replace("ws-9", "ws-2")


async def test_a_reader_may_read_and_not_change(world: World) -> None:
    (world.root / "a.txt").write_text("x")
    await world.ok("write_file", path="a.txt", content="x")

    assert (await world.ok("read_file", who="bob", path="a.txt"))["content"] == "x"
    for tool, arguments in (
        ("write_file", {"path": "b", "content": "x"}), ("copy_from_workspace", {"src": "a.txt", "dst": "b"}),
        ("copy_to_workspace", {"src": "a.txt", "dst": "b"}), ("move_file", {"src": "a.txt", "dst": "b"}), ("delete_file", {"path": "a.txt"}),
        # Refused before the disk is looked at: what is there is not theirs to know.
        ("copy_from_workspace", {"src": "nowhere", "dst": "b"}), ("copy_to_workspace", {"src": "nowhere", "dst": "b"}),
    ):
        assert (await world.refused(tool, who="bob", **arguments))[0] == "forbidden", tool
    assert not (world.root / "b").exists()


async def test_access_is_asked_again_after_a_revoke(world: World) -> None:
    await world.ok("write_file", path="a.txt", content="x")
    row = await world.sp.get_storage(Workspace).get("ws-1")
    await world.sp.get_storage(Workspace).update(row.model_copy(update={"access": Access(owners=["zoe"])}))

    assert (await world.refused("read_file", path="a.txt"))[0] == "not-found"


async def test_text_is_read_in_pages_of_lines(world: World) -> None:
    text = "".join(f"line {n}\n" for n in range(10)) + "the end"
    await world.ok("write_file", path="a.txt", content=text)

    seen, offset = "", 0
    while offset is not None:
        page = await world.ok("read_file", path="a.txt", offset=offset, limit=4)
        assert (page["offset"], page["size"]) == (offset, len(text))
        assert page["lines"] == len(page["content"].splitlines()) <= 4
        seen, offset = seen + page["content"], page["next_offset"]
    assert seen == text
    assert await world.ok("read_file", path="a.txt", offset=50) == {
        "path": "a.txt", "size": len(text), "offset": 50, "lines": 0, "next_offset": None, "content": "",
    }


async def test_one_answer_never_holds_more_than_the_limit(world: World) -> None:
    """Counted as the model gets it: two bytes for an accent, and two for a quote or the end of a line, which JSON escapes."""
    line = "é\"" * 500 + "\n"
    await world.ok("write_file", path="long.txt", content=line * 100 + '"' * MAX_TEXT + "\nlast\n")
    fit = MAX_TEXT // 2002

    is_error, output = await world.raw("read_file", path="long.txt")
    assert not is_error
    assert MAX_TEXT - 2002 < len(output.encode()) < 50 * 1024
    first = json.loads(output)
    assert first["content"] == line * fit
    assert first["next_offset"] == first["lines"] == fit
    assert "line_cut" not in first
    cut = await world.ok("read_file", path="long.txt", offset=100)
    assert (cut["content"], cut["lines"], cut["next_offset"], cut["line_cut"]) == ('"' * (MAX_TEXT // 2), 1, 101, True)
    assert (await world.ok("read_file", path="long.txt", offset=101))["content"] == "last\n"


async def test_the_lines_of_many_short_ones_fit_too(world: World) -> None:
    await world.ok("write_file", path="short.txt", content="\n" * 60_000)

    is_error, output = await world.raw("read_file", path="short.txt", limit=5000)

    assert not is_error
    assert json.loads(output)["lines"] == 5000
    assert len(output.encode()) < 50 * 1024


async def test_lines_and_letters_may_lie_across_two_pieces_of_the_stream() -> None:
    data = "één\ntwo\n\nfour".encode()

    async def pieces(size: int) -> AsyncIterator[bytes]:
        for start in range(0, len(data), size):
            yield data[start:start + size]

    for size in range(1, len(data) + 1):
        assert await stored_files._text_page(pieces(size), 0, 2) == ("één\ntwo\n", 2, 2)
        assert await stored_files._text_page(pieces(size), 2, 9) == ("\nfour", 2, None)
        assert await stored_files._text_page(pieces(size), 0, 4) == (data.decode(), 4, None)


@pytest.mark.parametrize("data", [b"%PDF-1.7\n\xe2\xe3\xcf\xd3\n", b"a\0b", b"cut off \xc3"])
async def test_a_file_that_is_not_text_says_what_it_is_and_what_to_do(world: World, data: bytes) -> None:
    (world.root / "may.pdf").write_bytes(data)
    await world.ok("copy_from_workspace", src="may.pdf", dst="may.pdf")

    kind, message = await world.refused("read_file", path="may.pdf")

    assert kind == "bad-request"
    assert f"application/pdf of {len(data)} bytes" in message
    assert "copy_to_workspace" in message


async def test_a_file_is_copied_both_ways_without_its_bytes_in_the_answer(world: World) -> None:
    data = bytes(range(256)) * 9000
    (world.root / "out").mkdir()
    (world.root / "out/a.bin").write_bytes(data)

    is_error, output = await world.raw("copy_from_workspace", src="./out/a.bin", dst="keep/a.bin")
    assert not is_error
    assert (json.loads(output)["size"], json.loads(output)["link"]) == (len(data), "/files/ws-1/keep/a.bin")
    assert len(output) < 500

    assert await world.ok("copy_to_workspace", src="keep/a.bin", dst="in/b.bin") == {"path": "in/b.bin", "size": len(data)}
    assert (world.root / "in/b.bin").read_bytes() == data


@pytest.mark.parametrize(("src", "dst", "expected"), [
    ("out", "keep", ["keep/a.txt", "keep/deep/b.txt"]),
    ("./out/", "keep/", ["keep/a.txt", "keep/deep/b.txt"]),
    ("out/deep", "", ["b.txt"]),
    (".", "all", ["all/out/a.txt", "all/out/deep/b.txt"]),
])
async def test_a_folder_keeps_its_shape_and_leaves_out_what_is_primer_s_own(world: World, src: str, dst: str, expected: list[str]) -> None:
    for path in ("out/a.txt", "out/deep/b.txt", ".tmp/x.txt"):
        (world.root / path).parent.mkdir(parents=True, exist_ok=True)
        (world.root / path).write_text(path)
    assert (world.root / ".state").is_dir()

    copied = await world.ok("copy_from_workspace", src=src, dst=dst)

    listed = [row["path"] for row in (await world.ok("list_files", recursive=True))["files"]]
    assert [path for path in listed if path in expected] == expected
    assert not [path for path in listed if ".state" in path or ".tmp" in path]
    assert copied == {"copied": len(listed), "failed": []}


@pytest.mark.parametrize("src", [".state", ".state/session.json", ".tmp"])
async def test_primer_s_own_files_are_not_copied(world: World, src: str) -> None:
    kind, message = await world.refused("copy_from_workspace", src=src, dst="x")

    assert (kind, message) == ("bad-request", f"{src!r} is inside primer's own files")


async def test_a_folder_copy_goes_on_when_one_file_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("a.txt", "b.txt", "c.txt"):
        (world.root / "out").mkdir(exist_ok=True)
        (world.root / "out" / name).write_text(name)
    await world.ok("write_file", path="keep/b.txt/under", content="a folder where the file should go")

    answer = await world.ok("copy_from_workspace", src="out", dst="keep")

    assert answer == {"copied": 2, "failed": [{"path": "out/b.txt", "reason": "'keep/b.txt' is a folder"}]}

    (world.root / "in/a.txt").mkdir(parents=True)
    answer = await world.ok("copy_to_workspace", src="keep", dst="in/")
    assert answer["copied"] == 2
    assert [failed["path"] for failed in answer["failed"]] == ["keep/a.txt"]
    assert (world.root / "in/b.txt/under").read_text() == "a folder where the file should go"
    assert (world.root / "in/c.txt").read_text() == "c.txt"


async def test_only_so_many_failures_are_named(world: World) -> None:
    (world.root / "out").mkdir()
    for n in range(MAX_FAILED + 3):
        (world.root / "out" / f"{n:03}").write_text("x")
    await world.ok("write_file", path="keep", content="a file where the folder should go")

    answer = await world.ok("copy_from_workspace", src="out", dst="keep")

    assert (answer["copied"], len(answer["failed"]), answer["failed_total"]) == (0, MAX_FAILED, MAX_FAILED + 3)


@pytest.mark.parametrize("error", [WorkspaceUnreachableError("no answer"), MachineOfflineError("mac", last_seen_at=None)])
async def test_a_machine_that_is_away_ends_the_copy_of_a_folder(
    world: World, monkeypatch: pytest.MonkeyPatch, error: PrimerError,
) -> None:
    (world.root / "out").mkdir()
    for name in ("a", "b"):
        (world.root / "out" / name).write_text("x")
    tried: list[str] = []

    async def away(path: str) -> AsyncIterator[bytes]:
        tried.append(path)
        raise error
        yield b""

    monkeypatch.setattr(world.disk, "read_file_stream", away)

    assert await world.refused("copy_from_workspace", src="out", dst="keep") == ("unavailable", error.message)
    assert len(tried) == 1


async def test_what_has_to_be_set_right_before_the_disk_can_be_used_is_said(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def get_workspace(_workspace_id: str) -> None:
        raise ConfigError("share the secret again")

    monkeypatch.setattr(world.disks, "get_workspace", get_workspace)

    assert await world.refused("copy_to_workspace", src="a", dst="b") == ("bad-request", "share the secret again")


async def test_a_failure_nobody_foresaw_is_one_failure_of_the_folder(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """What a container refuses is said in its words. The words of the store can name the server's own folders, so they are not."""
    (world.root / "out").mkdir()
    for name in ("a", "b", "c"):
        (world.root / "out" / name).write_text("x")
    read = world.disk.read_file_stream

    async def failing(path: str) -> AsyncIterator[bytes]:
        if path == "out/a":
            raise RuntimeOpError("EACCES", "Path escapes workspace root: 'out/a'")
        if path == "out/b":
            raise OSError(28, "No space left on device", "/srv/primer/objects/ab/12")
        async for chunk in read(path):
            yield chunk

    monkeypatch.setattr(world.disk, "read_file_stream", failing)

    assert await world.ok("copy_from_workspace", src="out", dst="keep") == {"copied": 1, "failed": [
        {"path": "out/a", "reason": "Path escapes workspace root: 'out/a'"},
        {"path": "out/b", "reason": "the store of this primer failed; its log says why"},
    ]}
    assert await world.refused("copy_from_workspace", src="out/a", dst="keep/a") == ("bad-request", "Path escapes workspace root: 'out/a'")


async def test_a_container_s_links_and_primer_s_own_files_are_left_out(world: World, tmp_path: Path) -> None:
    root = tmp_path / "container"
    for path in ("out/a.txt", ".state/sessions/s1/messages.jsonl"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(path)
    (root / "out/log.jsonl").symlink_to("../.state/sessions/s1/messages.jsonl")
    (root / "loop").symlink_to(".")
    world.disks.workspace = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=WorkspaceTemplate(description="", provider_id="p", backend=ContainerTemplateConfig(image="python:3.13")),
        sandbox=FakeSandbox(root=root), backend_kind="container", runtime_meta=WorkspaceRuntimeMeta(url="ws://ws", token="t"),
    )

    assert await world.ok("copy_from_workspace", src="out", dst="one") == {"copied": 1, "failed": []}
    assert (await world.ok("copy_from_workspace", src="loop", dst="two"))["failed"] == []
    assert await world.refused("copy_from_workspace", src="out/log.jsonl", dst="log") == (
        "bad-request", "'out/log.jsonl' is inside primer's own files",
    )

    listed = [row["path"] for row in (await world.ok("list_files", recursive=True))["files"]]
    assert {"one/a.txt", "two/out/a.txt"} <= set(listed)
    assert not [path for path in listed if ".state" in path or ".tmp" in path or "log" in path]


async def test_nothing_to_copy_is_said(world: World) -> None:
    assert (await world.refused("copy_from_workspace", src="nowhere", dst="x"))[0] == "not-found"
    assert await world.refused("copy_to_workspace", src="nowhere", dst="x") == (
        "not-found", "There is no stored file or folder at 'nowhere'",
    )


async def test_a_file_that_lands_on_the_disk_wakes_who_watches_it(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    woken: list[tuple[str, str]] = []

    async def wake(*, workspace_id: str, path: str, **_: Any) -> None:
        woken.append((workspace_id, path))

    monkeypatch.setattr(stored_files, "wake_watchers_best_effort", wake)
    await world.ok("write_file", path="keep/a.txt", content="x")

    await world.ok("copy_to_workspace", src="keep/a.txt", dst="one.txt")
    await world.ok("copy_to_workspace", src="keep", dst="in")
    await world.refused("copy_to_workspace", src="keep/a.txt", dst="../out")

    assert woken == [("ws-1", "one.txt"), ("ws-1", "in/a.txt")]


async def test_every_description_is_short(world: World) -> None:
    tools = [tool async for tool in world.tools.list_tools()]

    assert len(tools) == 8
    assert not [tool.id for tool in tools if len(tool.description) > 2000]
    assert {tool.required_role for tool in tools} == {"user"}
