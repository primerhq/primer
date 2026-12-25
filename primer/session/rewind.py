"""Rewind as an append-only marker, plus its guards: no line is deleted, the marker names the seq to keep and the replay
walk drops the rows past it (auditable, not undoable in v1).

A rewind into a compacted span is rejected before anything is appended: the next turn would rebuild from an EMPTY prompt
(the folded rows are gone from view and the summary past the target drops too). The marker's seq is RESERVED, not seeded
from a read, as a steer can land, run a turn and park in between: the caller re-reads the row under the session's
lifecycle lock and reserves with a guarded ``patch_if`` (idle, unparked, ``last_seq`` as just read). A rejection writes
NOTHING and the caller answers 409. The reservation is the ``last_seq`` write, so no later whole-row write.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from primer.model.except_ import ConflictError, ValidationError
from primer.model.workspace_session import (
    SessionMessageKind,
    SessionMessageRecord,
    WorkspaceSession,
)
from primer.session.persistence import WorkspaceMessageWriter
from primer.session.replay import visible_records
from primer.session.seq_reservation import reserve_seq

_USER_INPUT = SessionMessageKind.USER_INPUT.value
_COMPACTION = SessionMessageKind.COMPACTION_MARKER.value


def check_rewind_target(raw_lines: list[str], *, to_seq: int) -> None:
    """Raise unless ``to_seq`` is a legal rewind target. Legal means a user_input record that is currently visible,
    strictly after the newest visible compaction marker, and not already the newest visible record. ConflictError is
    reserved for the compaction case: that is a state conflict the operator resolves by choosing a later target. Every
    other rejection is a malformed target.
    """
    visible = visible_records(raw_lines)
    if not visible:
        raise ValidationError("session has no visible history to rewind")

    marker_seqs = [r["seq"] for r in visible if r.get("kind") == _COMPACTION]
    newest_marker = max(marker_seqs) if marker_seqs else None
    if newest_marker is not None and to_seq <= newest_marker:
        raise ConflictError(
            f"seq {to_seq} is at or behind the latest visible "
            f"compaction_marker (seq={newest_marker}); rewind targets "
            "must lie in post-compaction visibility"
        )

    by_seq = {r.get("seq"): r for r in visible}
    target = by_seq.get(to_seq)
    if target is None:
        raise ValidationError(
            f"seq {to_seq} is not a visible record in this session"
        )
    if target.get("kind") != _USER_INPUT:
        raise ValidationError(
            f"seq {to_seq} is a {target.get('kind')!r} record; rewind "
            "targets must be a user_input"
        )
    newest = max(r["seq"] for r in visible)
    if to_seq >= newest:
        raise ValidationError(
            f"seq {to_seq} is the newest visible record; nothing to discard"
        )


#: The fence of the marker's seq reservation: the route's own up-front guard (an idle, unparked
#: session), checked atomically with ``last_seq == the row the caller read`` by ``reserve_seq``.
_IDLE_UNPARKED: Mapping[str, Sequence[Any]] = {"turn_status": ["idle"], "parked_status": [None]}


async def append_rewind_marker(
    *,
    sessions: Any,
    row: WorkspaceSession,
    workspace_io: Any,
    to_seq: int,
    actor: str,
) -> int:
    """Append the marker AT the reserved seq and return it, the CALLER holding the session's lifecycle lock. ``row`` is
    the row the caller re-read under the lock; the marker's seq is reserved with a guarded ``patch_if`` fenced on the
    route's own up-front guard (an idle, unparked session) plus ``last_seq == row.last_seq``, so a steer that ran a turn
    and parked while the log was being read is rejected and NOTHING is written, and the caller answers 409, instead of
    the marker reusing the steer's seq.
    """
    seq = await reserve_seq(sessions, row.id, last_seq=row.last_seq, where=_IDLE_UNPARKED)
    if seq is None:
        raise ConflictError(
            f"session {row.id!r} is no longer idle: it moved while the log was being read; the marker "
            "was not written, retry the rewind"
        )
    writer = WorkspaceMessageWriter(
        workspace_io=workspace_io,
        session_id=row.id,
        start_seq=seq - 1,
    )
    appended = await writer.append(SessionMessageRecord(
        seq=1,  # overwritten by the writer's monotonic counter
        kind=SessionMessageKind.REWIND_MARKER,
        payload={"to_seq": to_seq, "actor": actor},
        created_at=datetime.now(UTC),
    ))
    if appended != seq:  # pragma: no cover - the writer was seeded from the reservation
        raise RuntimeError(f"rewind marker of session {row.id}: took seq {appended}, reserved {seq}")
    await writer.flush()
    return seq


__all__ = ["append_rewind_marker", "check_rewind_target"]
