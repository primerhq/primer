"""A real primer API process and a real primer-runner process, each in its own throwaway home, with a loopback
proxy between them that a test can cut. Used by the tests of a remote machine that run whole processes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

import httpx

from tests._support.remote_machine import REPO, end_group, free_port, until

_BEARER = re.compile(rb"authorization:\s*bearer\s+([^\r\n]+)", re.IGNORECASE)


#: The real ``primer-runner`` entry point, the way pyproject's ``primer-runner`` script runs it: the module has no
#: __main__ guard, so ``-m primer.runner.cli`` would be a silent no-op, and the console script itself may not be
#: installed in a linked venv.
_ENTRY_POINT = [sys.executable, "-c", "import sys; from primer.runner.cli import app; sys.exit(app())"]


def process_env(home: Path, **extra: str) -> dict[str, str]:
    """A clean environment: nothing of this user's but PATH, a home of its own, no cluster, no downloads."""
    home.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "PRIMER_HOME_DIR": str(home / "primer"),
        "PYTHONPATH": f"{REPO}:{REPO / 'runtime'}",
        "KUBECONFIG": "/nonexistent/none",
        "HF_HUB_OFFLINE": "1",
        **extra,
    }


class Process:
    """One process this test started, leader of its own group, its output appended to one log file."""

    def __init__(self, argv: list[str], *, env: dict[str, str], log: Path, cwd: Path) -> None:
        self.argv, self.env, self.log, self.cwd = argv, env, log, cwd
        self._child: subprocess.Popen | None = None
        #: The command line of every start, as ``ps`` shows it.
        self.shown: list[str] = []

    def start(self) -> None:
        with open(self.log, "ab") as out:
            self._child = subprocess.Popen(
                self.argv, env=self.env, cwd=self.cwd, stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
            )
        self.look()

    def look(self) -> None:
        """Note the command line the process shows now."""
        shown = subprocess.run(
            ["ps", "-ww", "-o", "args=", "-p", str(self.pid)], capture_output=True, text=True, check=False,
        ).stdout
        self.shown.append(shown)

    @property
    def pid(self) -> int:
        assert self._child is not None
        return self._child.pid

    def ended(self) -> bool:
        return self._child is None or self._child.poll() is not None

    async def stop(self, seconds: float = 15.0) -> None:
        if self.ended():
            return
        self.look()
        assert self._child is not None
        self._child.send_signal(signal.SIGTERM)
        try:
            await until(self.ended, seconds, f"{self.argv[-1]} to stop")
        finally:
            end_group(self.pid)
            self._child.wait(timeout=5)

    def text(self) -> str:
        return self.log.read_text(errors="replace") if self.log.exists() else ""


class Proxy:
    """A forwarder on loopback from the runner to primer. :meth:`cut` drops every open connection; new ones still
    go through. It keeps the bearer tokens it sees, so a test can look for them in logs."""

    def __init__(self, target_port: int) -> None:
        self._target = target_port
        self._server: asyncio.Server | None = None
        self._open: set[asyncio.StreamWriter] = set()
        self.tokens: set[str] = set()
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    def cut(self) -> int:
        """Drop every connection open now; how many sockets that was."""
        dropped = list(self._open)
        for writer in dropped:
            writer.transport.abort()
        self._open.clear()
        return len(dropped)

    async def aclose(self) -> None:
        if self._server is not None:
            self._server.close()
            self.cut()
            await self._server.wait_closed()

    async def target_for(self, request_line: bytes) -> int:
        """The port a new connection goes to; ``request_line`` is its first line."""
        return self._target

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await reader.readline()
            up_reader, up_writer = await asyncio.open_connection("127.0.0.1", await self.target_for(request_line))
        except OSError:
            writer.close()
            return
        up_writer.write(request_line)
        self._open.update((writer, up_writer))
        try:
            await asyncio.gather(self._pipe(reader, up_writer, keep=True), self._pipe(up_reader, writer))
        finally:
            self._open.difference_update((writer, up_writer))

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, keep: bool = False) -> None:
        tail = b""
        with contextlib.suppress(OSError):
            while chunk := await reader.read(65536):
                if keep:
                    seen = tail + chunk
                    self.tokens.update(found.decode("latin-1").strip() for found in _BEARER.findall(seen))
                    tail = seen[-512:]
                writer.write(chunk)
                await writer.drain()
        writer.close()


