"""Pure continuation walk for resuming a nested yield.

On resume the innermost frame resolves its own leaf, then the walk unwinds the stack innermost to outermost, each
frame's result going into its parent: :class:`Deliver` when the chain finishes (the value of the session's pending call)
or :class:`Repark` on a fresh yield. Deliberately I/O-free and pool-free: real work is reached through
:class:`InvocationServices`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from primer.model.chat import ToolResultPart


# ===========================================================================
# Services bundle
# ===========================================================================


@dataclass
class InvocationServices:
    """Callables the frames need to rehydrate and drive nested invocations, so the pure walk needs no pool or storage.

    ``graph_agent_tool_result`` computes the Message an agent-node leaf in a child graph continues from, ``None`` for
    approval and verdict leaves. ``session_id`` is for the ``ResumeContext`` of a value-yielding ``tool_call`` node in a
    child graph (``None`` without a session); ``resolve_provider`` is the registry's ``get_toolset`` for the same
    context (``None`` without a registry).
    """

    build_subagent_toolmanager: Callable[..., Any]
    resume_subagent: Callable[..., Any]
    resolve_graph: Callable[..., Any]
    build_child_graph_executor: Callable[..., Any]
    graph_agent_tool_result: Callable[..., Any]
    session_id: str | None = None
    resolve_provider: Callable[[str], Awaitable[Any]] | None = None


# ===========================================================================
# Walk outcomes
# ===========================================================================


@dataclass
class Deliver:
    """The continuation finished cleanly.

    ``tool_result`` is the final :class:`~primer.model.chat.ToolResultPart`
    the worker injects into the SESSION's pending tool call before re-running
    the session turn.
    """

    tool_result: ToolResultPart


@dataclass
class Repark:
    """The continuation raised a fresh yield and must be re-parked.

    ``frames`` is the reconstructed stack (root-first) the worker re-parks,
    ``leaf`` is the new innermost yield to await, and ``tool_call_id`` is the
    exact pending call that raised that leaf.
    """

    frames: list
    leaf: Any
    tool_call_id: str | None = None


# ===========================================================================
# The walk
# ===========================================================================


async def resume_continuation(
    frames: list,
    leaf: Any,
    payload: Any,
    services: InvocationServices,
    fired_key: str | None = None,
    gate_id: str | None = None,
    leaf_tool_call_id: str | None = None,
) -> Deliver | Repark:
    """Resolve ``leaf`` at the innermost frame, then unwind the stack. ``frames`` MUST be non-empty.

    ``fired_key`` is the event key the reply FIRED (``resume_event_key``): ``leaf`` is a child graph's PRIMARY gate, so
    a reply for a non-primary sibling must select the entry it names. ``gate_id`` is read from the RAW wake; sibling
    gates can share the key and a gated inner call runs with the approval bypassed, so the child resumes only that
    gate's entry. ``leaf_tool_call_id`` is the pending call of the leaf (an agent frame's ``tool_call_id`` names the
    parent's call).
    """
    assert frames, "resume_continuation requires a non-empty frame stack"

    # 1. The innermost frame resolves its OWN leaf polymorphically: an
    #    AgentFrame defers to apply_leaf (then continues its subagent turn),
    #    a GraphFrame defers to the child graph's own resume. Either returns a
    #    Completed (the leaf answer / final value) or a Reparked.
    inner = frames[-1]
    leaf_kwargs = {"fired_key": fired_key}
    if gate_id is not None:
        leaf_kwargs["gate_id"] = gate_id
    if leaf_tool_call_id is not None:
        leaf_kwargs["leaf_tool_call_id"] = leaf_tool_call_id
    outcome = await inner.resume_leaf(leaf, payload, services, **leaf_kwargs)
    if not outcome.completed:  # Reparked
        ny = outcome.new_yield
        return Repark(
            frames=list(frames[:-1]) + list(ny.frames or []),
            leaf=ny.yielded,
            tool_call_id=getattr(ny, "tool_call_id", None),
        )
    result = outcome.value

    # 2. Unwind the REST: innermost-but-one -> outermost.
    for i in range(len(frames) - 2, -1, -1):
        outcome = await frames[i].resume(result, services)
        if not outcome.completed:  # Reparked
            ny = outcome.new_yield
            return Repark(
                frames=list(frames[:i]) + list(ny.frames or []),
                leaf=ny.yielded,
                tool_call_id=getattr(ny, "tool_call_id", None),
            )
        result = outcome.value

    return Deliver(tool_result=result)


async def resume_pending_agent_yield(
    entry: dict[str, Any],
    payload: Any,
    services: InvocationServices,
    *,
    fired_key: str | None = None,
    gate_id: str | None = None,
) -> Deliver | Repark:
    """Resume the nested continuation carried by one graph agent entry.

    Graph sessions and invoked child graphs persist the same ``pending_agent_yields`` shape; one helper keeps the
    child-graph path from bypassing the nested subagent before it resumes the graph node.
    """
    from primer.model.yield_ import Yielded
    from primer.worker.frames import frames_from_jsonable

    frames = frames_from_jsonable(list(entry.get("frames") or []))
    leaf_raw = entry.get("leaf")
    assert frames and leaf_raw, "nested pending agent yield requires frames and leaf"
    return await resume_continuation(
        frames,
        Yielded.from_jsonable(leaf_raw),
        payload,
        services,
        fired_key=fired_key,
        leaf_tool_call_id=entry.get("tool_call_id"),
        **({"gate_id": gate_id} if gate_id is not None else {}),
    )


def checkpoint_with_reparked_agent_yield(
    checkpoint: dict[str, Any],
    entry: dict[str, Any],
    outcome: Repark,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return ``checkpoint`` with ``entry`` advanced to ``outcome``.

    The graph has not advanced when the nested continuation re-yields: only that entry's frame stack, leaf and wait
    metadata change. Matching by node plus the old event key keeps sibling selection when provider call ids collide.
    """
    from primer.model.yield_ import wait_deadline
    from primer.worker.frames import frames_to_jsonable

    leaf = outcome.leaf
    stamped_at = now or datetime.now(timezone.utc)
    updated = deepcopy(checkpoint)
    for pending in updated.get("pending_agent_yields") or []:
        if (
            pending.get("node_id") == entry.get("node_id")
            and pending.get("event_key") == entry.get("event_key")
        ):
            pending["frames"] = frames_to_jsonable(list(outcome.frames))
            pending["leaf"] = leaf.to_jsonable()
            pending["event_key"] = leaf.event_key
            pending["tool_name"] = leaf.tool_name
            pending["resume_metadata"] = dict(leaf.resume_metadata or {})
            if outcome.tool_call_id is not None:
                pending["tool_call_id"] = outcome.tool_call_id
            pending["deadline"] = wait_deadline(leaf.timeout, stamped_at)
            break
    else:
        raise RuntimeError("the nested graph entry being resumed is no longer pending")
    return updated


__all__ = [
    "checkpoint_with_reparked_agent_yield",
    "Deliver",
    "InvocationServices",
    "Repark",
    "resume_continuation",
    "resume_pending_agent_yield",
]
