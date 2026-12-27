"""A session's subscriptions (waits, and the triggers that feed it): list them (``?state=``) and cancel one.

The list needs READ on the session's workspace and a cancel needs FULL; a stranger gets the session's missing-row answer.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Query, Request
from pydantic import BaseModel, Field

from primer.access.person import person_from_request
from primer.api.deps import get_provider_registry, get_storage_provider, require_user
from primer.api.errors import common_responses
from primer.api.route_tools import route_tool
from primer.session.waits import SubscriptionView, cancel_session_subscription, session_subscriptions

waits_router = APIRouter(tags=["waits"])


class WaitsListResponse(BaseModel):
    """The session's waits, oldest first (the waiting ones by default), then the triggers that feed it."""

    items: list[SubscriptionView]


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
    summary="List what can wake a session (the waiting subscriptions by default)",
    responses=common_responses(403, 404, 500),
)
@route_tool(scoped_id="waits__get_session_waits")
async def get_session_waits(
    request: Request,
    session_id: str = Path(...),
    state: Annotated[str, Query()] = "waiting",
    user=Depends(require_user),
) -> WaitsListResponse:
    """What can wake the session: its waits, oldest first, then the triggers that feed it.

    The default is the waiting ones - what the console lists - and ``?state=`` one of the other states (``fired``,
    ``timed_out``, ``cancelled``) for the record of waits that are over. Needs read on the workspace the session lives in;
    ``can_cancel`` says which of them the caller may cancel. A stranger answers the session's missing-row text.
    """
    sp = get_storage_provider(request)
    items = await session_subscriptions(sp, session_id=session_id, person=person_from_request(request), state=state)
    return WaitsListResponse(items=items)


@waits_router.post(
    "/sessions/{session_id}/waits/{wait_id}/cancel",
    response_model=SubscriptionView,
    summary="Cancel one subscription of a session",
    responses=common_responses(403, 404, 409, 422, 500),
)
@route_tool(scoped_id="waits__post_cancel_wait")
async def post_cancel_wait(
    request: Request,
    session_id: str = Path(...),
    wait_id: str = Path(...),
    body: Annotated[CancelWaitBody, Body()] = CancelWaitBody(),
    user=Depends(require_user),
) -> SubscriptionView:
    """Cancel one of the session's subscriptions without a message.

    A cancelled wait never fires and no result is delivered for it; its record keeps the reason as the end note. A wait
    that is not waiting any more (it fired, timed out or was cancelled first) answers 409; an id that is not the
    session's answers 404. A trigger that feeds the session is removed under the rule of its own delete route. Needs full
    on the workspace the session lives in.
    """
    sp = get_storage_provider(request)
    return await cancel_session_subscription(
        sp, session_id=session_id, subscription_id=wait_id, reason=body.reason, person=person_from_request(request),
        resolve_provider=get_provider_registry(request).get_toolset,
    )


__all__ = [
    "CancelWaitBody",
    "WaitsListResponse",
    "get_session_waits",
    "post_cancel_wait",
    "waits_router",
]
