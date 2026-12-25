"""Reserve a session log's next seq before writing a record at it: appending at the read ``last_seq`` and writing the
row back whole repeats a seq a steer just took.

1. RESERVE: a guarded ``patch_if`` whose ``where`` carries the caller's guard and ``last_seq == old``; a rejection means
   the row changed and NOTHING is written.
2. Append the record with the reserved seq and flush.
3. One more guarded ``patch_if`` of the fields the record needs; no later whole-row write.

Callers hold ``session_lifecycle_lock``, which is not reentrant, so this module never takes it. A timeout after step 1
leaves a seq gap, which readers tolerate.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from primer.model.except_ import NotFoundError

logger = logging.getLogger(__name__)

__all__ = ["advance_last_seq", "reserve_next_seq", "reserve_seq"]


async def reserve_seq(
    sessions: Any, session_id: str, *, last_seq: int, where: Mapping[str, Sequence[Any]], conn: Any | None = None,
) -> int | None:
    """Reserve seq ``last_seq + 1`` of ``session_id``'s log, or return ``None`` when the guard rejects. ``last_seq`` is
    the value the caller READ; the reservation lands only if the row still holds it. ``where`` is the caller's own
    guard, and must not name ``last_seq``. ``conn`` is the transaction the caller is inside, if any (the claim adapter's
    release), so the patch is part of it and does not wait on a row lock that transaction holds. Raises
    ``NotFoundError`` for a row that is gone.
    """
    if "last_seq" in where:
        raise ValueError("reserve_seq adds its own last_seq term; the caller's guard must not name it")
    extra = {} if conn is None else {"conn": conn}
    written = await sessions.patch_if(
        session_id, {"last_seq": last_seq + 1}, where={**where, "last_seq": [last_seq]}, **extra,
    )
    return None if written is None else written.last_seq


async def advance_last_seq(sessions: Any, session_id: str, seq: int, *, attempts: int = 5) -> bool:
    """Raise ``last_seq`` of ``session_id`` to ``seq``; never lower it. True when this call wrote it. ONE field-scoped
    ``patch_if`` of ``last_seq`` alone, fenced on the value just read: a writer that moved the row since (a steer took a
    higher seq, a park wrote its columns) is never written over. A rejected fence means the row changed under us, so it
    is read again and decided again (a row that is now at or past ``seq`` is left alone); after ``attempts`` rejections
    the call gives up and logs. A row that is gone, or already at or past ``seq``, is not an error.
    """
    for _ in range(attempts):
        fresh = await sessions.get(session_id)
        if fresh is None or fresh.last_seq >= seq:
            return False
        try:
            written = await sessions.patch_if(session_id, {"last_seq": seq}, where={"last_seq": [fresh.last_seq]})
        except NotFoundError:
            return False                                 # deleted between the read and the patch: nothing left to advance
        if written is not None:
            return True
    logger.warning(
        "session %s: last_seq stayed behind %d after %d rejected fences (another writer kept moving the row)", session_id, seq, attempts,
    )
    return False


async def reserve_next_seq(sessions: Any, session_id: str, *, conn: Any | None = None, attempts: int = 5) -> int | None:
    """Reserve the next seq of ``session_id``'s log for an ADVISORY record that has no guard of its own, or ``None``.
    For a writer that only announces something (the release's terminal marker, a PAUSE_SUPERSEDED record): the record is
    then appended with ``start_seq = reserved - 1``. ``None`` when the row is gone or ``attempts`` reservations were
    each overtaken; the caller skips its record and nothing was written. A reservation whose record is never appended
    leaves a gap in the seqs, which readers already tolerate.
    """
    extra = {} if conn is None else {"conn": conn}
    for _ in range(attempts):
        fresh = await sessions.get(session_id, **extra)
        if fresh is None:
            return None
        try:
            reserved = await reserve_seq(sessions, session_id, last_seq=fresh.last_seq, where={}, conn=conn)
        except NotFoundError:
            return None
        if reserved is not None:
            return reserved
    logger.warning("session %s: no seq could be reserved for an advisory record after %d attempts", session_id, attempts)
    return None
