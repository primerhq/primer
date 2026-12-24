"""A confined command keeps to its own terminal.

Real sandbox, the policy from ``build_policy`` over a fake home, the commands through the exec tool and the
terminal. Only a terminal made here, holding made-up text, is read; the control is the same read without the
sandbox.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import sys
import tempfile
import tty
from collections.abc import Iterator
from pathlib import Path

import pytest

import primer.workspace.local.confine as confine_mod
from primer.api.config import AppConfig
from primer.common import hardening
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.workspace.local.confine import ExecIsolation, build_policy
from primer.workspace.local.pty_host import LocalPtySession
from primer.workspace.local.tools.exec_ import Exec, ExecArgs

pytestmark = pytest.mark.skipif(not hasattr(os, "openpty"), reason="needs a terminal")

MARK = b"made-up-mark\n"
_READ = """
import os, select, sys
try:
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
except OSError:
    print("refused")
    raise SystemExit
ready = select.select([fd], [], [], 3)[0]
print("got" if ready and b"made-up-mark" in os.read(fd, 100) else "nothing")
"""


def _template(*, privileged: bool = False) -> WorkspaceTemplate:
    return WorkspaceTemplate(
        description="terminal probe", provider_id="local-1", backend=LocalTemplateConfig(privileged=privileged),
    )


async def _run(root: Path, command: str, *, privileged: bool = False) -> str:
    from primer.workspace.tool import ToolCallContext

    ctx = ToolCallContext.model_construct(
        workspace_id="ws-1", session_id="s-1", agent_id="a-1", call_id="c-1", abort=asyncio.Event(), session=None,
    )
    tool = Exec(root, template=_template(privileged=privileged))
    result = await tool.execute(ExecArgs(command=command, description="terminal probe", timeout_ms=60_000), ctx)
    return result.output


@pytest.fixture
def root(monkeypatch) -> Iterator[Path]:
    base = Path(tempfile.mkdtemp(prefix="psk-", dir="/var/tmp")).resolve()
    (base / "home").mkdir()
    (base / "ws").mkdir()
    monkeypatch.setattr(confine_mod, "_account_home", lambda: None)  # this world has one home
    monkeypatch.setenv("HOME", str(base / "home"))
    policy = build_policy(AppConfig(host="127.0.0.1", port=8123))
    if policy.level is ExecIsolation.UNAVAILABLE:
        shutil.rmtree(base, ignore_errors=True)
        pytest.skip("this host cannot sandbox (no sandbox-exec, no working bwrap)")
    monkeypatch.setattr(confine_mod, "_POLICY", policy)
    try:
        yield base / "ws"
    finally:
        confine_mod.discard_workspace_temp(base / "ws")
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def other_terminal() -> Iterator[tuple[int, str]]:
    """A terminal of this test's own: its typing end and its name."""
    master, slave = os.openpty()
    tty.setraw(slave)
    try:
        yield master, os.ttyname(slave)
    finally:
        os.close(master)
        os.close(slave)


def test_the_rule_covers_every_kind_of_terminal_name_and_no_plain_device() -> None:
    pattern = re.search(r'regex #"([^"]*)"', hardening.MACOS_OWN_TERMINAL_RULE).group(1)

    for name in ("/dev/ttys000", "/dev/ttysa", "/dev/ttyp0", "/dev/ptyp0", "/dev/cu.made-up"):
        assert re.search(pattern, name), name
    for name in ("/dev/tty", "/dev/null", "/dev/zero", "/dev/urandom", "/dev/ptmx"):
        assert not re.search(pattern, name), name


async def test_a_command_reads_no_other_terminal(root: Path, other_terminal: tuple[int, str]) -> None:
    typing, name = other_terminal
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(_READ)} {name}"

    os.write(typing, MARK)
    assert "got" in await _run(root, command, privileged=True), "the control read nothing"
    os.write(typing, MARK)
    assert "refused" in await _run(root, command)


async def test_a_command_still_reads_the_plain_devices(root: Path) -> None:
    command = "for d in /dev/null /dev/zero /dev/urandom; do head -c 1 $d >/dev/null && echo read $d; done"

    output = await _run(root, command)

    assert all(f"read /dev/{name}" in output for name in ("null", "zero", "urandom")), output


async def test_a_command_on_its_own_terminal_still_reads_it(root: Path) -> None:
    command = 'tty; IFS= read -r line < /dev/tty && echo "got:$line"'
    session = LocalPtySession(root=root, template=_template(), cmd=["/bin/sh", "-c", command])
    await session.start()
    chunks = bytearray()

    async def drain() -> None:
        async for chunk in session.output():
            chunks.extend(chunk)

    try:
        await session.write(b"typed here\n")
        await asyncio.wait_for(drain(), timeout=30)
    finally:
        await session.close()

    assert b"got:typed here" in chunks, bytes(chunks)
    # On Linux the command has a device folder of its own, where the server's terminal has no name.
    if sys.platform == "darwin":
        assert b"/dev/ttys" in chunks, bytes(chunks)
