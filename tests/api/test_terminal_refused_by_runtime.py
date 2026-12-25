"""A runtime without a terminal says so when it is asked for one, and the socket closes ``terminal_unsupported``.

The refusal arrives after the socket is accepted, as the first frame of the open, so the route cannot see it when it
resolves the workspace.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from starlette.testclient import TestClient as SyncTestClient
from starlette.websockets import WebSocketDisconnect

from primer.api.routers.terminal import _RuntimePtyAdapter
from primer.workspace.runtime.protocol import ErrorCode
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError
from tests.api.test_terminal import _login, _StubRegistry
from tests._support.app import create_test_app


class _Refused:
    """The handle of a runtime that has no terminal: it says so to the open, and refuses the requests about it."""

    def __init__(self, *, after_s: float) -> None:
        self.after_s = after_s

    async def events(self) -> AsyncIterator[bytes]:
        await asyncio.sleep(self.after_s)
        raise RuntimeOpError(ErrorCode.EUNSUPPORTED, "Workspaces on Windows have no terminal yet")
        yield b""  # pragma: no cover - makes this an async generator

    async def resize(self, cols: int, rows: int) -> None:
        raise RuntimeOpError(ErrorCode.EUNSUPPORTED, "Op not implemented: 'pty_resize'")

    async def close(self) -> None:
        return None


@pytest.mark.parametrize("sends_a_resize", [False, True], ids=["quiet", "resize-first"])
def test_a_runtime_without_a_terminal_closes_terminal_unsupported(
    fake_storage_provider, fake_provider_registry, sends_a_resize: bool
) -> None:
    async def _resolver(workspace, *, cols, rows):
        return _RuntimePtyAdapter(_Refused(after_s=0.3))

    app = create_test_app(storage_provider=fake_storage_provider, provider_registry=fake_provider_registry)
    app.state.workspace_registry = _StubRegistry()
    app.state.terminal_pty_resolver = _resolver

    with SyncTestClient(app) as sclient:
        _login(sclient)
        with pytest.raises(WebSocketDisconnect) as closed:
            with sclient.websocket_connect("/v1/workspaces/ws-1/terminal") as ws:
                if sends_a_resize:  # the console sends one whenever its drawer changes size
                    ws.send_json({"resize": {"cols": 100, "rows": 30}})
                ws.receive_bytes()

    assert (closed.value.code, closed.value.reason) == (1011, "terminal_unsupported")
