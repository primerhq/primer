"""Shared protocol envelope, op enum, and error codes.

This file is the runtime-side authoritative copy.
Keep in sync with ``primer/workspace/runtime/protocol.py`` on the worker side
— the two files should have identical definitions.  Changes to ops or error
codes must be mirrored in both files manually.

The runtime container does NOT depend on the ``primer`` package; having
independent copies avoids that import dependency entirely.
"""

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
    # Single-shot control request (protocol 1.4) carrying ``target_req_id``, as WATCH_CANCEL and PTY_CLOSE do: cancels the
    # in-flight EXEC with that req_id (an exec still queued on the workspace write lock never starts). A client sends it
    # only to a runtime whose hello reported protocol >= 1.4; an older runtime answers it EUNSUPPORTED.
    EXEC_CANCEL = "exec_cancel"
    # More input (``data_b64``) for the EXEC with ``target_req_id``, started with ``stdin_open`` (protocol 1.10). ENOENT when
    # that command has ended.
    EXEC_STDIN = "exec_stdin"
    WATCH_START = "watch_start"
    WATCH_CANCEL = "watch_cancel"
    EVENTS_SUBSCRIBE = "events_subscribe"
    STATE_COMMIT = "state_commit"
    STATE_READ = "state_read"
    STATE_HISTORY = "state_history"
    STATE_SHOW_COMMIT = "state_show_commit"
    # Interactive PTY ops (Studio integrated terminal). PTY_OPEN is a
    # long-lived streaming op (emits pty_open / data / exit events) keyed by
    # its req_id; PTY_STDIN / PTY_RESIZE / PTY_CLOSE are single-shot control
    # requests carrying target_req_id (mirrors WATCH_START / WATCH_CANCEL).
    PTY_OPEN = "pty_open"
    PTY_STDIN = "pty_stdin"
    PTY_RESIZE = "pty_resize"
    PTY_CLOSE = "pty_close"
    # One recursive walk in the runtime (protocol 1.8): {path, max_entries,
    # timeout_s} -> {entries: [{path, is_dir, size, mtime}], truncated}.
    # Replaces the one-list_dir-round-trip-per-directory sandbox glob walk.
    WALK = "walk"
    # One recursive regex search in the runtime (protocol 1.8). The pattern is
    # compiled and matched with the ``regex`` library under a per-match timeout
    # with the GIL released; a timeout stops the search with stop_reason
    # regex_timeout. Output paths are relative to the workspace root.
    # ``stop_reasons`` lists every cap that fired and skipped_large counts files
    # over max_file_bytes.
    SEARCH = "search"
    # Compare-and-swap write (protocol 1.8): {path, expected_sha256,
    # content_b64, mode} -> {applied}. Under the same Tier-A write lock as
    # write_file, the current bytes are hashed and content_b64 written only
    # if the SHA-256 hex digest equals expected_sha256 (a digest, not the old
    # bytes, goes on the wire); a mismatch is applied=false, not an error.
    # Makes the sandbox ``edit`` tool's read-modify-write atomic.
    WRITE_FILE_CAS = "write_file_cas"
    # A session's browser (protocol 1.9). BROWSER_OPEN streams it (browser_open / message / closed) and answers ENOENT
    # where none is. BROWSER_SEND, BROWSER_COMMAND and BROWSER_CLOSE name that stream in target_req_id.
    # BROWSER_ANSWERS {session} -> {running}. EXEC takes browser_session and browser_state: the command's browser is
    # then that session's.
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
    """Deserialise a JSON text frame to the appropriate message type.

    Raises ``ValueError`` if the envelope has no recognisable ``__type__``
    discriminator.
    """
    d = json.loads(blob)
    msg_type = d.pop(_TYPE_KEY)
    if msg_type == _TYPE_REQUEST:
        return Request.model_validate(d)
    if msg_type == _TYPE_RESPONSE:
        return Response.model_validate(d)
    if msg_type == _TYPE_EVENT:
        return Event.model_validate(d)
    raise ValueError(f"Unknown envelope type: {msg_type!r}")
