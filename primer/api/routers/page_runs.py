"""Agents and graphs that a page runs, as its viewer.

A run is a session, in the viewer's own workspace or in the page's. It carries the page's id, which holds it to what no page may do, and
only that page can follow it, write to it, answer what it asks or stop it, and only for the viewer who started it. What needs approval the
page can never decide: the shell asks the viewer.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints, model_validator

from primer.access.workspaces import require_session
from primer.api.deps import (
    get_claim_engine,
    get_event_bus,
    get_scheduler,
    get_session_storage,
    get_storage_provider,
    get_workspace_registry,
)
from primer.api.middleware.artifact_gate import page_refusal
from primer.api.routers.sessions import SessionCreateBody, cancel_session, create_session
from primer.api.routers.tap import workspace_tap
from primer.api.routers.workspaces import SteerBody, _pending_item, interrupt_session, steer_session
from primer.api.routers.yields import AskUserRespondBody, post_ask_user_respond
from primer.api.user_default import ensure_default_for_request
from primer.artifacts.needs import covers
from primer.artifacts.passes import Holder
from primer.bootstrap.prime import resolve_default_workspace_id
from primer.channel.session_relay import read_session_final_text
from primer.model.access import Access, AccessLevel
from primer.model.except_ import AccessDeniedError, ConflictError, NotFoundError
from primer.model.graph import Graph, _BeginNode, _EndNode, _StaticEdge, _ToolCallNode
from primer.model.page_artifact import Need, NeedAgent, NeedGraph, NeedTool, PageArtifact
from primer.model.principal import PrincipalRef, person_ref
from primer.model.storage import FieldRef, Op, Predicate, Value
from primer.model.workspace import Workspace
from primer.model.workspace_session import AgentSessionBinding, GraphSessionBinding, SessionStatus, WorkspaceSession
from primer.model.yield_ import gate_id_of
from primer.session.approvers import may_decide
from primer.session.pending_gates import undecided_pending_gates
from primer.session.pending_messages import has_queued_messages
from primer.session.tool_wait_batches import is_tool_wait_park
from primer.tap.cursor import TapCursor
from primer.tap.selector import TapSelector
from primer.workspace.session_factory import SessionFactoryDeps, start_workspace_session

page_runs_router = APIRouter(prefix="/v1/page/runs", include_in_schema=False)

#: Where a run works: in the viewer's own workspace, or in the one the page was made in.
Where = Literal["mine", "artifact"]

#: How the id of a graph begins that calls one tool for a page.
_ONE_TOOL = "page-tool-"

#: A run and the last event the page has of it, 0 for none: `<session id>:<seq>`.
Followed = Annotated[str, StringConstraints(pattern=r"^[^:]+:\d{1,15}$")]


class RunStart(BaseModel):
    """What to run, and with what."""

    run: NeedAgent | NeedGraph = Field(..., discriminator="kind", description="The agent or the graph.")
    input: Any = Field(default=None, description="The message to an agent, or the input of a graph.")
    workspace: Where = Field(default="mine", description="Where it works.")

    @model_validator(mode="after")
    def _an_agent_reads_text(self) -> RunStart:
        if self.run.kind == "agent" and not (isinstance(self.input, str) and self.input.strip()):
            raise ValueError("an agent needs a message")
        return self


class RunStarted(BaseModel):
    """The run that was started."""

    session_id: str = Field(..., description="Id of its session.")
    workspace_id: str = Field(..., description="The workspace it works in.")


class RunState(BaseModel):
    """How far a run is."""

    status: Literal["running", "waiting", "done", "stopped", "failed"] = Field(..., description="Waiting is for a person.")
    text: str | None = Field(default=None, description="What it answered last, once it rests.")
    problem: str | None = Field(default=None, description="Why it failed, in a word or two.")
    waiting_for: list[dict[str, Any]] = Field(
        default_factory=list,
        description="What it asks a person. For an approval also whether the viewer can give it, and what is called with what, and where.",
    )


class RunMessage(BaseModel):
    """What to tell the agent next."""

    text: str = Field(..., min_length=1, description="The message.")


class RunAnswer(BaseModel):
    """The answer to a question of the run."""

    value: Any = Field(..., description="The answer, in the form the question asks for.")
    question: str | None = Field(default=None, description="Id of the question, as `gate_id` says it. Needed when there are several.")


def calling_page(request: Request) -> Holder:
    """Who the calling page acts for. Only a pass says so."""
    holder: Holder | None = request.state.page_pass
    if holder is None:
        raise AccessDeniedError("Only a page can do this.")
    return holder


def missing_item(request: Request, holder: Holder, need: Need) -> Response | None:
    """The refusal of what the viewer did not allow, or what the version they see does not ask for."""
    if covers(holder.items, need) and covers(holder.needs, need):
        return None
    return page_refusal(
        request.scope, "missing-item", "The page did not ask its viewer for this.", missing=[need.model_dump(mode="json")],
    )


async def _place(request: Request, holder: Holder, where: Where) -> tuple[str, str]:
    """The workspace a run works in, and the page's title, by which people find the run. What may be done there the start checks."""
    sp = get_storage_provider(request)
    page = await sp.get_storage(PageArtifact).get(holder.page_id)
    if page is None:
        raise NotFoundError("The page does not exist any more.")
    if where == "artifact":
        workspace_id = page.workspace_id
    elif holder.user is not None:
        workspace_id = await ensure_default_for_request(request, holder.user, fast=True)
    else:
        workspace_id = await resolve_default_workspace_id(sp)
    if workspace_id is None:
        raise ConflictError("There is no workspace to run this in.")
    return workspace_id, page.title


