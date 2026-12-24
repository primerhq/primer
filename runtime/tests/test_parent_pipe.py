"""Tests for the parent-pipe mode of ``python -m primer_runtime.server``.

With ``PRIMER_RUNTIME_PARENT_PIPE`` set, the runtime takes its token as the first line of standard input
(never in the environment) and stops as on SIGTERM when standard input ends. Without the variable, nothing
changes: the token comes from ``PRIMER_RUNTIME_TOKEN`` and standard input is never read or watched.

The kill tests start a small wrapper process that stands in for the program that starts the runtime: the wrapper
holds the runtime's stdin pipe, so SIGKILLing the wrapper closes that pipe exactly as the death of that program
would. Every process these tests signal is one they started, identified by its own pid; nothing scans the host.

The same code reads the pipe on Windows, so what needs no Unix call runs there too; the rest is marked and named in
``conftest.py``.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import types
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from primer_runtime import process_group, server, winjob
from primer_runtime.exec import run_exec
from primer_runtime.locks import WorkspaceLockTable
from primer_runtime.server import PROTOCOL_VERSION, _read_parent_token

RUNTIME_DIR = Path(__file__).resolve().parents[1]

needs_unix = pytest.mark.skipif(sys.platform == "win32", reason="signals, process groups and ps")

# The wrapper: reads the token line from ITS stdin (written by the test), starts the runtime with a fresh
# stdin pipe, prints the runtime's pid, then lives on holding the write end until it is killed. It must run
# from a directory where primer_runtime imports; the test passes the runtime dir as argv.
WRAPPER = r"""
import os, subprocess, sys, time
runtime_dir = sys.argv[1]
token = sys.stdin.buffer.readline().rstrip(b"\n")
env = dict(os.environ)
proc = subprocess.Popen(
    [sys.executable, "-m", "primer_runtime.server"], stdin=subprocess.PIPE, env=env, cwd=runtime_dir,
)
print(proc.pid, flush=True)
proc.stdin.write(token + b"\n")
proc.stdin.flush()
time.sleep(3600)
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _runtime_env(port: int, ws_root: Path, *, parent_pipe: bool, token: str | None = None) -> dict[str, str]:
    env = {
        **os.environ,
        "RUNTIME_HOST": "127.0.0.1",
        "RUNTIME_PORT": str(port),
        "WORKSPACE_ROOT": str(ws_root),
        "PYTHONPATH": str(RUNTIME_DIR),
    }
    if parent_pipe:
        env["PRIMER_RUNTIME_PARENT_PIPE"] = "1"
    else:
        env.pop("PRIMER_RUNTIME_PARENT_PIPE", None)
        env["PRIMER_RUNTIME_TOKEN"] = token or ""
    return env


