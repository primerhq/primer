"""The protocol envelope, op enum and error codes: the authoritative definition (the runtime package re-exports it)."""

from __future__ import annotations

import json
from enum import StrEnum
from typing import Any

from pydantic import BaseModel

PROTOCOL_VERSION: str = "1.10"


class OpName(StrEnum):
    HELLO = "hello"
    HEALTH = "health"
    READ_FILE = "read_file"
    WRITE_FILE = "write_file"
    APPEND_LINE = "append_line"
    LIST_DIR = "list_dir"
    STAT = "stat"
    DELETE = "delete"
    ARCHIVE = "archive"
    EXEC = "exec"
    # Cancels the EXEC with ``target_req_id`` (protocol 1.4, sent only to a runtime that reported it).
    EXEC_CANCEL = "exec_cancel"
    # More input for the EXEC with ``target_req_id``, started with ``stdin_open`` (protocol 1.10).
    EXEC_STDIN = "exec_stdin"
    WATCH_START = "watch_start"
    WATCH_CANCEL = "watch_cancel"
    EVENTS_SUBSCRIBE = "events_subscribe"
    STATE_COMMIT = "state_commit"
    STATE_READ = "state_read"
    STATE_HISTORY = "state_history"
    STATE_SHOW_COMMIT = "state_show_commit"
    # PTY_OPEN is a streaming op keyed by req_id; STDIN, RESIZE and CLOSE are single requests with ``target_req_id``.
    PTY_OPEN = "pty_open"
    PTY_STDIN = "pty_stdin"
    PTY_RESIZE = "pty_resize"
    PTY_CLOSE = "pty_close"
    # One recursive walk (1.8): {path, max_entries, timeout_s} -> {entries, truncated}.
    WALK = "walk"
    # One recursive regex search (1.8): {path, pattern, glob, output_mode, context, multiline, case_insensitive, skip,
    # max_files, max_file_bytes, max_matches, head_limit, max_output_bytes, timeout_s} -> {lines, match_count,
    # file_count, truncated, stop_reason, stop_reasons, skipped_large}. ``regex`` under a per-match timeout (GIL
    # released); paths are workspace-relative and lines are bounded before sending.
    SEARCH = "search"
    # Compare-and-swap write (1.8): {path, expected_sha256, content_b64, mode} -> {applied}, under the Tier-A lock of
    # write_file; a mismatch is applied=false, not an error.
    WRITE_FILE_CAS = "write_file_cas"
    # A session's browser (1.9): OPEN streams it (browser_open / message / closed) and answers ENOENT where none is;
    # SEND, COMMAND and CLOSE name that stream in target_req_id; ANSWERS {session} -> {running}. EXEC takes
    # browser_session and browser_state. An older runtime answers the five EUNSUPPORTED.
    BROWSER_ANSWERS = "browser_answers"
    BROWSER_OPEN = "browser_open"
    BROWSER_SEND = "browser_send"
    BROWSER_COMMAND = "browser_command"
    BROWSER_CLOSE = "browser_close"


class ErrorCode(StrEnum):
    ENOENT = "ENOENT"
    EACCES = "EACCES"
    EISDIR = "EISDIR"
    ENOTDIR = "ENOTDIR"
    EEXIST = "EEXIST"
    EBUSY = "EBUSY"
    ETIMEDOUT = "ETIMEDOUT"
    EUNSUPPORTED = "EUNSUPPORTED"
    EPROTOCOL = "EPROTOCOL"
    EINTERNAL = "EINTERNAL"


class Request(BaseModel):
    """Worker → Runtime: single-shot or streaming-op request."""

    req_id: int
    op: OpName
    args: dict[str, Any] | None = None

    model_config = {"frozen": True}


class Response(BaseModel):
    """Runtime → Worker: single-shot response (success or error)."""

    req_id: int
    ok: bool
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

    model_config = {"frozen": True}


class Event(BaseModel):
    """Runtime → Worker: streaming event (exec stdout, watch change, etc.)."""

    req_id: int
    event: str
    data: dict[str, Any] | None = None

    model_config = {"frozen": True}


# Discriminator key written into every serialised envelope so deserialize()
# can reconstruct the correct type without ambiguity.
_TYPE_KEY = "__type__"
_TYPE_REQUEST = "req"
_TYPE_RESPONSE = "resp"
_TYPE_EVENT = "evt"


def serialize(msg: Request | Response | Event) -> str:
    """Serialise a message to a JSON text frame."""
    if isinstance(msg, Request):
        d = msg.model_dump()
        d[_TYPE_KEY] = _TYPE_REQUEST
    elif isinstance(msg, Response):
        d = msg.model_dump()
        d[_TYPE_KEY] = _TYPE_RESPONSE
    elif isinstance(msg, Event):
        d = msg.model_dump()
        d[_TYPE_KEY] = _TYPE_EVENT
    else:
        raise TypeError(f"Unknown message type: {type(msg)}")
    return json.dumps(d)


def deserialize(blob: str) -> Request | Response | Event:
    """The message in a JSON text frame; ``ValueError`` without a known ``__type__``."""
    d = json.loads(blob)
    msg_type = d.pop(_TYPE_KEY)
    if msg_type == _TYPE_REQUEST:
        return Request.model_validate(d)
    if msg_type == _TYPE_RESPONSE:
        return Response.model_validate(d)
    if msg_type == _TYPE_EVENT:
        return Event.model_validate(d)
    raise ValueError(f"Unknown envelope type: {msg_type!r}")
