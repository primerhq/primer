"""More input for a running command: ``stdin_open`` of an exec, and ``exec_stdin``."""

from __future__ import annotations

import asyncio
import base64

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from primer_runtime import exec as exec_op
from primer_runtime.protocol import PROTOCOL_VERSION
from primer_runtime.server import build_app


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.mark.asyncio
async def test_a_command_reads_more_input_while_it_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(exec_op, "_STDIN_PENDING_MAX", 1000)
    async with (
        TestServer(build_app(token="t", workspace_root=str(tmp_path))) as server,
        aiohttp.ClientSession() as http,
        http.ws_connect(server.make_url("/"), headers={"Authorization": "Bearer t"}) as ws,
    ):
        async def ask(req_id: int, op: str, args: dict) -> dict:
            await ws.send_json({"req_id": req_id, "op": op, "args": args})
            return await frame(req_id)

        async def frame(req_id: int) -> dict:
            while True:
                found = await asyncio.wait_for(ws.receive_json(), 20)
                if found["req_id"] == req_id:
                    return found

        async def line() -> str:
            said = ""
            while not said.endswith("\n"):
                said += base64.b64decode((await frame(1))["data"]["data_b64"]).decode()
            return said.strip()

        assert (await ask(0, "hello", {"protocol": PROTOCOL_VERSION, "client": "test"}))["ok"]
        await ws.send_json({"req_id": 1, "op": "exec", "args": {
            "cmd": ["sh", "-c", 'read a; echo "got $a"; read b; echo "then $b"'],
            "stdin_open": True, "stdin_b64": _b64(b"one\n"),
        }})
        assert await line() == "got one"

        refused = {
            2: ({"target_req_id": 99, "data_b64": ""}, "ENOENT"),
            3: ({"data_b64": ""}, "EPROTOCOL"),
            4: ({"target_req_id": 1, "data_b64": "a"}, "EPROTOCOL"),
            5: ({"target_req_id": 1, "data_b64": _b64(b"x" * 1001)}, "EPROTOCOL"),
        }
        for req_id, (args, code) in refused.items():
            answer = await ask(req_id, "exec_stdin", args)
            assert (answer["ok"], answer["error"]["code"]) == (False, code), args

        await ws.send_json({"req_id": 6, "op": "exec_stdin", "args": {"target_req_id": 1, "data_b64": _b64(b"two\n")}})
        assert await line() == "then two"
        end = await frame(1)
        assert (end["event"], end["data"]["code"]) == ("exit", 0)
        late = await ask(7, "exec_stdin", {"target_req_id": 1, "data_b64": _b64(b"three\n")})
        assert late["error"]["code"] == "ENOENT"
