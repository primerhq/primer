"""The file operations on Windows: wire paths, names, files other programs hold, junctions, case and git."""

from __future__ import annotations

import asyncio
import base64
import os
import pathlib
import subprocess
import sys
from collections.abc import AsyncIterator
from typing import IO

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from primer_runtime import ops, watch
from primer_runtime.locks import WorkspaceLockTable
from primer_runtime.paths import to_wire
from primer_runtime.protocol import PROTOCOL_VERSION, ErrorCode
from primer_runtime.server import build_app

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows behaviour")


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture
def root(tmp_path: pathlib.Path) -> pathlib.Path:
    """A workspace with a space and an accent in its name, and room beside it for what must stay outside."""
    workspace = tmp_path / "Jane Do\u00e9"
    workspace.mkdir()
    return workspace


@pytest.fixture
def held(root: pathlib.Path) -> AsyncIterator[IO[bytes]]:
    """A file another program has open."""
    target = root / "held.txt"
    target.write_bytes(b"before")
    with target.open("rb") as handle:
        yield handle


async def put(root: pathlib.Path, path: str, data: bytes = b"new") -> dict:
    return await ops.write_file({"path": path, "content_b64": b64(data)}, str(root), WorkspaceLockTable())


def refusal(raised: pytest.ExceptionInfo[ops.OpError], words: str) -> None:
    assert raised.value.code == ErrorCode.EACCES
    assert words in raised.value.message


# --- paths ---------------------------------------------------------------------------------------------------------


async def test_paths_go_in_and_come_out_in_the_wire_form(root: pathlib.Path) -> None:
    wire = to_wire(root)
    assert wire.startswith("/") and "\\" not in wire and ":" not in wire

    await put(root, f"{wire}/sub/a.txt")

    assert (root / "sub" / "a.txt").read_bytes() == b"new"
    found = (await ops.stat({"path": f"{wire}/sub/a.txt"}, str(root)))["stat"]
    assert found["path"] == f"{wire}/sub/a.txt"
    listed = (await ops.list_dir({"path": "sub"}, str(root)))["entries"]
    assert [entry["path"] for entry in listed] == [f"{wire}/sub/a.txt"]


async def test_a_native_path_is_refused_like_one_outside(root: pathlib.Path) -> None:
    (root / "a.txt").write_bytes(b"x")

    with pytest.raises(ops.OpError) as refused:
        await ops.read_file({"path": str(root / "a.txt")}, str(root))

    refusal(refused, "escapes workspace root")


async def test_a_wire_path_outside_the_workspace_is_refused(root: pathlib.Path) -> None:
    (root.parent / "outside.txt").write_bytes(b"x")

    with pytest.raises(ops.OpError) as refused:
        await ops.read_file({"path": to_wire(root.parent / "outside.txt")}, str(root))

    refusal(refused, "escapes workspace root")


def test_a_watch_pattern_matches_in_any_case_and_with_either_slash() -> None:
    assert watch._matches_any("C:\\ws\\Sub\\a.txt", ["c:\\WS\\sub"])
    assert watch._matches_any("C:\\ws\\Sub\\a.txt", ["C:/ws/Sub/a.txt"])
    assert not watch._matches_any("C:\\ws\\Subway\\a.txt", ["C:\\ws\\Sub"])


# --- the server ----------------------------------------------------------------------------------------------------


async def ask(root: str, op: str, args: dict) -> dict:
    """One request against a served runtime, after the hello."""
    server = TestServer(build_app(token="t", workspace_root=root))
    await server.start_server()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(server.make_url("/"), headers={"Authorization": "Bearer t"}) as ws:
                await ws.send_json({"req_id": 0, "op": "hello", "args": {"protocol": PROTOCOL_VERSION}})
                assert (await ws.receive_json(timeout=10))["ok"] is True
                await ws.send_json({"req_id": 1, "op": op, "args": args})
                return await ws.receive_json(timeout=10)
    finally:
        await server.close()


