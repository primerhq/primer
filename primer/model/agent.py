"""Agent definition model.

An agent is the user-facing unit of "an LLM with a personality and a
toolset." An owned row persisted through the per-model ``Storage[T]``
handle (the ``description`` inherited from :class:`Describeable`
doubles as embedding-text for vector search over agents in a future
release).

Carries:

* identity + description (from :class:`Describeable`).
* :attr:`Agent.model` -- which configured
  :class:`primer.model.model_profile.ModelProfile` supplies the default
  provider-side model and API-level tunables.
* :attr:`Agent.temperature` -- sampling temperature for every call.
* :attr:`Agent.tools` -- first-class tools registered with the agent
  (referenced by id; resolved against the application's toolsets at
  session start).
* :attr:`Agent.system_prompt` -- multi-part system prompt; segments
  are joined by the runtime when building the LLM call (matches
  Anthropic's multi-part ``system`` shape; concatenated with
  ``\\n\\n`` for OpenAI / Ollama).

This is the *definition* model. The per-session snapshot taken at
session start is :class:`primer.model.workspace_session.AgentBinding` -- two
distinct types because session history is preserved even after the
underlying agent definition has been edited or deleted.
"""

from __future__ import annotations

from typing import Any, ClassVar

from pydantic import BaseModel, Field, NonNegativeInt, PositiveInt, field_validator, model_validator

from primer.model.access import Owned
from primer.model.work_priority import WorkPriority
from primer.model.common import Describeable

# The runtime default of the hard compaction trigger (the fraction of the
# model's usable context at which automatic compaction starts). It lives
# here, not in primer.agent.compaction (where the strategy's default sits),
# because primer.model must not import primer.agent and the Agent's
# soft-compaction setting validates against it; primer.agent.compaction
# binds its own DEFAULT_TRIGGER_RATIO to this value.
DEFAULT_HARD_TRIGGER_RATIO: float = 0.90


