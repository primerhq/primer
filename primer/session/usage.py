"""Per-session token accounting, folded from the record ledger. A DONE record carries its call's usage (an ``llm_call``
marked ``no_done`` does for a call with none), so the records are the ledger. A counter column on the row would be a
second source of truth to reconcile on every rewind and compaction; folding the VISIBLE set gets both right: rewound
turns stop counting, and a compaction folds the usage of the turns it replaced along with their text.
"""

from __future__ import annotations

from dataclasses import dataclass

from primer.model.workspace_session import SessionMessageKind
from primer.session.replay import _COMPACTION, _REWIND, visible_records
from primer.session.terminals import CLOSES, TurnWindowScanner, is_delegated, is_graph_end, payload_of

_DONE = SessionMessageKind.DONE.value
_LLM_CALL = SessionMessageKind.LLM_CALL.value


@dataclass(frozen=True)
class SessionUsage:
    """Token totals, and the turn and model-call counts, for what is currently visible in a session. ``turns`` is the
    number of turns IN VIEW, ended by the shared rule (:class:`primer.session.terminals.TurnWindowScanner`: a failed
    turn is one, however many error records it wrote); it is NOT the session's lifetime count (that is the row's
    ``turn_no``), because a compaction folds the turns it replaced away and a rewind drops the rewound ones.
    ``model_calls`` counts the visible ``done`` records (delegated runs' and graph nodes' too, not the graph's own end,
    which calls no model) and the ``llm_call`` records marked ``no_done``. ``total_*`` are summed over those calls;
    ``last_*`` come from the session's own ``done`` records: a subagent's small prompt does not stand for the
    session's. ``compacted_to_tokens`` is the newest summary's ``tokens_after``, 0 without one.
    """

    turns: int = 0
    model_calls: int = 0
    last_input_tokens: int = 0
    last_output_tokens: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cached_input_tokens: int = 0
    total_reasoning_tokens: int = 0
    compacted_to_tokens: int = 0


def session_usage(raw_lines: list[str]) -> SessionUsage:
    """Fold the visible records into a usage summary: tokens over the model calls, turns over the turn ends."""
    fold = UsageFold()
    for rec in visible_records(raw_lines):
        fold._add(rec)
    return fold.usage()


class UsageFold:
    """:func:`session_usage` as state that goes on from where it stopped: feed it the lines appended since, in file
    order. A compaction marker replaces everything before it (the fold starts over at the marker), and a rewind marker
    cannot be undone from totals: :meth:`feed` then returns False and the caller folds the whole log with
    :func:`session_usage`. ``consumed`` and ``guard`` are the reader's bookkeeping (bytes of the log folded so far and
    the last bytes of them).
    """

    def __init__(self) -> None:
        self.consumed = 0
        self.guard = b""
        self._reset()

    def _reset(self) -> None:
        self.turns = self.model_calls = self.last_in = self.last_out = 0
        self.tot_in = self.tot_out = self.tot_cached = self.tot_reasoning = self.compacted_to = 0
        self.scanner = TurnWindowScanner()

    def feed(self, raw_lines: list[str]) -> bool:
        """Fold the lines; False when one of them is a rewind marker (the fold is then unusable)."""
        from primer.session.replay import _parse

        for rec in _parse(raw_lines):
            kind = rec.get("kind")
            if kind == _REWIND:
                return False
            if kind == _COMPACTION:
                self._reset()
            self._add(rec)
        return True

    def _add(self, rec: dict) -> None:
        """Count one visible record."""
        if self.scanner.feed(rec) == CLOSES:
            self.turns += 1
        kind, payload = rec.get("kind"), payload_of(rec)
        if kind == _COMPACTION:
            self.compacted_to = payload.get("tokens_after") or 0
        if kind == _DONE and not is_graph_end(rec):          # the graph's own end is a done, but not a model call
            usage = payload.get("usage")
        elif kind == _LLM_CALL and payload.get("no_done"):
            usage = payload
        else:
            return
        self.model_calls += 1
        if not isinstance(usage, dict):
            return  # a turn can terminate without a usage envelope
        tokens_in, tokens_out = usage.get("input_tokens") or 0, usage.get("output_tokens") or 0
        if kind == _DONE and not is_delegated(rec):
            self.last_in, self.last_out = tokens_in, tokens_out
        self.tot_in += tokens_in
        self.tot_out += tokens_out
        self.tot_cached += usage.get("cached_input_tokens") or 0
        self.tot_reasoning += usage.get("reasoning_tokens") or 0

    def usage(self) -> SessionUsage:
        return SessionUsage(
            turns=self.turns, model_calls=self.model_calls, last_input_tokens=self.last_in, last_output_tokens=self.last_out,
            total_input_tokens=self.tot_in, total_output_tokens=self.tot_out, total_cached_input_tokens=self.tot_cached,
            total_reasoning_tokens=self.tot_reasoning, compacted_to_tokens=self.compacted_to,
        )


__all__ = ["SessionUsage", "UsageFold", "session_usage"]
