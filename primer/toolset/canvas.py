"""``canvas`` reserved toolset: the agent's door to :class:`~primer.canvas.service.CanvasService`.

Its tools act on the CALLING session's canvas, so they are role ``user``, need a workspace session, name no session and
are not exposed over MCP. ``canvas_wait`` PAUSES the turn until the user acts.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from primer.canvas.decompile import MAX_EVENT_LINES, decompile, preorder
from primer.canvas.lang import ROOT_ID, CanvasLangError, LangError, parse_program
from primer.canvas.ops import (
    MAX_BATCH_STATEMENTS,
    MAX_OPS_CHARS,
    MAX_SOURCE_CHARS,
    CanvasOp,
    ensure_ops_fit,
    ops_errors,
    ops_to_statements,
)
from primer.canvas.service import (
    CanvasApplyRefused,
    CanvasRevConflict,
    CanvasService,
)
from primer.canvas.wait import (
    CANVAS_WAIT_TOOL,
    canvas_wait_disabled_reason,
    canvas_wait_element_reason,
    canvas_wait_event_key,
    canvas_wait_filter,
    canvas_wait_matches,
    consume_events,
)
from primer.model.chat import Tool, ToolCallResult
from primer.model.event import EventSubscription, SessionWakeSink
from primer.events.stable_head import stable_head
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.yield_ import ToolContext, YieldCancelled, YieldTimeout, Yielded
from primer.toolset._describe import make_tool
from primer.toolset._system_common import _err_from_validation
from primer.toolset.internal import InternalToolsetProvider, ToolHandler
from primer.worker.yield_resume_registry import ResumeContext, register_resume_hook

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider

logger = logging.getLogger(__name__)

CANVAS_TOOLSET_ID = "canvas"

#: An id as the JSON schema states it (``primer.canvas.lang.IDENT_RE`` without ``\Z``; a test pins
#: they accept the same).
ID_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"
_MAX_IDS = 50
#: Every kind once (``CANVAS_EVENT_KINDS``); each is one alternation in the stored filter.
_MAX_KINDS = 8

_NO_SESSION = "the canvas belongs to a workspace session; this call has none"

_ElementId = Annotated[str, Field(pattern=ID_PATTERN)]
#: Every kind a canvas element sends; a test pins them to ``CANVAS_EVENT_KINDS``.
_EventKind = Literal["click", "change", "emit", "set_value", "play", "pause", "ended", "open"]


def _dump(payload: Any) -> str:
    """JSON for the model: readable (non-ASCII is not escaped, which costs tokens) and never fails on a stray type."""
    return json.dumps(payload, ensure_ascii=False, default=str)


def _ok(payload: Any) -> ToolCallResult:
    return ToolCallResult(output=_dump(payload), is_error=False)


def _error(error_type: str, message: str, **more: Any) -> ToolCallResult:
    return ToolCallResult(output=_dump({"type": error_type, "message": message, **more}), is_error=True)


def _no_session() -> ToolCallResult:
    return _error("unsupported-surface", _NO_SESSION)


def _scope(ctx: ToolContext | None) -> tuple[str, str] | None:
    """``(session_id, workspace_id)`` of the calling session, or ``None`` for a call that has none (a chat, a bare call)."""
    if ctx is None or not ctx.session_id or not ctx.workspace_id:
        return None
    return ctx.session_id, ctx.workspace_id


def _entries(errors: list[LangError] | tuple[LangError, ...]) -> list[dict[str, Any]]:
    """Errors as an agent reads them: ``{"line" or "op": n, "message", "expected"}`` (``expected`` only when there is a signature to show)."""
    return [
        {e.unit: e.line, "message": e.message, **({"expected": e.expected} if e.expected else {})} for e in errors
    ]


def _refused(errors: list[LangError] | tuple[LangError, ...], rev: int) -> ToolCallResult:
    return _error(
        "validation-error", f"{len(errors)} problem(s); nothing was applied", errors=_entries(errors), rev=rev,
    )


def _unknown_ids(ids: Sequence[str], elements: Mapping[str, Any]) -> ToolCallResult | None:
    """The refusal naming every id that is not on the canvas (once, in order), or ``None``."""
    missing = list(dict.fromkeys(element_id for element_id in ids if element_id not in elements))
    if not missing:
        return None
    noun = "element" if len(missing) == 1 else "elements"
    return _error("validation-error", f"no {noun} named " + ", ".join(f"'{element_id}'" for element_id in missing))


def _why_it_cannot_end(element_id: str, element: Mapping[str, Any] | None, elements: Mapping[str, Any], kinds: Sequence[str]) -> str | None:
    """Why an event of ``element`` can never end a wait for ``kinds``, or ``None`` when one can: the element is missing,
    disabled (itself or a container above) or sends no event the wait takes.
    """
    if element is None:
        return f"'{element_id}' is not on the canvas"
    disabled = canvas_wait_disabled_reason(element_id, elements)
    if disabled is not None:
        return disabled
    return canvas_wait_element_reason(element_id, element, kinds)


def _never_ends(ids: Sequence[str], kinds: Sequence[str], elements: Mapping[str, Any]) -> ToolCallResult | None:
    """The refusal for a wait no event can ever end, or ``None``; a canvas write re-runs this rule for a parked wait."""
    if not any(element_id != ROOT_ID for element_id in elements):
        return _error("validation-error", "the canvas is empty, so nothing on it can end the wait; draw on it with canvas_apply first")
    if ids:
        problems = [
            problem for element_id in dict.fromkeys(ids)
            if (problem := _why_it_cannot_end(element_id, elements.get(element_id), elements, kinds)) is not None
        ]
        return _error("validation-error", "this wait could never end: " + "; ".join(problems)) if problems else None
    if any(_why_it_cannot_end(element_id, element, elements, kinds) is None for element_id, element in elements.items()):
        return None
    if any(canvas_wait_disabled_reason(element_id, elements) is not None for element_id in elements if element_id != ROOT_ID):
        # A disabled element (or a container above one) would have been a way out: name what is actually wrong, not the sends rule.
        problems = [
            problem for problem in (
                _why_it_cannot_end(element_id, element, elements, kinds)
                for element_id, element in elements.items() if element_id != ROOT_ID
            )
            if problem is not None
        ]
        return _error("validation-error", "this wait could never end: " + "; ".join(problems))
    wanted = " or ".join(kinds) + " events" if kinds else "an event that wakes you (a Button click or an Html emit)"
    return _error("validation-error", f"this wait could never end: nothing on the canvas sends {wanted}")


class _CanvasGetArgs(BaseModel):
    ids: list[_ElementId] | None = Field(
        default=None,
        max_length=_MAX_IDS,
        description="Element ids to read, with everything under them (at most 50). Omit for the whole canvas.",
    )
    full: bool = Field(
        default=False,
        description="Write Html bodies out in full instead of `...` (the Canvas Lang program only).",
    )
    format: Literal["lang", "json"] = Field(
        default="lang",
        description="`lang` (default) returns a Canvas Lang program; `json` returns the stored form.",
    )


class _CanvasApplyArgs(BaseModel):
    source: str | None = Field(
        default=None,
        max_length=MAX_SOURCE_CHARS,
        description=(
            f"Canvas Lang statements, one per line (at most {MAX_BATCH_STATEMENTS} statements and {MAX_SOURCE_CHARS} characters). "
            "Give this or ops."
        ),
    )
    ops: list[CanvasOp] | None = Field(
        default=None,
        description=(
            f"JSON ops instead of source (at most {MAX_BATCH_STATEMENTS} ops and {MAX_OPS_CHARS} characters of JSON), applied in order: "
            '{op: "set", id, type, props?, children?}, {op: "prop", id, prop, value}, {op: "append", id, children}, '
            '{op: "delete", ids}, {op: "clear"}. Give this or source.'
        ),
    )
    base_rev: int | None = Field(
        default=None,
        ge=0,
        description=(
            "The canvas rev your batch was written against. The batch is refused, and the user's changes since then listed, "
            "when the canvas is at another rev."
        ),
    )

    @field_validator("ops", mode="before")
    @classmethod
    def _ops_fit(cls, raw: Any) -> Any:
        return ensure_ops_fit(raw)


class _CanvasWaitArgs(BaseModel):
    ids: list[_ElementId] | None = Field(
        default=None,
        max_length=_MAX_IDS,
        description="Wait only for events on these elements (at most 50). Omit for any element.",
    )
    kinds: list[_EventKind] | None = Field(
        default=None,
        max_length=_MAX_KINDS,
        description=(
            "Wait for events of these kinds (at most 8), whether or not they wake you. Omit to wait for an event that wakes you."
        ),
    )
    timeout_s: float = Field(
        default=600,
        ge=1,
        allow_inf_nan=False,
        description="Give up after this many seconds (at least 1, default 600); the tool then returns {timeout: true}.",
    )

    @field_validator("kinds")
    @classmethod
    def _each_kind_once(cls, kinds: list[str] | None) -> list[str] | None:
        return list(dict.fromkeys(kinds)) if kinds is not None else None


def _make_canvas_get(service: CanvasService):
    async def _canvas_get(arguments: dict[str, Any], *, ctx: ToolContext | None = None) -> ToolCallResult:
        scope = _scope(ctx)
        if scope is None:
            return _no_session()
        try:
            args = _CanvasGetArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        session_id, workspace_id = scope
        row = await service.snapshot(session_id, workspace_id=workspace_id)
        state = service.state_of(row)
        refused = _unknown_ids(args.ids or [], state.elements)
        if refused is not None:
            return refused
        # One row gives canvas and events, so they describe one moment. Only the shown events are marked seen: the rest
        # stay unread for next time, so none is ever hidden from the agent.
        unseen = row.unseen_events()
        shown = unseen[:MAX_EVENT_LINES]
        if args.format == "json":
            keep = preorder(state, args.ids) if args.ids else list(state.elements)
            kept = set(keep)
            result: dict[str, Any] = {
                "rev": row.rev,
                "format": "json",
                "elements": {eid: state.elements[eid] for eid in keep},
                "values": {eid: value for eid, value in state.values.items() if eid in kept},
                "value_set_by": {eid: who for eid, who in state.value_set_by.items() if eid in kept},
                "events": [event.public() for event in shown],
            }
            if len(unseen) > len(shown):
                result["more_events"] = len(unseen) - len(shown)
        else:
            result = {
                "rev": row.rev,
                "format": "lang",
                "source": decompile(
                    state,
                    ids=args.ids,
                    full=args.full,
                    events=[event.public() for event in unseen],
                    now=datetime.now(UTC),
                ),
            }
        if shown:
            await service.mark_seen(session_id, shown[-1].seq)
        return _ok(result)

    return _canvas_get


def _make_canvas_apply(service: CanvasService):
    async def _canvas_apply(arguments: dict[str, Any], *, ctx: ToolContext | None = None) -> ToolCallResult:
        scope = _scope(ctx)
        if scope is None:
            return _no_session()
        session_id, workspace_id = scope
        try:
            args = _CanvasApplyArgs.model_validate(arguments)
        except ValidationError as exc:
            malformed = ops_errors(exc)
            if malformed:
                return _refused(malformed, (await service.snapshot(session_id, workspace_id=workspace_id)).rev)
            return _err_from_validation(exc)
        if (args.source is None) == (args.ops is None):
            return _error("validation-error", "give source or ops, not both and not neither")
        if args.source is not None:
            try:
                # Off the loop: a program of the largest size is a few hundred milliseconds of parsing.
                statements = await asyncio.to_thread(parse_program, args.source)
            except CanvasLangError as exc:
                return _refused(exc.errors, (await service.snapshot(session_id, workspace_id=workspace_id)).rev)
            unit: Literal["line", "op"] = "line"
        else:
            statements = ops_to_statements(args.ops or [])
            unit = "op"
        try:
            outcome = await service.apply(
                session_id=session_id,
                workspace_id=workspace_id,
                statements=statements,
                unit=unit,
                base_rev=args.base_rev,
                source="agent",
                by="agent",
                call_id=ctx.tool_call_id if ctx is not None else None,
            )
        except CanvasApplyRefused as exc:
            return _refused(exc.errors, exc.rev)
        except CanvasRevConflict as exc:
            return _error("conflict", str(exc), rev=exc.rev, changes=exc.changes)
        except ConflictError as exc:
            return _error("conflict", getattr(exc, "message", str(exc)))
        return _ok({
            "rev": outcome.rev,
            "changed": {
                "added": list(outcome.changed.added),
                "updated": list(outcome.changed.updated),
                "removed": list(outcome.changed.removed),
            },
            "warnings": list(outcome.warnings),
        })

    return _canvas_apply


def _make_canvas_wait(service: CanvasService, storage_provider: "StorageProvider"):
    async def _canvas_wait(arguments: dict[str, Any], *, ctx: ToolContext | None = None) -> ToolCallResult | Yielded:
        scope = _scope(ctx)
        if scope is None or ctx is None:
            return _no_session()
        try:
            args = _CanvasWaitArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        session_id, workspace_id = scope
        ids, kinds = list(args.ids or []), list(args.kinds or [])
        meta = {"ids": ids, "kinds": kinds}
        # In a graph node the key carries the node: sibling nodes of one superstep can share a raw provider id. Lazy
        # import: primer.graph imports the toolsets at package init.
        from primer.graph._node_identity import current_graph_node_id

        event_key = canvas_wait_event_key(ctx, current_graph_node_id())

        # Pin the cursor FIRST, then check the canvas for unread events: an event is then on the canvas already, or
        # emitted after the pin and so reaches the subscription. The other order loses a click in between.
        subscriptions = storage_provider.get_storage(EventSubscription)
        created = await subscriptions.create(
            EventSubscription(
                description=f"canvas_wait park for session {session_id}",
                filter=canvas_wait_filter(session_id, ids=ids, kinds=kinds),
                sink=SessionWakeSink(event_key=event_key, session_id=session_id),
                managed_by="system",
            )
        )
        events = storage_provider.get_event_store()
        try:
            await events.set_cursor(created.id, await stable_head(events))
            row = await service.snapshot(session_id, workspace_id=workspace_id)
        except Exception:
            await _discard(storage_provider, created.id)
            raise
        # An id that names no element would never match: refuse it before any unread event is taken.
        refused = _unknown_ids(ids, row.elements)
        if refused is not None:
            await _discard(storage_provider, created.id)
            return refused
        waiting = [event.public() for event in row.unseen_events() if canvas_wait_matches(meta, event.public())]
        if waiting:
            await _discard(storage_provider, created.id)
            await consume_events(service, storage_provider, session_id, waiting)
            return _ok({"events": waiting, "values": row.values, "rev": row.rev})
        # Refuse a wait nothing can end; judged after the unread events, so one already there still ends the wait.
        dead = _never_ends(ids, kinds, row.elements)
        if dead is not None:
            await _discard(storage_provider, created.id)
            return dead
        return Yielded(
            tool_name="",  # stamped by the provider
            event_key=event_key,
            timeout=args.timeout_s,
            resume_metadata={
                "subscription_id": created.id,
                "ids": ids,
                "kinds": kinds,
                "after_event_seq": row.event_seq,
            },
        )

    return _canvas_wait


async def _discard(storage_provider: "StorageProvider", subscription_id: str) -> None:
    """Delete a wait's subscription and cursor when nothing will deliver to it, best effort and tried apart: an already
    deleted subscription is fine (a delivery deletes its one-shot), and the dispatcher collects orphans.
    """
    try:
        await storage_provider.get_storage(EventSubscription).delete(subscription_id)
    except NotFoundError:
        pass
    except Exception:  # noqa: BLE001 - an orphaned one-shot is garbage-collected by the dispatcher
        logger.warning("canvas_wait: subscription %s could not be removed", subscription_id, exc_info=True)
    try:
        await storage_provider.get_event_store().delete_cursor(subscription_id)
    except Exception:  # noqa: BLE001 - a cursor with no subscription is harmless and pruned with the log
        logger.warning("canvas_wait: the cursor of subscription %s could not be removed", subscription_id, exc_info=True)


async def canvas_wait_resume(meta: dict[str, Any], payload: Any, rctx: ResumeContext) -> ToolCallResult:
    """Format a woken ``canvas_wait`` park: the event, a timeout, a cancel or ``ended: unanswerable``.

    With ``rctx.resolve_provider`` it adds the canvas's current ``rev`` and ``values``, marks the waking event seen and
    drops its queued copy, so the agent gets it once. A timeout, cancel or unanswerable wake removes the subscription. A
    canvas that cannot be read never fails the resume: the wake is the answer.
    """
    service, storage_provider = await _resolve_canvas(rctx)
    row = None
    state: dict[str, Any] = {}
    if service is not None and rctx.session_id:
        try:
            row = await service.current(rctx.session_id)
        except Exception:  # noqa: BLE001 - the wake is the answer; the extras are not
            logger.warning("canvas_wait: the canvas of session %s could not be read", rctx.session_id, exc_info=True)
        else:
            state = {"rev": row.rev if row is not None else 0, "values": row.values if row is not None else {}}
    if isinstance(payload, (YieldTimeout, YieldCancelled)):
        # Nothing will deliver to this subscription: remove it now, or a wait on a quiet element leaves it behind.
        stale = meta.get("subscription_id") if isinstance(meta, dict) else None
        if storage_provider is not None and isinstance(stale, str):
            await _discard(storage_provider, stale)
        if isinstance(payload, YieldTimeout):
            return _ok({"timeout": True, **state})
        return _ok({"cancelled": True, "cancel_reason": payload.reason})
    unanswerable = payload.get("unanswerable") if isinstance(payload, dict) else None
    if isinstance(unanswerable, dict):
        # A canvas write left nothing able to end the wait and woke it with why. Remove the subscription, as on timeout.
        stale = meta.get("subscription_id") if isinstance(meta, dict) else None
        if storage_provider is not None and isinstance(stale, str):
            await _discard(storage_provider, stale)
        return _ok({
            "ended": "unanswerable",
            "reason": unanswerable.get("reason"),
            "ids": list(unanswerable.get("ids") or []),
            **state,
        })
    found = payload.get("payload") if isinstance(payload, dict) else None
    if isinstance(found, dict) and row is not None:
        event_id = found.get("id")
        if isinstance(event_id, str):
            stored = next((e.public() for e in row.events if e.id == event_id), None)
            if stored is not None:
                found = stored
    events = [found] if isinstance(found, dict) else []
    if service is not None and storage_provider is not None and rctx.session_id:
        await consume_events(service, storage_provider, rctx.session_id, events)
    return _ok({"events": events, **state})


async def _resolve_canvas(rctx: ResumeContext) -> tuple[CanvasService | None, Any]:
    """The canvas service (and its storage) behind the registry, or ``(None, None)`` where the resume has no registry to ask."""
    if rctx.resolve_provider is None:
        return None, None
    try:
        provider = await rctx.resolve_provider(CANVAS_TOOLSET_ID)
        return provider.service, provider.storage_provider
    except Exception:  # noqa: BLE001 - a resume without the extras is still a resume
        logger.warning("canvas_wait: the canvas toolset could not be resolved for session %s", rctx.session_id, exc_info=True)
        return None, None


register_resume_hook(CANVAS_WAIT_TOOL, canvas_wait_resume)


class CanvasToolsetProvider(InternalToolsetProvider):
    """The ``canvas`` toolset; ``service`` and ``storage_provider`` are public so a resume hook can reach them."""

    def __init__(
        self,
        registry: dict[str, tuple[Tool, ToolHandler]],
        *,
        service: CanvasService,
        storage_provider: "StorageProvider",
        toolset_id: str = CANVAS_TOOLSET_ID,
    ) -> None:
        super().__init__(toolset_id=toolset_id, registry=registry)
        self.service = service
        self.storage_provider = storage_provider


def build_canvas_toolset(
    *,
    storage_provider: "StorageProvider",
    event_bus: Any = None,
    workspace_registry: Any = None,
    toolset_id: str = CANVAS_TOOLSET_ID,
) -> CanvasToolsetProvider:
    """Construct the immutable ``canvas`` toolset. ``event_bus`` and ``workspace_registry`` are optional: without them a
    batch is still written, announced on the event log and read.
    """
    service = CanvasService(storage_provider, event_bus=event_bus, workspace_registry=workspace_registry)
    registry: dict[str, tuple[Tool, ToolHandler]] = {
        "canvas_get": (
            make_tool(
                id="canvas_get",
                toolset_id=toolset_id,
                args_schema=_CanvasGetArgs.model_json_schema(),
                requires_workspace=True,
                required_role="user",
            ),
            _make_canvas_get(service),
        ),
        "canvas_apply": (
            make_tool(
                id="canvas_apply",
                toolset_id=toolset_id,
                args_schema=_CanvasApplyArgs.model_json_schema(),
                requires_workspace=True,
                required_role="user",
                # The snapshot write, then the record and canvas.updated: a cancel between would leave a canvas the transcript does not show.
                interruptible=False,
            ),
            _make_canvas_apply(service),
        ),
        "canvas_wait": (
            make_tool(
                id="canvas_wait",
                toolset_id=toolset_id,
                args_schema=_CanvasWaitArgs.model_json_schema(),
                yields=True,
                requires_workspace=True,
                required_role="user",
            ),
            _make_canvas_wait(service, storage_provider),
        ),
    }
    logger.info("canvas toolset assembled with %d tools (id=%s)", len(registry), toolset_id)
    return CanvasToolsetProvider(registry, service=service, storage_provider=storage_provider, toolset_id=toolset_id)


__all__ = [
    "CANVAS_TOOLSET_ID",
    "ID_PATTERN",
    "CanvasToolsetProvider",
    "build_canvas_toolset",
    "canvas_wait_resume",
]