async def test_the_server_starts_on_a_wire_root(root: pathlib.Path) -> None:
    answer = await ask(to_wire(root), "stat", {"path": "."})

    assert answer["result"]["stat"]["path"] == to_wire(root)
    assert (root / ".runtime.ready").exists()


async def test_there_is_no_terminal(root: pathlib.Path) -> None:
    answer = await ask(str(root), "pty_open", {"cols": 80, "rows": 24})

    assert answer["ok"] is False
    assert answer["error"]["code"] == ErrorCode.EUNSUPPORTED
    assert answer["error"]["message"] == "Workspaces on Windows have no terminal yet"


# --- names ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["nul", "aux.txt", "a.txt.", "a.txt:x", "sub./b"])
async def test_a_name_windows_treats_in_its_own_way_is_not_written(root: pathlib.Path, name: str) -> None:
    (root / "a.txt").write_bytes(b"kept")
    args = {"path": name, "content_b64": b64(b"lost"), "line_b64": b64(b"lost"), "expected_sha256": "0" * 64}

    for op in (ops.write_file, ops.append_line, ops.write_file_cas):
        with pytest.raises(ops.OpError) as refused:
            await op(args, str(root), WorkspaceLockTable())
        refusal(refused, "Windows cannot store")

    assert os.listdir(root) == ["a.txt"]
    assert (root / "a.txt").read_bytes() == b"kept"


async def test_a_state_commit_refuses_such_a_name_and_writes_nothing(root: pathlib.Path) -> None:
    with pytest.raises(ops.OpError) as refused:
        await ops.state_commit({"files": {"ok.txt": b64(b"1"), "nul": b64(b"2")}, "message": "m"}, str(root))

    refusal(refused, "Windows cannot store")
    assert not (root / ".state" / "ok.txt").exists()


# --- a file another program holds ----------------------------------------------------------------------------------


async def test_a_write_waits_for_the_other_program_to_let_go(
    root: pathlib.Path, held: IO[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ops._time, "sleep", lambda seconds: held.close())  # it lets go while we wait

    await put(root, "held.txt")

    assert (root / "held.txt").read_bytes() == b"new"


async def test_a_delete_waits_for_the_other_program_to_let_go(
    root: pathlib.Path, held: IO[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ops._time, "sleep", lambda seconds: held.close())

    await ops.delete({"path": "held.txt"}, str(root), WorkspaceLockTable())

    assert not (root / "held.txt").exists()


@pytest.mark.parametrize("op", ["write", "delete"])
async def test_a_file_that_stays_held_is_reported_and_left_as_it_was(
    root: pathlib.Path, held: IO[bytes], monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    monkeypatch.setattr(ops, "_IN_USE_WAIT_S", 0.0)

    with pytest.raises(ops.OpError) as refused:
        if op == "write":
            await put(root, "held.txt")
        else:
            await ops.delete({"path": "held.txt"}, str(root), WorkspaceLockTable())

    refusal(refused, "Another program has this file open")
    assert os.listdir(root) == ["held.txt"]
    assert (root / "held.txt").read_bytes() == b"before"


async def test_a_read_only_file_is_not_reported_as_held(root: pathlib.Path) -> None:
    target = root / "fixed.txt"
    target.write_bytes(b"before")
    target.chmod(0o444)

    with pytest.raises(ops.OpError) as refused:
        await put(root, "fixed.txt")

    refusal(refused, "Permission denied")
    assert os.listdir(root) == ["fixed.txt"]  # the temporary file was read-only too, and is gone
    assert target.read_bytes() == b"before"


# --- junctions -----------------------------------------------------------------------------------------------------


@pytest.fixture
def junction(root: pathlib.Path) -> pathlib.Path:
    """``<workspace>/door`` leads to a folder outside the workspace. Making a junction needs no rights."""
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"needle")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "door"), str(outside)], check=True, capture_output=True)
    return root / "door"


