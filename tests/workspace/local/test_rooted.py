"""The server's file helper: nothing below a workspace root is followed, whatever the last part or a folder above is."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from primer.workspace.local import rooted

pytestmark = pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="needs openat")

_SECRET = b"outside\n"


@pytest.fixture
def world(tmp_path: Path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    (root / "d").mkdir(parents=True)
    (outside / "d").mkdir(parents=True)
    (outside / "victim").write_bytes(_SECRET)
    (outside / "d" / "victim").write_bytes(_SECRET)
    (root / "last").symlink_to(outside / "victim")
    (root / "above").symlink_to(outside / "d")
    return root, outside


def _snapshot(outside: Path) -> dict[str, bytes | None]:
    return {str(p.relative_to(outside)): (p.read_bytes() if p.is_file() else None) for p in sorted(outside.rglob("*"))}


_OPERATIONS = {
    "read": lambda root, path: rooted.read_bytes(root, path),
    "append": lambda root, path: rooted.append(root, path, b"x"),
    "open_write": lambda root, path: os.close(rooted.open_file(root, path, os.O_WRONLY | os.O_CREAT)),
}
_FOLDER_OPERATIONS = {
    **_OPERATIONS,
    "write": lambda root, path: rooted.write(root, path, b"x"),
    "makedirs": lambda root, path: rooted.makedirs(root, path),
    "mkdir": lambda root, path: rooted.makedirs(root, path, exist_ok=False),
    "unlink": lambda root, path: rooted.unlink(root, path),
    "rmdir": lambda root, path: rooted.rmdir(root, path),
    "rmtree": lambda root, path: rooted.rmtree(root, path),
    "lstat": lambda root, path: rooted.lstat(root, path),
    "listdir": lambda root, path: rooted.listdir(root, path),
    "rename_from": lambda root, path: rooted.rename(root, path, "taken"),
    "rename_to": lambda root, path: rooted.rename(root, "mine", path),
}


@pytest.mark.parametrize("operation", sorted(_OPERATIONS))
def test_a_link_as_the_last_part_is_refused(world, operation) -> None:
    root, outside = world
    before = _snapshot(outside)

    with pytest.raises(rooted.Refused):
        _OPERATIONS[operation](root, "last")

    assert _snapshot(outside) == before


@pytest.mark.parametrize("operation", sorted(_FOLDER_OPERATIONS))
def test_a_link_as_a_folder_above_is_refused(world, operation) -> None:
    root, outside = world
    (root / "mine").write_bytes(b"inside")
    before = _snapshot(outside)

    with pytest.raises(rooted.Refused):
        _FOLDER_OPERATIONS[operation](root, "above/victim")

    assert _snapshot(outside) == before
    assert (root / "mine").read_bytes() == b"inside"


def test_write_replaces_a_link_and_keeps_the_mode_of_a_file(world) -> None:
    root, outside = world
    before = _snapshot(outside)

    rooted.write(root, "last", b"new")
    (root / "run").write_bytes(b"old")
    (root / "run").chmod(0o750)
    rooted.write(root, "run", b"new")
    rooted.write(root, "d/made", b"new", mode=0o600)

    assert _snapshot(outside) == before
    assert not (root / "last").is_symlink() and (root / "last").read_bytes() == b"new"
    assert stat.S_IMODE((root / "run").stat().st_mode) == 0o750
    assert stat.S_IMODE((root / "d" / "made").stat().st_mode) == 0o600
    assert sorted(p.name for p in root.iterdir()) == ["above", "d", "last", "run"], "no temp file is left"


def test_an_absolute_path_is_taken_under_the_root_as_written_or_resolved(world, tmp_path) -> None:
    root, outside = world
    (root / "d" / "f").write_bytes(b"inside")
    linked = tmp_path / "linked-root"
    linked.symlink_to(root)

    assert rooted.read_bytes(linked, linked / "d" / "f") == b"inside"
    assert rooted.read_bytes(linked, root.resolve() / "d" / "f") == b"inside"
    assert rooted.lstat(root, root) is not None
    for elsewhere in (outside / "victim", tmp_path / "rooted-not" / "f"):
        with pytest.raises(ValueError):
            rooted.read_bytes(root, elsewhere)


def test_removing_a_link_removes_the_link_only(world) -> None:
    root, outside = world
    before = _snapshot(outside)

    rooted.rmtree(root, "above")
    rooted.unlink(root, "last")

    assert _snapshot(outside) == before
    assert sorted(p.name for p in root.iterdir()) == ["d"]


def test_drop_link_leaves_a_real_folder_alone(world) -> None:
    root, _ = world

    rooted.drop_link(root, "above")
    rooted.drop_link(root, "d")
    rooted.drop_link(root, "absent/entry")
    rooted.drop_link(root, ".")

    assert sorted(p.name for p in root.iterdir()) == ["d", "last"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
@pytest.mark.parametrize("flags", [os.O_RDONLY, os.O_WRONLY, os.O_RDWR | os.O_APPEND])
def test_a_fifo_is_refused_without_blocking(world, flags) -> None:
    root, _ = world
    os.mkfifo(root / "pipe")

    with pytest.raises(rooted.Refused):
        rooted.open_file(root, "pipe", flags)


def test_missing_and_wrong_kinds_keep_their_own_errors(world) -> None:
    root, _ = world
    (root / "file").write_bytes(b"x")

    assert rooted.lstat(root, "nope/deeper") is None
    assert rooted.lstat(root, "file/below") is None
    assert stat.S_ISDIR(rooted.lstat(root, ".").st_mode)
    with pytest.raises(FileNotFoundError):
        rooted.read_bytes(root, "nope")
    with pytest.raises(IsADirectoryError):
        rooted.read_bytes(root, "d")
    with pytest.raises(IsADirectoryError):
        rooted.read_bytes(root, ".")


@pytest.mark.parametrize("path", ["../outside/victim", "d/../../outside/victim"])
def test_a_path_with_dot_dot_is_not_taken(world, path) -> None:
    root, outside = world
    before = _snapshot(outside)

    with pytest.raises(ValueError):
        rooted.write(root, path, b"x")

    assert _snapshot(outside) == before


def test_the_root_itself_may_be_a_link(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "root").symlink_to(tmp_path / "real")

    rooted.write(tmp_path / "root", "a/b", b"x")
    rooted.append(tmp_path / "root", tmp_path / "root" / "a" / "b", b"y")

    assert (tmp_path / "real" / "a" / "b").read_bytes() == b"xy"
    assert rooted.read_bytes(tmp_path / "root", (tmp_path / "real" / "a" / "b")) == b"xy"


#: Another process (as a workspace's command is): swaps the folder and a link, in one step, until it is stopped.
_SWAPPER = """
import ctypes, sys, time
libc = ctypes.CDLL(None)
while True:
    if sys.platform == "darwin":
        libc.renamex_np(b"d", b"d.lnk", 2)
    else:
        libc.renameat2(-100, b"d", -100, b"d.lnk", 2)
    time.sleep(0.0005)
