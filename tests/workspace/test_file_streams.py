"""Files streamed to and from a workspace's disk: the read moves them in pieces of at most ``STREAM_CHUNK``, the write
takes the file whole or not at all.
"""

from __future__ import annotations

import asyncio
import os
import random
import shutil
import stat as stat_mod
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic import SecretStr

import primer.workspace  # noqa: F401  (ToolCallContext model_rebuild)
from primer.int.workspace import STREAM_CHUNK
from primer.model.except_ import BadRequestError, NotFoundError
from primer.model.workspace import (
    ContainerTemplateConfig,
    LocalTemplateConfig,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
)
from primer.workspace.local.backend import LocalWorkspaceBackend
from primer.workspace.runtime.runtime_client import ConnectionLost
from primer.workspace.sandbox import workspace as sandbox_workspace
from primer.workspace.sandbox.workspace import SandboxWorkspace
from tests._support.fake_sandbox import FakeSandbox

#: Sources come in parts of this size, which never line up with ``STREAM_CHUNK``.
_PART = 700_001


def _template() -> WorkspaceTemplate:
    return WorkspaceTemplate(
        description="stream probe", provider_id="local-1", backend=LocalTemplateConfig(),
    )


def _sandbox_template() -> WorkspaceTemplate:
    return WorkspaceTemplate(
        id="t1", provider_id="c1", description="",
        backend=ContainerTemplateConfig(image="python:3.13"),
    )


def _runtime_meta(workspace_id: str = "ws-test") -> WorkspaceRuntimeMeta:
    return WorkspaceRuntimeMeta(url=f"ws://fake/{workspace_id}", token=SecretStr("fake-token"))


@pytest.fixture(params=["local", "sandbox"])
async def ws(request: pytest.FixtureRequest, tmp_path: Path):
    """One workspace per kind, as ``(workspace, root)``: ``root`` is the folder on disk that holds the files.

    The local kind is closed afterwards; the sandbox kind stays open, as the sandbox suite leaves its handles.
    """
    kind = request.param
    if kind == "sandbox":
        if shutil.which("git") is None:
            pytest.skip("git CLI not available on PATH (SandboxStateRepo needs it)")
        sb = FakeSandbox(root=tmp_path)
        handle = await SandboxWorkspace.materialise(
            workspace_id="ws-1", template=_sandbox_template(),
            sandbox=sb, backend_kind="container", runtime_meta=_runtime_meta(),
        )
        yield handle, tmp_path
    else:
        backend = LocalWorkspaceBackend(root=tmp_path / "workspaces")
        handle = await backend.create(_template(), workspace_id="ws-1")
        try:
            yield handle, handle.root
        finally:
            await backend.aclose()


def _files(root: Path) -> dict[str, bytes]:
    """Every file below ``root`` outside the ``.state`` and ``.tmp`` trees, as ``{relative path: bytes}``."""
    out: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative.split("/")[0] in {".state", ".tmp"}:
            continue
        out[relative] = path.read_bytes()
    return out


async def _split(data: bytes) -> AsyncIterator[bytes]:
    """``data`` in parts of ``_PART`` bytes."""
    for start in range(0, len(data), _PART):
        yield data[start:start + _PART]


async def _drain(chunks: AsyncIterator[bytes]) -> list[bytes]:
    return [piece async for piece in chunks]


async def test_a_stream_round_trips_at_every_size(ws) -> None:
    handle, root = ws
    for size in (0, 1, STREAM_CHUNK, STREAM_CHUNK + 1, 5 * STREAM_CHUNK + 7):
        data = random.Random(size).randbytes(size)

        written = await handle.write_file_stream("a/b/file.bin", _split(data))

        assert written == size
        assert (root / "a/b/file.bin").read_bytes() == data
        pieces = await _drain(handle.read_file_stream("a/b/file.bin"))
        assert all(len(piece) <= STREAM_CHUNK for piece in pieces)
        assert b"".join(pieces) == data
    assert _files(root) == {"a/b/file.bin": random.Random(5 * STREAM_CHUNK + 7).randbytes(5 * STREAM_CHUNK + 7)}


