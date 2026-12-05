"""The pure core of the compaction controls: anchors and history edits.

An anchored view is a sequence of :class:`AnchoredMessage`: each stored
message carries the stable number (anchor) it holds in the history's
anchor stream, and the current turn's messages carry theirs too, from the
first call they appear in, continuing the stream. The two runtime tools
(``ctx__delete`` and ``ctx__replace``) and replay all reduce to
:func:`plan_delete`, :func:`plan_replace` and :func:`apply_edits` on such
a view, so the rules live here once, with no store, provider or I/O.

Blocks stay whole: an assistant message with tool calls and the tool
messages that answer those calls are one unit; edits name whole blocks
only. Edits are total: applying a recorded edit whose anchors the view
no longer shows hides what is left of them instead of raising, so a
replay of a log can never fail on a stale anchor.

See ``docs/superpowers/specs/2026-12-05-compaction-controls-design.md``
for the surrounding design (sections 4.3, 4.4 and 4.5).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from primer.llm._tokenizer.char_fallback import count_tokens_char_fallback
from primer.model.chat import (
    CompactionSummary,
    Message,
    TextPart,
    ToolCallPart,
    ToolResultPart,
)


#: The cap on a ``ctx__replace`` text (about 4,000 tokens).
REPLACE_TEXT_MAX = 16_000

# An anchor the model echoed is stripped from its output only at the very
# start or the very end of a text part; one in the middle is left alone.
_ANCHOR_LEADING = re.compile(r"^\s*\[#\d+\]\s*")
_ANCHOR_TRAILING = re.compile(r"\s*\[#\d+\]\s*$")


@dataclass(frozen=True)
class AnchoredMessage:
    """One message of a view.

    ``anchor`` is its number in the history's anchor stream (the order
    entries were added: the messages and the replace summaries). The
    current turn's messages are anchored too, from the first call they
    appear in, continuing the stream (the guard numbers them from the
    stream's next number); ``None`` marks the few messages a view holds
    that the writer did not number (the marker's synthetic tail when the
    fold had to give it a placeholder, a message the history changed
    under the turn), which render as is and cannot be named.
    """

    anchor: int | None
    message: Message


@dataclass(frozen=True)
class HistoryEdit:
    """One recorded edit of a history.

    ``anchors`` names the messages the edit hides, in view order. A
    ``replace`` carries the summary's ``text``; ``summary_anchor`` (the
    summary's own anchor) and ``after_messages`` (a run's position hint)
    are filled in by the store when the edit is persisted, so a planned
    edit leaves them ``None``.
    """

    op: Literal["delete", "replace"]
    anchors: tuple[int, ...]
    text: str | None = None
    summary_anchor: int | None = None
    after_messages: int | None = None


def edit_to_dict(edit: HistoryEdit) -> dict[str, Any]:
    """One :class:`HistoryEdit` in its stored form: the dict shape a run's
    ``context_edits`` entry (and a checkpoint's pending edit) takes."""
    return {
        "op": edit.op,
        "anchors": list(edit.anchors),
        "text": edit.text,
        "summary_anchor": edit.summary_anchor,
        "after_messages": edit.after_messages,
    }


def edit_from_dict(data: dict[str, Any]) -> HistoryEdit:
    """The inverse of :func:`edit_to_dict`: a stored edit back to the frozen
    plan object (a checkpoint written before a field existed leaves it absent)."""
    return HistoryEdit(
        op=data["op"],
        anchors=tuple(data.get("anchors") or ()),
        text=data.get("text"),
        summary_anchor=data.get("summary_anchor"),
        after_messages=data.get("after_messages"),
    )


class ContextEditError(Exception):
    """A refused edit.

    ``kind`` is ``not-found``, ``bad-request`` or ``validation-error``
    (exactly the kinds the tools answer with) and the message names the
    problem and the anchors involved.
    """

    def __init__(
        self,
        kind: Literal["not-found", "bad-request", "validation-error"],
        message: str,
    ) -> None:
        super().__init__(message)
        self.kind = kind


# ---- Block structure -----------------------------------------------------------


def _blocks(view: Sequence[AnchoredMessage]) -> dict[int, frozenset[int]]:
    """Map each visible anchor to the anchors of its whole block.

    An assistant message with tool calls, together with every tool
    message after it that answers one of those calls (by part id), is one
    block; any other message is a block of one.
    """
    blocks: dict[int, frozenset[int]] = {}
    for i, am in enumerate(view):
        if am.anchor is None or am.message.role != "assistant":
            continue
        call_ids = [p.id for p in am.message.parts if isinstance(p, ToolCallPart)]
        if not call_ids:
            continue
        group = {am.anchor}
        for later in view[i + 1 :]:
            if later.anchor is None or later.message.role != "tool":
                continue
            if any(
                isinstance(p, ToolResultPart) and p.id in call_ids for p in later.message.parts
            ):
                group.add(later.anchor)
        for anchor in group:
            blocks[anchor] = frozenset(group)
    for am in view:
        if am.anchor is not None and am.anchor not in blocks:
            blocks[am.anchor] = frozenset({am.anchor})
    return blocks


def _unanswered_input(view: Sequence[AnchoredMessage]) -> AnchoredMessage | None:
    """The view's last user message when no assistant message follows it, else ``None``."""
    for i in range(len(view) - 1, -1, -1):
        if view[i].message.role != "user":
            continue
        answered = any(m.message.role == "assistant" for m in view[i + 1 :])
        return None if answered else view[i]
    return None


def _named(anchors: Sequence[int]) -> str:
    return ", ".join(str(a) for a in sorted(anchors))


# ---- Planning -------------------------------------------------------------------


def plan_delete(view: Sequence[AnchoredMessage], ids: Sequence[int]) -> HistoryEdit:
    """Plan the ``ctx__delete`` edit: hide the whole blocks that ``ids`` names.

    Refusals: an anchor the view does not show (``not-found``); a set that
    splits a block, or names the newest user input the model has not
    answered yet (``bad-request``). The returned edit names the blocks'
    anchors in view order.
    """
    blocks = _blocks(view)
    unknown = [a for a in dict.fromkeys(ids) if a not in blocks]
    if unknown:
        raise ContextEditError("not-found", f"unknown anchor: {_named(unknown)}")
    wanted = set(ids)
    for anchor in sorted(wanted):
        block = blocks[anchor]
        if not block <= wanted:
            raise ContextEditError(
                "bad-request", f"tool calls and their results go together: block {_named(block)}"
            )
    pending = _unanswered_input(view)
    if pending is not None and pending.anchor in wanted:
        raise ContextEditError("bad-request", f"cannot edit the current input: {pending.anchor}")
    anchors = tuple(am.anchor for am in view if am.anchor in wanted)
    return HistoryEdit(op="delete", anchors=anchors)


def plan_replace(
    view: Sequence[AnchoredMessage], first: int, last: int, text: str
) -> HistoryEdit:
    """Plan the ``ctx__replace`` edit: hide ``first``..``last`` (inclusive) and stand the summary in for them.

    The range spans the anchor numbers, not view positions: anchors the
    view no longer shows (already deleted, replaced or compacted) are
    simply skipped, so the edit hides the messages still shown between
    ``first`` and ``last``. Refusals: ``first`` after ``last`` or a text
    over :data:`REPLACE_TEXT_MAX` (``validation-error``); a range with
    nothing left in it (``not-found``); a range that splits a block or
    covers the newest user input the model has not answered yet
    (``bad-request``). ``summary_anchor`` is left ``None`` for the store
    to fill when it persists the edit.
    """
    if first > last:
        raise ContextEditError("validation-error", f"first is after last: {first} > {last}")
    if not text:
        raise ContextEditError("validation-error", "text must not be empty")
    if len(text) > REPLACE_TEXT_MAX:
        raise ContextEditError(
            "validation-error", f"text is over the cap: {len(text)} > {REPLACE_TEXT_MAX}"
        )
    blocks = _blocks(view)
    hidden = [am for am in view if am.anchor is not None and first <= am.anchor <= last]
    if not hidden:
        raise ContextEditError("not-found", f"nothing to replace in {first}..{last}")
    for am in hidden:
        block = blocks[am.anchor]
        if any(not first <= m <= last for m in block):
            raise ContextEditError(
                "bad-request", f"tool calls and their results go together: block {_named(block)}"
            )
    pending = _unanswered_input(view)
    if pending is not None and pending.anchor is not None and first <= pending.anchor <= last:
        raise ContextEditError("bad-request", f"cannot edit the current input: {pending.anchor}")
    return HistoryEdit(
        op="replace", anchors=tuple(am.anchor for am in hidden), text=text
    )


# ---- Applying --------------------------------------------------------------------


def apply_edits(
    view: Sequence[AnchoredMessage], edits: Sequence[HistoryEdit]
) -> list[AnchoredMessage]:
    """Apply recorded edits to a view, in order. Total: never raises.

    A delete hides its anchors; a replace hides its anchors and stands its
    summary (``summary_anchor``) where the first hidden message was. An
    edit whose anchors the view no longer shows hides what is left of
    them; a replace with nothing left hides nothing and inserts nothing.
    """
    result = list(view)
    for edit in edits:
        wanted = set(edit.anchors)
        if not wanted:
            continue
        first_at = next((i for i, am in enumerate(result) if am.anchor in wanted), None)
        kept = [am for am in result if am.anchor not in wanted]
        if edit.op == "replace" and first_at is not None:
            summary = CompactionSummary(
                role="assistant", parts=[TextPart(text=edit.text or "")]
            )
            kept.insert(first_at, AnchoredMessage(edit.summary_anchor, summary))
        result = kept
    return result


# ---- Rendering -------------------------------------------------------------------


def render_anchors(view: Sequence[AnchoredMessage]) -> list[Message]:
    """The view the model sees: every stored message prefixed with its anchor.

    ``[#<n>] `` (trailing space) goes at the start of the first text part
    of user and assistant messages and on each tool result's output; a
    tool-call-only assistant message gets a leading ``TextPart("[#<n>]")``
    in front of its calls. Current-turn messages (``anchor is None``)
    pass through unchanged. Anchored messages come back as new message
    objects.
    """
    rendered: list[Message] = []
    for am in view:
        message = am.message
        if am.anchor is None:
            rendered.append(message)
            continue
        tag = f"[#{am.anchor}]"
        parts = list(message.parts)
        if message.role == "tool":
            parts = [
                ToolResultPart(
                    id=p.id,
                    output=f"{tag} " + p.output,
                    error=p.error,
                    media=p.media,
                    metadata=p.metadata,
                )
                if isinstance(p, ToolResultPart)
                else p
                for p in parts
            ]
        elif any(isinstance(p, TextPart) for p in parts):
            first = next(i for i, p in enumerate(parts) if isinstance(p, TextPart))
            parts[first] = TextPart(text=f"{tag} " + parts[first].text)
        else:
            parts.insert(0, TextPart(text=tag))
        rendered.append(Message(role=message.role, parts=parts))
    return rendered


def strip_anchor(text: str) -> str:
    """Drop an anchor the model echoed at the very start or end of a text part.

    Only ``^[#<digits>]`` at the start and ``[#<digits>]`` at the end are
    stripped (one of each); an anchor in the middle of a reply, where the
    model is quoting one, is left alone.
    """
    text = _ANCHOR_LEADING.sub("", text, count=1)
    return _ANCHOR_TRAILING.sub("", text, count=1)


# ---- The note's largest messages --------------------------------------------------


def _result_name(view: Sequence[AnchoredMessage], i: int) -> str:
    """The tool name of a tool message's first result: the call's name, walked back from it."""
    results = [p for p in view[i].message.parts if isinstance(p, ToolResultPart)]
    if not results:
        return ""
    for j in range(i - 1, -1, -1):
        for p in view[j].message.parts:
            if isinstance(p, ToolCallPart) and p.id == results[0].id:
                return p.name
    return ""


def largest(view: Sequence[AnchoredMessage], k: int = 10) -> list[tuple[int, int, str]]:
    """The up-to-``k`` largest anchored messages of the view: ``(anchor, estimated_tokens, label)``, largest first.

    Ties keep view order. ``label`` is ``"text"``, ``"call <tool
    name>"``, ``"result <tool name>"`` or ``"summary"``; the current
    turn's messages are in too, since they are anchored. Token estimates
    come from ``count_tokens_char_fallback``, the estimator the hard
    trigger uses.
    """
    entries: list[tuple[int, int, str]] = []
    for i, am in enumerate(view):
        if am.anchor is None:
            continue
        message = am.message
        tokens = count_tokens_char_fallback(messages=[message])
        if isinstance(message, CompactionSummary):
            label = "summary"
        elif message.role == "tool":
            name = _result_name(view, i)
            label = f"result {name}" if name else "result"
        elif any(isinstance(p, ToolCallPart) for p in message.parts) and not any(
            isinstance(p, TextPart) for p in message.parts
        ):
            calls = [p for p in message.parts if isinstance(p, ToolCallPart)]
            label = f"call {calls[0].name}"
        else:
            label = "text"
        entries.append((am.anchor, tokens, label))
    # stable sort on the size alone: ties keep view order (a replace summary
    # holds the largest anchor yet sits where the first hidden message was,
    # so the anchor number does not order a tie)
    entries.sort(key=lambda e: -e[1])
    return entries[:k]


__all__ = [
    "AnchoredMessage",
    "ContextEditError",
    "HistoryEdit",
    "REPLACE_TEXT_MAX",
    "apply_edits",
    "edit_from_dict",
    "edit_to_dict",
    "largest",
    "plan_delete",
    "plan_replace",
    "render_anchors",
    "strip_anchor",
]
