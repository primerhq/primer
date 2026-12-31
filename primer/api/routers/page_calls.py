"""A tool that a page calls as its viewer.

The call comes with a pass, which says what page it is. The gate leaves everything under ``/v1/page/`` to its route, because what it needs
stands in the body. A call that needs approval is not run: the shell shows the viewer what it is about and brings their answer to
``/a/_approve/``, with their session and never with the pass. A tool that cannot run by itself runs in a session of its own.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from primer.agent.approval_record import record_from_parked_blob
from primer.api.deps import get_provider_registry, get_storage_provider
from primer.api.middleware.artifact_gate import page_refusal
from primer.api.routers.artifact_passes import viewer_of
from primer.api.routers.page_runs import Where, calling_page, missing_item, start_tool
from primer.artifacts.challenge import Challenge, digest, mint_challenge, read_challenge
from primer.artifacts.passes import holder_of
from primer.artifacts.tool_calls import CALL_TOOL, call, call_approved, runs_alone
from primer.canvas.files import canvas_file_secret
from primer.model.chat import ToolCallResult
from primer.model.except_ import ConflictError
from primer.model.page_artifact import NeedTool, ToolId
from primer.model.principal import PrincipalRef
from primer.model.tool_approval import ToolApprovalRecord
from primer.session.approvers import ensure_may_decide, may_decide

page_calls_router = APIRouter(include_in_schema=False)
#: Apart from the calls of the page: the viewer's session answers, and a page never can.
page_approvals_router = APIRouter(include_in_schema=False)


class ToolCall(BaseModel):
    """A tool, and what to call it with."""

    tool: ToolId = Field(..., description="Id of the tool, as `toolset__tool`.")
    arguments: dict[str, Any] = Field(default_factory=dict, description="Its arguments.")
    workspace: Where = Field(default="mine", description="Where it works, when it needs a workspace or has to wait.")


class ToolAnswer(BaseModel):
    """What the tool answered."""

    output: str = Field(..., description="The answer, as an agent would read it.")
    is_error: bool = Field(..., description="Whether the tool failed.")


class ApprovalAsked(BaseModel):
    """What the viewer has to say yes to first."""

    challenge: str = Field(..., description="Goes back with the answer.")
    tool: str = Field(..., description="Id of the tool.")
    arguments: dict[str, Any] = Field(..., description="Everything it will be called with.")
    reason: str | None = Field(..., description="Why the policy asks, when it says so.")


class ApprovalAnswer(BaseModel):
    """What the viewer said."""

    challenge: str = Field(..., description="As it was asked.")
    arguments: dict[str, Any] = Field(..., description="As they were shown.")
    approved: bool = Field(..., description="Yes or no.")


def _answer(result: ToolCallResult) -> ToolAnswer:
    return ToolAnswer(output=result.output, is_error=result.is_error)


@page_calls_router.post("/v1/page/tool", response_model=ToolAnswer)
async def call_tool(request: Request, body: ToolCall) -> ToolAnswer | Response:
    """Run one tool as the viewer. 202 with what has to be approved first, or with the session that runs it."""
    holder = calling_page(request)
    if body.tool == CALL_TOOL:
        return page_refusal(request.scope, "not-allowed", "Name the tool itself.")
    if refusal := missing_item(request, holder, NeedTool(id=body.tool)):
        return refusal
    registry = get_provider_registry(request)
    caller = PrincipalRef.from_principal(holder.principal())
    result = await call(registry, caller, body.tool, body.arguments) if await runs_alone(registry, caller, body.tool) else None
    if isinstance(result, ToolCallResult):
        return _answer(result)
    if result is None or not may_decide(result, username=caller.display, role=request.state.user.role):
        # Somebody else has to approve it, or it does not run by itself: a session can wait for both.
        started = await start_tool(request, holder, tool=body.tool, arguments=body.arguments, where=body.workspace)
        return JSONResponse(status_code=202, content=started.model_dump())
    asked = Challenge(
        asked=holder.claim,
        toolset_id=result["via_call_tool"]["toolset_id"],
        tool_name=result["via_call_tool"]["tool_name"],
        arguments=digest(body.arguments),
        gate={key: value for key, value in result.items() if key not in ("original_call", "preview", "via_call_tool")},
    )
    return JSONResponse(status_code=202, content=ApprovalAsked(
        challenge=mint_challenge(canvas_file_secret(request.app.state), asked),
        tool=body.tool, arguments=body.arguments, reason=result["gate_reason"],
    ).model_dump(mode="json"))


@page_approvals_router.post("/a/_approve/{page_id}", response_model=ToolAnswer)
async def answer_approval(request: Request, page_id: str, body: ApprovalAnswer) -> ToolAnswer | Response:
    """The viewer's yes or no. A yes runs the call; the first answer counts. A no counts also once they took back what the page may do."""
    viewer = viewer_of(request)
    sp = get_storage_provider(request)
    asked = read_challenge(canvas_file_secret(request.app.state), body.challenge)
    if (
        asked is None or (asked.asked.page_id, asked.asked.viewer) != (page_id, viewer.user_id) or asked.arguments != digest(body.arguments)
        or (holder := await holder_of(sp, asked.asked, auth_enabled=request.app.state.config.auth.enabled)) is None and body.approved
    ):
        raise ConflictError("This question is not open any more.")
    user = request.state.user
    ensure_may_decide(asked.gate, username=user.username, role=user.role)
    call_ = {"id": None, "name": asked.tool_name, "arguments": body.arguments}
    record = record_from_parked_blob(
        blob={"yielded": {"resume_metadata": {**asked.gate, "toolset_id": asked.toolset_id, "original_call": call_}}},
        decision="approved" if body.approved else "rejected", reason=None, decided_by=user.username, gate_event_key=f"page:{page_id}",
    )
    try:
        await sp.get_storage(ToolApprovalRecord).create(record)
    except ConflictError:
        raise ConflictError("This question was answered already.") from None
    if holder is None or not body.approved:
        return Response(status_code=204)
    return _answer(await call_approved(
        get_provider_registry(request), PrincipalRef.from_principal(holder.principal()),
        toolset_id=asked.toolset_id, tool_name=asked.tool_name, arguments=body.arguments,
    ))


__all__ = ["page_approvals_router", "page_calls_router"]