async def test_a_name_with_a_space_a_quote_a_dollar_and_a_leading_dash(ws) -> None:
    handle, root = ws
    name = "-a 'b' $c.bin"
    data = random.Random(99).randbytes(2 * STREAM_CHUNK)

    written = await handle.write_file_stream(name, _split(data))

    assert written == len(data)
    pieces = await _drain(handle.read_file_stream(name))
    assert b"".join(pieces) == data
    assert _files(root) == {name: data}


async def test_a_replaced_file_keeps_its_mode(ws) -> None:
    handle, root = ws
    target = root / "keep-mode.bin"
    target.write_bytes(b"old")
    os.chmod(target, 0o755)
    data = random.Random(7).randbytes(2 * STREAM_CHUNK)

    written = await handle.write_file_stream("keep-mode.bin", _split(data))

    assert written == len(data)
    assert target.read_bytes() == data
    assert stat_mod.S_IMODE(target.stat().st_mode) == 0o755


async def test_a_source_that_dies_leaves_the_file_unchanged(ws) -> None:
    handle, root = ws
    target = root / "a/file.bin"
    old = random.Random(5).randbytes(3 * STREAM_CHUNK)
    await handle.write_file_stream("a/file.bin", _split(old))
    before = _files(root)

    async def dying() -> AsyncIterator[bytes]:
        async for part in _split(random.Random(6).randbytes(2 * STREAM_CHUNK)):
            yield part
        raise RuntimeError("the source died")

    with pytest.raises(RuntimeError, match="the source died"):
        await handle.write_file_stream("a/file.bin", dying())

    assert target.read_bytes() == old
    assert _files(root) == before


