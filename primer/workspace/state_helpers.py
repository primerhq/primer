"""Helpers both StateRepo implementations share: commit trailers, valid ops, message builders and input validators.

The messages must be byte-compatible (``tests/workspace/test_state_repo_conformance.py``). The protocol is in
:mod:`primer.int.state_repo`.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath


TRAILER_WORKSPACE = "X-Primer-Workspace"
TRAILER_SESSION = "X-Primer-Session"
TRAILER_AGENT = "X-Primer-Agent"
TRAILER_OP = "X-Primer-Op"
TRAILER_TOOL = "X-Primer-Tool"
TRAILER_CALL = "X-Primer-Call"


# Allowed values of the ``op`` trailer (canonical type lives in
# ``primer.model.workspace.Op``; this set is the runtime validator).
VALID_OPS: frozenset[str] = frozenset(
    [
        "attach",
        "message",
        "user_instruction",
        "tool_call",
        "tool_result",
        "memory_write",
        "todo_update",
        "status_change",
        "rename",
    ]
)


# Every character the history parsers or the process act on: C0 controls (CR/LF end a line, RS/US separate git records
# and fields, NUL cannot be a git argument), DEL, NEL, U+2028 and U+2029.
_UNSAFE_COMMIT_CHARS = re.compile("[\x00-\x1f\x7f\x85\u2028\u2029]")


def commit_text(value: object) -> str:
    """``value`` safe for a commit message: every control or line-separating character becomes a space.

    Caller text (ids, names, failure codes) must not change the shape of a commit message.
    """
    return _UNSAFE_COMMIT_CHARS.sub(" ", str(value))


def has_unsafe_commit_chars(value: str) -> bool:
    """Whether ``value`` holds a character :func:`commit_text` would replace (the API refuses such a name rather than writing a changed one)."""
    return _UNSAFE_COMMIT_CHARS.search(value) is not None


def trailer_line(key: str, value: object) -> str:
    """``key: value`` as ONE commit line, both through :func:`commit_text`."""
    return f"{commit_text(key)}: {commit_text(value)}"


def build_message(
    *,
    subject: str,
    workspace_id: str,
    session_id: str,
    agent_id: str,
    op: str,
    tool: str | None,
    call_id: str | None,
) -> str:
    """A commit message with trailers, byte-compatible across the two backends."""
    trailers = [
        trailer_line(TRAILER_WORKSPACE, workspace_id),
        trailer_line(TRAILER_SESSION, session_id),
        trailer_line(TRAILER_AGENT, agent_id),
        trailer_line(TRAILER_OP, op),
    ]
    if tool is not None:
        trailers.append(trailer_line(TRAILER_TOOL, tool))
    if call_id is not None:
        trailers.append(trailer_line(TRAILER_CALL, call_id))
    return f"{commit_text(subject)}\n\n" + "\n".join(trailers) + "\n"


def validate_session_id(session_id: str) -> None:
    """Reject session ids that would let writes escape the slot."""
    if not session_id:
        raise ValueError("session_id must be non-empty")
    if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
        raise ValueError(
            f"session_id contains illegal characters: {session_id!r}"
        )
    if "\x00" in session_id:
        raise ValueError("session_id contains a null byte")


_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")


def validate_sha(sha: str) -> str:
    """A git revision must be a hex object name (4 to 64 digits), never an option, ref or expression; returns it."""
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        raise ValueError(f"sha {sha!r} must be 4 to 64 hexadecimal digits")
    return sha


def grep_literal(value: str) -> str:
    """``value`` as a literal inside a ``git log --grep`` basic regular expression (a session id must not act as a pattern)."""
    return re.sub(r"([\\.\[\]*^$])", r"\\\1", value)


def validate_relative_path(rel: str) -> None:
    """Reject paths that would escape the session slot."""
    if not rel:
        raise ValueError("path must be non-empty")
    if rel.startswith("/") or rel.startswith("\\"):
        raise ValueError(f"path must be relative: {rel!r}")
    parts = PurePosixPath(rel).parts
    if any(part == ".." for part in parts):
        raise ValueError(f"path must not contain '..': {rel!r}")
    if "\x00" in rel:
        raise ValueError("path contains a null byte")


__all__ = [
    "TRAILER_WORKSPACE",
    "TRAILER_SESSION",
    "TRAILER_AGENT",
    "TRAILER_OP",
    "TRAILER_TOOL",
    "TRAILER_CALL",
    "VALID_OPS",
    "build_message",
    "commit_text",
    "has_unsafe_commit_chars",
    "trailer_line",
    "validate_session_id",
    "validate_relative_path",
]