async def test_a_junction_that_leads_outside_is_refused(root: pathlib.Path, junction: pathlib.Path) -> None:
    for path in ("door/secret.txt", "door"):
        with pytest.raises(ops.OpError) as refused:
            await ops.stat({"path": path}, str(root))
        refusal(refused, "escapes workspace root")


async def test_walk_and_search_do_not_go_through_a_junction(root: pathlib.Path, junction: pathlib.Path) -> None:
    walked = await ops.walk({"path": "."}, str(root))
    searched = await ops.search({"path": ".", "pattern": "needle"}, str(root))

    assert [(entry["path"], entry["is_dir"]) for entry in walked["entries"]] == [("door", False)]
    assert searched["lines"] == []


async def test_delete_removes_the_junction_not_what_it_leads_to(root: pathlib.Path, junction: pathlib.Path) -> None:
    await ops.delete({"path": "door"}, str(root), WorkspaceLockTable())

    assert not os.path.lexists(junction)
    assert (root.parent / "outside" / "secret.txt").read_bytes() == b"needle"


# --- case ----------------------------------------------------------------------------------------------------------


async def test_two_spellings_of_one_file_are_one_lock() -> None:
    locks = WorkspaceLockTable()
    entered = asyncio.Event()

    async def take_the_other_spelling() -> None:
        async with locks.hold_path("c:\\ws\\a.txt"):
            entered.set()

    async with locks.hold_path("C:\\ws\\A.txt"):
        other = asyncio.create_task(take_the_other_spelling())
        for _ in range(5):
            await asyncio.sleep(0)
        assert not entered.is_set()
    await asyncio.wait_for(other, 5)


async def test_naming_one_file_twice_does_not_wait_for_itself() -> None:
    async def take() -> None:
        locks = WorkspaceLockTable()
        async with locks.hold_paths(["C:\\ws\\A.txt", "c:\\ws\\a.txt"]):
            pass
        async with locks.hold_multi(["C:\\ws", "c:\\WS"], ["C:\\ws\\A.txt", "c:\\ws\\a.txt"]):
            pass

    await asyncio.wait_for(take(), 5)


# --- git -----------------------------------------------------------------------------------------------------------


@pytest.fixture
def turning_line_ends(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A user whose git settings turn line ends around, as Git for Windows sets them when it is installed."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[core]\n\tautocrlf = true\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


def committed(root: pathlib.Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root / ".state"), *args], check=True, capture_output=True).stdout


async def test_a_state_commit_keeps_the_bytes_it_was_given(root: pathlib.Path, turning_line_ends: None) -> None:
    both = b"crlf\r\nlf\n"

    await ops.state_commit({"files": {"a.txt": b64(both)}, "message": "m"}, str(root))

    assert committed(root, "cat-file", "blob", "HEAD:a.txt") == both


async def test_a_state_commit_holds_a_file_with_a_long_path(root: pathlib.Path) -> None:
    name = "/".join(letter * 100 for letter in "xyz") + ".txt"

    await ops.state_commit({"files": {name: b64(b"deep")}, "message": "m"}, str(root))

    assert committed(root, "-c", "core.longpaths=true", "ls-tree", "-r", "--name-only", "HEAD").decode().split() == [name]


async def test_a_watch_on_a_wire_path_reports_wire_paths(root: pathlib.Path) -> None:
    (root / "sub").mkdir()
    server = TestServer(build_app(token="t", workspace_root=str(root)))
    await server.start_server()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(server.make_url("/"), headers={"Authorization": "Bearer t"}) as ws:
                await ws.send_json({"req_id": 0, "op": "hello", "args": {"protocol": PROTOCOL_VERSION}})
                await ws.receive_json(timeout=10)
                await ws.send_json({"req_id": 1, "op": "watch_start", "args": {"paths": [f"{to_wire(root)}/sub"]}})
                assert (await ws.receive_json(timeout=10))["event"] == "watch_open"
                (root / "sub" / "a.txt").write_bytes(b"x")
                change = await ws.receive_json(timeout=10)
                assert change["data"]["path"] == f"{to_wire(root)}/sub/a.txt"
    finally:
        await server.close()
