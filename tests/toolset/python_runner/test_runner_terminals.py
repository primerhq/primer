"""A python tool keeps to its own terminal.

Only a terminal made here, holding made-up text, is read; the control is the same read without the runner.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tty
from collections.abc import Iterator

import pytest

from primer.toolset.python_runner import runners as runners_mod
from primer.toolset.python_runner.protocol import build_request
from primer.toolset.python_runner.runners import IsolationLevel, LocalHardenedRunner

pytestmark = pytest.mark.skipif(
    runners_mod.detect_local_isolation() not in (IsolationLevel.SANDBOX_EXEC, IsolationLevel.LANDLOCK),
    reason="this host cannot confine a tool's file access",
)

_MODULE = """
import os, select

def run(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError:
        return "refused"
    ready = select.select([fd], [], [], 3)[0]
    return "got" if ready and b"made-up-mark" in os.read(fd, 100) else "nothing"

def devices(names):
    return [len(open(d, "rb").read(1)) for d in names]
"""


async def _call(fn: str, args: dict[str, object]) -> object:
    request = build_request(
        module=_MODULE, fn=fn, phase="call", args=args, ctx={}, cpu_seconds=10, address_space_bytes=512 * 1024 * 1024,
    )
    request["allow_network"] = False
    response = await LocalHardenedRunner(env={}).run(request, timeout_seconds=30)
    assert response.ok, response.error
    return response.value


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


async def test_a_tool_reads_no_other_terminal(other_terminal: tuple[int, str]) -> None:
    typing, name = other_terminal
    os.write(typing, b"made-up-mark\n")
    control = subprocess.run(
        [sys.executable, "-I", "-S", "-c", f"{_MODULE}\nprint(run({name!r}))"],
        capture_output=True, text=True, timeout=30,
    )
    assert control.stdout.strip() == "got", control.stderr

    os.write(typing, b"made-up-mark\n")
    assert await _call("run", {"path": name}) == "refused"


async def test_a_tool_still_reads_the_plain_devices() -> None:
    # Landlock never gave a tool /dev/zero.
    names = ["/dev/null", "/dev/urandom", *(["/dev/zero"] if sys.platform == "darwin" else [])]

    assert await _call("devices", {"names": names}) == [0, 1, *([1] if sys.platform == "darwin" else [])]
