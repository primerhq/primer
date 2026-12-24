"""What the file operations promise on every system, and that Windows would break if a detail were missed."""

from __future__ import annotations

import base64
import hashlib
import os
import pathlib

import pytest

from primer_runtime import ops
from primer_runtime.locks import WorkspaceLockTable
from primer_runtime.paths import to_wire
from primer_runtime.protocol import ErrorCode

CRLF = b"one\r\ntwo\r\n\x1athree\n"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


async def read(root: pathlib.Path, path: pathlib.Path) -> bytes:
    result = await ops.read_file({"path": to_wire(path)}, str(root))
    return base64.b64decode(result["content_b64"])


async def test_a_file_with_windows_line_ends_comes_back_byte_for_byte(tmp_path: pathlib.Path) -> None:
    (tmp_path / "a.txt").write_bytes(CRLF)

    assert await read(tmp_path, tmp_path / "a.txt") == CRLF


async def test_append_line_keeps_the_bytes_and_returns_the_true_offset(tmp_path: pathlib.Path) -> None:
    log = tmp_path / "log"
    log.write_bytes(b"old\r\n")

    result = await ops.append_line({"path": to_wire(log), "line_b64": b64(b"new\n")}, str(tmp_path), WorkspaceLockTable())

    assert log.read_bytes() == b"old\r\nnew\n"
    assert result["byte_offset"] == len(b"old\r\nnew\n")


async def test_write_file_cas_compares_the_bytes_on_disk(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "a.txt"
    target.write_bytes(CRLF)

    result = await ops.write_file_cas(
        {"path": to_wire(target), "expected_sha256": hashlib.sha256(CRLF).hexdigest(), "content_b64": b64(b"x\r\n")},
        str(tmp_path),
        WorkspaceLockTable(),
    )

    assert result == {"applied": True}
    assert target.read_bytes() == b"x\r\n"


async def test_search_sees_the_line_ends_of_the_file(tmp_path: pathlib.Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"one\r\ntwo\r\n")

    result = await ops.search(
        {"path": to_wire(tmp_path), "pattern": "one\r\ntwo", "multiline": True, "output_mode": "count"}, str(tmp_path)
    )

    assert result["lines"] == ["a.txt:1"]


@pytest.mark.parametrize("windows", [False, True], ids=["unix rules", "windows rules"])
async def test_a_failed_write_leaves_no_temporary_file_where_modes_cannot_be_set(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    def refused(*args: object) -> None:  # as some network and FUSE mounts answer
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(ops, "WINDOWS", windows)
    monkeypatch.setattr(os, "chmod", refused)

    with pytest.raises(PermissionError):
        ops._atomic_write_bytes(tmp_path / "a.txt", b"x", None)

    assert list(tmp_path.iterdir()) == []


async def test_a_link_swapped_in_after_the_check_is_not_followed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"not yours")
    link = root / "a.txt"
    link.symlink_to(outside)
    monkeypatch.setattr(ops, "_resolve_safe", lambda raw_path, workspace_root: link)  # as if swapped in just now

    with pytest.raises(ops.OpError) as refused:
        await ops.read_file({"path": "a.txt"}, str(root))
    assert refused.value.code == ErrorCode.EACCES
    with pytest.raises(ops.OpError) as refused_write:
        await ops.write_file_cas(
            {"path": "a.txt", "expected_sha256": hashlib.sha256(b"not yours").hexdigest(), "content_b64": b64(b"mine")},
            str(root),
            WorkspaceLockTable(),
        )
    assert refused_write.value.code == ErrorCode.EACCES
    assert outside.read_bytes() == b"not yours"