def _validate_response_format_schema(
    value: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Validate ``value`` against the JSON Schema 2020-12 meta-schema.

    Mirrors the graph-node ``response_format`` validator
    (:func:`primer.model.graph._validate_json_schema`): malformed
    schemas are rejected at save time rather than at runtime, and
    ``None`` (the default, unconstrained) passes through unchanged.
    """
    if value is None:
        return value
    import jsonschema as _js

    try:
        _js.Draft202012Validator.check_schema(value)
    except _js.SchemaError as exc:
        raise ValueError(f"invalid JSON Schema: {exc.message}") from exc
    return value


def _soft_compaction_below_hard(agent: "Agent") -> "Agent":
    """A soft trigger at or above the effective hard trigger is unreachable: the
    automatic compaction starts first. Refuse it, naming both values."""
    soft = agent.soft_compaction
    if soft is None:
        return agent
    hard = agent.compaction_trigger_ratio or DEFAULT_HARD_TRIGGER_RATIO
    if not soft.trigger_ratio < hard:
        raise ValueError(
            f"soft_compaction.trigger_ratio ({soft.trigger_ratio}) must be below "
            f"the hard trigger ({hard})"
        )
    return agent


class AgentModel(BaseModel):
    """Reference to the LLM the agent talks to.

    Field name is ``model`` on :class:`Agent` so the type name carries
    a tiny collision with the Pydantic-internal sense of "model" --
    the docstring + module context disambiguate.
    """

    profile_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Identifier of the "
            ":class:`primer.model.model_profile.ModelProfile` this agent "
            "runs under by DEFAULT. The profile carries the provider, the "
            "provider-side model name, the context length, and any "
            "API-level tunables. Resolved at executor-build time; not "
            "validated at construction, but creating or updating an agent "
            "through the REST route or the agent tools is refused when no "
            "such profile is stored. Three invocation surfaces may "
            "override it per run (session create, chat create and agent "
            "switch, and graph agent nodes), so this is the fallback "
            "rather than a fixed binding."
        ),
    )


class SoftCompaction(BaseModel):
    """The agent's opt-in soft-compaction setting (compaction controls).

    Once enabled, the message anchors and the context edit tools are
    always on the agent's model calls (no threshold gates them); only
    the warning note waits: the runtime appends it while the outgoing
    prompt is at or above ``trigger_ratio`` of the model's usable
    context and below the hard trigger, so the agent can compact its
    own history before the automatic (hard-trigger) compaction starts.
    ``None`` (the default) leaves every path exactly as before.
    """

    trigger_ratio: float = Field(
        ...,
        gt=0,
        lt=1,
        description=(
            "The fraction of the model's usable context (the context length "
            "minus the output reserve) at which the warning note is appended "
            "to the agent's calls, in (0, 1). The message anchors and the "
            "context edit tools are always on once the setting is present; "
            "only the note waits for this threshold. Must be strictly below "
            "the effective hard trigger (``compaction_trigger_ratio``, or "
            "the runtime default when unset): a value at or above it cannot "
            "be reached before the automatic compaction starts."
        ),
    )


class Agent(Owned, Describeable):
    """A configured agent definition.

    Inherits ``id`` and ``description`` from :class:`Describeable`.
    The ``description`` is intended for human display AND for vector
    indexing once an agents :class:`primer.model.collection.Collection`
    is introduced.
    """

    _id_prefix: ClassVar[str] = "agent"

    default_priority: WorkPriority = Field(
        default=0, description="Priority for a new session from a noninteractive trigger fire.",
    )

    model: AgentModel = Field(
        ...,
        description="Which LLM provider + model the agent talks to.",
    )
    temperature: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "Sampling temperature. ``None`` defers to the LLM "
            "adapter's default. Lower bound is 0.0; no upper bound "
            "is enforced because providers disagree (OpenAI / Ollama "
            "accept up to ~2.0, Anthropic / Google cap at 1.0). The "
            "adapter is responsible for clamping or rejecting values "
            "outside its own range."
        ),
    )
    max_tool_turns: PositiveInt | None = Field(
        default=None,
        description=(
            "Cap on tool-call rounds in a single turn. The turn is "
            "force-stopped when the model asks for its Nth round: that "
            "round is answered with 'not executed' results instead of "
            "being run, so a value of N runs at most N-1 tool rounds. "
            "None (the default) means unbounded."
        ),
    )
    reasoning_only_retries: NonNegativeInt = Field(
        default=2,
        description=(
            "How many times a reasoning-only or empty round (the LLM "
            "stream ended cleanly with no convertible content) is "
            "re-invoked on the SAME round - same prompt, same tools - "
            "before the turn fails with ``reasoning_only_response``. "
            "A retried attempt's events are buffered out of the "
            "turn log, so only the attempts the turn kept are recorded. "
            "Hard errors, intercepted overflows, and a model refusal "
            "(stop reason content_filter, which fails at once with "
            "``model_refusal`` instead) are never retried. "
            "0 disables the retry."
        ),
    )
    max_turn_seconds: PositiveInt | None = Field(
        default=None,
        description=(
            "Wall-clock cap on a whole turn, in seconds, measured from the "
            "turn's start. When it is reached between tool rounds the turn "
            "ends there, before another model call is spent, and the session "
            "records the turn as ended by the limit; the round already in "
            "flight finishes first, so the turn can overshoot the deadline "
            "by one round. The deadline is measured per run of the turn: a "
            "turn that parks and resumes gets a fresh budget on the resume, "
            "so the limit bounds each run of the turn, not the sum across a "
            "park and a resume. None (default) means no wall-clock cap."
        ),
    )
    turn_continuation_steps: NonNegativeInt = Field(
        default=0,
        description=(
            "Budget of turn-continuation steps: when the model ends the "
            "turn with a final message (no tool calls) and steps remain, "
            "the loop makes one more model call in the SAME turn with one "
            "outgoing-only system notice asking which completion condition "
            "the task requires and what evidence in the conversation "
            "establishes it, instead of letting the turn end. The check "
            "runs on an autonomous turn and on a chat that has run a tool "
            "round; a chat that has run no tool round makes exactly one "
            "model call. A step is a normal round of the turn (it cannot "
            "extend any cap and a Stop or the wall-clock deadline still "
            "wins), and the notice is never persisted. "
            "``continuation_exhausted`` marks a turn that went back to "
            "work (a tool round) after its last check; a plain reply to "
            "the last check ends the turn on the model's own stop reason. "
            "0 (default) disables the gate entirely."
        ),
    )
    max_output_tokens: PositiveInt | None = Field(
        default=None,
        description=(
            "Hard cap on the tokens the model may generate in a single "
            "turn. ``None`` (default) defers to the adapter / model-server "
            "default, which is often unbounded. Set this to bound runaway "
            "or looping generations -- e.g. an agent that rambles on a "
            "list-shaped input and never stops emitting tokens, which on a "
            "single-slot backend reads as a multi-minute hang."
        ),
    )
    tools: list[str] = Field(
        default_factory=list,
        description=(
            "Scoped tool ids the agent has access to, each of the form "
            "``<toolset_id>__<tool_name>`` (e.g. ``system__list_channel_bindings``). "
            "Empty list means the agent has NO tools registered. The "
            "runtime derives the set of toolset providers to resolve "
            "from the unique prefixes of this list, and exposes exactly "
            "the listed tools to the LLM — never a whole toolset. "
            "Workspace tools are NOT listed here; they are composed "
            "onto the agent automatically when it attaches to a "
            "workspace (see :class:`primer.workspace.session.AgentSession`)."
        ),
    )
    system_prompt: list[str] = Field(
        default_factory=list,
        description=(
            "Multi-part system prompt. Segments are joined by the "
            "runtime when building the LLM call -- preserving the "
            "list shape lets adapters that natively support a "
            "multi-segment system parameter (Anthropic) emit it "
            "directly, while adapters that take a single string "
            "(OpenAI / Ollama) join with ``\\n\\n``. An empty list "
            "means the agent has no system prompt."
        ),
    )
    compaction_prompt: list[str] = Field(
        default_factory=list,
        description=(
            "Instructions the runtime uses to compact the agent's "
            "conversation when it exceeds the configured LLM's context "
            "window. Multi-part for the same reason as "
            ":attr:`system_prompt` (segments joined by the runtime). "
            "Compaction strategy is agent-specific because what to keep "
            "and what to drop depends on the agent's purpose -- a "
            "researcher might preserve cited sources, a coder might "
            "preserve the current file under edit. An empty list means "
            "the runtime falls back to its default compaction prompt."
        ),
    )
    compaction_tool_access: bool = Field(
        default=False,
        description=(
            "When true, the agent's tools are registered on the LLM call "
            "that performs history compaction, so a ``compaction_prompt`` can "
            "instruct the model to call them -- e.g. dump the compacted "
            "content to workspace files via the workspace tools (on a "
            "workspace session the tool set already includes those). The tool "
            "calls run in a bounded, ephemeral loop capped by "
            ":attr:`max_tool_turns`; they surface as debug/activity events but "
            "do NOT enter the agent's conversation history. The prompt should "
            "make the model's FINAL message carry the summary text (a trailing "
            "tool-only round yields a generic marker instead). Auth/approval/"
            "yielding tools (ask_user, sleep, watch_files) do not function "
            "during compaction -- they surface an error result and the model "
            "moves on. Default false keeps compaction a plain text-only "
            "summarisation."
        ),
    )
    compaction_trigger_ratio: float | None = Field(
        default=None,
        gt=0,
        le=1,
        description=(
            "Fraction of the model's usable context (the context length "
            "minus the output reserve) at which history compaction "
            "starts, in (0, 1]. ``None`` (default) keeps the runtime "
            "default (0.90); a lower value compacts earlier -- the "
            "lever for an agent whose long sessions die at a wall-clock "
            "or round budget before the window overflows."
        ),
    )
    soft_compaction: SoftCompaction | None = Field(
        default=None,
        description=(
            "Opt-in soft compaction (compaction controls): the message "
            "anchors and the context edit tools are always on the agent's "
            "model calls once set, and the warning note is appended while "
            "the outgoing prompt is at or above ``trigger_ratio`` of the "
            "model's usable context and below the hard trigger, so the "
            "agent can compact its own history. ``None`` (default) "
            "leaves the agent's paths exactly as before."
        ),
    )
    compaction_prune_per_output_tokens: PositiveInt | None = Field(
        default=None,
        description=(
            "A tool output over this many estimated tokens is replaced "
            "by a placeholder when the tier-1 compaction prune runs (the "
            "call/result envelope is kept and the model can re-invoke "
            "the tool for the full text). ``None`` (default) keeps the "
            "runtime default (20000); a lower value prunes the "
            "medium-sized outputs that bloat a long session's context."
        ),
    )
    compaction_prune_total_threshold: PositiveInt | None = Field(
        default=None,
        description=(
            "The tier-1 compaction prune runs only when the total of all "
            "tool outputs in the history passes this many estimated "
            "tokens. ``None`` (default) keeps the runtime default "
            "(40000)."
        ),
    )
    allow_external_tools: bool = Field(
        default=False,
        description=(
            "When true, an API caller invoking this agent may register "
            "per-invocation external tool definitions. When the LLM calls "
            "one, the turn parks and the caller resumes it with the result "
            "through the invocation API. Default false: invocation bodies "
            "carrying external_tools are rejected with 422."
        ),
    )
    use_workspace_instructions: bool = Field(
        default=True,
        description=(
            "Load the workspace's agents.md (or AGENTS.md) into this agent's "
            "instructions on every turn it runs in a workspace. Turn off for an "
            "agent that must not follow workspace instructions. A row stored "
            "before this field existed reads true."
        ),
    )
    response_format: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional structured-output JSON Schema. When set, the "
            "runtime forwards it as the agent's "
            "``invoke(response_format=...)`` so the LLM is constrained "
            "to emit JSON matching the schema. ``None`` (default) runs "
            "the agent unconstrained. Validated against the JSON Schema "
            "2020-12 meta-schema at save time; same shape and semantics "
            "as a graph agent-node's per-node ``response_format``."
        ),
    )
    tts_voice: str | None = Field(
        default=None,
        description=(
            "Provider-side voice this agent speaks with, overriding the "
            "install-wide default. Voice names are not portable across "
            "providers, so this is only meaningful alongside the TTS "
            "provider that serves it."
        ),
    )

    _validate_response_format = field_validator("response_format")(
        _validate_response_format_schema
    )
    _validate_soft_compaction = model_validator(mode="after")(
        _soft_compaction_below_hard
    )


__all__ = [
    "Agent",
    "AgentModel",
    "DEFAULT_HARD_TRIGGER_RATIO",
    "SoftCompaction",
]