"""


@pytest.mark.skipif(not sys.platform.startswith(("darwin", "linux")), reason="needs an atomic exchange of two names")
@pytest.mark.parametrize("kind", ["append", "write"])
def test_a_folder_swapped_for_a_link_while_writing_lets_nothing_out(world, kind) -> None:
    root, outside = world
    (root / "d" / "victim").write_bytes(b"inside")
    (root / "d.lnk").symlink_to(outside / "d")
    before = _snapshot(outside)
    swapper = subprocess.Popen([sys.executable, "-c", _SWAPPER], cwd=root)
    refused = done = 0
    deadline = time.monotonic() + 20
    try:
        while (done < 500 or refused < 50) and time.monotonic() < deadline:
            try:
                getattr(rooted, kind)(root, "d/victim", b"x")
                done += 1
            except (rooted.Refused, NotADirectoryError):  # the link, or it was swapped back before it was named
                refused += 1
            except OSError:
                pass  # the folder moved under the call (the platform's own error for that)
        assert swapper.poll() is None, "the swapper stopped early"
    finally:
        swapper.kill()
        swapper.wait(timeout=30)

    assert done and refused, f"the race was not exercised: {done} done, {refused} refused"
    assert _snapshot(outside) == before


# ---- many files, folder by folder: the last folder stays open ----------------------------------------------------------------


def _two_folders(root: Path) -> None:
    for folder in ("d", "e"):
        (root / folder).mkdir(exist_ok=True)
        for name in ("a", "b"):
            (root / folder / name).write_bytes(f"inside {folder}/{name}".encode())


def _replace_by_link(folder: Path, target: Path) -> None:
    folder.rename(folder.with_name(folder.name + ".was"))
    folder.symlink_to(target)


def _read(files, path: str) -> bytes:
    with files.open_read(path) as handle:
        return handle.read()


def test_a_link_in_place_of_the_held_folder_is_not_followed_for_its_next_file(world) -> None:
    root, outside = world
    _two_folders(root)
    (outside / "d" / "b").write_bytes(_SECRET)

    with rooted.LastFolder(root) as files:
        assert _read(files, "d/a") == b"inside d/a"
        _replace_by_link(root / "d", outside / "d")

        assert _read(files, "d/b") == b"inside d/b"
        assert files.lstat("d/b").st_size == len(b"inside d/b")


def test_a_link_in_place_of_the_next_folder_is_refused(world) -> None:
    root, outside = world
    _two_folders(root)
    (outside / "d" / "a").write_bytes(_SECRET)

    with rooted.LastFolder(root) as files:
        assert _read(files, "d/a") == b"inside d/a"
        _replace_by_link(root / "e", outside / "d")
        with pytest.raises(rooted.Refused):
            _read(files, "e/a")
        with pytest.raises(rooted.Refused):
            files.lstat("e/a")

        # and going back to the first folder walks to it again: a link there is refused too
        _replace_by_link(root / "d", outside / "d")
        with pytest.raises(rooted.Refused):
            _read(files, "d/a")


def test_a_link_or_a_fifo_as_the_file_itself_is_refused(world) -> None:
    root, _ = world
    os.mkfifo(root / "pipe")

    with rooted.LastFolder(root) as files:
        for name in ("last", "pipe"):
            with pytest.raises(rooted.Refused):
                files.open_read(name)
        assert files.lstat("missing") is None and files.lstat("gone/file") is None
        assert files.lstat(".") is not None


def test_files_of_one_folder_cost_one_open_each(world, monkeypatch) -> None:
    root, _ = world
    _two_folders(root)
    opened: list[str] = []
    real = os.open
    monkeypatch.setattr(os, "open", lambda name, *args, **kwargs: (opened.append(name), real(name, *args, **kwargs))[1])

    with rooted.LastFolder(root) as files:
        for path in ("d/a", "d/b", "e/a", "e/b"):
            files.lstat(path)
            _read(files, path)

    # the root and the folder for each of the two folders, then one open for each file
    assert len(opened) == 8


def test_every_descriptor_is_closed_after_an_error_in_the_middle(world) -> None:
    root, _ = world
    _two_folders(root)
    before = len(os.listdir("/dev/fd"))

    with pytest.raises(rooted.Refused), rooted.LastFolder(root) as files:
        _read(files, "d/a")
        _read(files, "e/a")
        _read(files, "above/victim")

    assert len(os.listdir("/dev/fd")) == before
