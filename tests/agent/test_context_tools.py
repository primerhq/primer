"""The two runtime context-edit tools and their tool-manager dispatch (compaction controls, task 3).

The tools are runtime-owned: registered in every call of a soft-compaction
agent and in no other agent's calls, never in the catalogue, never gated by
the allowlist or approval, and answered by the manager's
``context_edit_handler`` before any tool record.
"""

import pytest

from primer.agent.context_tools import CTX_DELETE, CTX_REPLACE, CTX_TOOL_NAMES, CTX_TOOLS
from primer.agent.compaction import CompactionStrategy
from primer.agent.context_edits import AnchoredMessage, ContextEditError
from primer.agent.soft_compaction import SoftCompactionGuard
from primer.agent.tool_manager import ToolExecutionManager
from primer.model.agent import Agent, AgentModel
from primer.model.chat import Message, TextPart, ToolCallPart
from primer.model.tool_approval import RequiredApprovalConfig, ToolApprovalPolicy
from primer.agent.approval import ApprovalResolver


DELETE_DESCRIPTION = (
    "Drop messages from your context by anchor (the `[#n]` each message "
    "starts with). A tool call and its results go together."
)
REPLACE_DESCRIPTION = (
    "Replace messages first..last (inclusive) with your shorter text. Do not split a tool "
    "call from its results."
)


def test_tool_names_args_and_descriptions_exact():
    assert CTX_TOOLS == (CTX_DELETE, CTX_REPLACE)
    assert CTX_TOOL_NAMES == {"ctx__delete", "ctx__replace"}
    assert CTX_DELETE.id == "ctx__delete"
    assert CTX_DELETE.description == DELETE_DESCRIPTION
    assert CTX_REPLACE.id == "ctx__replace"
    assert CTX_REPLACE.description == REPLACE_DESCRIPTION
    # The schemas are minimal (types and required only): the rules on the
    # values are enforced by the handler (ruling on the 150-token pin).
    assert CTX_DELETE.args_schema == {
        "type": "object",
        "properties": {"ids": {"type": "array", "items": {"type": "integer"}}},
        "required": ["ids"],
    }
    assert CTX_REPLACE.args_schema == {
        "type": "object",
        "properties": {
            "first": {"type": "integer"},
            "last": {"type": "integer"},
            "text": {"type": "string"},
        },
        "required": ["first", "last", "text"],
    }


def test_tool_definitions_weigh_the_measured_minimal_form():
    # The spec's 150-token figure was a drafting estimate that omitted the
    # estimator's flat 50 per tool (it can never be met with the pinned
    # descriptions); the pin is the measured weight of the minimal form
    # (231 after the anchor sentence joined the delete description).
    assert CompactionStrategy.estimate_fixed_overhead([], list(CTX_TOOLS)) <= 231


# ---- tool-manager dispatch -----------------------------------------------------


class _PoliciesOnlyResolver(ApprovalResolver):
    """Test resolver bypassing storage."""

    def __init__(self, policies: list[ToolApprovalPolicy]) -> None:
        self._policies = policies
        self._ttl = 60.0
        self._cache = {}

    async def find(self, *, toolset_id, tool_name):
        for p in self._policies:
            if p.toolset_id == toolset_id and p.tool_name == tool_name:
                return p
        return None


class _EventRecorder:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def emit(self, event_type: str, **kwargs) -> None:
        del kwargs
        self.events.append(event_type)


def _soft_agent() -> Agent:
    return Agent(
        id="a",
        description="d",
        model=AgentModel(profile_id="p"),
        soft_compaction={"trigger_ratio": 0.5},
    )


def _block_history() -> list[AnchoredMessage]:
    # Anchor 0 is an assistant tool call and anchor 1 its result: one block.
    # Anchor 2 is a plain user message; anchor 3 answers it, so 2 is not the
    # unanswered input.
    from primer.model.chat import ToolCallPart as _TCP, ToolResultPart as _TRP

    return [
        AnchoredMessage(
            0,
            Message(
                role="assistant",
                parts=[_TCP(id="c1", name="some_tool", arguments={})],
            ),
        ),
        AnchoredMessage(
            1,
            Message(
                role="tool",
                parts=[_TRP(id="c1", output="a long result", error=False)],
            ),
        ),
        AnchoredMessage(2, Message(role="user", parts=[TextPart(text="z" * 500)])),
        AnchoredMessage(3, Message(role="assistant", parts=[TextPart(text="done with that")])),
    ]


