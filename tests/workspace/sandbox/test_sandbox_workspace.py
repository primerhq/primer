"""Tests for SandboxWorkspace against FakeSandbox."""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from pydantic import SecretStr

from primer.coordinator.outage import TurnOutage, turn_outage
from primer.model.except_ import BadRequestError, WorkspaceUnreachableError
from primer.model.workspace import (
    WorkspaceRuntimeMeta,
    WorkspaceStatus,
    WorkspaceTemplate,
    ContainerTemplateConfig,
)
from primer.workspace.sandbox.workspace import SandboxWorkspace
from tests._support.fake_sandbox import FakeSandbox


def _runtime_meta(workspace_id: str = "ws-test") -> WorkspaceRuntimeMeta:
    return WorkspaceRuntimeMeta(
        url=f"ws://fake/{workspace_id}",
        token=SecretStr("fake-token"),
    )


pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="git CLI not available on PATH (SandboxStateRepo needs it)",
)


def _template() -> WorkspaceTemplate:
    return WorkspaceTemplate(
        id="t1", provider_id="c1", description="",
        backend=ContainerTemplateConfig(image="python:3.13"),
    )


@pytest.mark.asyncio
async def test_status_ready(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    s = await ws.status()
    assert isinstance(s, WorkspaceStatus)
    assert s.state == "ready"
    assert s.backend == "container"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [".STATE", ".State", ".\u017ftate"])
async def test_a_reserved_tree_is_the_same_tree_in_any_letter_case(tmp_path: Path, monkeypatch, name: str) -> None:
    """The disk of a joined Mac or Windows machine opens ``.state`` under each of these names."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-case", template=_template(), sandbox=sb, backend_kind="local", runtime_meta=_runtime_meta(),
    )
    assert ws.reserved_tree_of(f"{name}/x") == ".state"
    assert ws.reserved_tree_of(f"{name}-of-mine/x") is None
    with pytest.raises(BadRequestError, match="reserved tree"):
        await ws.write_file(f"{name}/x", b"made-up")

    # A link to it: the runtime answers with the spelling the link was made with.
    monkeypatch.setattr(sb, "resolve", AsyncMock(return_value=f"{ws._workspace_root}/{name}/x"))
    assert await ws.reserved_tree_of_resolved("link/x") == ".state"


@pytest.mark.asyncio
async def test_a_local_workspace_on_a_machine_reports_its_backend(tmp_path: Path) -> None:
    """A template of kind ``local`` materialised on a remote machine (the
    remote backend passes the template's kind): the workspace accepts the
    kind and its status names it, not a container."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-local-1", template=_template(),
        sandbox=sb, backend_kind="local",
        runtime_meta=_runtime_meta(),
    )
    s = await ws.status()
    assert isinstance(s, WorkspaceStatus)
    assert s.backend == "local"


@pytest.mark.asyncio
async def test_get_tools_returns_seven(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    tools = ws.get_tools()
    ids = sorted(t.id for t in tools)
    assert ids == ["edit", "exec", "glob", "grep", "ls", "read", "write"]


@pytest.mark.asyncio
async def test_read_write_file(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws.write_file("hello.txt", b"world")
    assert await ws.read_file("hello.txt") == b"world"


@pytest.mark.asyncio
async def test_read_file_refuses_fifo_before_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "agents.md"
    os.mkfifo(fifo)
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )

    read_task = asyncio.create_task(ws.read_file("agents.md"))
    try:
        with pytest.raises(BadRequestError, match="FIFO"):
            await asyncio.wait_for(asyncio.shield(read_task), timeout=0.1)
    finally:
        if not read_task.done():
            for _ in range(50):
                try:
                    fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                except OSError as exc:
                    if exc.errno != errno.ENXIO:
                        raise
                    await asyncio.sleep(0.01)
                else:
                    try:
                        os.write(fd, b"release")
                    finally:
                        os.close(fd)
                    break
            await asyncio.wait_for(read_task, timeout=1.0)


@pytest.mark.asyncio
async def test_read_file_refuses_a_socket_as_a_bad_request(tmp_path: Path) -> None:
    """Anything that is not a regular file is refused before the runtime is asked: a socket or a device used to
    reach the read, whose failure came back as a raw error (a 500), not a 400."""
    import socket

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(tmp_path / "agent.sock"))
        sb = FakeSandbox(root=tmp_path)
        sb.read_file = AsyncMock(side_effect=AssertionError("the read must not be asked for a socket"))
        ws = await SandboxWorkspace.materialise(
            workspace_id="ws-1", template=_template(),
            sandbox=sb, backend_kind="container",
            runtime_meta=_runtime_meta(),
        )
        with pytest.raises(BadRequestError, match="'agent.sock' is not a regular file"):
            await ws.read_file("agent.sock")
    finally:
        server.close()


