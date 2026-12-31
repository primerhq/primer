"""Routes a runner and primer's other processes use to reach a machine: no login cookie or API token (join token,
machine key or signed ticket), and none is in the API document, so none becomes an agent tool.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

import aiohttp
import pydantic
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.websockets import WebSocket, WebSocketDisconnect

from primer.model.except_ import NotFoundError, ValidationError
from primer.model.runner import (
    CLOSE_BAD_MESSAGE,
    CLOSE_KEY_REMOVED,
    CLOSE_KIND_UNAVAILABLE,
    CLOSE_WORKSPACE_GONE,
    CLOSE_WORKSPACE_UNAVAILABLE,
    MAX_KEY_CHARS,
    CreateParams,
    DestroyParams,
    RunnerMachine,
)
from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value
from primer.model.workspace import WorkspaceProvider, WorkspaceProviderType
from primer.workspace.remote.hub import MAX_FRAME_BYTES, MachineCallError, MachineHub
from primer.workspace.remote.proof import (
    CLOCK_SKEW_SECONDS,
    is_post_quantum,
    join_token_hash,
    read_public_key,
    read_stream_ticket,
    verify_new_key,
)
from primer.workspace.remote.relay import ClientSide, ServerSide, relay

log = logging.getLogger(__name__)

runners_router = APIRouter()

_FORWARDED = "x-primer-forwarded"
_MAX_STREAM_MESSAGE_BYTES = 16 * 1024 * 1024  # uvicorn's own limit for what comes in
_ENV_SECONDS = 10.0
_JOIN_REFUSED = "this join token is wrong, used or expired"
# How the internal stream route says why the machine opened no stream (the runner's codes); anything else is "this
# workspace, not now".
_STREAM_CLOSE = {
    "not_found": CLOSE_WORKSPACE_GONE, "unavailable": CLOSE_KIND_UNAVAILABLE, "refused": CLOSE_KIND_UNAVAILABLE,
}


class _Join(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    token: str = Field(..., min_length=1, max_length=256, repr=False)
    public_key: str = Field(..., min_length=1, max_length=MAX_KEY_CHARS)


class _NewKey(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    provider_id: str = Field(..., min_length=1, max_length=200)
    public_key: str = Field(..., min_length=1, max_length=MAX_KEY_CHARS)
    signature: str = Field(..., min_length=1, max_length=MAX_KEY_CHARS)


class _Call(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    method: Literal["create", "destroy"]
    params: dict[str, Any] = Field(..., repr=False)
    timeout: float = Field(..., gt=0, le=3600)


class _StreamRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    env: dict[str, str] = Field(..., repr=False)


_PARAMS: dict[str, type[CreateParams] | type[DestroyParams]] = {"create": CreateParams, "destroy": DestroyParams}


def _hub(connection: Request | WebSocket) -> MachineHub:
    return connection.app.state.machine_hub


def _bearer(headers: Headers) -> str:
    scheme, _, value = headers.get("authorization", "").partition(" ")
    return value if scheme == "Bearer" else ""


async def _stream_request(websocket: WebSocket) -> _StreamRequest | None:
    """The caller's first message, held to a control frame's limits; None when it is not that."""
    try:
        async with asyncio.timeout(_ENV_SECONDS):
            text = await websocket.receive_text()
        if len(text.encode()) > MAX_FRAME_BYTES:
            return None
        return _StreamRequest.model_validate_json(text)
    except (TimeoutError, KeyError, pydantic.ValidationError):  # KeyError: a binary message
        return None


async def _deny(websocket: WebSocket, status: int) -> None:
    """Refuse the handshake with an HTTP status the other side can read."""
    await websocket.send_denial_response(Response(status_code=status))


@runners_router.post("/runners/join", include_in_schema=False)
async def join(body: _Join, request: Request) -> dict[str, str]:
    """A machine trades its one-time token for its key being known."""
    if read_public_key(body.public_key) is None:
        raise ValidationError("public_key is not a machine key")
    refused = HTTPException(401, detail=_JOIN_REFUSED)
    digest = join_token_hash(body.token)
    if digest is None:
        raise refused
    storage = request.app.state.storage_provider
    machines = storage.get_storage(RunnerMachine)
    found = await machines.find(
        Predicate(left=FieldRef(name="join_token_hash"), op=Op.EQ, right=Value(value=digest)),
        OffsetPage(offset=0, length=1),
    )
    if not found.items:
        raise refused
    machine = found.items[0]
    provider = await storage.get_storage(WorkspaceProvider).get(machine.id)
    expires = machine.join_token_expires_at
    if (
        provider is None
        or provider.provider != WorkspaceProviderType.REMOTE
        or expires is None
        or datetime.now(UTC) > expires + timedelta(seconds=CLOCK_SKEW_SECONDS)
    ):
        raise refused
    try:
        # Fenced on the hash, so a token used twice at the same moment works once.
        written = await machines.patch_if(
            machine.id,
            {"public_key": body.public_key, "join_token_hash": None, "join_token_expires_at": None, "connection_id": None},
            where={"join_token_hash": [digest]},
        )
    except NotFoundError:
        written = None
    if written is None:
        raise refused
    log.info("machine %.64r joined", machine.id)
    return {"provider_id": machine.id, "machine_name": provider.config.machine_name}


@runners_router.post("/runners/key", include_in_schema=False, status_code=204)
async def replace_key(body: _NewKey, request: Request) -> None:
    """A machine that joined with an Ed25519 key trades it for an ML-DSA one, which the old key signs.

    Asked again with the key that is already stored it says yes again: the machine may not have heard the first answer.
    """
    if not is_post_quantum(body.public_key) or read_public_key(body.public_key) is None:
        raise ValidationError("public_key is not an ML-DSA-65 public key")
    machines = request.app.state.storage_provider.get_storage(RunnerMachine)
    machine = await machines.get(body.provider_id)
    old = None if machine is None else machine.public_key
    if old == body.public_key:
        return
    refused = HTTPException(401, detail="unknown machine or key")
    if old is None or is_post_quantum(old):
        raise refused
    if not verify_new_key(old, body.provider_id, body.public_key, body.signature):
        raise refused
    try:
        written = await machines.patch_if(
            body.provider_id, {"public_key": body.public_key, "connection_id": None}, where={"public_key": [old]}
        )
    except NotFoundError:
        written = None
    if written is None:
        raise refused
    # What another process holds under the old key ends at that process's next look at the row.
    await _hub(request).drop(body.provider_id, CLOSE_KEY_REMOVED)
    log.info("machine %.64r has a new key", body.provider_id)


@runners_router.websocket("/runners/connect")
async def connect(websocket: WebSocket) -> None:
    await _hub(websocket).serve(websocket)


@runners_router.websocket("/runners/streams")
async def streams(websocket: WebSocket) -> None:
    """A runner's end of one workspace stream."""
    hub = _hub(websocket)
    raw = _bearer(websocket.headers)
    ticket = read_stream_ticket(hub.secret, raw)
    if ticket is None:
        await _deny(websocket, 401)
        return
    if _FORWARDED in websocket.headers:
        hub.note_peer(websocket)
    if await hub.adopt_stream(ticket, websocket):
        await websocket.state.released.wait()
    elif ticket.owner_url == hub.owner_url() or _FORWARDED in websocket.headers:
        await _deny(websocket, 401)
    else:
        await _forward(websocket, ticket.owner_url, raw, hub.tls)


