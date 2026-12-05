"""The two runtime context-edit tools (compaction controls, task 3).

``ctx__delete`` and ``ctx__replace`` belong to the soft-compaction layer, not
to any toolset: they are registered in every call of an agent with
``soft_compaction`` on (and in no other agent's calls), never enter the tool
catalogue, and the :class:`primer.agent.tool_manager.ToolExecutionManager`
answers them through its ``context_edit_handler`` before catalogue routing,
the agent's allowlist, approval and the tool records. The definitions are
short on purpose: they ride on every call, so the two together are kept at a
measured size (spec section 4.5).
"""

from __future__ import annotations

from primer.model.chat import Tool

#: A reserved id for the two runtime tools: they belong to no toolset (no
#: toolset lists them) and the id cannot collide with a catalogue scope.
CTX_TOOLSET_ID = "ctx"

#: ``ctx__delete(ids)``: drop whole blocks of messages by anchor. The schema
#: is deliberately minimal (types and ``required`` only): the rules on the
#: values (at least one id, unique, each >= 0) are enforced by the handler
#: with ``validation-error`` answers, keeping the per-call size of the two
#: definitions low (the user's ask; the spec's 150-token figure omitted the
#: estimator's flat 50 per tool). The description says what an anchor is:
#: nothing else tells the model before the note (spec 4.5, Version 2).
CTX_DELETE: Tool = Tool(
    id="ctx__delete",
    description=(
        "Drop messages from your context by anchor (the `[#n]` each message "
        "starts with). A tool call and its results go together."
    ),
    toolset_id=CTX_TOOLSET_ID,
    args_schema={
        "type": "object",
        "properties": {
            "ids": {"type": "array", "items": {"type": "integer"}},
        },
        "required": ["ids"],
    },
)

#: ``ctx__replace(first, last, text)``: hide the anchors of a range and stand
#: one assistant summary in for them (``text`` 1 to 16,000 characters,
#: enforced by the handler).
CTX_REPLACE: Tool = Tool(
    id="ctx__replace",
    description=(
        "Replace messages first..last (inclusive) with your shorter text. Do "
        "not split a tool call from its results."
    ),
    toolset_id=CTX_TOOLSET_ID,
    args_schema={
        "type": "object",
        "properties": {
            "first": {"type": "integer"},
            "last": {"type": "integer"},
            "text": {"type": "string"},
        },
        "required": ["first", "last", "text"],
    },
)

#: The two definitions, the order a turn adds them to its ``tools``.
CTX_TOOLS: tuple[Tool, Tool] = (CTX_DELETE, CTX_REPLACE)

#: The call names the tool manager answers through the soft layer.
CTX_TOOL_NAMES = {"ctx__delete", "ctx__replace"}

__all__ = [
    "CTX_DELETE",
    "CTX_REPLACE",
    "CTX_TOOL_NAMES",
    "CTX_TOOLS",
    "CTX_TOOLSET_ID",
]
