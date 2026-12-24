"""A folder that can be passed through but not listed (0o111, 0o311) stops only what has to list it."""

from __future__ import annotations

import importlib.util
import os
import sys
from types import SimpleNamespace

import pytest

from primer.model.except_ import BadRequestError, NotFoundError
from primer.model.workspace import ResourceLimits, WorkspaceTemplate
from primer.workspace import LocalWorkspace
from primer.workspace.local import rooted
from primer.workspace.local.tools import Edit, EditArgs, Ls, LsArgs, Read, ReadArgs, Write, WriteArgs

# Root is not held back by folder permissions.
async def _was_read_true(path: str) -> bool:
    return True
pytestmark = pytest.mark.skipif(
    os.open not in os.supports_dir_fd or os.geteuid() == 0, reason="needs openat and a user that permissions apply to",
)


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(session=SimpleNamespace(was_read=_was_read_true, mark_read=lambda p: None))


@pytest.fixture
async def ws(tmp_path):
    root = tmp_path / "ws"
    (root / "d").mkdir(parents=True)
    (root / "d" / "f").write_text("inside\n")
    template = WorkspaceTemplate(id="dev", description="d", provider_id="local-1", resources=ResourceLimits())
    workspace = await LocalWorkspace.materialise(workspace_id="ws-1", root=root, template=template, env={})
    yield workspace
    (root / "d").chmod(0o755)


async def test_reading_below_a_folder_that_cannot_be_listed(ws) -> None:
    (ws.root / "d").chmod(0o111)

    assert await ws.read_file("d/f") == b"inside\n"
    assert await ws.read_file_tail("d/f", 100) == (b"inside\n", True)
    assert (await ws.file_info("d/f")).size_bytes == 7
    assert "inside" in (await Read(ws.root).execute(ReadArgs(path="d/f"), _ctx())).output
    with pytest.raises(NotFoundError):
        await ws.delete_file("d/missing")


async def test_writing_below_a_folder_that_cannot_be_listed(ws) -> None:
    (ws.root / "d").chmod(0o311)

    await ws.write_file("d/routed", b"1")
    await Write(ws.root).execute(WriteArgs(path="d/tooled", content="2"), _ctx())
    await Edit(ws.root).execute(EditArgs(path="d/tooled", old_string="2", new_string="3"), _ctx())
    await ws.make_dir("d/sub")
    await ws.move_file("d/routed", "d/moved")
    await ws.delete_file("d/f")

    (ws.root / "d").chmod(0o755)
    assert sorted(p.name for p in (ws.root / "d").iterdir()) == ["moved", "sub", "tooled"]
    assert (ws.root / "d" / "moved").read_text() == "1" and (ws.root / "d" / "tooled").read_text() == "3"


@pytest.mark.parametrize("through", ["list_files", "list_files_recursive", "ls_tool"])
async def test_listing_it_is_refused_in_words(ws, through) -> None:
    (ws.root / "d").chmod(0o111)

    with pytest.raises(BadRequestError, match="cannot list 'd': Permission denied"):
        if through == "ls_tool":
            await Ls(ws.root).execute(LsArgs(path="d"), _ctx())
        else:
            await ws.list_files("d", recursive=through == "list_files_recursive")


async def test_a_listing_from_above_names_the_folder_and_skips_what_is_in_it(ws) -> None:
    (ws.root / "d").chmod(0o111)

    listed = [entry.path for entry in await ws.list_files(".", recursive=True, skip_reserved=True)]
    shown = (await Ls(ws.root).execute(LsArgs(path=".", recursive=True), _ctx())).output

    assert "d" in listed and "d/f" not in listed
    assert any(line.endswith(" d") for line in shown.splitlines()) and "d/f" not in shown


@pytest.mark.parametrize("op", ["write", "delete", "move"])
async def test_what_a_folder_without_write_permission_refuses_is_a_bad_request(ws, op) -> None:
    (ws.root / "d").chmod(0o111)

    with pytest.raises(BadRequestError, match="Permission denied"):
        if op == "write":
            await ws.write_file("d/new", b"1")
        elif op == "delete":
            await ws.delete_file("d/f")
        else:
            await ws.move_file("d/f", "out")


@pytest.mark.parametrize("op", ["info", "read", "list", "write", "delete", "move_out", "move_in"])
async def test_what_a_folder_without_search_permission_refuses_is_a_bad_request(ws, op) -> None:
    (ws.root / "mine").write_text("1")
    (ws.root / "d").chmod(0o666)

    with pytest.raises(BadRequestError, match="Permission denied"):
        if op == "info":
            await ws.file_info("d/f")
        elif op == "read":
            await ws.read_file("d/f")
        elif op == "list":
            await ws.list_files("d/sub")
        elif op == "write":
            await ws.write_file("d/new", b"1")
        elif op == "delete":
            await ws.delete_file("d/f")
        elif op == "move_out":
            await ws.move_file("d/f", "out")
        else:
            await ws.move_file("mine", "d/new")


@pytest.mark.parametrize("mode", [0o111, 0o311])
async def test_a_link_in_such_a_folder_is_still_refused(ws, tmp_path, mode) -> None:
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "f").write_text("outside")
    (ws.root / "d" / "up").symlink_to(tmp_path / "outside")
    (ws.root / "d").chmod(mode)

    with pytest.raises(rooted.Refused):
        rooted.read_bytes(ws.root.resolve(), "d/up/f")
    with pytest.raises(rooted.Refused):
        rooted.write(ws.root.resolve(), "d/up/made", b"x")

    assert [p.name for p in (tmp_path / "outside").iterdir()] == ["f"]


@pytest.mark.skipif(sys.platform != "darwin", reason="the flag is macOS's")
def test_a_python_that_does_not_name_the_search_flag_still_passes_through(tmp_path, monkeypatch) -> None:
    """python.org's macOS build is made with an older SDK and has no ``os.O_SEARCH``; the kernel knows it all the same."""
    monkeypatch.delattr(os, "O_SEARCH", raising=False)
    spec = importlib.util.spec_from_file_location("rooted_without_o_search", rooted.__file__)
    bare = importlib.util.module_from_spec(spec)  # a copy of its own: the real module stays as it is
    spec.loader.exec_module(bare)
    root = (tmp_path / "ws").resolve()
    (root / "d").mkdir(parents=True)
    (root / "d" / "f").write_text("inside\n")
    (root / "d").chmod(0o311)

    try:
        assert bare.read_bytes(root, "d/f") == b"inside\n"
        bare.write(root, "d/made", b"x")
    finally:
        (root / "d").chmod(0o755)

    assert (root / "d" / "made").read_bytes() == b"x"