def _pid_gone(pid: int) -> bool:
    """Gone means exited: the pid is unknown, or what is left is a zombie waiting to be reaped."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    state = subprocess.run(
        ["ps", "-o", "state=", "-p", str(pid)], capture_output=True, text=True, timeout=10,
    ).stdout.strip()
    return state == "" or state.startswith("Z")


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if sys.platform != "win32":  # there it would let a port that is being served be bound again
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


async def _wait_port(port: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            return
        except OSError:
            await asyncio.sleep(0.1)
    raise AssertionError(f"the runtime never opened port {port}")


async def _connect(port: int, token: str) -> tuple[aiohttp.ClientSession, aiohttp.ClientWebSocketResponse]:
    session = aiohttp.ClientSession()
    ws = await session.ws_connect(f"http://127.0.0.1:{port}/", headers={"Authorization": f"Bearer {token}"})
    await ws.send_json({"req_id": 0, "op": "hello", "args": {"protocol": PROTOCOL_VERSION, "client": "test/0"}})
    resp = await ws.receive_json()
    assert resp["ok"] is True, f"handshake failed: {resp}"
    return session, ws


def _start_wrapper(token: str, port: int, ws_root: Path) -> tuple[subprocess.Popen, int]:
    """Start the wrapper (the runtime's parent) and return it with the runtime's pid."""
    ws_root.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, "-c", WRAPPER, str(RUNTIME_DIR)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_runtime_env(port, ws_root, parent_pipe=True),
        cwd=str(RUNTIME_DIR),
    )
    assert proc.stdin is not None
    proc.stdin.write(token.encode() + b"\n")
    proc.stdin.flush()
    runtime_pid = int(proc.stdout.readline().strip())  # type: ignore[union-attr]
    return proc, runtime_pid


# ---------------------------------------------------------------------------
# the token on standard input; the variable removed; the process stops with the parent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_command_runs_and_end_of_input_stops_the_runtime(tmp_path: Path) -> None:
    """The whole parent pipe on every system: the token line, a command while the pipe is read, the end of input."""
    port = _free_port()
    token = "pipe-token-everywhere"
    proc = subprocess.Popen(
        [sys.executable, "-m", "primer_runtime.server"], stdin=subprocess.PIPE,
        env=_runtime_env(port, tmp_path, parent_pipe=True), cwd=str(RUNTIME_DIR),
    )
    try:
        proc.stdin.write(token.encode() + b"\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]
        await _wait_port(port)
        session, ws = await _connect(port, token)
        try:
            # On Windows a program that got the pipe as its input would not even start while the pipe is being read.
            await ws.send_json({"req_id": 1, "op": "exec", "args": {"cmd": ["echo", "hi"], "access": "read"}})
            output = b""
            while (frame := await asyncio.wait_for(ws.receive_json(), timeout=30)).get("event") != "exit":
                assert frame.get("ok") is not False, frame
                output += base64.b64decode(frame["data"]["data_b64"]) if frame.get("event") == "stdout" else b""
            assert (frame["data"]["code"], output.strip()) == (0, b"hi")
        finally:
            await ws.close()
            await session.close()
        proc.stdin.close()  # type: ignore[union-attr]
        await asyncio.wait_for(asyncio.to_thread(proc.wait), timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


@needs_unix
@pytest.mark.asyncio
async def test_token_from_stdin_stops_when_stdin_ends(tmp_path: Path) -> None:
    port = _free_port()
    token = "pipe-token-abc123"
    wrapper, runtime_pid = _start_wrapper(token, port, tmp_path)
    try:
        await _wait_port(port)
        session, ws = await _connect(port, token)
        try:
            # The runtime serves with the token from standard input.
            await ws.send_json({"req_id": 1, "op": "health", "args": {}})
            resp = await asyncio.wait_for(ws.receive_json(), timeout=5)
            assert resp["ok"] is True
        finally:
            await ws.close()
            await session.close()
        # The parent is gone: standard input ends, the runtime stops as on SIGTERM.
        wrapper.kill()
        wrapper.wait(timeout=10)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (_port_free(port) and _pid_gone(runtime_pid)):
            await asyncio.sleep(0.1)
        assert _port_free(port), "the port is still taken after the parent died"
        assert _pid_gone(runtime_pid), "the runtime is still there after the parent died"
        # The token is in no log line.
        logs = (wrapper.stderr.read() or b"").decode(errors="replace")
        assert token not in logs
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
            wrapper.wait(timeout=10)
        if not _pid_gone(runtime_pid):
            try:
                os.kill(runtime_pid, 15)
            except ProcessLookupError:
                pass


@pytest.mark.asyncio
async def test_bytes_after_the_first_line_are_ignored(tmp_path: Path) -> None:
    """The token is the first line; bytes the parent writes after it are ignored, and end of input stops."""
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "primer_runtime.server"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_runtime_env(port, tmp_path, parent_pipe=True),
        cwd=str(RUNTIME_DIR),
    )
    try:
        proc.stdin.write(b"first-line-token\n")  # type: ignore[union-attr]
        proc.stdin.flush()
        await _wait_port(port)
        # Extra bytes after the first line: the token reader took the first line; the watcher drains these.
        proc.stdin.write(b"more bytes that are not the token\nand more\n")  # type: ignore[union-attr]
        proc.stdin.flush()
        await asyncio.sleep(1.0)
        assert proc.poll() is None, "the runtime stopped on bytes after the first line"
        # End of input: the runtime stops as on SIGTERM. If it does not, wait_for raises TimeoutError.
        proc.stdin.close()  # type: ignore[union-attr]
        await asyncio.wait_for(asyncio.to_thread(proc.wait), timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


@pytest.mark.asyncio
async def test_an_empty_line_is_the_error_of_a_missing_token(tmp_path: Path) -> None:
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "primer_runtime.server"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_runtime_env(port, tmp_path, parent_pipe=True),
        cwd=str(RUNTIME_DIR),
    )
    proc.stdin.write(b"\n")  # type: ignore[union-attr]
    proc.stdin.flush()
    proc.stdin.close()  # type: ignore[union-attr]
    rc = await asyncio.to_thread(proc.wait)
    assert rc != 0, "an empty token line must be refused like a missing token"
    assert b"token" in proc.stderr.read().lower()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_stdin_ending_before_a_token_is_the_error_of_a_missing_token(tmp_path: Path) -> None:
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "primer_runtime.server"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_runtime_env(port, tmp_path, parent_pipe=True),
        cwd=str(RUNTIME_DIR),
    )
    proc.stdin.close()  # type: ignore[union-attr]
    rc = await asyncio.to_thread(proc.wait)
    assert rc != 0
    assert b"token" in proc.stderr.read().lower()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_token_line_over_the_limit_is_refused(tmp_path: Path) -> None:
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "primer_runtime.server"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_runtime_env(port, tmp_path, parent_pipe=True),
        cwd=str(RUNTIME_DIR),
    )
    proc.stdin.write(b"x" * 5000 + b"\n")  # type: ignore[union-attr]
    proc.stdin.flush()
    proc.stdin.close()  # type: ignore[union-attr]
    rc = await asyncio.to_thread(proc.wait)
    assert rc != 0, "a token line over 4 KiB must be refused, not truncated"


# ---------------------------------------------------------------------------
# with a client connected
# ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _piped_client(
    ws_root: Path, token: str,
) -> AsyncIterator[tuple[subprocess.Popen, aiohttp.ClientWebSocketResponse]]:
    """A runtime started with a parent pipe, and a client connected to it."""
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "primer_runtime.server"], stdin=subprocess.PIPE,
        env=_runtime_env(port, ws_root, parent_pipe=True), cwd=str(RUNTIME_DIR),
    )
    try:
        proc.stdin.write(token.encode() + b"\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]
        await _wait_port(port)
        session, ws = await _connect(port, token)
        try:
            yield proc, ws
        finally:
            await ws.close()
            await session.close()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


@pytest.mark.asyncio
async def test_a_connected_client_and_its_command_do_not_hold_the_stop(tmp_path: Path) -> None:
    """They are ended with the runtime at once, not after the server has waited for them."""
    async with _piped_client(tmp_path, "pipe-token-connected") as (proc, ws):
        args = {"cmd": ["sh", "-c", "echo up; exec sleep 60"], "access": "read"}
        await ws.send_json({"req_id": 1, "op": "exec", "args": args})
        while (await asyncio.wait_for(ws.receive_json(), timeout=30)).get("event") != "stdout":
            pass
        started = time.monotonic()
        proc.stdin.close()  # type: ignore[union-attr]
        await asyncio.wait_for(asyncio.to_thread(proc.wait), timeout=30)
        took = time.monotonic() - started
        assert took < 4.5, f"the stop took {took:.1f} s"


@pytest.mark.asyncio
async def test_a_git_the_runtime_starts_gets_none_of_the_pipe(tmp_path: Path) -> None:
    # On Windows a git that got the pipe as its input would not start while the runtime is reading it.
    async with _piped_client(tmp_path, "pipe-token-git") as (_proc, ws):
        args = {"files": {"a.txt": base64.b64encode(b"x").decode()}, "message": "m"}
        await ws.send_json({"req_id": 1, "op": "state_commit", "args": args})
        answer = await asyncio.wait_for(ws.receive_json(), timeout=30)
        assert answer["ok"] is True, answer


# ---------------------------------------------------------------------------
# without the variable, nothing changes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "asks"), [("1", True), ("0", False), ("", False), ("true", False)])
def test_only_1_turns_the_parent_pipe_mode_on(monkeypatch: pytest.MonkeyPatch, value: str, asks: bool) -> None:
    monkeypatch.setenv("PRIMER_RUNTIME_PARENT_PIPE", value)

    assert server._parent_pipe_requested() is asks


@pytest.mark.asyncio
async def test_a_refused_hello_is_not_kept_among_the_live_sockets(tmp_path: Path) -> None:
    app = server.build_app(token="hello-token", workspace_root=str(tmp_path))
    headers = {"Authorization": "Bearer hello-token"}

    def hello(protocol: str) -> str:
        return json.dumps({"req_id": 0, "op": "hello", "args": {"protocol": protocol, "client": "test/0"}})

    async with TestClient(TestServer(app)) as client:
        live = app[server._KEY_LIVE_SOCKETS]
        for first in (b"bytes", "not json", '{"op": "exec"}', hello("x.y"), hello("999.0")):
            ws = await client.ws_connect("/", headers=headers)
            await (ws.send_bytes(first) if isinstance(first, bytes) else ws.send_str(first))
            assert (await ws.receive(timeout=5)).type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
            await ws.close()
        assert len(live) == 0, f"{len(live)} refused connections are still counted as live"

        ws = await client.ws_connect("/", headers=headers)  # the control: an accepted one is there while it is open
        await ws.send_str(hello(PROTOCOL_VERSION))
        await ws.receive_json(timeout=5)
        await ws.send_json({"req_id": 1, "op": "health", "args": {}})
        await ws.receive_json(timeout=5)
        assert len(live) == 1
        await ws.close()


def test_a_stdin_that_cannot_be_read_stops_the_runtime() -> None:
    # The descriptor is closed under the watch, so its read raises: that must stop the process as the end of input does.
    code = (
        "import asyncio, os\n"
        "from aiohttp.web_runner import GracefulExit\n"
        "from primer_runtime.server import _watch_stdin\n"
        "async def main():\n"
        "    os.close(0)\n"
        "    _watch_stdin(asyncio.get_running_loop())\n"
        "    await asyncio.sleep(10)\n"
        "try:\n"
        "    asyncio.run(main())\n"
        "except GracefulExit:\n"
        "    print('stopped')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=RUNTIME_DIR, capture_output=True, text=True, timeout=30,
        stdin=subprocess.PIPE,
    )

    assert done.stdout == "stopped\n", done.stderr


@pytest.mark.asyncio
async def test_without_the_variable_stdin_is_never_read_or_watched(tmp_path: Path) -> None:
    port = _free_port()
    token = "env-token-xyz789"
    proc = subprocess.Popen(
        [sys.executable, "-m", "primer_runtime.server"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_runtime_env(port, tmp_path, parent_pipe=False, token=token),
        cwd=str(RUNTIME_DIR),
    )
    try:
        await _wait_port(port)
        session, ws = await _connect(port, token)  # the token from the ENVIRONMENT still works
        try:
            await ws.send_json({"req_id": 1, "op": "health", "args": {}})
            resp = await asyncio.wait_for(ws.receive_json(), timeout=5)
            assert resp["ok"] is True
        finally:
            await ws.close()
            await session.close()
        # Standard input ends: with the variable unset the runtime must NOT stop (it never watched stdin).
        proc.stdin.write(b"garbage that must never be read\n")  # type: ignore[union-attr]
        proc.stdin.flush()
        proc.stdin.close()  # type: ignore[union-attr]
        await asyncio.sleep(2.0)
        assert proc.poll() is None, "without the variable the runtime stopped on stdin EOF; nothing may change"
        assert _port_free(port) is False, "the port must still be served"
        # SIGTERM still stops it, as always.
        proc.terminate()
        rc = await asyncio.wait_for(asyncio.to_thread(proc.wait), timeout=30)
        if sys.platform != "win32":  # there terminate() ends the process without asking it
            assert rc == 0, f"SIGTERM did not stop the runtime cleanly: {rc}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# no child of the runtime inherits the runtime's stdin or the token
# ---------------------------------------------------------------------------


@needs_unix
@pytest.mark.asyncio
async def test_a_child_reading_stdin_gets_nothing_of_ours(tmp_path: Path) -> None:
    port = _free_port()
    token = "pipe-token-child"
    wrapper, runtime_pid = _start_wrapper(token, port, tmp_path)
    try:
        await _wait_port(port)
        session, ws = await _connect(port, token)
        try:
            # cat with no stdin_b64: the exec gives it DEVNULL, so it reads end-of-file at once and exits.
            # Had it inherited the runtime's stdin pipe, it would block until the pipe ended: the timeout catches it.
            await ws.send_json({"req_id": 5, "op": "exec", "args": {"cmd": ["cat"], "access": "read"}})
            exit_frame = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                frame = await asyncio.wait_for(ws.receive_json(), timeout=5)
                if frame.get("event") == "exit" and frame.get("req_id") == 5:
                    exit_frame = frame
                    break
            assert exit_frame is not None, "cat never exited: it may have inherited the runtime's stdin"
            assert exit_frame["data"]["code"] == 0
            # The token and the variable are in no child's environment.
            await ws.send_json({"req_id": 6, "op": "exec", "args": {"cmd": ["/bin/sh", "-c", "env"], "access": "read"}})
            env_out = b""
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                frame = await asyncio.wait_for(ws.receive_json(), timeout=5)
                if frame.get("req_id") != 6:
                    continue
                if frame.get("event") == "stdout":
                    env_out += base64.b64decode(frame["data"]["data_b64"])
                elif frame.get("event") == "exit":
                    break
            assert token.encode() not in env_out, "the token reached a child's environment"
            assert b"PRIMER_RUNTIME_PARENT_PIPE" not in env_out, "the parent-pipe variable reached a child"
        finally:
            await ws.close()
            await session.close()
    finally:
        wrapper.kill()
        wrapper.wait(timeout=10)
        if not _pid_gone(runtime_pid):
            try:
                os.kill(runtime_pid, 15)
            except ProcessLookupError:
                pass


@needs_unix
@pytest.mark.asyncio
async def test_the_token_is_in_neither_ps_nor_the_environment_file(tmp_path: Path) -> None:
    port = _free_port()
    token = "ps-token-unique-9f3"
    wrapper, runtime_pid = _start_wrapper(token, port, tmp_path)
    try:
        await _wait_port(port)
        # ps eww shows the runtime's environment: the token was never there (it arrived on stdin).
        listing = subprocess.run(
            ["ps", "eww", "-p", str(runtime_pid)], capture_output=True, text=True, timeout=10,
        ).stdout
        assert token not in listing, "the token is visible in ps eww"
        environ_file = Path(f"/proc/{runtime_pid}/environ")
        if environ_file.exists():  # Linux; macOS has no /proc
            assert token.encode() not in environ_file.read_bytes(), "the token is in /proc/<pid>/environ"
    finally:
        wrapper.kill()
        wrapper.wait(timeout=10)
        if not _pid_gone(runtime_pid):
            try:
                os.kill(runtime_pid, 15)
            except ProcessLookupError:
                pass


# ---------------------------------------------------------------------------
# a second runtime started by the same parent does not keep the first one's pipe open
# ---------------------------------------------------------------------------


@needs_unix
@pytest.mark.asyncio
async def test_a_second_runtime_does_not_keep_the_firsts_pipe_open(tmp_path: Path) -> None:
    port_a, port_b = _free_port(), _free_port()
    token_a, token_b = "token-a", "token-b"
    wrapper_a, pid_a = _start_wrapper(token_a, port_a, tmp_path / "a")
    wrapper_b, pid_b = _start_wrapper(token_b, port_b, tmp_path / "b")
    try:
        await _wait_port(port_a)
        await _wait_port(port_b)
        # The first runtime's parent is killed while the second lives: the first must still see its stdin end.
        wrapper_a.kill()
        wrapper_a.wait(timeout=10)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (_port_free(port_a) and _pid_gone(pid_a)):
            await asyncio.sleep(0.1)
        assert _port_free(port_a) and _pid_gone(pid_a), "the first runtime did not stop with its parent"
        # The second is untouched.
        assert not _pid_gone(pid_b), "the second runtime died with the first"
        assert not _port_free(port_b), "the second runtime's port closed with the first"
        session, ws = await _connect(port_b, token_b)
        await ws.close()
        await session.close()
        wrapper_b.kill()
        wrapper_b.wait(timeout=10)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (_port_free(port_b) and _pid_gone(pid_b)):
            await asyncio.sleep(0.1)
        assert _port_free(port_b) and _pid_gone(pid_b)
    finally:
        for wrapper, pid in ((wrapper_a, pid_a), (wrapper_b, pid_b)):
            if wrapper.poll() is None:
                wrapper.kill()
                wrapper.wait(timeout=10)
            if not _pid_gone(pid):
                try:
                    os.kill(pid, 15)
                except ProcessLookupError:
                    pass


# ---------------------------------------------------------------------------
# the kill test: SIGKILL while a client is connected and a command runs
# ---------------------------------------------------------------------------


@needs_unix
@pytest.mark.asyncio
async def test_sigkill_of_the_parent_ends_the_runtime_and_its_command(tmp_path: Path) -> None:
    port = _free_port()
    token = "kill-token-1"
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    wrapper, runtime_pid = _start_wrapper(token, port, ws_root)
    try:
        await _wait_port(port)
        session, ws = await _connect(port, token)
        try:
            # A command runs, holding the client's attention: it writes its pid, then execs sleep so the pid
            # IS the session leader the runtime's stop must take down.
            pidfile = ws_root / "cmd.pid"
            await ws.send_json({
                "req_id": 9, "op": "exec",
                "args": {"cmd": ["/bin/sh", "-c", f"echo $$ > {pidfile}; exec sleep 60"], "access": "read"},
            })
            deadline = time.monotonic() + 10
            command_pid = 0
            while time.monotonic() < deadline:
                if pidfile.exists():
                    command_pid = int(pidfile.read_text().strip())
                    break
                await asyncio.sleep(0.05)
            assert command_pid, "the command never started"
            await asyncio.sleep(0.3)  # let the command settle into sleep

            # The parent is SIGKILLed with the client still connected and the command running.
            killed_at = time.monotonic()
            wrapper.kill()
            gone_by = None
            while time.monotonic() - killed_at < 10:
                if _port_free(port) and _pid_gone(runtime_pid) and _pid_gone(command_pid):
                    gone_by = time.monotonic() - killed_at
                    break
                await asyncio.sleep(0.1)
            assert gone_by is not None, (
                f"10 s after the SIGKILL: port free={_port_free(port)} runtime gone={_pid_gone(runtime_pid)} "
                f"command gone={_pid_gone(command_pid)}"
            )
            print(f"SIGKILL to port free and command gone: {gone_by:.2f}s")
        finally:
            await ws.close()
            await session.close()
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
            wrapper.wait(timeout=10)
        for pid in (runtime_pid,):
            if not _pid_gone(pid):
                try:
                    os.kill(pid, 15)
                except ProcessLookupError:
                    pass


# ---------------------------------------------------------------------------
# what a finished command left running goes with a parent-pipe runtime, and only with it
# ---------------------------------------------------------------------------


def _leaves(pidfile: Path, *, ignoring_term: bool = False) -> str:
    """A shell line that leaves a program running behind it, with that program's pid in *pidfile*."""
    # Ignored before the program starts, so that a terminal's hang-up (and, for one, SIGTERM) finds it deaf.
    ignored = "TERM HUP" if ignoring_term else "HUP"
    return f'trap "" {ignored}; sleep 60 >/dev/null 2>&1 </dev/null & echo $! > {shlex.quote(str(pidfile))}'


async def _to_its_exit(ws: aiohttp.ClientWebSocketResponse, req_id: int, op: str, script: str) -> None:
    """Run *script* as a command (``exec``) or in a terminal (``pty_open``) and wait for it to end."""
    args = {"cmd": ["/bin/sh", "-c", script], "access": "read"}
    await ws.send_json({"req_id": req_id, "op": op, "args": args})
    while (frame := await asyncio.wait_for(ws.receive_json(), timeout=10)).get("event") != "exit":
        assert frame.get("ok") is not False, frame


def _kill_left(pids: list[int]) -> None:
    for pid in pids:
        if not _pid_gone(pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


@needs_unix
@pytest.mark.asyncio
@pytest.mark.parametrize("stopped_by", ["sigterm", "the parent gone"])
async def test_a_stopping_runtime_ends_what_finished_commands_left_running(tmp_path: Path, stopped_by: str) -> None:
    port = _free_port()
    token = "left-token-1"
    ws_root = tmp_path / "ws"
    wrapper, runtime_pid = _start_wrapper(token, port, ws_root)
    pidfiles = [ws_root / name for name in ("job.pid", "deaf.pid", "terminal.pid")]
    left: list[int] = []
    try:
        await _wait_port(port)
        session, ws = await _connect(port, token)
        try:
            await _to_its_exit(ws, 1, "exec", _leaves(pidfiles[0]))
            await _to_its_exit(ws, 2, "exec", _leaves(pidfiles[1], ignoring_term=True))
            await _to_its_exit(ws, 3, "pty_open", _leaves(pidfiles[2]))
            left = [int(pidfile.read_text()) for pidfile in pidfiles]
            await _to_its_exit(ws, 4, "exec", "true")
            assert not any(_pid_gone(pid) for pid in left), "they stay while the runtime runs"

            if stopped_by == "sigterm":
                os.kill(runtime_pid, signal.SIGTERM)
            else:
                wrapper.kill()
            deadline = time.monotonic() + 4  # a parent gives it a few seconds
            while time.monotonic() < deadline and not all(_pid_gone(pid) for pid in (runtime_pid, *left)):
                await asyncio.sleep(0.05)
            assert [_pid_gone(pid) for pid in left] == [True, True, True]
            assert _pid_gone(runtime_pid)
        finally:
            await ws.close()
            await session.close()
    finally:
        wrapper.kill()
        wrapper.wait(timeout=10)
        _kill_left([runtime_pid, *left])


@needs_unix
@pytest.mark.asyncio
async def test_a_runtime_without_a_parent_pipe_leaves_them_running(tmp_path: Path) -> None:
    port = _free_port()
    token = "container-token-1"
    pidfile = tmp_path / "job.pid"
    runtime = subprocess.Popen(
        [sys.executable, "-m", "primer_runtime.server"], cwd=str(RUNTIME_DIR),
        env=_runtime_env(port, tmp_path, parent_pipe=False, token=token),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    left: list[int] = []
    try:
        await _wait_port(port)
        session, ws = await _connect(port, token)
        await _to_its_exit(ws, 1, "exec", _leaves(pidfile))
        left = [int(pidfile.read_text())]
        await ws.close()
        await session.close()

        runtime.terminate()
        await asyncio.to_thread(runtime.wait, 10)

        assert not _pid_gone(left[0])
    finally:
        runtime.kill()
        runtime.wait(timeout=10)
        _kill_left(left)


@needs_unix
@pytest.mark.asyncio
async def test_a_runtime_without_a_parent_pipe_keeps_no_command_groups(tmp_path: Path) -> None:
    # It never ends them, so it must not look through them after every command either.
    pidfile = tmp_path / "job.pid"
    args = {"cmd": ["/bin/sh", "-c", _leaves(pidfile)], "access": "read"}
    async for _ in run_exec(1, args, str(tmp_path), WorkspaceLockTable()):
        pass
    try:
        assert process_group._COMMAND_GROUPS == set()
    finally:
        _kill_left([int(pidfile.read_text())])


@needs_unix
@pytest.mark.asyncio
async def test_a_command_group_is_kept_only_while_something_in_it_lives(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(process_group, "_COMMAND_GROUPS", set())
    monkeypatch.setattr(process_group, "_KEEP_GROUPS", True)
    locks = WorkspaceLockTable()

    async def run(script: str) -> None:
        args = {"cmd": ["/bin/sh", "-c", script], "access": "read"}
        async for _ in run_exec(1, args, str(tmp_path), locks):
            pass

    from primer_runtime.pty_op import PtyRegistry, start_pty  # Unix only, so not at the top of the module

    pidfile = tmp_path / "job.pid"
    await run("true")
    assert process_group._COMMAND_GROUPS == set()
    await run(_leaves(pidfile))
    job = int(pidfile.read_text())
    try:
        (group,) = process_group._COMMAND_GROUPS
        await run("true")
        assert process_group._COMMAND_GROUPS == {group}

        os.kill(job, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while not _pid_gone(job):
            assert time.monotonic() < deadline
            await asyncio.sleep(0.02)

        async def send(_frame: str) -> None:
            pass

        # A terminal that ends counts as a command ending.
        args = {"cmd": ["/bin/sh", "-c", "true"]}
        await start_pty(2, args, str(tmp_path), send, PtyRegistry())
        await asyncio.sleep(0)
        assert process_group._COMMAND_GROUPS == set()
    finally:
        _kill_left([job])


@needs_unix
@pytest.mark.asyncio
async def test_a_group_that_ends_by_itself_is_forgotten_without_another_command(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(process_group, "_COMMAND_GROUPS", set())
    monkeypatch.setattr(process_group, "_KEEP_GROUPS", False)  # the runtime turns it on; put back after the test
    monkeypatch.setattr(process_group, "FORGET_EVERY_S", 0.02, raising=False)
    monkeypatch.setenv("PRIMER_RUNTIME_PARENT_PIPE", "1")
    monkeypatch.delenv("PRIMER_RUNTIME_TOKEN", raising=False)
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(server, "_read_parent_token", lambda: "timer-token-1")
    monkeypatch.setattr(server, "_watch_stdin", lambda loop: None)
    apps: list[web.Application] = []
    monkeypatch.setattr(server.web, "run_app", lambda app, **_: apps.append(app))
    server.main()  # the app as the runtime builds it, started and stopped here instead of served

    def timers() -> int:
        return sum(task.get_coro().__name__ == "keep_forgetting_dead_groups" for task in asyncio.all_tasks())

    pidfile = tmp_path / "job.pid"
    runner = web.AppRunner(apps[0])
    await runner.setup()
    try:
        assert timers() == 1
        args = {"cmd": ["/bin/sh", "-c", _leaves(pidfile)], "access": "read"}
        async for _ in run_exec(1, args, str(tmp_path), WorkspaceLockTable()):
            pass
        job = int(pidfile.read_text())
        try:
            assert len(process_group._COMMAND_GROUPS) == 1
            os.kill(job, signal.SIGKILL)  # it ends, and no other command runs
            deadline = time.monotonic() + 5
            while process_group._COMMAND_GROUPS:
                assert time.monotonic() < deadline, "the ended group is still remembered"
                await asyncio.sleep(0.02)
        finally:
            _kill_left([job])
    finally:
        await runner.cleanup()
    await asyncio.sleep(0)
    assert timers() == 0


# ---------------------------------------------------------------------------
# the token read's bounds, unit-tested with the clock and the pipe under control
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _token_pipe(data: bytes, close_writer: bool = False) -> Iterator[int]:
    """A pipe holding *data*, yielding its read end as an fd for ``_read_parent_token``.

    ``_read_parent_token`` reads the fd it is given (0, standard input, in production); the tests hand it the
    read end of an ``os.pipe()``. *close_writer* ends the pipe after *data*, so the read sees end of input.
    """
    read_fd, write_fd = os.pipe()

    def write() -> None:
        # From a thread: a Windows pipe holds 4 KiB, and nothing reads it yet.
        with contextlib.suppress(OSError):
            view = memoryview(data)
            while view:
                view = view[os.write(write_fd, view):]
        if close_writer:
            os.close(write_fd)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    try:
        yield read_fd
    finally:
        try:
            os.close(read_fd)
        except OSError:
            pass  # the reader (or the timeout path) may already have closed it
        writer.join(timeout=5)
        if not close_writer:
            os.close(write_fd)


def test_read_parent_token_reads_the_first_line() -> None:
    with _token_pipe(b"the-token\nsecond line ignored\n") as fd:
        assert _read_parent_token(fd) == "the-token"


def test_read_parent_token_strips_crlf() -> None:
    with _token_pipe(b"crlf-token\r\n") as fd:
        assert _read_parent_token(fd) == "crlf-token"


def test_read_parent_token_empty_line() -> None:
    with _token_pipe(b"\n") as fd:
        assert _read_parent_token(fd) == ""


def test_read_parent_token_stdin_ended() -> None:
    with _token_pipe(b"", close_writer=True) as fd:
        assert _read_parent_token(fd) == ""


def test_read_parent_token_over_the_limit() -> None:
    with _token_pipe(b"x" * 5000 + b"\n") as fd:
        with pytest.raises(RuntimeError, match="4096"):
            _read_parent_token(fd)


def test_read_parent_token_at_the_limit() -> None:
    with _token_pipe(b"y" * 4096 + b"\n") as fd:
        assert len(_read_parent_token(fd)) == 4096


def test_read_parent_token_times_out(monkeypatch) -> None:
    import primer_runtime.server as server
    monkeypatch.setattr(server, "_TOKEN_READ_TIMEOUT_S", 0.3)
    read_fd, write_fd = os.pipe()  # open, nothing ever written
    try:
        t0 = time.monotonic()
        with pytest.raises(RuntimeError, match="within"):
            _read_parent_token(read_fd)
        assert time.monotonic() - t0 < 2.0
        # The reader thread is still blocked; feed it a line so it ends before the fd is closed or reused.
        os.write(write_fd, b"wake\n")
        time.sleep(0.1)
    finally:
        os.close(write_fd)
        os.close(read_fd)

# ---------------------------------------------------------------------------
# Windows, faked where the platform is asked, so that it is checked on every system
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("parent_pipe", [True, False], ids=["parent pipe", "token in the environment"])
def test_on_windows_the_job_and_the_path_rule_come_before_the_token(
    tmp_path: Path, monkeypatch, parent_pipe: bool,
) -> None:
    seen: list[str] = []

    def note(step: str) -> None:
        seen.append(f"{step} rule={os.environ.get('NoDefaultCurrentDirectoryInExePath')}")

    class Job:
        def __init__(self, *, kill_on_close: bool) -> None:
            assert kill_on_close

        def add(self, pid: int) -> None:
            assert pid == os.getpid()
            # The token of the environment is still there: it has not been read yet. (Asked for outside the assert,
            # which would print the whole environment on a failure.)
            unread = "PRIMER_RUNTIME_TOKEN" in os.environ
            assert unread is not parent_pipe
            note("job")

    def read_token() -> str:
        note("token")
        return "order-token"

    monkeypatch.setattr(server, "WINDOWS", True)
    monkeypatch.setattr(server, "winjob", types.SimpleNamespace(Job=Job), raising=False)
    monkeypatch.setattr(server, "_read_parent_token", read_token)
    monkeypatch.setattr(server.web, "run_app", lambda app, **_: note("serve"))
    # Set first so that what main() sets is taken away again after the test.
    monkeypatch.setenv("NoDefaultCurrentDirectoryInExePath", "")
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath")
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    if parent_pipe:
        monkeypatch.setenv("PRIMER_RUNTIME_PARENT_PIPE", "1")
        monkeypatch.delenv("PRIMER_RUNTIME_TOKEN", raising=False)
    else:
        monkeypatch.delenv("PRIMER_RUNTIME_PARENT_PIPE", raising=False)
        monkeypatch.setenv("PRIMER_RUNTIME_TOKEN", "order-token")

    server.main()

    token = ["token rule=1"] if parent_pipe else []
    assert seen == ["job rule=1", *token, "serve rule=1"]


@pytest.mark.asyncio
async def test_on_windows_commands_are_left_to_the_job_objects(monkeypatch) -> None:
    # Windows has neither killpg nor SIGKILL; a command's job and the runtime's job do this work there.
    monkeypatch.setattr(process_group, "WINDOWS", True)
    monkeypatch.setattr(process_group, "_COMMAND_GROUPS", set())
    monkeypatch.setattr(process_group, "_KEEP_GROUPS", True)
    monkeypatch.delattr(os, "killpg", raising=False)
    monkeypatch.delattr(signal, "SIGKILL", raising=False)

    process_group.remember_group(4242)
    assert process_group._COMMAND_GROUPS == set()
    process_group.forget_dead_groups()
    await process_group.stop_command_groups()


def test_the_git_that_is_asked_for_sh_gets_none_of_our_input(monkeypatch) -> None:
    # On Windows a child that inherits standard input may wait for the parent-pipe read to end before it starts.
    asked: dict[str, object] = {}
    monkeypatch.setattr(winjob.subprocess, "run", lambda *args, **kwargs: asked.update(kwargs))

    assert winjob._sh_of.__wrapped__("git") is None

    assert asked["stdin"] == subprocess.DEVNULL
