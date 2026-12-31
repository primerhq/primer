"""Post a session's final result to its reply binding.

There is deliberately no start acknowledgement: the first post creates the platform thread, so a thread appears only
for a real gate, ``inform`` or final result.
"""

from __future__ import annotations

import json
import logging

from primer.channel.adapter import PromptEnvelope
from primer.channel.reply_binding import resolve_reply_binding
from primer.common.answer_parts import plain_answer
from primer.model.except_ import NotFoundError
from primer.session.terminals import is_delegated, is_graph_end, is_session_terminal


_log = logging.getLogger(__name__)

# What a channel is told when a turn was stopped by the agent's ``max_tool_turns`` instead of finishing: said as a
# notice, never posted as if it were the answer (the partial text, when there is any, follows it).
TOOL_TURN_CAP_NOTICE = "This run stopped at its tool-turn cap (the agent's max_tool_turns) before it finished."
# The same for a turn whose last reply was left unfinished.
_CUT_NOTICES = {
    "max_tokens": "This run's reply was cut off at the output length limit before it finished.",
    "content_filter": "This run's reply was stopped by the model provider's content filter before it finished.",
}


def stopped_short_message(partial_text: str | None, reason: str | None = None) -> str:
    """The message a turn stopped short posts: the notice, then what the agent had so far when it had something."""
    partial = (partial_text or "").strip()
    notice = _CUT_NOTICES.get(reason or "", TOOL_TURN_CAP_NOTICE)
    return f"{notice}\n\nWhat it had so far:\n\n{partial}" if partial else notice



def _count_reached(results: list) -> int:
    """Count dispatcher results that reached a channel (non-error dicts)."""
    return sum(
        1 for r in results
        if isinstance(r, dict) and "error" not in r
    )


# "Work the binding out": the default for a caller that has not already resolved it. A sentinel, not None, because None
# is a resolved answer ("this session has no binding") a caller may pass in to skip the lookup.
_RESOLVE = object()


async def _post_lifecycle(
    *,
    dispatcher,
    session,
    storage_provider,
    text: str,
    binding=_RESOLVE,
) -> bool:
    """Resolve the binding, honour ``quiet``, post an ``inform``; True when a channel was reached. Never raises."""
    if binding is _RESOLVE:
        binding = await resolve_reply_binding(
            session, storage_provider=storage_provider,
        )
    if binding is None or getattr(binding, "quiet", False):
        return False

    env = PromptEnvelope(
        kind="inform",
        workspace_id=session.workspace_id,
        session_id=session.id,
        tool_call_id="",
        prompt=text,
        response_schema=None,
        choices=None,
        timeout_at_iso=None,
        thread_anchor=getattr(binding, "anchor", None),
    )
    try:
        results = await dispatcher.dispatch_prompt(envelope=env, session=session)
    except Exception as exc:  # never raise into the turn loop
        _log.warning(
            "session relay: dispatch failed for %s: %s", session.id, exc,
        )
        return False
    return _count_reached(results) > 0


async def post_session_final_result(
    *,
    dispatcher,
    session,
    storage_provider,
    text: str,
    binding=_RESOLVE,
) -> bool:
    """Post ``text`` to the session's binding, unless it is empty or the binding is absent or quiet.

    Pass an already resolved ``binding`` to avoid resolving it twice.
    """
    if not text:
        return False
    return await _post_lifecycle(
        dispatcher=dispatcher,
        session=session,
        storage_provider=storage_provider,
        text=text,
        binding=binding,
    )


def derive_session_final_text(records: list[dict]) -> str | None:
    """The text of the LAST completed turn in ``messages.jsonl`` records, or None.

    None when the latest turn did not complete (``cancelled``, ``error``, or a ``done`` with stop_reason ``error``) or has
    no text; ``max_tokens`` counts as completed. A failed turn's partial tokens precede its terminal and must not join the
    next reply.
    """
    # A window ends at the SESSION's own terminal (every model call has one, so only the last round's text is relayed). A
    # subagent's (payload.delegated) would make its last words the result when the parent died after it.
    boundaries = [i for i, r in enumerate(records) if is_session_terminal(r)]
    if not boundaries:
        return None
    # The LATEST turn must have completed, or an earlier answer would be handed over as this run's result.
    last_done = boundaries[-1]
    if records[last_done].get("kind") != "done":
        return None
    # A turn that fails mid-stream can end in ``Done(stop_reason="error")`` with no ``error`` record before it:
    # that ``done`` is a terminal record but the turn did not complete, and its partial text is not a result.
    if (records[last_done].get("payload") or {}).get("stop_reason") == "error":
        return None
    # A graph run's final node-less ``done`` gives the verdict but is not a text boundary, so drop only that one (an
    # earlier run's still separates its text from this one's).
    end_only = False
    end_output_start = last_done + 1
    if is_graph_end(records[last_done]):
        boundaries = boundaries[:-1]
        previous_graph_end = next(
            (i for i in reversed(boundaries) if is_graph_end(records[i])),
            -1,
        )
        end_output_start = previous_graph_end + 1
        last_done = boundaries[-1] if boundaries else -1
        # The new last boundary was not checked above: with ``on_failure: collect`` the worker that finishes last may
        # have FAILED, and its partial text is not the graph's result. Then only an End output (the graph's own result,
        # rendered after the nodes) counts; a pass-through End relays nothing.
        end_only = last_done >= 0 and (records[last_done].get("kind") != "done" or (records[last_done].get("payload") or {}).get("stop_reason") == "error")
    # Text after the last terminal is a turn that never ended (its ``cancelled`` write is best-effort): no result then.
    # A graph End output (``assistant_token`` with ``end_node_id``, written after the last ``done``) IS the result. Only
    # top-level ones count; a ``nested`` subgraph one stands in only when there is none. End outputs before later nodes
    # are collected from the whole invocation.
    for r in records[last_done + 1:]:
        if r.get("kind") != "assistant_token":
            continue
        payload = r.get("payload") or {}
        if not payload.get("end_node_id"):
            return None
    end_outputs: list[str] = []
    nested_outputs: list[str] = []
    for r in records[end_output_start:]:
        if r.get("kind") != "assistant_token":
            continue
        payload = r.get("payload") or {}
        if not payload.get("end_node_id"):
            continue
        text = payload.get("text")
        if isinstance(text, str) and text.strip():
            (nested_outputs if payload.get("nested") else end_outputs).append(text.strip())
    if end_outputs:
        return "\n\n".join(end_outputs)
    if nested_outputs:
        return nested_outputs[-1]
    if end_only:
        return None
    prev_boundary = boundaries[-2] if len(boundaries) > 1 else -1
    chunks: list[str] = []
    for r in records[prev_boundary + 1:max(last_done, 0)]:          # last_done is -1 for a graph whose nodes wrote no done: no node answer to fall back on
        # The subagents' text sits inside the parent's window now that their terminals are not boundaries; it is theirs.
        if r.get("kind") == "assistant_token" and not is_delegated(r):
            text = (r.get("payload") or {}).get("text")
            if isinstance(text, str):
                chunks.append(text)
    out = "".join(chunks).strip()
    return out or None