class Primer:
    """``primer api`` (with its own worker) on a loopback port, over one SQLite file that survives a restart."""

    def __init__(self, base: Path, *, env_extra: dict[str, str] | None = None) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        env = process_env(
            base / "primer-home",
            PRIMER_HOST="127.0.0.1",
            PRIMER_PORT=str(self.port),
            PRIMER_DB__PROVIDER="sqlite",
            PRIMER_DB__CONFIG__PATH=str(base / "primer.sqlite"),
            PRIMER_AUTO_BOOTSTRAP="false",
            **(env_extra or {}),
        )
        self.process = Process([sys.executable, "-m", "primer", "api"], env=env, log=base / "api.log", cwd=base)

    async def start(self) -> None:
        self.process.start()
        async with httpx.AsyncClient(base_url=self.url, timeout=5) as client:

            async def healthy() -> bool:
                if self.process.ended():
                    raise AssertionError(f"primer ended while starting:\n{self.process.text()[-3000:]}")
                with contextlib.suppress(httpx.HTTPError):
                    return (await client.get("/v1/health")).status_code == 200
                return False

            await until(healthy, 60.0, "primer to answer /v1/health")


class Runner:
    """``primer-runner``, its folder and home under ``base``.

    By default it runs against the stand-in Docker (``tests._support.remote_machine``), so no engine is needed.
    ``real_docker=True`` runs the real ``primer-runner`` entry point (``primer.runner.cli:app``, which pyproject's
    ``primer-runner`` script points at) instead, talking to the machine's own Docker engine through
    ``DOCKER_HOST``/the usual sockets: the whole-path end-to-end case. One argument, no other behaviour changes, so
    the stand-in tests keep working unchanged.

    ``local=True`` runs the same real entry point with no engine and no ``DOCKER_HOST`` at all: the runner's
    ``local`` workspaces are real folders under ``folder / "workspaces"``, sandboxed by the machine's own sandbox.
    """

    def __init__(self, base: Path, *, real_docker: bool = False, local: bool = False) -> None:
        self.folder = base / "runner"
        self.docker = base / "docker"
        self.join_output = ""
        self._base = base
        if local:
            # A machine of the local kind keeps the real entry point and needs no engine, so no ``DOCKER_HOST`` is
            # handed back and the folder starts empty.
            self._command = list(_ENTRY_POINT)
            self._env = process_env(base / "runner-home")
        else:
            # The real runner talks to the machine's Docker engine; the clean env drops DOCKER_HOST, so hand it back
            # when the operator set one (a socket path or tcp://). The stand-in never needs it.
            engine = {"DOCKER_HOST": os.environ["DOCKER_HOST"]} if real_docker and os.environ.get("DOCKER_HOST") else {}
            if real_docker:
                # The real entry point is the pyproject console script (``primer-runner = primer.runner.cli:app``);
                # the module has no __main__ guard, so ``-m primer.runner.cli`` would be a silent no-op. The script
                # itself may not be installed in a linked venv, so invoke the entry point the same way it does.
                self._command = list(_ENTRY_POINT)
            else:
                self._command = [sys.executable, "-m", "tests._support.remote_machine", str(self.docker)]
            self._env = process_env(base / "runner-home", **engine)
        self.process = Process(
            [*self._command, "start", "--folder", str(self.folder)],
            env=self._env, log=base / "runner.log", cwd=base,
        )

    async def join(self, url: str, token: str) -> None:
        """``join``, the token on standard input."""
        child = await asyncio.create_subprocess_exec(
            *self._command, "join", url, "--folder", str(self.folder),
            env=self._env, cwd=self._base, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(child.communicate(f"{token}\n".encode()), 60)
        self.join_output = out.decode(errors="replace")
        assert child.returncode == 0, f"join failed:\n{self.join_output.replace(token, '<join token>')}"

    def connections(self) -> int:
        """How often this runner has said it is connected to primer."""
        return self.process.text().count("connected to primer '")


__all__ = ["Primer", "Process", "Proxy", "Runner", "process_env"]
