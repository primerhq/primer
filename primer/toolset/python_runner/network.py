"""The connections that the code of a Python tool opens.

Its process cannot open one. primer does, by the rule for every address its tools go to
(:func:`primer.common.netguard.vet_host`), and hands the open socket over.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import socket
from typing import Any

import httpx

from primer.common import netguard

#: For one address of a host, where the code names no time.
CONNECT_SECONDS = 10.0

#: The most it may name. The time limit of a tool is far below it.
_MOST_SECONDS = 3600.0

#: Of the reason for a failure. The tool's process reads an answer in one piece, and a character can take 12 bytes.
_REASON_CHARS = 500


async def connect(host: str, port: int, timeout: float | None) -> socket.socket:
    """A connection to ``host``, whose addresses are tried in turn, each for ``timeout``, as ``socket.create_connection`` does."""
    loop, failed = asyncio.get_running_loop(), None
    for address in await netguard.vet_host(host, port):
        with contextlib.ExitStack() as unless_connected:
            try:
                connection = unless_connected.enter_context(
                    socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM)
                )
                connection.setblocking(False)
                async with asyncio.timeout(CONNECT_SECONDS if timeout is None else min(timeout, _MOST_SECONDS)):
                    await loop.sock_connect(connection, (address, port))
            except OSError as exc:
                failed = exc
                continue
            connection.setblocking(True)      # the two processes share this, and Python expects it of a socket it is given
            unless_connected.pop_all()
            return connection
    raise failed


async def connect_for(wanted: dict[str, Any]) -> socket.socket | bytes:
    """The connection that a line of the tool's process asks for, or what to answer when there is none: the arguments of
    the ``OSError`` that the code gets."""
    try:
        (host, port), timeout = wanted["connect"], wanted["timeout"]
        if not (isinstance(host, str) and isinstance(port, int) and 0 < port < 65536):
            raise ValueError("a connection needs the name or address of a host and a port from 1 to 65535")
        if timeout is not None and not (isinstance(timeout, int | float) and timeout >= 0):     # NaN is not either
            raise ValueError("the time for a connection is a number of seconds from 0")
        return await connect(host, port, timeout)
    except netguard.EgressRefused as exc:
        reason: list[Any] = [errno.EACCES, str(exc)]
    except TimeoutError:
        reason = [errno.ETIMEDOUT, f"connecting to {host} port {port} timed out"]
    except OSError as exc:
        reason = [exc.errno, exc.strerror] if exc.errno and exc.strerror else [str(exc)]
    except (httpx.RequestError, ValueError, TypeError, KeyError) as exc:
        reason = [str(exc)]
    return json.dumps([*reason[:-1], reason[-1][:_REASON_CHARS]]).encode()


__all__ = ["CONNECT_SECONDS", "connect", "connect_for"]