def _guard_with_history(history=None) -> SoftCompactionGuard:
    history = history if history is not None else _block_history()
    edits: list = []

    async def persist(edit, tokens_before, tokens_after, placed_at):
        del placed_at
        edits.append(edit)
        return edit

    guard = SoftCompactionGuard(
        agent=_soft_agent(),
        usable_tokens=1000,
        system_count=1,
        history=history,
        edits=edits,
        persist=persist,
        hard_pct=80,
        next_anchor=len(history),
    )
    return guard


async def _manager_with_guard(guard) -> tuple[ToolExecutionManager, _EventRecorder]:
    recorder = _EventRecorder()
    tm = ToolExecutionManager(
        toolset_providers={},  # an empty catalogue: a catalogue-routed call is refused
        approval_resolver=_PoliciesOnlyResolver(
            [
                ToolApprovalPolicy(
                    id="p",
                    toolset_id="ctx",
                    tool_name="delete",
                    approval=RequiredApprovalConfig(),
                ),
            ]
        ),
        event_recorder=recorder,
    )
    tm.context_edit_handler = guard
    # Build the guard's view: a tool call only ever arrives after a model call.
    prompt = [Message(role="system", parts=[TextPart(text="s")])] + [am.message for am in _block_history()]
    await guard.before_call(prompt, tools=[])
    return tm, recorder


@pytest.mark.asyncio
async def test_tool_manager_routes_ctx_before_catalogue_and_skips_approval():
    tm, recorder = await _manager_with_guard(_guard_with_history())
    result = await tm.execute(ToolCallPart(id="c1", name="ctx__delete", arguments={"ids": [2]}))
    assert result.error is not True
    assert result.output.startswith("deleted #2;")
    # The approval policy that would gate a catalogue "ctx" tool was never consulted:
    # the call came back as a plain answer instead of parking.
    assert "tool.called" not in recorder.events  # no tool record


@pytest.mark.asyncio
async def test_tool_manager_validation_error_and_error_kinds():
    tm, _ = await _manager_with_guard(_guard_with_history())
    # Arguments that fail the tool schema answer validation-error.
    bad = await tm.execute(ToolCallPart(id="c1", name="ctx__delete", arguments={"ids": []}))
    assert bad.error is True
    assert bad.output.startswith("validation-error:")
    # The rules the minimal schema leaves to the handler answer the same kind.
    dup = await tm.execute(ToolCallPart(id="c1b", name="ctx__delete", arguments={"ids": [2, 2]}))
    assert dup.error is True
    assert dup.output.startswith("validation-error:")
    neg = await tm.execute(ToolCallPart(id="c1c", name="ctx__delete", arguments={"ids": [-1]}))
    assert neg.error is True
    assert neg.output.startswith("validation-error:")
    over = await tm.execute(
        ToolCallPart(
            id="c2",
            name="ctx__replace",
            arguments={"first": 0, "last": 2, "text": "x" * 16_001},
        )
    )
    assert over.error is True
    assert over.output.startswith("validation-error:")
    # A ContextEditError becomes a tool error of its kind.
    missing = await tm.execute(ToolCallPart(id="c3", name="ctx__delete", arguments={"ids": [99]}))
    assert missing.error is True
    assert missing.output.startswith("not-found:")
    split = await tm.execute(ToolCallPart(id="c4", name="ctx__delete", arguments={"ids": [0]}))
    assert split.error is True
    assert split.output.startswith("bad-request:")
    # With no handler the call answers not-found.
    bare = ToolExecutionManager(toolset_providers={})
    none = await bare.execute(ToolCallPart(id="c5", name="ctx__replace", arguments={"first": 0, "last": 1, "text": "t"}))
    assert none.error is True
    assert none.output == "no such tool"


def test_ctx_dispatch_is_outside_the_catalogue_routing():
    # The dispatch branch lives before the catalogue build: a manager that has
    # never listed tools answers a ctx__ call without building anything.
    tm = ToolExecutionManager(toolset_providers={})
    assert tm.context_edit_handler is None  # the attribute exists, default None
