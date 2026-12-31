"""The admin routes of a remote workspace provider's machine: join token, status, disconnect and leftovers.

A provider that is not remote is a 404. The join token, key hash and owner URL are never served or logged, and the token
route is never a tool.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from primer.api.deps import get_storage_provider, get_workspace_registry
from primer.api.registries import WorkspaceRegistry
from primer.api.errors import common_responses
from primer.api.route_tools import route_tool
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.runner import CLOSE_KEY_REMOVED, MachineStatus, RunnerMachine, RunnerReport
from primer.model.storage import CursorPage, OrderBy
from primer.model.workspace import Workspace as WorkspaceRow, WorkspaceProvider, WorkspaceProviderType
from primer.model.workspace_refusal import MachineOfflineError
from primer.workspace.remote.proof import is_post_quantum, new_join_token

logger = logging.getLogger(__name__)

#: The join token's life: one hour.
JOIN_TOKEN_SECONDS = 3600

#: Retries of the join-token write, which is fenced on the hash just read so a concurrent join or token is refused.
_JOIN_TOKEN_RETRIES = 5


class JoinTokenResponse(BaseModel):
    """Body of ``POST .../join_token``: the token once, and when it expires."""

    model_config = ConfigDict(extra="forbid")
    token: str = Field(..., description="The one-time join token. Shown once; only its hash is stored.")
    expires_at: datetime = Field(..., description="When the token stops working.")


class MachineResponse(BaseModel):
    """Body of ``GET .../machine``: the machine's status, report and leftovers. Nothing secret."""

    model_config = ConfigDict(extra="forbid")
    status: MachineStatus = Field(..., description="``never_joined``, ``online`` or ``offline``.")
    machine_name: str = Field(..., description="What a person calls this machine.")
    last_seen_at: datetime | None = Field(default=None)
    report: RunnerReport | None = Field(default=None, description="The runner's latest self-report, as sent.")
    post_quantum_key: bool | None = Field(
        default=None,
        description="Whether the machine proves itself with a key that a quantum computer cannot forge; null without a "
        "key. A machine with an older key gets a new one by itself once its primer-runner is updated and started again.",
    )
    leftovers: list[str] = Field(
        default_factory=list,
        description="Ids the report carries without a workspace row on this provider and that the machine's own "
        "clock says are older than ten minutes.",
    )


async def _require_remote(request: Request, provider_id: str) -> WorkspaceProvider:
    """The provider row, refused as missing unless it is a remote provider (404 for both cases)."""
    storage = get_storage_provider(request).get_storage(WorkspaceProvider)
    provider = await storage.get(provider_id)
    if provider is None or provider.provider != WorkspaceProviderType.REMOTE:
        raise NotFoundError(f"workspace provider {provider_id!r} is not a remote machine")
    return provider


async def _machine_row(request: Request, provider_id: str) -> RunnerMachine | None:
    return await get_storage_provider(request).get_storage(RunnerMachine).get(provider_id)


async def _drop_connection(request: Request, provider_id: str) -> None:
    """Drop the live connection with the key-removed code, if this process has a hub; others notice at their next
    write.
    """
    hub = getattr(request.app.state, "machine_hub", None)
    if hub is not None:
        await hub.drop(provider_id, CLOSE_KEY_REMOVED)


def _leftovers(report: RunnerReport | None, row_ids: set[str], *, now: datetime) -> list[str]:
    """Reported ids with no workspace row, minus those the machine says it made in the last 10 minutes.

    A create in progress has no row yet, and the machine's clock is the only age signal.
    """
    if report is None:
        return []
    recent = set(report.recent_workspace_ids)
    return [ws_id for ws_id in report.workspace_ids if ws_id not in row_ids and ws_id not in recent]


machines_router = APIRouter(tags=["remote-machines"])


@machines_router.post(
    "/workspace_providers/{provider_id}/join_token",
    response_model=JoinTokenResponse,
    summary="Create a new one-time join token for a remote machine (admin only)",
    responses=common_responses(404, 500),
)
# A join token must never enter a conversation, so this route is never a tool.
@route_tool(mapping_state="skip", skip_code="console_only")
async def create_join_token(request: Request, provider_id: str) -> JoinTokenResponse:
    """A new join token, shown once.

    The current public key is removed and the live connection dropped (4410), so a machine that has already joined
    goes offline until it joins again with the new token: an admin who suspects a leaked key gets the result they
    expect. A second call replaces the first token. The token is never logged and never an error.

    The write is fenced on the token hash just read (a concurrent join that cleared it, or another token creation,
    is refused rather than clobbered); the fenced write is retried a few times, and a token is returned only once
    its hash is confirmed stored, so a token that was never stored is never handed out.
    """
    await _require_remote(request, provider_id)
    storage = get_storage_provider(request).get_storage(RunnerMachine)
    machine = await storage.get(provider_id)
    if machine is None:
        machine = RunnerMachine(id=provider_id)
        await storage.create(machine)
    token, token_hash = new_join_token()
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=JOIN_TOKEN_SECONDS)
    await _replace_access(storage, provider_id, token_hash=token_hash, expires_at=expires_at)
    await _drop_connection(request, provider_id)
    return JoinTokenResponse(token=token, expires_at=expires_at)