async def start_tool(request: Request, holder: Holder, *, tool: str, arguments: dict[str, Any], where: Where) -> RunStarted:
    """Start a run that calls one tool and ends: for a tool that works on a workspace, waits, or needs the yes of somebody who is not at
    the page. Its graph is stored nowhere else.
    """
    workspace_id, title = await _place(request, holder, where)
    caller = PrincipalRef.from_principal(holder.principal())
    # A string in `arguments` of the node would be a template, and the page's text is none.
    graph = Graph(
        id=f"{_ONE_TOOL}{uuid4().hex[:12]}",
        description=f"One call of {tool}, made by a page.",
        access=Access(owners=[caller.user_id] if caller.user_id is not None else []),
        nodes=[
            _BeginNode(id="begin"),
            _ToolCallNode(id="call", tool_id=tool, arguments_template="{{ initial_input | tojson }}"),
            _EndNode(id="end", output_template="{{ nodes.call.text }}"),
        ],
        edges=[_StaticEdge(from_node="begin", to_node="call"), _StaticEdge(from_node="call", to_node="end")],
    )
    session = await start_workspace_session(
        workspace_id=workspace_id, binding=GraphSessionBinding(graph_id=graph.id, graph_snapshot=graph), own_graph=graph,
        initial_instructions=None, graph_input=arguments, auto_start=True, metadata=None, parent_session_id=None, name=title,
        initiated_by=caller, trusted_starter=person_ref(caller), workspace_person=holder.person,
        deps=SessionFactoryDeps(
            storage_provider=get_storage_provider(request), claim_engine=get_claim_engine(request), scheduler=get_scheduler(request),
            workspace_registry=get_workspace_registry(request),
        ),
    )
    return RunStarted(session_id=session.id, workspace_id=workspace_id)


