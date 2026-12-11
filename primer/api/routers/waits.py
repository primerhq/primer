"""The session's waits over REST (non-blocking waits, Task 5).

A wait that returned at once instead of parking the turn (spec
2026-12-11-non-blocking-waits-design.md section 5.1) is stored in
``SessionWait``; these are the two doors a person uses to see and stop
them: list the session's waits (the waiting ones by default, ``?state=``
any other state) and cancel one of them. Both apply the access rule of
the yields cancel route (P2 Task 3): full on the workspace the session
lives in, a stranger answering the session's missing-row text (spec 9).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Query, Request
from pydantic import BaseModel, Field

from primer.access.person import person_from_request
from primer.access.workspaces import require_session
from primer.api.deps import get_storage_provider, require_user
from primer.api.errors import common_responses
from primer.api.route_tools import route_tool
from primer.model.access import AccessLevel
from primer.model.session_wait import SessionWait
from primer.session.waits import cancel_wait, list_waits

waits_router = APIRouter(tags=["waits"])


class WaitsListResponse(BaseModel):
    """The session's waits, oldest first (the waiting ones by default)."""

    items: list[SessionWait]


class CancelWaitBody(BaseModel):
    """The reason the wait is stopped, carried to its record as the end note."""

    reason: str | None = Field(
        default=None,
        max_length=1024,
        description=(
            "Free-text reason the person stopped this wait. Carried to the "
            "wait's record as its end note; a cancelled wait delivers no "
            "message, so nothing carries it into a turn."
        ),
    )


@waits_router.get(
    "/sessions/{session_id}/waits",
    response_model=WaitsListResponse,
    summary="List a session's waits (the waiting ones by default)",
    responses=common_responses(403, 404, 500),
)
@route_tool(scoped_id="waits__get_session_waits")
async def get_session_waits(
    request: Request,
    session_id: str = Path(...),
    state: Annotated[str, Query()] = "waiting",
    user=Depends(require_user),
) -> WaitsListResponse:
    """The session's waits, oldest first.

    The default is the waiting waits - what the console's panel lists - and
    ``?state=`` one of the other states (``fired``, ``timed_out``,
    ``cancelled``) for the record of waits that are over. Both are full on
    the workspace the session lives in (the yields cancel rule, P2 Task 3):
    a stranger answers the session's missing-row text.
    """
    sp = get_storage_provider(request)
    await require_session(sp, person_from_request(request), session_id, AccessLevel.FULL)
    return WaitsListResponse(items=await list_waits(sp, session_id=session_id, state=state))


@waits_router.post(
    "/sessions/{session_id}/waits/{wait_id}/cancel",
    response_model=SessionWait,
    summary="Cancel one waiting wait of a session",
    responses=common_responses(403, 404, 409, 422, 500),
)
@route_tool(scoped_id="waits__post_cancel_wait")
async def post_cancel_wait(
    request: Request,
    session_id: str = Path(...),
    wait_id: str = Path(...),
    body: Annotated[CancelWaitBody, Body()] = CancelWaitBody(),
    user=Depends(require_user),
) -> SessionWait:
    """End one of the session's waiting waits without a message.

    The cancelled wait never fires and no result is delivered for it; its
    record keeps the reason as the end note. A wait that is not waiting any
    more (it fired, timed out or was cancelled first) answers 409; a wait
    that is not the session's - and an unknown id - answers 404. Full on the
    workspace the session lives in (the yields cancel rule, P2 Task 3).
    """
    sp = get_storage_provider(request)
    await require_session(sp, person_from_request(request), session_id, AccessLevel.FULL)
    return await cancel_wait(sp, session_id=session_id, wait_id=wait_id, reason=body.reason)


__all__ = [
    "CancelWaitBody",
    "WaitsListResponse",
    "get_session_waits",
    "post_cancel_wait",
    "waits_router",
]