def _lines_from_the_end(raw: "bytes | str"):
    """The ``\\n``-terminated lines of ``raw``, last first, without splitting it all.

    Split on ``\\n`` only: ``splitlines`` also breaks at U+2028 and friends, which ``model_dump_json`` writes unescaped.
    """
    newline = b"\n" if isinstance(raw, bytes) else "\n"
    end = len(raw)
    while end > 0:
        start = raw.rfind(newline, 0, end) + 1  # 0 when there is no earlier newline
        yield raw[start:end]
        end = start - 1


def _parse_tail(lines_last_first) -> list[dict]:
    """Parse lines, last first, only as far back as the final-text window needs; returned in file order.

    Two terminals are enough, except when the newest is a graph-final End: then back to the previous graph-final,
    ``user_input`` or ``invocation_divider``. Blank and malformed lines are skipped.
    """
    tail: list[dict] = []
    boundaries = 0
    final_is_graph: bool | None = None
    for line in lines_last_first:
        if isinstance(line, bytes):
            line = line.decode("utf-8", "replace")
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(record, dict):
            continue  # a line that is valid JSON but not a record (a stray number or list): skipped like an unparseable one
        tail.append(record)
        if final_is_graph is None:
            if not is_session_terminal(record):
                continue
            final_is_graph = is_graph_end(record)
            if not final_is_graph:
                boundaries = 1
            continue
        if final_is_graph:
            if is_graph_end(record) or record.get("kind") in {"user_input", "invocation_divider"}:
                break
        elif is_session_terminal(record):
            boundaries += 1
            if boundaries == 2:
                break
    tail.reverse()
    return tail


async def _read_final_window(log) -> bytes | None:
    """Read enough of the segmented log to hold the final window, starting at a line boundary."""
    from primer.workspace.tail_read import read_window

    def enough(lines: list[bytes]) -> bool:
        boundaries = 0
        final_is_graph: bool | None = None
        for line in reversed(lines):
            try:
                record = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(record, dict):
                continue
            if final_is_graph is None:
                if not is_session_terminal(record):
                    continue
                final_is_graph = is_graph_end(record)
                if not final_is_graph:
                    boundaries = 1
                continue
            if final_is_graph:
                if is_graph_end(record) or record.get("kind") in {"user_input", "invocation_divider"}:
                    return True
            elif is_session_terminal(record):
                boundaries += 1
                if boundaries == 2:
                    return True
        return False

    return await read_window(log.read_tail, enough)


async def read_session_final_text(workspace_io, session_id: str) -> str | None:
    """The final text from ``messages.jsonl`` with its parts written plain, or None; never raises.

    Reads only the end of the file when the workspace can read a range (:func:`_read_final_window`).
    """
    lines_last_first = None
    read_lines = getattr(workspace_io, "read_lines", None)
    if callable(read_lines):
        try:
            result = read_lines(session_id)
            lines_last_first = reversed(list(result) if result is not None else [])
        except Exception:
            _log.warning("session relay: read_lines failed for %s", session_id, exc_info=True)
            return None
    else:
        read_file = getattr(workspace_io, "read_file", None)
        if not callable(read_file):
            # The relay's silent failure for months: handed a write-only adapter (the pool's ``_WorkspaceIOShim``),
            # there is nothing to read through and the answer is never found. Hand it the workspace.
            _log.warning(
                "session relay: %s has neither read_lines nor read_file; the final text of %s cannot be read",
                type(workspace_io).__name__, session_id,
            )
            return None
        from primer.workspace.segments import session_log_for

        log = session_log_for(workspace_io, session_id)
        can_range = callable(getattr(workspace_io, "read_file_tail", None)) or callable(getattr(workspace_io, "read_file_from", None))
        try:
            raw = (await _read_final_window(log) if can_range else None) or await log.read_all()
        except NotFoundError:
            return None  # no log yet: nothing to relay, and not a fault
        except Exception:
            _log.warning("session relay: reading the log of %s failed", session_id, exc_info=True)
            return None
        lines_last_first = _lines_from_the_end(raw)

    text = derive_session_final_text(_parse_tail(lines_last_first))
    return None if text is None else plain_answer(text)


__all__ = [
    "derive_session_final_text",
    "post_session_final_result",
    "read_session_final_text",
]
