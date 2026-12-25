"""Turn pairing: every user message is closed by exactly one terminal record, and the next turn is found by COUNTING the
pairs, never by a flag (a worker dying mid-turn would strand the session).

A terminal is a DONE / ERROR / CANCELLED that ``terminals.closes_turn`` accepts: not ``done(tool_use)``, not a
subagent's, and a failed turn is one terminal however many error records it wrote. YIELDED is not terminal (a parked
turn is open). A steer arriving while a turn is open becomes a PendingSessionMessage, not a second USER_INPUT, which
keeps the pairing 1:1. The log mixes record lines and plain role/parts Message lines; only record lines carry ``seq``
and ``kind``, so others, and half-written lines, are skipped.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from primer.model.workspace_session import SessionMessageKind
from primer.session.terminals import CLOSES, TurnWindowScanner, payload_of


@dataclass
class TurnCount:
    """Tally of a scan window: the input and terminal TOTALS, the turns still open, and the high-water seq.
    ``open_turns`` is order-aware: each terminal closes one input that came BEFORE it, so a terminal at the front of the
    window closes nothing and cannot cancel out an input that arrived after it.
    """

    open_user_inputs: int
    terminals: int
    max_seen_seq: int
    open_turns: int


def count_turn_state(raw_lines: list[str], *, cursor: int) -> TurnCount:
    """Count non-excluded USER_INPUTs against terminals at seq >= cursor, in the order the log holds them."""
    user_inputs = 0
    terminals = 0
    open_turns = 0
    max_seq = cursor - 1
    scanner = TurnWindowScanner()
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or "kind" not in obj or "seq" not in obj:
            continue  # role/parts Message line, or a foreign record
        seq = obj.get("seq")
        if not isinstance(seq, int) or seq < cursor:
            continue
        max_seq = max(max_seq, seq)
        kind = obj.get("kind")
        verdict = scanner.feed(obj)          # every record, a history-excluded input included: it starts a turn for the failure fold
        if kind == SessionMessageKind.USER_INPUT.value:
            if payload_of(obj).get("_history_excluded"):
                continue
            user_inputs += 1
            open_turns += 1
        elif verdict == CLOSES:
            terminals += 1
            open_turns = max(open_turns - 1, 0)   # a terminal closes an input before it; with none open it closes nothing
    return TurnCount(
        open_user_inputs=user_inputs, terminals=terminals, max_seen_seq=max_seq, open_turns=open_turns,
    )


#: How far below the cursor a record must be before the tail is known to hold every record at or past it. Records are
#: written in seq order except that a record reserved while a turn runs can land in the file before the turn's own later
#: records, which sit inside the turn writer's lease (``persistence._SEQ_LEASE_BLOCK``, 64); twice that is the margin.
_WINDOW_MARGIN = 128


async def window_lines(read_tail, cursor: int) -> list[str] | None:
    """The lines of the log's end that hold every record at ``seq >= cursor``, or ``None`` when the log cannot be read
    by range.

    ``read_tail(max_bytes)`` is the ranged read (``(bytes, is_whole_file)``); the tail is widened until it holds a
    record with ``seq <= cursor - _WINDOW_MARGIN`` or is the whole file. :func:`count_turn_state` ignores records below
    the cursor, so its answer on these lines is its answer on the whole log.
    """
    from primer.workspace.tail_read import read_window

    floor = cursor - _WINDOW_MARGIN

    def enough(lines: list[bytes]) -> bool:
        if floor < 0:
            return False
        for line in reversed(lines):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and "kind" in obj and isinstance(obj.get("seq"), int) and obj["seq"] <= floor:
                return True
        return False

    data = await read_window(read_tail, enough)
    return None if data is None else data.decode("utf-8", "replace").splitlines()


def has_open_turn(raw_lines: list[str], cursor: int) -> bool:
    """True when a user message in the window has no closing terminal after it."""
    return count_turn_state(raw_lines, cursor=cursor).open_turns > 0


__all__ = ["TurnCount", "count_turn_state", "has_open_turn", "window_lines"]
