"""What ends a SESSION turn: one predicate for every reader of ``messages.jsonl``, shared with the console's mirror
(ui/foundation/shell-turns.js).

A subagent's records are written inline into the parent session's log and carry ``payload.delegated``; each delegated
run ends with its own terminal record, which is the end of the SUBAGENT'S turn, never of the session's. A NON-fatal
``error`` (an explicit ``payload.fatal`` of ``false``) is neither a terminal nor a turn end: it is a recoverable error
the stream went on from. Only an explicit false counts; no flag, ``true`` and ``null`` are terminals. A failed model
call writes the stream's own terminal, then dispatch's failure-exit ERROR with the same words, then the claim adapter's
release marker: ``TurnWindowScanner`` files them as one failed turn, one window, and the per-record predicates still
read a copy at the END of the log as a terminal.

A graph run is one window too: every node's record carries a ``node_id`` and ends nothing; the graph's own END is the
node-less ``done`` (``payload.graph_end``) the writers append when the run ends. NOT EVERY PATH THAT ENDS A GRAPH
SESSION WRITES IT: a cancelled parked graph (``cancel_session``, the pool's resume branch and the preempt-cancel
convergence), several resume early exits, and logs written before the end was a record have none; an
``invocation_divider``, written ONLY to an ENDED session, closes a graph run still open. The residual: the last
invocation of a session that ended with no end record stays one open window until a reopen (``usage.turns`` one short,
``terminal_seq`` None; its status comes from ``turns.jsonl``).

All folding is computed on read, so old logs renumber the same way.
"""

from __future__ import annotations

from typing import Any

from primer.model.workspace_session import SessionMessageKind

_DONE = SessionMessageKind.DONE.value
_ERROR = SessionMessageKind.ERROR.value
_CANCELLED = SessionMessageKind.CANCELLED.value
_USER_INPUT = SessionMessageKind.USER_INPUT.value
_INVOCATION_DIVIDER = SessionMessageKind.INVOCATION_DIVIDER.value

TERMINAL_KINDS = frozenset({_DONE, _ERROR, _CANCELLED})


def payload_of(rec: dict[str, Any]) -> dict[str, Any]:
    """``rec``'s payload as a dict: a payload that is not an object (a string, a list, a number, ``null``) reads as an
    empty one, here and in the console's mirror, instead of crashing the reader.
    """
    payload = rec.get("payload")
    return payload if isinstance(payload, dict) else {}


def is_delegated(rec: dict[str, Any]) -> bool:
    """True when ``rec`` was written by a delegated (subagent) run rather than by the session's own turn."""
    return bool(payload_of(rec).get("delegated"))


def is_non_fatal_error(rec: dict[str, Any]) -> bool:
    """True for an ``error`` record that says, with an explicit ``payload.fatal`` of ``false``, that the stream went on from it."""
    return rec.get("kind") == _ERROR and payload_of(rec).get("fatal") is False


def is_session_terminal(rec: dict[str, Any]) -> bool:
    """True when ``rec`` is a ``done`` / ``error`` / ``cancelled`` of the session's OWN run.

    A delegated run's terminal is the subagent's turn end, never the session's, so it is not one; neither is a non-fatal
    ``error`` (a recoverable stream error is a notice inside the turn).
    """
    return rec.get("kind") in TERMINAL_KINDS and not is_delegated(rec) and not is_non_fatal_error(rec)


def closes_turn(rec: dict[str, Any]) -> bool:
    """True when ``rec`` ends the session's turn rather than a tool round or a subagent's run.

    Every tool round's ``llm.stream`` ends with its own ``Done`` carrying ``stop_reason="tool_use"``; counting those
    would split one turn into several windows. A delegated run's terminal is not the session's (see
    :func:`is_session_terminal`).
    """
    if not is_session_terminal(rec):
        return False
    if rec.get("kind") == _DONE:
        return payload_of(rec).get("stop_reason") != "tool_use"
    return True


def is_bare_marker(rec: dict[str, Any]) -> bool:
    """True for the claim adapter's release marker: an ``error`` that is ``terminal`` and says nothing (no message, code or title)."""
    payload = payload_of(rec)
    return rec.get("kind") == _ERROR and payload.get("terminal") is True and not payload.get("message") and not payload.get("code") and not payload.get("title")


def is_dispatch_failure_record(rec: dict[str, Any]) -> bool:
    """True for the ERROR record ``dispatch._end_turn_failed`` writes: built from the problem details, so it has a
    ``title`` and an integer ``status`` and no ``fatal`` flag.

    It is written exactly once, by the failure exit, AFTER the failure it describes, so it is a copy of the open turn's
    failure whatever its words are: old logs stored the stream's message raw (not migrated), so comparing the words
    would take a copy for a new failure.
    """
    payload = payload_of(rec)
    status = payload.get("status")
    return rec.get("kind") == _ERROR and isinstance(payload.get("title"), str) and isinstance(status, int) and not isinstance(status, bool) and "fatal" not in payload