async def test_a_cancelled_upload_leaves_the_file_unchanged(ws) -> None:
    handle, root = ws
    target = root / "a/file.bin"
    old = random.Random(5).randbytes(3 * STREAM_CHUNK)
    await handle.write_file_stream("a/file.bin", _split(old))
    before = _files(root)
    waiting = asyncio.Event()

    async def hanging() -> AsyncIterator[bytes]:
        async for part in _split(random.Random(6).randbytes(2 * STREAM_CHUNK)):
            yield part
        waiting.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(handle.write_file_stream("a/file.bin", hanging()))
    await asyncio.wait_for(waiting.wait(), timeout=30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert target.read_bytes() == old
    assert _files(root) == before


@pytest.mark.parametrize("path", [".state/x", ".tmp/x", "../x"])
async def test_a_refused_path_is_refused_before_the_source_is_read(ws, path: str) -> None:
    handle, _root = ws
    started = False

    async def recording() -> AsyncIterator[bytes]:
        nonlocal started
        started = True
        yield b"x"

    with pytest.raises(BadRequestError):
        await handle.write_file_stream(path, recording())

    assert started is False


async def test_a_folder_is_refused_before_the_source_is_read(ws) -> None:
    handle, root = ws
    await handle.make_dir("folder")
    started = False

    async def recording() -> AsyncIterator[bytes]:
        nonlocal started
        started = True
        yield b"x"

    with pytest.raises(BadRequestError):
        await handle.write_file_stream("folder", recording())

    assert started is False


async def test_a_link_outside_the_workspace_is_refused_both_ways(ws, tmp_path: Path) -> None:
    handle, root = ws
    if isinstance(handle, SandboxWorkspace):
        pytest.skip("FakeSandbox does not check links")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    try:
        os.symlink(outside, root / "link")
    except OSError:
        pytest.skip("this disk does not allow links")
    started = False

    async def recording() -> AsyncIterator[bytes]:
        nonlocal started
        started = True
        yield b"x"

    with pytest.raises(BadRequestError):
        await handle.write_file_stream("link/x", recording())
    with pytest.raises(BadRequestError):
        await _drain(handle.read_file_stream("link/secret.txt"))

    assert started is False
    assert _files(outside) == {"secret.txt": b"secret"}


async def test_a_file_of_primer_s_own_is_not_read_also_behind_a_link(ws) -> None:
    handle, root = ws
    (root / ".state").mkdir(exist_ok=True)
    (root / ".state/log.jsonl").write_bytes(b"{}")
    (root / "log").symlink_to(".state/log.jsonl")

    for path in (".state/log.jsonl", "log"):
        with pytest.raises(BadRequestError, match="primer's own files"):
            await _drain(handle.read_file_stream(path))


async def test_a_link_to_nothing_is_no_way_into_primer_s_own_files(ws) -> None:
    """A write through such a link makes what it points to."""
    handle, root = ws
    (root / ".state").mkdir(exist_ok=True)
    (root / "file").symlink_to(".state/planted")
    (root / "folder").symlink_to(".state/planted-folder")

    for path in ("file", "folder/x"):
        with pytest.raises(BadRequestError):
            await handle.write_file_stream(path, _split(b"x"))
        with pytest.raises(BadRequestError):
            await handle.write_file(path, b"x")

    assert not (root / ".state/planted").exists()
    assert not (root / ".state/planted-folder").exists()


async def test_a_root_that_is_a_link_keeps_primer_s_own_files_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The runtime then answers every path from where the link leads."""
    sandbox = FakeSandbox(root=tmp_path)
    handle = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_sandbox_template(), sandbox=sandbox, backend_kind="container", runtime_meta=_runtime_meta(),
    )
    resolve = sandbox.resolve

    async def from_elsewhere(path: str) -> str:
        return f"/data/ws/{await resolve(path)}".removesuffix("/.")

    monkeypatch.setattr(sandbox, "resolve", from_elsewhere)     # its stat answers the same path
    (tmp_path / ".state").mkdir(exist_ok=True)
    (tmp_path / ".state/log.jsonl").write_bytes(b"{}")
    (tmp_path / "log").symlink_to(".state/log.jsonl")

    with pytest.raises(BadRequestError, match="primer's own files"):
        await _drain(handle.read_file_stream("log"))
    with pytest.raises(BadRequestError, match="reserved tree"):
        await handle.write_file("log", b"x")
    await handle.write_file("mine", b"x")
    assert (tmp_path / "mine").read_bytes() == b"x"


async def test_a_write_through_a_link_changes_the_file_and_keeps_the_link(ws) -> None:
    handle, root = ws
    (root / "real.bin").write_bytes(b"old")
    (root / "link.bin").symlink_to("real.bin")
    for size in (10, 2 * STREAM_CHUNK):
        data = random.Random(size).randbytes(size)

        await handle.write_file_stream("link.bin", _split(data))

        assert (root / "link.bin").is_symlink()
        assert (root / "real.bin").read_bytes() == data


async def test_a_lost_connection_does_not_hold_the_failure_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a connection the temp file cannot be deleted, and the runtime client waits for it to come back."""
    sandbox = FakeSandbox(root=tmp_path)
    handle = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_sandbox_template(), sandbox=sandbox, backend_kind="container", runtime_meta=_runtime_meta(),
    )

    async def lost(*_args: object, **_kwargs: object) -> None:
        raise ConnectionLost("the connection is gone")

    async def waiting(_path: str) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(sandbox, "exec", lost)
    monkeypatch.setattr(sandbox, "delete", waiting)
    monkeypatch.setattr(sandbox_workspace, "_DISCARD_SECONDS", 0.05)

    with pytest.raises(ConnectionLost):
        await asyncio.wait_for(handle.write_file_stream("big.bin", _split(b"x" * 2 * STREAM_CHUNK)), timeout=30)


async def test_a_missing_file_reads_as_not_found_and_a_folder_as_bad_request(ws) -> None:
    handle, root = ws
    await handle.make_dir("folder")

    with pytest.raises(NotFoundError):
        await _drain(handle.read_file_stream("nowhere.bin"))
    with pytest.raises(BadRequestError):
        await _drain(handle.read_file_stream("folder"))


async def test_a_slow_upload_blocks_nobody(ws) -> None:
    handle, _root = ws
    if isinstance(handle, SandboxWorkspace):
        pytest.skip("the runtime holds a lock for one command at a time")
    started = asyncio.Event()

    async def slow() -> AsyncIterator[bytes]:
        yield b"first part"
        started.set()
        await asyncio.Event().wait()
        yield b"never"

    task = asyncio.create_task(handle.write_file_stream("slow.bin", slow()))
    await asyncio.wait_for(started.wait(), timeout=30)
    # The upload holds no lock while it waits for its source, so a write of the same folder still runs.
    await asyncio.wait_for(handle.write_file("plain.bin", b"same folder file"), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
