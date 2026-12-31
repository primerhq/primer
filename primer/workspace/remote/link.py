"""How primer reaches a machine's workspaces: every call and stream goes to the connection's owner over the internal
routes. "No such workspace" stays apart from "cannot be reached now": only the first reads as gone. No ticket, token or
env value is logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from pydantic import BaseModel

from primer.int.storage_provider import StorageProvider
from primer.model.except_ import NotFoundError, WorkspaceUnreachableError
from primer.model.runner import (
    CLOSE_BAD_MESSAGE,
    CLOSE_KEY_REMOVED,
    CLOSE_KIND_UNAVAILABLE,
    CLOSE_WORKSPACE_GONE,
    RunnerMachine,
)
from primer.model.workspace_refusal import MachineOfflineError
from primer.workspace.remote.hub import MachineCallError
from primer.workspace.remote.pieces import PIECE_BYTES, PieceSocket
from primer.workspace.remote.proof import mint_internal_ticket

log = logging.getLogger(__name__)

_CONNECT_SECONDS = 10.0
_CALL_MARGIN_SECONDS = 30.0  # past the owner's own limit, so that it gives up first and says why
_STREAM_SECONDS = 45.0  # the owner waits up to 30 s for the runner's stream
_CLOSE_SECONDS = 5.0


class MachineLink:
    """One remote provider's machine, as this process reaches it."""

    def __init__(
        self,
        storage_provider: StorageProvider,
        *,
        provider_id: str,
        machine_name: str,
        secret: str,
        owner_url: Callable[[], str],
        local_url: str | None = None,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self._machines = storage_provider.get_storage(RunnerMachine)
        self.provider_id = provider_id
        self.machine_name = machine_name
        self._secret = secret
        # This process's own advertised address, and where it reaches itself (None in a process that serves no API).
        self._owner_url = owner_url
        self._local_url = local_url
        # Whom this process trusts when it calls another one over https; None: the system's authorities.
        self._tls = tls
        self._session: aiohttp.ClientSession | None = None

    async def machine(self) -> RunnerMachine:
        """The machine's row; :class:`MachineOfflineError` when it is not online."""
        row = await self._machines.get(self.provider_id)
        if row is None or row.owner_url is None or not row.online(datetime.now(UTC)):
            raise self._offline(row)
        return row

    async def call(self, method: str, params: BaseModel, *, workspace_id: str, timeout: float) -> dict[str, Any]:
        """One call to the machine: a refusal is :class:`MachineCallError`; no answer is :class:`MachineOfflineError`
        (what the machine did is unknown, so leave things as they are).
        """
        row = await self.machine()
        base = self._base(row)
        try:
            async with self._client().post(
                f"{base}/v1/internal/runners/{self.provider_id}/calls",
                json={"method": method, "params": params.model_dump(mode="json"), "timeout": timeout},
                headers=self._bearer(workspace_id, method),
                timeout=aiohttp.ClientTimeout(total=timeout + _CALL_MARGIN_SECONDS, sock_connect=_CONNECT_SECONDS),
                allow_redirects=False,
                server_hostname=self._server_name(base),
            ) as response:
                if response.status != 200:
                    raise self._turned_away(row, base, response.status, await _detail(response))
                answer = await response.json()
        except (aiohttp.ClientError, OSError, ValueError) as exc:  # TimeoutError is an OSError
            raise self._unreachable(row, base, exc) from None
        if not answer.get("ok"):
            error = answer.get("error") or {}
            raise MachineCallError(str(error.get("code")), str(error.get("message")))
        return answer.get("value") or {}

    async def dial(self, workspace_id: str, env: dict[str, str]) -> PieceSocket:
        """A new stream to the runtime of ``workspace_id``: :class:`NotFoundError` (no such workspace),
        MachineOfflineError or WorkspaceUnreachableError.
        """
        row = await self.machine()
        base = self._base(row)
        url = f"{base}/v1/internal/runners/{self.provider_id}/workspaces/{workspace_id}/stream"
        try:
            async with asyncio.timeout(_STREAM_SECONDS):
                ws = await self._client().ws_connect(
                    url,
                    headers=self._bearer(workspace_id, "stream"),
                    max_msg_size=2 * PIECE_BYTES,
                    timeout=aiohttp.ClientWSTimeout(ws_close=_CLOSE_SECONDS),
                    server_hostname=self._server_name(base),
                )
                try:
                    await ws.send_str(json.dumps({"env": env}))
                    answer = await ws.receive()
                    if answer.type == aiohttp.WSMsgType.TEXT and answer.data == '{"ok":true}':
                        return PieceSocket(ws)
                    raise self._no_stream(row, workspace_id, answer, ws.close_code)
                except BaseException:
                    await ws.close()
                    raise
        except aiohttp.WSServerHandshakeError as exc:
            raise self._turned_away(row, base, exc.status, None) from None
        except (aiohttp.ClientError, OSError, ValueError) as exc:
            raise self._unreachable(row, base, exc) from None

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()

    # ----- helpers ----------------------------------------------------------

    def _client(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # Streams are long-lived connections: no limit on how many at once, and no overall deadline on one.
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=0, ssl=self._tls or True),
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=_CONNECT_SECONDS),
            )
        return self._session

    def _base(self, row: RunnerMachine) -> str:
        """The owner's address: the local one when this process is the owner."""
        if self._local_url is not None and row.owner_url == self._owner_url():
            return self._local_url
        return str(row.owner_url).rstrip("/")

    def _server_name(self, base: str) -> str | None:
        """The name to look for in the certificate when this process dials itself over loopback: the advertised one."""
        if base != self._local_url or not base.startswith("https:"):
            return None
        return urlsplit(self._owner_url()).hostname

    def _bearer(self, workspace_id: str, action: str) -> dict[str, str]:
        ticket = mint_internal_ticket(self._secret, self.provider_id, workspace_id, action)
        return {"Authorization": f"Bearer {ticket}"}

    def _offline(self, row: RunnerMachine | None, why: str | None = None) -> MachineOfflineError:
        return MachineOfflineError(
            self.machine_name,
            last_seen_at=row.last_seen_at if row is not None else None,
            provider_id=self.provider_id,
            reason=why,
        )

    def _unreachable(self, row: RunnerMachine, base: str, exc: BaseException) -> MachineOfflineError:
        if isinstance(exc, aiohttp.ClientConnectorCertificateError):
            why = getattr(exc.certificate_error, "verify_message", None) or type(exc.certificate_error).__name__
            return self._offline(
                row,
                f"the certificate of the primer process at {_shown(base)} was refused ({why}); check "
                "PRIMER_ADVERTISE_URL on that process and PRIMER_TLS_CA_FILE on this one",
            )
        return self._offline(
            row,
            f"no answer from the primer process at {_shown(base)}, which holds its connection ({type(exc).__name__}); "
            "check advertise_url (PRIMER_ADVERTISE_URL) on that process",
        )

    def _turned_away(self, row: RunnerMachine, base: str, status: int, detail: str | None) -> Exception:
        """An owner that answers a request with something other than a yes. Nothing reads as "gone" here."""
        shown = _shown(base)
        if status == 401:
            log.error(
                "the primer process at %s refused this process's ticket for machine %r: do both use one session "
                "secret, and are their clocks right?", shown, self.machine_name,
            )
        said = f": {detail}" if detail else ""
        return self._offline(row, f"the primer process at {shown} answered HTTP {status}{said}")

    def _no_stream(
        self, row: RunnerMachine, workspace_id: str, answer: aiohttp.WSMessage, code: int | None
    ) -> Exception:
        """Why the owner gave no stream, from the close code of the internal route."""
        reason = answer.extra if answer.type == aiohttp.WSMsgType.CLOSE else None
        if code == CLOSE_WORKSPACE_GONE:
            return NotFoundError(f"workspace {workspace_id!r} is not on machine {self.machine_name!r}")
        if code == CLOSE_KEY_REMOVED:
            return self._offline(row, "its key was removed")
        if code == CLOSE_KIND_UNAVAILABLE:
            return self._offline(row, str(reason or "it gave no reason"))
        if code == CLOSE_BAD_MESSAGE:
            log.error("the owner of machine %r did not accept this process's stream request", self.machine_name)
        return WorkspaceUnreachableError(
            f"workspace {workspace_id!r} on machine {self.machine_name!r} cannot be reached now: "
            f"{reason or f'the stream was closed with {code}'}"
        )


def _shown(address: str) -> str:
    """An address for a message: without any name and password it carries."""
    parts = urlsplit(address)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


async def _detail(response: aiohttp.ClientResponse) -> str | None:
    """The problem detail of an owner's refusal, when it sent one."""
    try:
        body = await response.json(content_type=None)
    except (aiohttp.ClientError, ValueError):
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    return str(detail)[:200] if detail else None


__all__ = ["MachineLink"]
