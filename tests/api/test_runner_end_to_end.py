"""primer's routes against the real ``primer-runner`` control and stream code.

Only the machine's workspaces and a workspace's runtime are stand-ins: every frame between the runner and primer is
the one a deployment would send.
"""

from __future__ import annotations

import asyncio
import contextlib

import aiohttp
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from primer.model.runner import CreateParams, DestroyParams
from primer.model.workspace import ContainerTemplateConfig, WorkspaceTemplate
from primer.runner import keys
from primer.runner.control import StopReason
from primer.workspace.remote.hub import MachineCallError
from primer.workspace.remote.pieces import PieceSocket
from primer.workspace.remote.proof import mint_internal_ticket, public_key_text

from tests.api._machines import database, machine, primer, running
from tests.runner._primer import FakeRuntime, FakeWorkspaces


@pytest.fixture
async def storage(tmp_path):
    async with database(tmp_path) as provider:
        yield provider


@contextlib.asynccontextmanager
async def _workspace_stream(api, runtime):
    """What the worker's side holds, and the runtime's end that the runner opened for it."""
    ticket = mint_internal_ticket(api.hub.secret, "remote-1", "ws-1", "stream")
    async with aiohttp.ClientSession() as session:
        caller = await session.ws_connect(
            f"{api.url}/v1/internal/runners/remote-1/workspaces/ws-1/stream",
            headers={"Authorization": f"Bearer {ticket}"},
            max_msg_size=4 * 1024 * 1024,
        )
        await caller.send_json({"env": {"A": "1"}})
        async with asyncio.timeout(10):
            assert await caller.receive_str() == '{"ok":true}'
        yield PieceSocket(caller), await runtime.link()


async def _whole(socket) -> str | bytes:
    async with asyncio.timeout(20):
        return (await socket.receive()).data


async def test_calls_reach_the_runners_workspaces(storage, tmp_path) -> None:
    key = await machine(storage)
    workspaces = FakeWorkspaces()
    template = WorkspaceTemplate(id="t-1", provider_id="remote-1", description="t", backend=ContainerTemplateConfig())
    async with primer(storage) as api, running(api, key, tmp_path, workspaces):
        made = await api.hub.call("remote-1", "create", CreateParams(workspace_id="ws-1", template=template), timeout=10)
        assert made == {"instance_id": "box-ws-1", "workspace_root": "/workspace"}
        assert await api.hub.call("remote-1", "destroy", DestroyParams(workspace_id="ws-1"), timeout=10) == {}
        assert workspaces.events[-1] == "destroyed ws-1"
        assert (await api.row()).report.workspace_ids == ["ws-old"]


async def test_a_machine_with_an_older_key_comes_online_with_a_new_one(storage, tmp_path) -> None:
    key = await machine(storage, kind=Ed25519PrivateKey)
    keys.save_key(tmp_path, key)
    async with primer(storage) as api, running(api, key, tmp_path, FakeWorkspaces(), key_folder=tmp_path):
        stored = (await api.row()).public_key
    assert stored == public_key_text(keys.read_key(tmp_path)) != public_key_text(key)


async def test_a_workspace_stream_carries_whole_messages_both_ways(storage, tmp_path) -> None:
    key = await machine(storage)
    workspaces = FakeWorkspaces()
    async with primer(storage) as api, FakeRuntime() as runtime:
        workspaces.address = (runtime.url, "runtime-token-made-up")
        async with running(api, key, tmp_path, workspaces), _workspace_stream(api, runtime) as (caller, inside):
            large = "x" * (3 * 1024 * 1024)
            await caller.send_str(large)
            frame = await inside.frame()
            assert (frame.type, len(frame.data)) == (aiohttp.WSMsgType.TEXT, len(large))
            await inside.ws.send_bytes(large.encode())
            assert await _whole(caller) == large.encode()


async def test_a_removed_key_ends_the_runner_and_its_streams(storage, tmp_path) -> None:
    key = await machine(storage)
    workspaces = FakeWorkspaces()
    async with primer(storage) as api, FakeRuntime() as runtime:
        workspaces.address = (runtime.url, "runtime-token-made-up")
        async with running(api, key, tmp_path, workspaces) as runner:
            async with _workspace_stream(api, runtime) as (caller, inside):
                await api.hub.drop("remote-1", 4410)
                async with asyncio.timeout(10):
                    assert await runner == StopReason.KEY_REMOVED
                    assert (await caller.receive()).type == aiohttp.WSMsgType.CLOSE
                    assert (await inside.frame()).type == aiohttp.WSMsgType.CLOSE


async def test_a_workspace_the_machine_cannot_reach_fails_the_call(storage, tmp_path) -> None:
    key = await machine(storage)
    workspaces = FakeWorkspaces()  # its address is a port nothing listens on
    async with primer(storage) as api, running(api, key, tmp_path, workspaces):
        with pytest.raises(MachineCallError) as refused:
            async with asyncio.timeout(20):
                await api.hub.open_stream("remote-1", "ws-1", {})
    assert refused.value.code != "unreachable", "the runner answered: the machine is there"
