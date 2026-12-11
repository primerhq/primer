"""Hand-written individual system tools (non-CRUD) for the ``system`` toolset.

Split out of :mod:`primer.toolset.system` (a god-module decomposition). This
module holds the bespoke, hand-written tools whose handlers do not come from
the generic CRUD factory. Today that is the ``ask_user`` yielding tool (its
argument model, resume hook, and handler);
``build_system_toolset`` in ``system.py`` wires the tool entries themselves
(the other bespoke tools - reply-binding, channel-binding, invoke_agent,
switch_to_agent - are defined inline in the builder because they close over
its per-build dependencies).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from primer.worker.yield_resume_registry import ResumeContext

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError, model_validator

from primer.agent.inner_dispatch import run_principal
from primer.authz import _role_allows
from primer.model.chat import ToolCallResult
from primer.toolset._helpers import err as _err, ok as _ok
from primer.model.yield_ import GATE_ID_KEY, ToolContext, Yielded, new_gate_id
from primer.toolset._system_common import _err_from_validation


# ===========================================================================
# ask_user - yielding tool. Lives in the ``system`` toolset so it is
# available everywhere. It parks the session until a human answers.
#
# Pauses the agent's turn until a human operator types a response via
# the API surface (GET .../ask_user/pending + POST .../ask_user/respond).
# The optional ``timeout_seconds`` falls back to the global yield cap
# when omitted. The optional ``response_schema`` is surfaced to the
# UI and validated server-side at POST time.
# ===========================================================================


class _AskUserChoice(BaseModel):
    """One option of a multiple-choice ``ask_user`` prompt."""

    label: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="The option as the operator sees it (1..200 chars).",
    )
    description: str | None = Field(
        default=None,
        max_length=500,
        description="Optional one line of detail shown under the label.",
    )


class _AskUserArgs(BaseModel):
    """Prompt the operator sees and shape of the expected reply."""

    prompt: str = Field(
        ...,
        min_length=1,
        max_length=8000,
        description=(
            "Question or instruction shown to the operator. Newlines "
            "are preserved by the UI panel. Required."
        ),
    )
    choices: list[_AskUserChoice] | None = Field(
        default=None,
        min_length=1,
        max_length=20,
        description=(
            "Optional 1..20 multiple-choice options (unique labels). When "
            "given, the operator answers with one (or several, when "
            "``multiple``) of the labels and optionally their own text "
            "(when ``allow_other``); the tool resumes with "
            "``{response: {choices: [<label>, ...], other: <text> | null}}``. "
            "Rich or custom interfaces belong on the canvas "
            "(``canvas_apply`` + ``canvas_wait``), not here."
        ),
    )
    multiple: bool = Field(
        default=False,
        description=(
            "With ``choices``: whether the operator may pick any number of "
            "options (default false: exactly one answer)."
        ),
    )
    allow_other: bool = Field(
        default=True,
        description=(
            "With ``choices``: whether to add a write-your-own option "
            "beside the listed choices (default true)."
        ),
    )
    response_schema: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional JSON Schema the operator's response must satisfy. "
            "Validated server-side at POST time; a violation is "
            "surfaced inline in the UI without resuming the agent. "
            "Omit for free-text responses. Mutually exclusive with "
            "``choices``."
        ),
    )

    @model_validator(mode="after")
    def _choices_and_schema_are_mutually_exclusive(self) -> "_AskUserArgs":
        if self.choices and self.response_schema is not None:
            raise ValueError(
                "choices and response_schema are mutually exclusive: a "
                "choices question is answered with {choices, other}, a "
                "schema question with whatever the schema names"
            )
        if self.choices:
            seen = {choice.label for choice in self.choices}
            if len(seen) != len(self.choices):
                raise ValueError("choice labels must be unique")
        return self
    timeout_seconds: float | None = Field(
        default=None,
        gt=0.0,
        description=(
            "Optional per-call timeout. When omitted, falls back to "
            "the global yield cap (default 60 minutes). If the "
            "operator doesn't respond in time the resume hook returns "
            "``{timed_out: true, elapsed_seconds: ...}`` so the agent "
            "can decide whether to retry or proceed."
        ),
    )
    files: list[str] | None = Field(
        default=None,
        description=(
            "Optional workspace-relative file paths to attach to the prompt. "
            "Each file is read from the session's workspace, stored, and sent "
            "to the channel as media (image/document/audio) alongside the "
            "prompt text. Ignored on the chat surface (no workspace)."
        ),
    )


# The JSON Schema keywords whose values jsonschema runs as Python ``re`` patterns when an answer is validated.
_REGEX_KEYWORDS = ("pattern", "patternProperties")


def _regex_keyword_paths(schema: Any) -> list[str]:
    """The paths (``#/properties/name/pattern``) of every ``pattern`` (a string) and ``patternProperties`` (an object) in ``schema``.

    Every object of the document is searched, under ANY key, not only under the keywords that apply subschemas (``properties``, ``items``,
    ``allOf`` ...): a ``$ref`` can point at any location (``{"$ref": "#/x", "x": {"pattern": ...}}`` validates against ``x``, and so does a
    ``$ref`` into a value such as a ``default``). The walk is iterative, so a deeply nested document cannot exhaust the stack. A property
    that happens to be NAMED ``patternProperties`` is reported too; one named ``pattern`` is not (its value is a schema, not a string).
    """
    found: list[str] = []
    stack: list[tuple[Any, str]] = [(schema, "#")]
    while stack:
        node, path = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                child = f"{path}/{str(key).replace('~', '~0').replace('/', '~1')}"
                if (key == "pattern" and isinstance(value, str)) or (key == "patternProperties" and isinstance(value, dict)):
                    found.append(child)
                stack.append((value, child))
        elif isinstance(node, list):
            stack.extend((item, f"{path}/{index}") for index, item in enumerate(node))
    return sorted(found)


def _non_admin_schema_refusal(ctx: ToolContext, schema: dict[str, Any] | None) -> str | None:
    """Why this run may not ask with this ``response_schema`` (the ``forbidden`` message), or ``None``: always ``None`` for an admin.

    ``ask_user`` is role user (pivot P1), and its ``response_schema`` is the AGENT's: ``POST /v1/sessions/{id}/ask_user/respond`` validates
    the answer against it with jsonschema, synchronously in the API process's event loop, and ``pattern`` / ``patternProperties`` run as
    Python ``re``. A run whose principal is not an admin (``run_principal`` under the role floor's own predicate: a context with no initiator
    is not an admin, the system principal is) could otherwise park a catastrophic pattern (``(a+)+$``) and stall that loop for every user
    with one answer. So such a run may not use either keyword anywhere in the schema; every other keyword stays open.
    """
    if schema is None or _role_allows(run_principal(ctx), "admin"):
        return None
    paths = _regex_keyword_paths(schema)
    if not paths:
        return None
    return (
        "this run's principal is not an admin, so its response_schema may not use "
        + " or ".join(_REGEX_KEYWORDS)
        + " (the server runs those regular expressions on the answer); refused at: "
        + ", ".join(repr(path) for path in paths)
    )


def ask_user_resume(
    yield_metadata: dict[str, Any],
    event_payload: Any,
    ctx: "ResumeContext",
) -> ToolCallResult:
    """Resume hook for ask_user - translate payload into tool result.

    Four branches:

    * real response (``{"response": <any>}`` from the POST endpoint) →
      ``{"response": <any>}``
    * a person's message that answered the question (spec 5.6,
      ``{"person_said": <text>}`` from the steer's park resolution) →
      ``{"answered": false, "person_said": <text>}`` - outside the question's
      ``response_schema``
    * :class:`YieldTimeout` from the sweeper → ``{"timed_out": true,
      "elapsed_seconds": ...}``
    * :class:`YieldCancelled` from the cancel-yielded-tool API →
      ``{"cancelled": true, "cancel_reason": ..., "elapsed_seconds": ...}``

    ``yield_metadata`` carries ``parked_at_iso`` (worker-injected) so
    we can compute elapsed even if the event payload didn't include
    it (defensive - both timeout and cancel synthesise elapsed
    upstream via :func:`classify_resume_payload`, but the dataclass
    instance is the source of truth).
    """
    from primer.model.yield_ import (  # avoid cycle
        ASK_USER_PERSON_SAID_KEY,
        YieldCancelled,
        YieldTimeout,
        person_message_answer_result,
    )

    if isinstance(event_payload, YieldTimeout):
        return _ok(
            {
                "timed_out": True,
                "elapsed_seconds": event_payload.elapsed_seconds,
            }
        )
    if isinstance(event_payload, YieldCancelled):
        return _ok(
            {
                "cancelled": True,
                "cancel_reason": event_payload.reason,
                "elapsed_seconds": event_payload.elapsed_seconds,
            }
        )
    # A person's message that answered the question (spec 5.6): the steer resolved the
    # park with the person's text (no "response"), so the result is outside the question's
    # response_schema.
    if (
        isinstance(event_payload, dict)
        and ASK_USER_PERSON_SAID_KEY in event_payload
        and "response" not in event_payload
    ):
        return _ok(person_message_answer_result(event_payload[ASK_USER_PERSON_SAID_KEY]))
    # Real operator response from the POST endpoint.
    response = (
        event_payload.get("response")
        if isinstance(event_payload, dict)
        else None
    )
    return _ok({"response": response})


async def _ask_user_handler(
    arguments: dict[str, Any],
    *,
    ctx: ToolContext,
) -> ToolCallResult | Yielded:
    try:
        args = _AskUserArgs.model_validate(arguments)
    except ValidationError as exc:
        return _err_from_validation(exc)

    # Scope the event_key on (session_id|chat_id, tool_call_id). The session
    # path (workspace sessions) uses session_id and PARKS; a chat has no
    # session, so fall back to chat_id (the chat surface degrades a yield to a
    # conversational turn rather than parking). Fail only when neither id exists.
    scope_id = ctx.session_id or ctx.chat_id
    if scope_id is None:
        return _err(
            "ask_user requires ctx.session_id or ctx.chat_id; the worker must "
            "pass the live session or chat id when invoking yielding tools",
            error_type="bad-request",
        )
    # Before parking: a refused question leaves no schema for the respond route to run.
    refusal = _non_admin_schema_refusal(ctx, args.response_schema)
    if refusal is not None:
        return _err(refusal, error_type="forbidden")

    # Inside a graph node the ambient fan-out-instance id is folded into the key, as the approval gate's key is (primer.agent.tool_manager): two concurrent
    # siblings that share a raw provider tool_call_id would otherwise wait on ONE key, and an answer to either could not say which it was for (C-033 round 2).
    # Lazy import: primer.graph imports this toolset transitively at package-init time. None (every non-graph path) keeps the key byte-identical.
    from primer.graph._node_identity import current_graph_node_id

    node_scope = current_graph_node_id()
    event_key = (
        f"ask_user:{scope_id}:{node_scope}:{ctx.tool_call_id}" if node_scope is not None
        else f"ask_user:{scope_id}:{ctx.tool_call_id}"
    )
    return Yielded(
        tool_name="",  # filled in by the provider
        event_key=event_key,
        timeout=args.timeout_seconds,
        resume_metadata={
            "prompt": args.prompt,
            "response_schema": args.response_schema,
            "choices": [choice.model_dump() for choice in args.choices] if args.choices else None,
            "multiple": args.multiple,
            "allow_other": args.allow_other,
            "tool_call_id": ctx.tool_call_id,
            "files": args.files or None,
            # Minted per yield: the provider repeats tool_call_id across rounds, so the event key alone cannot tell a stale answer from a current one.
            GATE_ID_KEY: new_gate_id(),
        },
    )
