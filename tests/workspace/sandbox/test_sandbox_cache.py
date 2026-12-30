"""Tests for SandboxTruncationStore against FakeSandbox."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from primer.coordinator.outage import TurnOutage, turn_outage
from primer.model.except_ import WorkspaceUnreachableError
from primer.workspace.sandbox.cache import SandboxTruncationStore
from tests._support.fake_sandbox import FakeSandbox


@pytest.mark.asyncio
async def test_write_and_path(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    store = SandboxTruncationStore(sb, root="/workspace/.tmp")
    path = await store.write("hello", session_id="sess-a")
    assert path.startswith("/workspace/.tmp/sess-a/tool_")
    body = await sb.read_file(path)
    assert body == b"hello"


@pytest.mark.asyncio
async def test_output_below_limits_passthrough(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    store = SandboxTruncationStore(sb, root="/workspace/.tmp")
    res = await store.output("short", session_id="sess-a")
    assert res.truncated is False
    assert res.content == "short"


@pytest.mark.asyncio
async def test_output_above_byte_limit_truncates(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    store = SandboxTruncationStore(sb, root="/workspace/.tmp", max_bytes=10)
    res = await store.output("x" * 1000, session_id="sess-a")
    assert res.truncated is True
    assert res.output_path is not None
    assert "Full output saved to" in res.content


@pytest.mark.asyncio
async def test_output_above_line_limit_truncates(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    store = SandboxTruncationStore(sb, root="/workspace/.tmp", max_lines=2)
    res = await store.output("a\nb\nc\nd\n", session_id="sess-a")
    assert res.truncated is True


@pytest.mark.asyncio
async def test_cleanup_session(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    store = SandboxTruncationStore(sb, root="/workspace/.tmp")
    await store.write("a", session_id="sess-x")
    await store.write("b", session_id="sess-x")
    removed = await store.cleanup_session("sess-x")
    assert removed >= 2
    # Subdir is gone.
    assert await sb.stat("/workspace/.tmp/sess-x") is None


@pytest.mark.asyncio
async def test_cleanup_retention(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    # Very short retention so files just written are past it after a tick.
    store = SandboxTruncationStore(
        sb, root="/workspace/.tmp",
        retention=timedelta(microseconds=1),
    )
    await store.write("hi", session_id="sess-a")
    import time

    time.sleep(0.05)
    removed = await store.cleanup()
    assert removed >= 1


@pytest.mark.asyncio
async def test_invalid_session_id_rejected(tmp_path: Path) -> None:
    sb = FakeSandbox(root=tmp_path)
    store = SandboxTruncationStore(sb, root="/workspace/.tmp")
    with pytest.raises(ValueError):
        await store.write("x", session_id="../bad")


async def test_a_turn_waits_to_save_an_output_while_its_workspace_is_away(tmp_path: Path, monkeypatch) -> None:
    async def nothing(*_: object) -> None:
        return None

    monkeypatch.setattr("primer.coordinator.outage.outage_wait", lambda failures: 0.0)
    sb = FakeSandbox(root=tmp_path)
    write, away = sb.write_file, [WorkspaceUnreachableError("away")]

    async def write_file(*args, **kwargs):
        if away:
            raise away.pop()
        return await write(*args, **kwargs)

    sb.write_file = write_file
    token = turn_outage.set(TurnOutage(stop=asyncio.Event(), report=nothing, revive=nothing))
    try:
        path = await SandboxTruncationStore(sb, root="/workspace/.tmp").write("hello", session_id="sess-a")
    finally:
        turn_outage.reset(token)
    assert await sb.read_file(path) == b"hello"
