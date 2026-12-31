"""The runtime server pops its shared secret out of ``os.environ`` at startup.

The runtime authenticates every WebSocket connection against ``PRIMER_RUNTIME_TOKEN``. While that variable lives in
the server's environment, every exec, terminal and git process it starts inherits it, so any command an agent runs
could read the secret with ``env``. ``main()`` takes the variable OUT of ``os.environ`` and hands it to
``build_app(token=...)`` instead, so nothing started later can inherit it.

These tests start the REAL server as a separate process (``python -m primer_runtime.server``, exactly how the runtime
image starts it) and drive it over the WebSocket, because the leak lives in the process environment, not in any one
handler: a per-file test would only prove the handler was untouched. The marker variable is the control: the command
sees an ordinary env var, so a passing test means the token alone is missing, not that the environment is empty.

KNOWN LIMIT (stated, not fixed): on Linux a process of the same user can still read the server's startup environment
from ``/proc/<pid>/environ``. The pop stops inheritance into child processes; it is not a defence against that path.
"""

from __future__ import annotations

import asyncio
import base64
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import aiohttp
import pytest

pytestmark = pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"),
    reason="the runtime server subprocess needs a POSIX host",
)

_TOKEN = "made-up-token-not-a-secret-d1f4"
_MARKER_NAME = "RUNTIME_ENV_MARKER_TEST"
_MARKER_VALUE = "marker-value-visible-to-commands"
_MISSING_TOKEN_ERROR = "PRIMER_RUNTIME_TOKEN must be set (or pass token= to build_app)"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _server_env(token: str | None, workspace_root: Path, port: int) -> dict[str, str]:
    env = {
        "WORKSPACE_ROOT": str(workspace_root),
        "RUNTIME_HOST": "127.0.0.1",
        "RUNTIME_PORT": str(port),
        "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "runtime"),
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", str(workspace_root)),
        # The control for the env assertions below: an ordinary variable the commands must keep seeing.
        _MARKER_NAME: _MARKER_VALUE,
    }
    if token is not None:
        env["PRIMER_RUNTIME_TOKEN"] = token
        env["RUNTIME_TOKEN"] = token     # as an earlier primer sets it
    return env


async def _start_server(token: str | None, workspace_root: Path) -> tuple[subprocess.Popen[bytes], int]:
    """Start the runtime server as its own process; wait until it accepts connections, with a deadline."""
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "primer_runtime.server"],
        env=_server_env(token, workspace_root, port),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    deadline = time.monotonic() + 30
    while True:
        if proc.poll() is not None:
            stderr = (proc.stderr.read() if proc.stderr else b"").decode(errors="replace")
            proc.stderr and proc.stderr.close()
            raise RuntimeError(f"server exited before it was ready (code {proc.returncode}): {stderr[-2000:]}")
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            if time.monotonic() > deadline:
                proc.kill()
                raise
            await asyncio.sleep(0.05)
            continue
        writer.close()
        await writer.wait_closed()
        return proc, port


async def _connect(session: aiohttp.ClientSession, port: int, token: str | None) -> aiohttp.ClientWebSocketResponse:
    from primer_runtime.protocol import PROTOCOL_VERSION

    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    ws = await session.ws_connect(f"http://127.0.0.1:{port}/", headers=headers)
    await ws.send_json({"req_id": 0, "op": "hello", "args": {"protocol": PROTOCOL_VERSION}})
    hello = await asyncio.wait_for(ws.receive_json(), 10)
    assert hello.get("ok") is True, "hello must be accepted with the right token"
    return ws


async def _frames(ws: aiohttp.ClientWebSocketResponse) -> list[dict]:
    out: list[dict] = []
    async with asyncio.timeout(30):
        while True:
            msg = await ws.receive()
            if msg.type != aiohttp.WSMsgType.TEXT:
                return out
            frame = msg.json()
            out.append(frame)
            if frame.get("req_id") == FRAME_ID and frame.get("event") == "exit":
                return out


FRAME_ID = 7


def _streamed_text(frames: list[dict], req_id: int) -> str:
    chunks = b""
    for frame in frames:
        if frame.get("req_id") == req_id and frame.get("event") in ("stdout", "stderr"):
            chunks += base64.b64decode(frame.get("data", {}).get("data_b64", ""))
    return chunks.decode(errors="replace")


async def _exec_env(ws: aiohttp.ClientWebSocketResponse, *, env_extra: dict[str, str] | None = None) -> str:
    args: dict = {"cmd": ["env"]}
    if env_extra is not None:
        args["env"] = env_extra
    await ws.send_json({"req_id": FRAME_ID, "op": "exec", "args": args})
    frames = await _frames(ws)
    exit_frame = next(f for f in frames if f.get("req_id") == FRAME_ID and f.get("event") == "exit")
    assert exit_frame.get("data", {}).get("code") == 0, f"env must run cleanly, got {exit_frame.get('data')}"
    return _streamed_text(frames, FRAME_ID)


