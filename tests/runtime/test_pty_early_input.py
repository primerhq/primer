"""What arrives for a terminal before its program has started is kept, not refused.

The platform's client does not wait for ``pty_open`` before it sends input, so the runtime has to know the terminal by
the time it reads the next request.
"""

from __future__ import annotations

import base64
import sys

import pytest

from primer_runtime.pty_op import _STDIN_PENDING_MAX, PtyRegistry
from tests.runtime.test_runtime_freezes import runtime  # noqa: F401 - the fixture: a real server over a real socket

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the runtime's terminals need a POSIX pseudo-terminal")


async def test_input_and_a_resize_sent_right_behind_the_open_reach_the_terminal(runtime) -> None:  # noqa: F811
    connect, _root, _url = runtime
    conn = await connect()
    typed = base64.b64encode(b"stty size\n").decode()
    pty_id = await conn.send("pty_open", {"cmd": ["/bin/sh"], "cols": 80, "rows": 24})
    resize = await conn.send("pty_resize", {"target_req_id": pty_id, "cols": 120, "rows": 40})
    stdin = await conn.send("pty_stdin", {"target_req_id": pty_id, "data_b64": typed})

    assert (await conn.reply(resize))["ok"] is True
    assert (await conn.reply(stdin))["ok"] is True
    await conn.output_contains(pty_id, b"40 120")
    await conn.ws.close()


async def test_a_close_sent_right_behind_the_open_ends_the_terminal(runtime) -> None:  # noqa: F811
    connect, _root, _url = runtime
    conn = await connect()
    pty_id = await conn.send("pty_open", {"cmd": ["sleep", "60"]})
    close = await conn.send("pty_close", {"target_req_id": pty_id})

    assert (await conn.reply(close))["ok"] is True
    await conn.until(lambda f: f.get("req_id") == pty_id and f.get("event") == "exit")
    await conn.ws.close()


def test_input_for_a_terminal_still_starting_is_bounded() -> None:
    registry = PtyRegistry()
    registry.opening(1)
    with pytest.raises(BufferError):
        registry.write_stdin(1, bytes(_STDIN_PENDING_MAX + 1))