async def _replace_access(
    storage: Any, provider_id: str, *, token_hash: str | None, expires_at: datetime | None,
) -> None:
    """Set the token fields and remove the key and connection, with a write fenced on the token hash just read, retried.

    After the retries a ``ConflictError``: a token is never handed out for a lost write, nor a disconnect reported done.
    """
    for _attempt in range(_JOIN_TOKEN_RETRIES):
        machine = await storage.get(provider_id)
        if machine is None:  # deleted between the guard and the read: nothing to write to.
            raise NotFoundError(f"workspace provider {provider_id!r} is not a remote machine")
        previous_hash = machine.join_token_hash
        written = await storage.patch_if(
            provider_id,
            {
                "join_token_hash": token_hash,
                "join_token_expires_at": expires_at.isoformat() if expires_at is not None else None,
                "public_key": None,
                "connection_id": None,
            },
            where={"join_token_hash": [previous_hash]},
        )
        if written is not None:
            return
        # The fence lost to a concurrent join or token: re-read and retry, a few times only.
        await asyncio.sleep(0)
    raise ConflictError(
        f"the access of workspace provider {provider_id!r} could not be replaced: "
        "another join or token change kept winning the race"
    )


@machines_router.get(
    "/workspace_providers/{provider_id}/machine",
    response_model=MachineResponse,
    summary="Read a remote machine's status, report and leftovers (admin only)",
    responses=common_responses(404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__get_remote_machine",))
async def get_machine(request: Request, provider_id: str) -> MachineResponse:
    """The machine's status: ``never_joined``, ``online`` or ``offline``, with its last report and leftovers.

    Nothing secret: no token hash, no public key, no owner URL, no connection id.
    """
    provider = await _require_remote(request, provider_id)
    machine = await _machine_row(request, provider_id)
    if machine is None:
        return MachineResponse(status="never_joined", machine_name=provider.config.machine_name)
    now = datetime.now(timezone.utc)
    leftovers: list[str] = []
    if machine.report is not None:
        row_ids = {row.id for row in await _workspace_rows(request, provider_id)}
        leftovers = _leftovers(machine.report, row_ids, now=now)
    return MachineResponse(
        status=machine.status(now),
        machine_name=provider.config.machine_name,
        last_seen_at=machine.last_seen_at,
        report=machine.report,
        post_quantum_key=None if machine.public_key is None else is_post_quantum(machine.public_key),
        leftovers=leftovers,
    )


@machines_router.delete(
    "/workspace_providers/{provider_id}/machine",
    status_code=204,
    summary="Disconnect a remote machine: remove its key and token (admin only)",
    responses=common_responses(404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def delete_machine(request: Request, provider_id: str) -> None:
    """Remove the machine's key and token, and drop its live connection (4410).

    The disconnect wins over a join in progress: the write is fenced on the token hash just read and retried, so
    a key that joins between the read and the write is cleared too; when the race is never won the route answers
    409 and drops nothing. The row stays (its last seen and report are not lost, so a disconnected machine does
    not read as one that never joined); the machine can join again with a new token. Only deleting the provider
    deletes the row.
    """
    await _require_remote(request, provider_id)
    storage = get_storage_provider(request).get_storage(RunnerMachine)
    machine = await storage.get(provider_id)
    if machine is not None:  # no row: nothing to clear, still a success.
        await _replace_access(storage, provider_id, token_hash=None, expires_at=None)
    await _drop_connection(request, provider_id)


@machines_router.delete(
    "/workspace_providers/{provider_id}/machine/leftovers/{workspace_id}",
    status_code=204,
    summary="Delete a leftover workspace on a remote machine (admin only)",
    responses=common_responses(404, 409, 500, 503),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def delete_leftover(
    request: Request,
    provider_id: str,
    workspace_id: str,
    registry: WorkspaceRegistry = Depends(get_workspace_registry),
) -> None:
    """Destroy on the machine a workspace the machine reports and primer has no row for.

    409 when primer has the workspace, or the machine made it in the last 10 minutes (a create still running has no
    row yet); 503 while the machine is offline; 404 when the machine does not report the id.
    """
    provider = await _require_remote(request, provider_id)
    machine = await _machine_row(request, provider_id)
    report = machine.report if machine is not None else None
    row = await get_storage_provider(request).get_storage(WorkspaceRow).get(workspace_id)
    if row is not None and row.provider_id == provider_id:
        raise ConflictError(f"workspace {workspace_id!r} is not a leftover: primer has it")
    if report is not None and workspace_id in report.recent_workspace_ids:
        raise ConflictError(f"workspace {workspace_id!r} was made in the last 10 minutes and may still be being set up")
    name = provider.config.machine_name
    if machine is None or machine.status(datetime.now(timezone.utc)) != "online":
        last_seen_at = None if machine is None else machine.last_seen_at
        raise MachineOfflineError(name, last_seen_at=last_seen_at, provider_id=provider_id)
    if report is None or workspace_id not in report.workspace_ids:
        raise NotFoundError(f"machine {name!r} does not report a workspace {workspace_id!r}")
    backend = await registry.get_backend(provider_id)
    await backend.destroy(workspace_id)


async def _workspace_rows(request: Request, provider_id: str) -> list[WorkspaceRow]:
    """Every workspace row on ``provider_id``, paged through the whole store (never only the first page)."""
    storage = get_storage_provider(request).get_storage(WorkspaceRow)
    from primer.model.storage import FieldRef, Op, Predicate, Value

    predicate = Predicate(left=FieldRef(name="provider_id"), op=Op.EQ, right=Value(value=provider_id))
    out: list[WorkspaceRow] = []
    cursor: str | None = None
    while True:
        page = await storage.find(
            predicate, CursorPage(cursor=cursor, length=200), order_by=[OrderBy(field="id", direction="asc")]
        )
        out.extend(page.items)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    return out


__all__ = ["machines_router"]