async def _pty_env(session: aiohttp.ClientSession, port: int, token: str) -> str:
    """Open a terminal, run ``env; echo END-$((40+2))`` in it, and return the whole terminal output.

    The reader must not stop at the first sight of the environment: ``env`` prints the marker early and the token
    (when the leak is present) later, so the sentinel ``END-42`` is what proves the output was read to the end. The
    typed line echoes as ``END-$((40+2))``; only the finished command prints ``END-42``.
    """
    ws = await _connect(session, port, token)
    deadline = time.monotonic() + 30
    frames: list[dict] = []

    def pty_text() -> bytes:
        return b"".join(
            base64.b64decode(f.get("data", {}).get("data_b64", ""))
            for f in frames
            if f.get("req_id") == FRAME_ID and f.get("event") == "data"
        )

    async def read_until(pred) -> bool:
        """Drain frames until *pred* holds or the deadline passes; True once pred holds."""
        while time.monotonic() < deadline:
            if pred():
                return True
            msg = await asyncio.wait_for(ws.receive(), 10)
            if msg.type != aiohttp.WSMsgType.TEXT:
                return pred()
            frames.append(msg.json())
        return pred()

    try:
        await ws.send_json({"req_id": FRAME_ID, "op": "pty_open", "args": {"cmd": ["/bin/sh"], "cols": 80, "rows": 24}})
        if not await read_until(lambda: any(f.get("req_id") == FRAME_ID and f.get("event") == "pty_open" for f in frames)):
            pytest.fail("the terminal never announced pty_open")

        command = base64.b64encode(b"env; echo END-$((40+2))\n").decode()
        await ws.send_json({"req_id": FRAME_ID + 1, "op": "pty_stdin", "args": {"target_req_id": FRAME_ID, "data_b64": command}})
        # Read to the sentinel: everything the command printed after the environment is included.
        if not await read_until(lambda: b"END-42" in pty_text()):
            pytest.fail("the terminal output never reached END-42 before the deadline; the env output may be truncated")
        return pty_text().decode(errors="replace")
    finally:
        await ws.close()


@pytest.fixture
async def live_server(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    proc, port = await _start_server(_TOKEN, root)
    try:
        yield proc, root, port
    finally:
        proc.kill()
        proc.wait()


async def test_a_command_sees_the_environment_but_not_the_runtime_token(live_server) -> None:
    """The control and the guarantee in one exec: the marker is visible, the token variable is not."""
    _proc, _root, port = live_server
    async with aiohttp.ClientSession() as session:
        ws = await _connect(session, port, _TOKEN)
        try:
            text = await _exec_env(ws)
        finally:
            await ws.close()
    # Control: the command really inherits the server's environment.
    assert _MARKER_NAME in text, "the marker variable is missing from the command environment"
    # The token's own name and value are gone, so nothing an agent runs can read the secret with `env`.
    assert "RUNTIME_TOKEN" not in text, "the runtime token variable is inherited by commands"
    assert _TOKEN not in text, "the runtime token value is visible to commands"


async def test_a_command_with_env_extra_still_cannot_reach_the_token(live_server) -> None:
    """The exec-with-extra-env path builds ``dict(os.environ)`` itself; it inherits the popped environment too."""
    _proc, _root, port = live_server
    async with aiohttp.ClientSession() as session:
        ws = await _connect(session, port, _TOKEN)
        try:
            text = await _exec_env(ws, env_extra={_MARKER_NAME: "override-value"})
        finally:
            await ws.close()
    assert "override-value" in text, "env_extra must reach the command"
    assert "RUNTIME_TOKEN" not in text, "the runtime token variable is inherited with env_extra set"
    assert _TOKEN not in text, "the runtime token value is visible with env_extra set"


@pytest.mark.skipif(
    sys.platform != "linux" or not hasattr(os, "openpty"),
    reason="PTY ops require a POSIX/Linux pseudo-terminal",
)
async def test_a_terminal_command_cannot_reach_the_token(live_server) -> None:
    """The pty path also copies ``os.environ`` per session; the pop covers it the same way."""
    _proc, _root, port = live_server
    async with aiohttp.ClientSession() as session:
        text = await _pty_env(session, port, _TOKEN)
    # Control: the terminal's shell ran and printed its environment, as the exec test asserts the marker.
    assert _MARKER_NAME in text, "the marker variable is missing from the terminal environment"
    assert "RUNTIME_TOKEN" not in text, "the runtime token variable is inherited by terminal commands"
    assert _TOKEN not in text, "the runtime token value is visible to terminal commands"


async def test_the_server_still_knows_its_secret(live_server) -> None:
    """The pop moved the secret, it did not drop it: right token connects, wrong token is refused."""
    _proc, _root, port = live_server
    async with aiohttp.ClientSession() as session:
        ws = await _connect(session, port, _TOKEN)
        await ws.close()

        with pytest.raises(aiohttp.WSServerHandshakeError) as excinfo:
            await _connect(session, port, "wrong-token")
    assert excinfo.value.status == 401, "the wrong-token connection must be refused with 401, not a dead server"


async def test_a_server_without_the_token_refuses_to_start(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    port = _free_port()
    direct = subprocess.Popen(
        [sys.executable, "-m", "primer_runtime.server"],
        env=_server_env(None, root, port),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(asyncio.to_thread(direct.communicate), timeout=30)
    assert direct.returncode != 0, "the server must not start without its token"
    output = (stdout + stderr).decode(errors="replace")
    assert _MISSING_TOKEN_ERROR in output, "the server must fail with the existing error text"
    assert _TOKEN not in output and _MARKER_VALUE not in output