@page_runs_router.post("", status_code=201, response_model=RunStarted)
async def start_run(request: Request, body: RunStart) -> RunStarted | Response:
    """Start the agent or the graph."""
    holder = calling_page(request)
    if refusal := missing_item(request, holder, body.run):
        return refusal
    workspace_id, title = await _place(request, holder, body.workspace)
    agent = body.run.kind == "agent"
    session = await create_session(
        SessionCreateBody(
            binding=AgentSessionBinding(agent_id=body.run.id) if agent else GraphSessionBinding(graph_id=body.run.id),
            initial_instructions=body.input if agent else None, graph_input=None if agent else body.input, auto_start=True, name=title,
        ),
        request, workspace_id,
        scheduler=get_scheduler(request), workspace_registry=get_workspace_registry(request), engine=get_claim_engine(request),
        storage_provider=get_storage_provider(request),
    )
    return RunStarted(session_id=session.id, workspace_id=workspace_id)


async def _run(request: Request, session_id: str, need: AccessLevel = AccessLevel.FULL) -> WorkspaceSession:
    """A run of this page and this viewer. Any other session is not there, one that such a run started included."""
    holder = calling_page(request)
    session = await require_session(get_storage_provider(request), holder.person, session_id, need)
    starter = session.initiated_by
    if (
        starter is None or (starter.artifact_id, starter.user_id) != (holder.page_id, holder.person.user_id)
        or session.parent_session_id is not None
    ):
        raise NotFoundError(f"Session {session_id!r} does not exist")
    return session


@page_runs_router.get("/events")
async def run_events(request: Request, run: Annotated[list[Followed], Query(min_length=1)]) -> StreamingResponse:
    """What happens in runs of one workspace, each from the event after the last one the page has. One stream serves them all, because a
    browser opens only a few connections to a server at once, over all its tabs.
    """
    seqs = {session_id: int(seq) for session_id, _, seq in (item.rpartition(":") for item in run)}
    workspaces = {(await _run(request, session_id, AccessLevel.READ)).workspace_id for session_id in seqs}
    if len(workspaces) > 1:
        raise ConflictError("These runs work in different workspaces.")
    only_these = Predicate(left=FieldRef(name="id"), op=Op.IN, right=Value(value=list(seqs)))
    return await workspace_tap(
        workspaces.pop(), request, selector=TapSelector(sessions=only_these).model_dump_json(),
        cursor=TapCursor(seqs=seqs, known_as_of=datetime.fromtimestamp(0, UTC)).encode(),
    )


async def _asked(request: Request, session: WorkspaceSession, gate: dict[str, Any]) -> dict[str, Any]:
    """What the run asks a person, as the shell shows it or hands it to the page."""
    item = _pending_item(session, gate)
    del item["event_key"]
    if gate["kind"] != "_approval":
        return item
    viewer, metadata = request.state.user, gate["resume_metadata"]
    workspace = await get_storage_provider(request).get_storage(Workspace).get(session.workspace_id)
    return {
        **item, "reason": metadata.get("gate_reason"), "may_decide": may_decide(metadata, username=viewer.username, role=viewer.role),
        "workspace": (workspace and workspace.name) or session.workspace_id,
        # As text: a browser rounds a long number, and the viewer has to see what runs.
        "arguments": json.dumps((metadata.get("original_call") or {}).get("arguments") or {}, indent=2, ensure_ascii=False),
    }


@page_runs_router.get("/{session_id}", response_model=RunState)
async def run_state(request: Request, session_id: str) -> RunState:
    """How far the run is, and what it answered once it rests."""
    session = await _run(request, session_id, AccessLevel.READ)
    asks = [
        await _asked(request, session, gate) for gate in undecided_pending_gates(session) if gate["kind"] in ("ask_user", "_approval")
    ]
    if asks:
        return RunState(status="waiting", waiting_for=asks)
    ended = session.status == SessionStatus.ENDED
    # A turn that was refused pauses the session. Nothing goes on by itself then, so the page has to hear of it.
    refused = session.status == SessionStatus.PAUSED and session.turn_status == "idle" and (
        session.last_turn_error is not None or session.workspace_refusal is not None
    )
    if not ended and not refused and (
        session.status != SessionStatus.WAITING or session.parked_status is not None or session.turn_status != "idle"
        or await has_queued_messages(get_storage_provider(request), session.id)
    ):
        return RunState(status="running")
    workspace = await get_workspace_registry(request).get_workspace(session.workspace_id)
    text = await read_session_final_text(workspace, session.id)
    if ended and session.ended_reason == "cancelled":
        return RunState(status="stopped", text=text)
    if session.last_turn_error is not None:
        return RunState(status="failed", text=text, problem=session.last_turn_error.code)
    if ended and session.ended_reason != "completed":
        return RunState(status="failed", text=text, problem=session.ended_detail or session.ended_reason)
    return RunState(status="done", text=text)


