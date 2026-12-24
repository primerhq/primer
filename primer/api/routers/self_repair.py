"""Admin-only self-repair routes for the console: the remote-action preference singleton, applied patches and per-patch
revert, and installation status (no secrets).
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from primer.api.errors import common_responses
from primer.api.route_tools import route_tool
from primer.diagnostics.installation import installation_facts
from primer.diagnostics.patches import PatchRecord, PatchRefused, PatchStore
from primer.diagnostics.restart import last_restart
from primer.model.self_repair import (
    RemoteAction,
    SELF_REPAIR_PREFERENCE_ID,
    SelfRepairPreference,
)
from primer.observability.span_redaction import redact_text


self_repair_router = APIRouter(tags=["self-repair"])


def _preference_storage(request: Request):
    return request.app.state.storage_provider.get_storage(SelfRepairPreference)


def _patch_store(request: Request) -> PatchStore:
    store = getattr(request.app.state, "self_repair_patch_store", None)
    if store is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "subsystem_not_bootstrapped",
                "message": (
                    "the self-repair patch store is missing; the lifespan "
                    "constructs it at startup. Check server logs."
                ),
            },
        )
    return store


class _PreferenceBody(BaseModel):
    """Wire body for PUT; the enum field makes an unknown action a 422."""

    remote_action: RemoteAction


def _not_bootstrapped(message: str) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={"error": "subsystem_not_bootstrapped", "message": message},
    )


def _refusal_problem(exc: PatchRefused) -> HTTPException:
    """Status and code follow ``PatchRefused.kind``, not the message text."""
    message = str(exc)
    if exc.kind == "not_found":
        return HTTPException(
            status_code=404,
            detail={"error": "unknown_patch_id", "message": message},
        )
    if exc.kind == "conflict":
        return HTTPException(
            status_code=409,
            detail={
                "error": "patch_conflict",
                "message": message,
                "changed": list(exc.changed),
            },
        )
    if exc.kind == "not_live":
        return HTTPException(
            status_code=409,
            detail={"error": "patch_not_live", "message": message},
        )
    return HTTPException(
        status_code=422,
        detail={"error": "patch_refused", "message": message},
    )


def _redacted_record(record: PatchRecord) -> dict:
    """The record with its verification command and result masked, as the tools do; the stored manifest keeps them
    verbatim.
    """
    data = record.model_dump(mode="json")
    verification = data.get("verification")
    if isinstance(verification, dict):
        for field in ("command", "result"):
            value = verification.get(field)
            if isinstance(value, str):
                verification[field] = redact_text(value)
    return data


# Three operations are curated onto the diagnostics toolset; the patches list and status are console-only.
@self_repair_router.get(
    "/self_repair/preference",
    responses=common_responses(503, 500),
    summary="Read the self-repair remote-action preference",
)
@route_tool(mapping_state="curated", curated_tool_ids=("diagnostics__remote_preference",))
async def get_preference(request: Request) -> dict:
    row = await _preference_storage(request).get(SELF_REPAIR_PREFERENCE_ID)
    if row is None:
        raise _not_bootstrapped(
            "the self-repair preference row is missing; bootstrap should have "
            "created it at startup. Check server logs."
        )
    return {"remote_action": row.remote_action}


@self_repair_router.put(
    "/self_repair/preference",
    responses=common_responses(500),
    summary="Replace the self-repair remote-action preference",
)
@route_tool(mapping_state="curated", curated_tool_ids=("diagnostics__set_remote_preference",))
async def put_preference(request: Request, body: _PreferenceBody) -> dict:
    storage = _preference_storage(request)
    row = SelfRepairPreference(
        id=SELF_REPAIR_PREFERENCE_ID, remote_action=body.remote_action
    )
    if await storage.get(SELF_REPAIR_PREFERENCE_ID) is None:
        row = await storage.create(row)
    else:
        row = await storage.update(row)
    return {"remote_action": row.remote_action}


@self_repair_router.get(
    "/self_repair/patches",
    responses=common_responses(503, 500),
    summary="List the patches applied to the installed code",
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def list_patches(request: Request) -> dict:
    return {"patches": [_redacted_record(r) for r in _patch_store(request).list()]}


@self_repair_router.post(
    "/self_repair/patches/{patch_id}/revert",
    responses=common_responses(404, 409, 422, 503, 500),
    summary="Revert an applied patch",
)
@route_tool(mapping_state="curated", curated_tool_ids=("diagnostics__revert_patch",))
async def revert_patch(request: Request, patch_id: str) -> dict:
    try:
        record = _patch_store(request).revert(patch_id)
    except PatchRefused as exc:
        raise _refusal_problem(exc) from exc
    return {"patch": _redacted_record(record)}


@self_repair_router.get(
    "/self_repair/status",
    responses=common_responses(500),
    summary="The installation summary and the last requested restart",
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def status(request: Request) -> dict:
    config = request.app.state.config
    ticket = last_restart()
    # installation_facts shells out to git: keep the event loop free.
    installation = await asyncio.to_thread(installation_facts, config)
    return {
        "installation": installation.model_dump(mode="json"),
        "last_restart": (
            {
                "requested_at": ticket.requested_at,
                # The reason is free-form agent text: mask it, as the tools do.
                "reason": redact_text(ticket.reason),
                "pid": ticket.pid,
            }
            if ticket is not None
            else None
        ),
    }


__all__ = ["self_repair_router"]