def is_graph_end(rec: dict[str, Any]) -> bool:
    """True for the record that ends a graph RUN: the node-less ``done`` the writers append after the last node
    (``payload.graph_end``). ``stop_reason`` is ``stop`` when the graph ended ``completed`` and ``error`` when it did
    not; it carries no usage and is not a model call.
    """
    return rec.get("kind") == _DONE and payload_of(rec).get("graph_end") is True and not rec.get("node_id") and not is_delegated(rec)


# What :meth:`TurnWindowScanner.feed` says about a record.
CLOSES = "closes"        # the record ends a window
COPY = "copy"            # a copy of a failure that already ended one: ends nothing, and belongs to the window it copies
INSIDE = "inside"        # an ordinary record of the open window


class TurnWindowScanner:
    """Feed the records of a log in order; it says which ones end a window, which are copies of a failure that did, and
    which are neither. A delegated record and a graph NODE's record (carries ``node_id``) are always INSIDE;
    ``user_input`` / ``yielded`` end nothing; ``invocation_divider`` ends a window only in the case below.

    * ``user_input`` starts a new turn: nothing before it can be copied from.
    * ``done`` / ``cancelled`` (a ``done`` that is not a tool round's) ends a window; one with ``stop_reason: "error"``
      (OpenResponses ``response.failed``) is a FAILURE end and what follows can copy it.
    * an ``error`` saying ``fatal: false`` is a notice: ends nothing, its words remembered, because for OpenResponses
      the cause arrives AFTER the ``done(error)`` it belongs to.
    * a bare release marker and dispatch's own failure ERROR are ``COPY`` once the turn has failed; the marker is the
      only evidence, and ends the window, when nothing has.
    * a graph's own end is a ``COPY`` once the turn has failed (a graph-level error names no node, so it already ended
      the window), and an ordinary terminal otherwise.
    * an ``invocation_divider`` is written only to an ENDED session: it CLOSES a graph run still open (a node's record
      since the last close or copy ended without its end record), else it is the first record of the next window. Either
      way it starts a new turn: nothing before a reopen is a copy of anything after it.
    * any other ``error`` ends a window, unless the turn has already failed and an earlier error has the same non-empty
      message.

    A notice alone does not make a turn failed: with no ``response.failed`` the dispatch error that follows it (same
    words) is the only end the turn has, so it ends the window instead of being filed as a copy of a notice.
    """

    def __init__(self) -> None:
        self._failed = False
        self._words: list[str] = []
        self._graph_open = False          # a graph node's record since the last close or copy: a graph run no terminal has ended yet

    def _new_turn(self) -> None:
        self._failed = False
        self._words = []

    def _remember(self, message: str | None) -> None:
        if message:
            self._words.append(message)

    def _copies_an_earlier_error(self, message: str | None) -> bool:
        return bool(message) and message in self._words

    def feed(self, rec: dict[str, Any]) -> str:
        verdict = self._feed(rec)
        # A close ends the graph run, and so does a COPY: the graph's end after a failure that already ended the window
        # follows a run a late node record opened again, so a divider after it must not read the run as open.
        if verdict in (CLOSES, COPY):
            self._graph_open = False
        return verdict

    def _feed(self, rec: dict[str, Any]) -> str:
        if rec.get("node_id"):
            self._graph_open = True
        if is_delegated(rec) or rec.get("node_id"):          # a subagent's record, or a graph node's: the turn is the session's / the graph's, and it is not over
            return INSIDE
        kind = rec.get("kind")
        if kind == _INVOCATION_DIVIDER:
            # Written only to an ENDED session, so the invocation before it is over. A graph run it finds open ended
            # WITHOUT its end record, so the divider closes it; nothing written before a divider is a copy of anything
            # after it (the failure fold restarts here). After a closed turn it stays inside, the first record of the
            # next window.
            closes = self._graph_open
            self._new_turn()
            return CLOSES if closes else INSIDE
        if kind == _USER_INPUT:
            self._new_turn()
            return INSIDE
        if kind == _ERROR:
            payload = payload_of(rec)
            message = payload.get("message") if isinstance(payload.get("message"), str) else None
            if is_bare_marker(rec):
                if self._failed:
                    return COPY
                self._failed = True
                return CLOSES
            if is_non_fatal_error(rec):
                self._remember(message)
                return INSIDE
            if self._failed and (is_dispatch_failure_record(rec) or self._copies_an_earlier_error(message)):
                return COPY
            self._remember(message)
            self._failed = True
            return CLOSES
        if self._failed and is_graph_end(rec):
            return COPY          # the graph's end after a failure that already ended the window (a graph-level error, which names no node): a copy of it
        if not closes_turn(rec):
            return INSIDE
        if kind == _DONE and payload_of(rec).get("stop_reason") == "error":
            self._failed = True
        else:
            self._new_turn()
        return CLOSES


__all__ = [
    "CLOSES", "COPY", "INSIDE", "TERMINAL_KINDS", "TurnWindowScanner", "closes_turn", "payload_of", "is_bare_marker", "is_delegated", "is_dispatch_failure_record",
    "is_graph_end", "is_non_fatal_error", "is_session_terminal",
]