def _item_of(session: WorkspaceSession) -> Need:
    """What the viewer has to allow for a page to take part in the run."""
    binding = session.binding
    if binding.kind == "agent":
        return NeedAgent(id=binding.agent_id)
    if binding.graph_id.startswith(_ONE_TOOL) and binding.graph_snapshot is not None:
        return NeedTool(id=next(node.tool_id for node in binding.graph_snapshot.nodes if node.kind == "tool_call"))
    return NeedGraph(id=binding.graph_id)


@page_runs_router.post("/{session_id}/messages", status_code=202)
async def write_to_run(request: Request, session_id: str, body: RunMessage) -> Response:
    """Tell the agent something more. It takes the same item as starting it."""
    session = await _run(request, session_id)
    if refusal := missing_item(request, calling_page(request), _item_of(session)):
        return refusal
    await steer_session(
        request, SteerBody(instruction=body.text), session.workspace_id, session.id,
        registry=get_workspace_registry(request), scheduler=get_scheduler(request), engine=get_claim_engine(request),
        storage_provider=get_storage_provider(request), event_bus=get_event_bus(request), artifact_registry=None,
    )
    return Response(status_code=202)


@page_runs_router.post("/{session_id}/stop", status_code=202)
async def stop_run(request: Request, session_id: str) -> Response:
    """Stop what it is doing. It can be written to afterwards."""
    session = await _run(request, session_id)
    deps = {
        "storage_provider": get_storage_provider(request), "event_bus": get_event_bus(request), "engine": get_claim_engine(request),
    }
    if session.parked_status == "parked" and not is_tool_wait_park(session.parked_state):
        # It waits for a person or for a time. There is nothing to interrupt, so the wait ends with the run.
        await cancel_session(
            request, session.workspace_id, session.id, False,
            scheduler=get_scheduler(request), workspace_registry=get_workspace_registry(request), **deps,
        )
    elif session.status != SessionStatus.ENDED:
        await interrupt_session(request, session.workspace_id, session.id, **deps)
    return Response(status_code=202)


@page_runs_router.post("/{session_id}/answer", status_code=202)
async def answer_run(request: Request, session_id: str, body: RunAnswer) -> Response:
    """Answer a question. An approval is none: that one the shell brings to the viewer."""
    session = await _run(request, session_id)
    if refusal := missing_item(request, calling_page(request), _item_of(session)):
        return refusal
    questions = [gate for gate in undecided_pending_gates(session) if gate["kind"] == "ask_user"]
    if body.question is not None:
        questions = [gate for gate in questions if gate_id_of(gate["resume_metadata"]) == body.question]
    if not questions:
        raise ConflictError("This question is not open any more.")
    if len(questions) > 1:
        raise ConflictError("Several questions are open: name the one this answers.")
    sp = get_storage_provider(request)
    await post_ask_user_respond(
        request, session.id,
        AskUserRespondBody(
            tool_call_id=questions[0]["tool_call_id"], gate_id=gate_id_of(questions[0]["resume_metadata"]), response=body.value,
        ),
        session_storage=get_session_storage(sp), event_bus=get_event_bus(request), engine=get_claim_engine(request), storage_provider=sp,
    )
    return Response(status_code=202)


__all__ = ["RunStarted", "Where", "calling_page", "missing_item", "page_runs_router", "start_tool"]