@pytest.mark.asyncio
async def test_read_file_still_refuses_directory(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws.make_dir("src")

    with pytest.raises(BadRequestError, match="not a file"):
        await ws.read_file("src")


@pytest.mark.asyncio
async def test_write_file_refuses_fifo_before_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "output"
    os.mkfifo(fifo)
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )

    write_task = asyncio.create_task(ws.write_file("output", b"content"))
    try:
        with pytest.raises(BadRequestError, match="FIFO"):
            await asyncio.wait_for(asyncio.shield(write_task), timeout=0.1)
    finally:
        if not write_task.done():
            fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            try:
                await asyncio.wait_for(write_task, timeout=1.0)
                os.read(fd, 1024)
            finally:
                os.close(fd)


@pytest.mark.asyncio
async def test_list_files_recursive(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws.write_file("a.txt", b"1")
    await ws.write_file("dir/b.txt", b"2")
    entries = await ws.list_files(".", recursive=True)
    paths = sorted(e.path for e in entries)
    assert "a.txt" in paths
    assert any(p.endswith("b.txt") for p in paths)


@pytest.mark.asyncio
async def test_list_files_recursive_max_entries_bounds_the_walk(
    tmp_path: Path,
) -> None:
    """_walk's naive unbounded recursion otherwise visits every
    file/subdirectory before returning - max_entries stops both
    appending AND descending further the moment the cap is hit."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    for i in range(10):
        await ws.write_file(f"d/f{i}.txt", str(i).encode())
    entries = await ws.list_files(".", recursive=True, max_entries=3)
    assert len(entries) == 3


class _AbsPathSandbox(FakeSandbox):
    """Mimics the real container/k8s runtime, whose ``list_dir`` returns
    ABSOLUTE entry paths (``/workspace/...``) — unlike FakeSandbox, which
    returns basenames. Reproduces the list/read path double-anchor bug so
    it can't regress."""

    async def list_dir(self, path):  # type: ignore[override]
        from primer.int.sandbox import FileStat
        base = path.rstrip("/")
        return [
            FileStat(
                path=f"{base}/{e.path}",
                kind=e.kind,
                size_bytes=e.size_bytes,
                mode=e.mode,
                modified_at=e.modified_at,
            )
            for e in await super().list_dir(path)
        ]


@pytest.mark.asyncio
async def test_list_files_roundtrip_with_absolute_runtime_paths(tmp_path: Path) -> None:
    """The real runtime returns ABSOLUTE list_dir paths; the consumer must
    still emit workspace-RELATIVE FileEntry.path that round-trips through
    read_file (bug: root files 404), and must list nested dirs (bug: the
    artifacts directory can't be expanded)."""
    sb = _AbsPathSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws.write_file(".runtime.ready", b"ok")
    await ws.write_file("artifacts/sess/recommendation.md", b"# rec")

    # Flat root listing -> relative paths, never absolute /workspace/...
    entries = await ws.list_files(".", recursive=False)
    by_path = {e.path for e in entries}
    assert ".runtime.ready" in by_path
    assert "artifacts" in by_path
    assert not any(p.startswith("/workspace") for p in by_path)

    # Reading the LISTED path round-trips (the .runtime.ready 404 bug).
    ready = next(e for e in entries if e.path.endswith(".runtime.ready"))
    assert await ws.read_file(ready.path) == b"ok"

    # Expanding a nested directory works (the artifacts-expand bug).
    sub = await ws.list_files("artifacts", recursive=False)
    assert any(e.path == "artifacts/sess" for e in sub)


@pytest.mark.asyncio
async def test_make_dir_then_listed(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws.make_dir("src")
    info = await ws.file_info("src")
    assert info.kind == "dir"


@pytest.mark.asyncio
async def test_make_dir_conflict(tmp_path: Path) -> None:
    from primer.model.except_ import BadRequestError

    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws.make_dir("src")
    with pytest.raises(BadRequestError):
        await ws.make_dir("src")


@pytest.mark.asyncio
async def test_delete_dir_recursive_vs_refused(tmp_path: Path) -> None:
    from primer.model.except_ import BadRequestError

    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws.make_dir("src")
    await ws.write_file("src/a.txt", b"1")
    with pytest.raises(BadRequestError):
        await ws.delete_file("src")  # non-empty, no recursive
    await ws.delete_file("src", recursive=True)
    entries = await ws.list_files(".", recursive=True)
    assert not any(e.path.startswith("src") for e in entries)


@pytest.mark.asyncio
async def test_refuses_writes_under_state(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    from primer.model.except_ import BadRequestError
    with pytest.raises(BadRequestError):
        await ws.write_file(".state/sneaky", b"x")


@pytest.mark.asyncio
async def test_status_kubernetes_backend_label(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-2", template=_template(),
        sandbox=sb, backend_kind="kubernetes",
        runtime_meta=_runtime_meta(),
    )
    s = await ws.status()
    assert s.backend == "kubernetes"


# ===========================================================================
# SandboxWorkspace.append_message_line
# ===========================================================================


@pytest.mark.asyncio
async def test_append_message_line_creates_file(tmp_path: Path) -> None:
    """First append creates messages.jsonl in the right sandbox path."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-aml-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    sid = "sess-aml-1"
    await ws.append_message_line(sid, b'{"seq":1,"kind":"done"}\n')

    # FakeSandbox maps /workspace/<...> to tmp_path/<...>
    # Path pattern: <workspace_root>/<state_path>/sessions/<sid>/messages.jsonl
    # With workspace_root=/workspace and state_path=.state:
    #   /workspace/.state/sessions/sess-aml-1/messages.jsonl
    #   => tmp_path/.state/sessions/sess-aml-1/messages.jsonl
    expected = tmp_path / ".state" / "sessions" / sid / "messages.jsonl"
    assert expected.exists()
    assert expected.read_bytes() == b'{"seq":1,"kind":"done"}\n'


@pytest.mark.asyncio
async def test_append_message_line_appends_sequentially(tmp_path: Path) -> None:
    """Multiple appends accumulate correctly."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-aml-2", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    sid = "sess-aml-2"
    line1 = b'{"seq":1,"kind":"user_input"}\n'
    line2 = b'{"seq":2,"kind":"done"}\n'

    await ws.append_message_line(sid, line1)
    await ws.append_message_line(sid, line2)

    path = tmp_path / ".state" / "sessions" / sid / "messages.jsonl"
    assert path.read_bytes() == line1 + line2


@pytest.mark.asyncio
async def test_append_message_line_adds_trailing_newline(tmp_path: Path) -> None:
    """Line without trailing newline gets one added."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-aml-3", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    sid = "sess-aml-3"
    await ws.append_message_line(sid, b'{"seq":1}')

    path = tmp_path / ".state" / "sessions" / sid / "messages.jsonl"
    assert path.read_bytes().endswith(b"\n")


@pytest.mark.asyncio
async def test_append_message_line_noop_for_empty(tmp_path: Path) -> None:
    """Appending empty bytes is a no-op."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-aml-4", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    sid = "sess-aml-4"
    await ws.append_message_line(sid, b"")

    path = tmp_path / ".state" / "sessions" / sid / "messages.jsonl"
    assert not path.exists()


@pytest.mark.asyncio
async def test_append_message_line_routes_through_append_line_not_append_file(
    tmp_path: Path,
) -> None:
    """Regression guard for the WSSandbox.append_file truncation bug: the
    line-append path must go through the atomic ``append_line`` primitive,
    not the read-modify-write ``append_file`` fallback (which is unsafe on
    a real runtime backend when its own read step fails transiently)."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-aml-route", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    sb.append_line = AsyncMock(wraps=sb.append_line)
    sb.append_file = AsyncMock(wraps=sb.append_file)

    await ws.append_message_line("sess-aml-route", b'{"seq":1}\n')

    sb.append_line.assert_awaited_once()
    sb.append_file.assert_not_awaited()


# ===========================================================================
# SandboxWorkspace.append_state_line
# ===========================================================================


@pytest.mark.asyncio
async def test_append_state_line_creates_file(tmp_path: Path) -> None:
    """First append creates the state file at the given relative path."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-asl-1", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    rel = ".state/sessions/sess-asl-1/turns.jsonl"
    await ws.append_state_line(rel, b'{"seq":1,"kind":"turn_start"}\n')

    expected = tmp_path / ".state" / "sessions" / "sess-asl-1" / "turns.jsonl"
    assert expected.exists()
    assert expected.read_bytes() == b'{"seq":1,"kind":"turn_start"}\n'


@pytest.mark.asyncio
async def test_append_state_line_appends_sequentially(tmp_path: Path) -> None:
    """Multiple appends accumulate correctly -- no prior record is lost."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-asl-2", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    rel = ".state/sessions/sess-asl-2/turns.jsonl"
    line1 = b'{"seq":1,"kind":"turn_start"}\n'
    line2 = b'{"seq":2,"kind":"turn_end"}\n'

    await ws.append_state_line(rel, line1)
    await ws.append_state_line(rel, line2)

    path = tmp_path / ".state" / "sessions" / "sess-asl-2" / "turns.jsonl"
    assert path.read_bytes() == line1 + line2


@pytest.mark.asyncio
async def test_append_state_line_adds_trailing_newline(tmp_path: Path) -> None:
    """Line without trailing newline gets exactly one added."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-asl-3", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    rel = ".state/sessions/sess-asl-3/turns.jsonl"
    await ws.append_state_line(rel, b'{"seq":1}')

    path = tmp_path / ".state" / "sessions" / "sess-asl-3" / "turns.jsonl"
    data = path.read_bytes()
    assert data == b'{"seq":1}\n'


@pytest.mark.asyncio
async def test_append_state_line_noop_for_empty(tmp_path: Path) -> None:
    """Appending empty bytes is a no-op."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-asl-4", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    rel = ".state/sessions/sess-asl-4/turns.jsonl"
    await ws.append_state_line(rel, b"")

    path = tmp_path / ".state" / "sessions" / "sess-asl-4" / "turns.jsonl"
    assert not path.exists()


@pytest.mark.asyncio
async def test_append_state_line_routes_through_append_line_not_append_file(
    tmp_path: Path,
) -> None:
    """Same routing guard as append_message_line, for the turn-log path --
    this is the exact method the truncation bug was originally traced
    through (io_shim's turn-log writer)."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-asl-route", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    sb.append_line = AsyncMock(wraps=sb.append_line)
    sb.append_file = AsyncMock(wraps=sb.append_file)

    await ws.append_state_line(".state/sessions/sess-asl-route/turns.jsonl", b'{"seq":1}\n')

    sb.append_line.assert_awaited_once()
    sb.append_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_diagnostic_exec_delegates_to_sandbox(tmp_path: Path) -> None:
    """SandboxWorkspace.diagnostic_exec forwards to Sandbox.exec and
    re-wraps the ExecResult into a WorkspaceDiagnosticResult."""
    from primer.int.sandbox import ExecResult

    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-diag", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )

    # Swap the sandbox's exec out AFTER materialise (which skips git init
    # because FakeSandbox satisfies _StateCapableSandbox). The diagnostic
    # call must then hit our recording stub.
    captured: dict = {}

    async def _recording_exec(
        command, *, workdir="/workspace", env=None,
        timeout_seconds=None, stdin=None, abort=None,
    ):
        captured["command"] = command
        captured["workdir"] = workdir
        captured["timeout_seconds"] = timeout_seconds
        return ExecResult(
            exit_code=0,
            stdout="hello\n",
            stderr="",
            duration_seconds=0.02,
        )

    sb.exec = _recording_exec  # type: ignore[assignment]

    result = await ws.diagnostic_exec("echo hello", timeout_seconds=3.0)
    assert result.stdout == "hello\n"
    assert result.exit_code == 0
    assert result.duration_seconds == 0.02
    # An argv list: a string would be wrapped in ``/bin/sh -c`` by the runtime client.
    assert captured["command"] == ["echo", "hello"]
    assert captured["timeout_seconds"] == 3.0
    # workdir should be the workspace root inside the sandbox
    # (default "/workspace").
    assert captured["workdir"] == "/workspace"


# ===========================================================================
# Cross-process session rehydration (parity with LocalWorkspace.get_session)
# ===========================================================================


from primer.model.workspace_session import AgentBinding


def _binding(agent_id: str = "ag-1") -> AgentBinding:
    return AgentBinding(agent_id=agent_id, agent_name="Agent One")


@pytest.mark.asyncio
async def test_get_session_rehydrates_from_persisted_state(
    tmp_path: Path,
) -> None:
    """A session created via one SandboxWorkspace wrapper is recoverable
    via a *fresh* wrapper over the same sandbox -- simulating the API
    process allocating the slot and the worker process re-attaching."""
    sb = FakeSandbox(root=tmp_path)
    ws_api = await SandboxWorkspace.materialise(
        workspace_id="ws-rh", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    created = await ws_api.start_session(_binding(), id="sess-rh-1")
    assert created.session_id == "sess-rh-1"

    # Fresh wrapper over the SAME sandbox => empty in-memory registry, but
    # the persisted slot lives in the sandbox state repo.
    ws_worker = await SandboxWorkspace.materialise(
        workspace_id="ws-rh", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    assert ws_worker._sessions == {}  # nothing cached yet
    rehydrated = await ws_worker.get_session("sess-rh-1")
    assert rehydrated is not None
    assert rehydrated.session_id == "sess-rh-1"
    assert rehydrated.agent_id == "ag-1"
    # Second call returns the now-cached handle.
    again = await ws_worker.get_session("sess-rh-1")
    assert again is rehydrated


@pytest.mark.asyncio
async def test_get_session_uses_in_memory_fast_path(tmp_path: Path) -> None:
    """When the slot is already cached, get_session returns it without
    touching the state repo (the same object identity)."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-fast", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    created = await ws.start_session(_binding(), id="sess-fast-1")
    got = await ws.get_session("sess-fast-1")
    assert got is created


@pytest.mark.asyncio
async def test_get_session_missing_returns_none(tmp_path: Path) -> None:
    """No persisted slot => None (mirrors LocalWorkspace.get_session)."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-miss", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    assert await ws.get_session("sess-does-not-exist") is None


@pytest.mark.asyncio
async def test_list_sessions_rehydrates_all_persisted(tmp_path: Path) -> None:
    """list_sessions surfaces every persisted session, even those created
    by a different wrapper (the API/worker split)."""
    sb = FakeSandbox(root=tmp_path)
    ws_api = await SandboxWorkspace.materialise(
        workspace_id="ws-la", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws_api.start_session(_binding("ag-a"), id="sess-la-1")
    await ws_api.start_session(_binding("ag-b"), id="sess-la-2")

    ws_worker = await SandboxWorkspace.materialise(
        workspace_id="ws-la", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    infos = await ws_worker.list_sessions()
    ids = sorted(i.session_id for i in infos)
    assert ids == ["sess-la-1", "sess-la-2"]


@pytest.mark.asyncio
async def test_list_sessions_filters_after_rehydrate(tmp_path: Path) -> None:
    """The agent_id / status filters apply to rehydrated sessions too."""
    sb = FakeSandbox(root=tmp_path)
    ws_api = await SandboxWorkspace.materialise(
        workspace_id="ws-lf", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws_api.start_session(_binding("ag-x"), id="sess-lf-1")
    await ws_api.start_session(_binding("ag-y"), id="sess-lf-2")

    ws_worker = await SandboxWorkspace.materialise(
        workspace_id="ws-lf", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    only_x = await ws_worker.list_sessions(agent_id="ag-x")
    assert [i.session_id for i in only_x] == ["sess-lf-1"]


@pytest.mark.asyncio
async def test_remove_session_drops_in_memory_handle(tmp_path: Path) -> None:
    """remove_session unbinds the cached handle (parity with local)."""
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-rm", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws.start_session(_binding(), id="sess-rm-1")
    assert await ws.remove_session("sess-rm-1") is True
    assert "sess-rm-1" not in ws._sessions
    # remove_session also reaps the persisted slot (see
    # test_remove_session_reaps_persisted_slot); removing a session that was
    # never started returns False and is a harmless no-op reap.
    assert await ws.remove_session("never-existed") is False


@pytest.mark.asyncio
async def test_remove_session_reaps_persisted_slot(tmp_path: Path) -> None:
    """remove_session reaps the persisted slot so a rehydrating
    list_sessions / get_session no longer resurrects the deleted session.

    Regression test for the console "deleted session reappears" bug: the
    sandbox backend keeps its slot inside the pod's ``.state`` git repo
    (via ``_state_repo``), which the old local-only host rmtree in the API
    delete handler never reached, so ``_rehydrate_all_sessions`` kept
    re-surfacing the session on the next list.
    """
    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-reap", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    await ws.start_session(_binding(), id="sess-reap-1")
    # Persisted + listed before removal.
    infos = await ws.list_sessions()
    assert [i.session_id for i in infos] == ["sess-reap-1"]

    assert await ws.remove_session("sess-reap-1") is True

    # Same wrapper: the in-memory handle is gone AND the rehydrating
    # list_sessions no longer surfaces it (the persisted slot was reaped).
    assert await ws.list_sessions() == []
    assert await ws.get_session("sess-reap-1") is None

    # A fresh wrapper over the same sandbox has an empty in-memory registry,
    # so it can only learn about the session by rehydrating persisted state.
    # If the slot had survived it would re-surface here -- exactly the bug.
    ws_fresh = await SandboxWorkspace.materialise(
        workspace_id="ws-reap", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    assert await ws_fresh.list_sessions() == []
    assert await ws_fresh.get_session("sess-reap-1") is None


async def _diagnostic_ws(tmp_path: Path, captured: dict):
    """A SandboxWorkspace over a FakeSandbox whose ``exec`` records what it is handed."""
    from primer.int.sandbox import ExecResult

    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-diag-inject", template=_template(),
        sandbox=sb, backend_kind="container", runtime_meta=_runtime_meta(),
    )

    async def _recording_exec(command, *, workdir="/workspace", env=None, timeout_seconds=None, stdin=None, abort=None):
        captured.setdefault("calls", []).append(command)
        return ExecResult(exit_code=0, stdout="", stderr="", duration_seconds=0.01)

    sb.exec = _recording_exec  # type: ignore[assignment]
    return ws


@pytest.mark.asyncio
async def test_diagnostic_exec_hands_the_sandbox_an_argv_list_never_a_shell_string(tmp_path: Path) -> None:
    """A string command is wrapped in ``/bin/sh -c`` by the runtime client (``runtime_client.py``), so the
    diagnostic must send the sandbox an argv LIST, which the runtime executes directly."""
    captured: dict = {}
    ws = await _diagnostic_ws(tmp_path, captured)

    await ws.diagnostic_exec("echo hello world")

    assert captured["calls"] == [["echo", "hello", "world"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["echo hi ; id", "ls\nid", "echo $(id)", "ls | cat", "echo hi > out"])
async def test_diagnostic_exec_refuses_shell_syntax_before_the_sandbox_sees_it(tmp_path: Path, payload: str) -> None:
    captured: dict = {}
    ws = await _diagnostic_ws(tmp_path, captured)

    with pytest.raises(ValueError):
        await ws.diagnostic_exec(payload)

    assert captured.get("calls", []) == []


@pytest.mark.asyncio
async def test_diagnostic_exec_timeout_returns_minus_one(
    tmp_path: Path,
) -> None:
    """If Sandbox.exec raises TimeoutError, diagnostic_exec maps it to
    a result with exit_code=-1 rather than propagating the exception."""

    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-diag-to", template=_template(),
        sandbox=sb, backend_kind="container",
        runtime_meta=_runtime_meta(),
    )

    async def _timeout_exec(
        command, *, workdir="/workspace", env=None,
        timeout_seconds=None, stdin=None, abort=None,
    ):
        raise TimeoutError("sandbox exec timed out")

    sb.exec = _timeout_exec  # type: ignore[assignment]

    result = await ws.diagnostic_exec("sleep 99", timeout_seconds=0.1)
    assert result.exit_code == -1
    assert "timed out" in result.stderr.lower()


@pytest.mark.asyncio
async def test_aclose_ends_no_session(tmp_path: Path) -> None:
    """Architecture review A-24: closing the handle releases it; the sessions on the pod are not ended. A fresh wrapper over the
    same sandbox (a restarted process) reads the slot as it was and can still be told something."""
    from primer.model.workspace_session import SessionStatus

    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-close", template=_template(), sandbox=sb, backend_kind="container", runtime_meta=_runtime_meta(),
    )
    session = await ws.start_session(_binding(), id="sess-live-1")

    await ws.aclose()

    assert await session.status() == SessionStatus.RUNNING
    fresh = await SandboxWorkspace.materialise(
        workspace_id="ws-close", template=_template(), sandbox=sb, backend_kind="container", runtime_meta=_runtime_meta(),
    )
    again = await fresh.get_session("sess-live-1")
    info = await again.info()
    assert (info.status, info.ended_reason) == (SessionStatus.RUNNING, None), "the slot on the pod was ended by a handle close"
    await again.append_instruction("a wake after the workspace handle was closed")


@pytest.mark.asyncio
async def test_end_all_sessions_ends_what_is_live_and_one_failure_does_not_skip_the_rest(tmp_path: Path, caplog) -> None:
    import logging

    from primer.model.workspace_session import SessionStatus

    sb = FakeSandbox(root=tmp_path)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-end", template=_template(), sandbox=sb, backend_kind="container", runtime_meta=_runtime_meta(),
    )
    first = await ws.start_session(_binding(), id="sess-end-1")
    second = await ws.start_session(_binding(), id="sess-end-2")

    async def cannot_end():
        raise OSError("the pod's runtime connection is gone")

    first.aclose = cannot_end  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        await ws.end_all_sessions()

    assert await second.status() == SessionStatus.ENDED, "a session that could not be ended must not skip the next one"
    assert any("aclose on session failed" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_second_listing_makes_no_history_call_and_skips_slotless_ids(tmp_path: Path) -> None:
    """The console pages the listing; a repeat within the TTL does not reread the commit history or ask again about an id with no slot."""
    sb = FakeSandbox(root=tmp_path)
    ws_api = await SandboxWorkspace.materialise(
        workspace_id="ws-ttl", template=_template(), sandbox=sb, backend_kind="container", runtime_meta=_runtime_meta(),
    )
    await ws_api.start_session(_binding("ag-a"), id="sess-ttl-1")
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-ttl", template=_template(), sandbox=sb, backend_kind="container", runtime_meta=_runtime_meta(),
    )
    calls = {"history": 0, "info": 0}
    repo = ws._state_repo
    real_ids, real_info = repo.list_session_ids, repo.load_session_info

    async def counted_ids():
        calls["history"] += 1
        return [*(await real_ids()), "sess-gone"]  # a deleted session still named by the history

    async def counted_info(sid):
        calls["info"] += 1
        return None if sid == "sess-gone" else await real_info(sid)

    repo.list_session_ids, repo.load_session_info = counted_ids, counted_info

    first = await ws.list_sessions()
    info_after_first = calls["info"]
    second = await ws.list_sessions()

    assert [i.session_id for i in first] == [i.session_id for i in second] == ["sess-ttl-1"]
    assert calls["history"] == 1 and calls["info"] == info_after_first


async def test_a_turn_that_waits_for_its_session_holds_up_no_other(tmp_path: Path, monkeypatch) -> None:
    """The wait is outside the workspace's lock, which every session of it needs."""
    async def nothing(*_: object) -> None:
        return None

    monkeypatch.setattr("primer.coordinator.outage.outage_wait", lambda failures: 0.0)
    ws = await SandboxWorkspace.materialise(
        workspace_id="ws-1", template=_template(), sandbox=FakeSandbox(root=tmp_path), backend_kind="container",
        runtime_meta=_runtime_meta(),
    )
    locked: list[bool] = []

    async def revive() -> None:
        locked.append(ws._lock.locked())

    async def rebuild(_session_id: str) -> str | None:
        assert ws._lock.locked() and turn_outage.get() is None
        if not locked:
            raise WorkspaceUnreachableError("away")
        return "rebuilt"

    monkeypatch.setattr(ws, "_rehydrate_locked", rebuild)
    token = turn_outage.set(TurnOutage(stop=asyncio.Event(), report=nothing, revive=revive))
    try:
        async with asyncio.timeout(10):
            assert await ws.get_session("s1") == "rebuilt"
    finally:
        turn_outage.reset(token)
    assert locked == [False]