async def _forward(websocket: WebSocket, owner_url: str, ticket: str, tls: ssl.SSLContext | None) -> None:
    """A load balancer brought the stream to another API process than the one that asked for it: pass it on."""
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls or True)) as session:
        try:
            owner = await session.ws_connect(
                f"{owner_url.rstrip('/')}/v1/runners/streams",
                headers={"Authorization": f"Bearer {ticket}", _FORWARDED: "1"},
                max_msg_size=_MAX_STREAM_MESSAGE_BYTES,
            )
        except aiohttp.WSServerHandshakeError as exc:
            await _deny(websocket, 401 if exc.status == 401 else 503)
            return
        except (aiohttp.ClientError, OSError) as exc:  # the host only: an address can hold a password
            log.warning(
                "cannot reach %s, which asked for a stream (%s); check PRIMER_ADVERTISE_URL there, and over https "
                "PRIMER_TLS_CA_FILE here",
                urlsplit(owner_url).hostname, type(exc).__name__,
            )
            await _deny(websocket, 503)
            return
        async with owner:
            await websocket.accept()
            await relay(ServerSide(websocket), ClientSide(owner))


@runners_router.post("/internal/runners/{provider_id}/calls", include_in_schema=False)
async def internal_call(provider_id: str, body: _Call, request: Request) -> dict[str, Any]:
    """Another process of this deployment asks the owner of the connection for a create or a destroy."""
    hub = _hub(request)
    try:
        params = _PARAMS[body.method].model_validate(body.params)
    except pydantic.ValidationError:
        raise ValidationError(f"params do not fit a {body.method} call") from None
    if not hub.internal_tickets.accept(
        _bearer(request.headers), provider_id=provider_id, workspace_id=params.workspace_id, action=body.method
    ):
        raise HTTPException(401, detail="not a ticket for this call")
    hub.note_peer(request)
    try:
        value = await hub.call(provider_id, body.method, params, timeout=body.timeout)
    except MachineCallError as exc:
        if exc.code == "unreachable":
            raise HTTPException(503, detail=exc.message) from None
        return {"ok": False, "error": {"code": exc.code, "message": exc.message}}
    return {"ok": True, "value": value}


@runners_router.websocket("/internal/runners/{provider_id}/workspaces/{workspace_id}/stream")
async def internal_stream(websocket: WebSocket, provider_id: str, workspace_id: str) -> None:
    """Another process of this deployment asks the owner for a stream to one workspace's runtime.

    The caller's first message is ``{"env": {...}}`` (too large for a header); the answer is ``{"ok": true}``, and
    every message after it is passed as it is. 4404: the machine does not have the workspace. 4424: the machine cannot
    use that kind of workspace now. 4503: no stream to this one now.
    """
    hub = _hub(websocket)
    if not hub.internal_tickets.accept(
        _bearer(websocket.headers), provider_id=provider_id, workspace_id=workspace_id, action="stream"
    ):
        await _deny(websocket, 401)
        return
    hub.note_peer(websocket)
    if not hub.connected(provider_id):
        await _deny(websocket, 503)
        return
    await websocket.accept()
    try:
        request = await _stream_request(websocket)
    except WebSocketDisconnect:
        return
    if request is None:
        await websocket.close(CLOSE_BAD_MESSAGE)
        return
    try:
        machine = await hub.open_stream(provider_id, workspace_id, request.env)
    except MachineCallError as exc:
        reason = exc.message.encode()[:120].decode(errors="ignore")  # a close reason holds 123 bytes
        await websocket.close(_STREAM_CLOSE.get(exc.code, CLOSE_WORKSPACE_UNAVAILABLE), reason)
        return
    try:
        await websocket.send_text('{"ok":true}')
        await relay(ServerSide(websocket), ServerSide(machine), revoked=machine.state.revoked)
    finally:
        hub.release(machine)


__all__ = ["runners_router"]
