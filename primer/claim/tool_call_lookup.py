"""Read a ToolCallTask's durable TOOL_CALL record, by ``record_seq``, and the TOOL_RESULT written for it.

``ToolCallTask`` is ref-only: it never carries the call's name or arguments, only ``record_seq``, a pointer into the
session's ``messages.jsonl``. A task cannot be built with a real ``record_seq`` before that record is durable, so a
claiming worker must never see a task whose record does not exist.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from primer.model.workspace_session import SessionMessageKind, SessionMessageRecord
from primer.tap.reader import read_record_by_seq, read_records_from

if TYPE_CHECKING:
    from primer.model.tool_call_task import ToolCallTask
    from primer.tap.reader import _WorkspaceReadIO


class ToolCallRecordMismatch(RuntimeError):
    """Raised when a task's ``record_seq`` does not resolve: no log, no record there, not a ``TOOL_CALL``, or its
    ``payload['id']`` is not the task's scoped call id. Each means "record durable before task claimable" broke
    upstream: surface it loudly, never scan for a substitute.
    """


async def read_tool_call_record(
    workspace_io: "_WorkspaceReadIO", task: "ToolCallTask",
) -> SessionMessageRecord:
    """Read and verify the TOOL_CALL record ``task.record_seq`` points at.

    Raises :class:`ToolCallRecordMismatch` (never ``None``, never a scan for a substitute) if it is missing, not a
    TOOL_CALL, or its id is not ``task.scoped_call_id`` (the transcript's id, the task id without its session
    qualification).
    """
    record = await read_record_by_seq(
        workspace_io, session_id=task.session_id, seq=task.record_seq,
    )
    if record is None:
        raise ToolCallRecordMismatch(
            f"no record at seq={task.record_seq} for task {task.id!r} "
            f"(session {task.session_id!r}) - a claimable task's own "
            "TOOL_CALL record must already be durable"
        )
    if record.kind != SessionMessageKind.TOOL_CALL:
        raise ToolCallRecordMismatch(
            f"record at seq={task.record_seq} for task {task.id!r} is "
            f"kind={record.kind!r}, expected TOOL_CALL"
        )
    if record.payload.get("id") != task.scoped_call_id:
        raise ToolCallRecordMismatch(
            f"record at seq={task.record_seq} has payload id="
            f"{record.payload.get('id')!r}, expected {task.scoped_call_id!r}"
        )
    return record


async def read_tool_result_records(
    workspace_io: "_WorkspaceReadIO", tasks: "Sequence[ToolCallTask]",
) -> dict[str, SessionMessageRecord]:
    """The TOOL_RESULT record of each of ``tasks`` (one session's) that already has one, by task id.

    A job writes its result when its call ends, so a record here means the call finished. The log is read from the oldest
    of the calls' ``record_seq`` on, once. A record a subagent wrote inside a call (``delegated``) is not the call's result,
    even under the same call id. An unreadable log has no records.
    """
    if not tasks:
        return {}
    by_call = {task.scoped_call_id: task.id for task in tasks}
    records = await read_records_from(
        workspace_io, session_id=tasks[0].session_id, seq=min(task.record_seq for task in tasks),
    )
    return {
        by_call[record.payload.get("call_id")]: record
        for record in records
        if record.kind == SessionMessageKind.TOOL_RESULT
        and not record.payload.get("delegated")
        and record.payload.get("call_id") in by_call
    }


__all__ = ["ToolCallRecordMismatch", "read_tool_call_record", "read_tool_result_records"]
