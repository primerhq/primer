"""Channel-neutral prompt and response payloads, here so the agent and worker layers never import ``primer.channel``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class PromptEnvelope:
    """Provider-agnostic ask-user / approval payload."""

    kind: str
    workspace_id: str
    session_id: str
    tool_call_id: str
    prompt: str
    response_schema: dict[str, Any] | None
    choices: list[str] | None
    timeout_at_iso: str | None
    # Structured approval detail (kind == "tool_approval"), so renderers can
    # format the call cleanly instead of parsing it out of ``prompt``.
    tool_name: str | None = None
    tool_args: dict[str, Any] | None = None
    # Artifact-backed media parts (as dicts) to upload alongside the prompt,
    # e.g. workspace files attached to ask_user / inform_user. None == no media.
    media: list[dict[str, Any]] | None = None
    # Optional attribution context surfaced in channel gate posts.
    workspace_name: str | None = None
    session_label: str | None = None
    # The thread to post into (from the session's reply binding); ``None`` lets the adapter open or reuse its own.
    thread_anchor: str | None = None
    # The gate's id: the platform returns it on a click, so a decision for a replaced gate (same ``tool_call_id``) is
    # refused. ``None`` for informs.
    gate_id: str | None = None
    # A choices question: the options (``{label, description}``), multi-pick and free text; ``None`` otherwise. Read
    # back by ``parse_choices_reply``.
    ask_choices: list[dict[str, Any]] | None = None
    ask_multiple: bool = False
    ask_allow_other: bool = True


@dataclass
class ResponseEnvelope:
    """Provider-agnostic response from the platform."""

    kind: str
    workspace_id: str
    session_id: str
    tool_call_id: str
    response: Any
    decision: str | None
    reason: str | None
    platform_metadata: dict[str, Any] = field(default_factory=dict)
    # The gate id the click carried back (maybe its first 12 characters); ``None`` for a reply to whatever is pending in
    # a thread.
    gate_id: str | None = None


RELAY_EVERY_TURN_KEY = "relay_every_turn"
"""``WorkspaceSession.metadata`` flag: relay after EVERY drained turn.

Set by the channel thread mapper when the source trigger is interactive
(S6 section 4). Lives in core model so the worker turn loop reads it
without importing the optional ``primer.channel`` package.
"""


__all__ = ["RELAY_EVERY_TURN_KEY", "PromptEnvelope", "ResponseEnvelope"]
