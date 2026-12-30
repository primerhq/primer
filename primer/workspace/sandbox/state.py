"""State repo kept inside a sandbox: every state operation goes to the workspace runtime over :class:`WSSandbox`.

It needs runtime protocol 1.1 or later (older: the mutating methods raise ``ValidationError``, a 422). File layout and
commit messages are byte-compatible with :class:`primer.workspace.local.state.LocalStateRepo`.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from pydantic import TypeAdapter

from primer.coordinator.outage import until_reachable
from primer.int.state_repo import LogRewrite
from primer.model.except_ import ConflictError, ValidationError
from primer.model.workspace import CommitInfo, Op
from primer.model.workspace_session import (
    AgentBinding,
    SessionInfo,
    WaitingState,
)
from primer.session.mutation_lock import KeyedLock
from primer.workspace.segments import LOG_NAME, ordered, segment_bytes_default, segment_name
from primer.workspace.state_helpers import (
    TRAILER_AGENT as _TRAILER_AGENT,
    TRAILER_CALL as _TRAILER_CALL,
    TRAILER_OP as _TRAILER_OP,
    TRAILER_SESSION as _TRAILER_SESSION,
    TRAILER_TOOL as _TRAILER_TOOL,
    TRAILER_WORKSPACE as _TRAILER_WORKSPACE,
    VALID_OPS as _VALID_OPS,
    build_message as _build_message,
    commit_text,
    trailer_line,
    validate_relative_path as _validate_relative_path,
    validate_session_id as _validate_session_id,
    validate_sha as _validate_sha,
)

if TYPE_CHECKING:
    from primer.model.chat import Message


logger = logging.getLogger(__name__)


# The commit message format MUST stay byte-compatible with the local backend (shared helpers in state_helpers).

_waiting_state_adapter: TypeAdapter[WaitingState] = TypeAdapter(WaitingState)


@runtime_checkable
class _StateCapableSandbox(Protocol):
    """A Sandbox that also exposes the runtime state ops (:class:`WSSandbox` does, and test mocks may)."""

    @property
    def protocol_version(self) -> str: ...

    async def state_commit(
        self,
        *,
        files: dict[str, bytes],
        deletes: list[str],
        message: str,
        allow_empty: bool = False,
    ) -> str: ...

    async def state_read(self, paths: list[str]) -> dict[str, bytes | None]: ...

    async def state_history(
        self,
        *,
        session_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 50,
        with_files: bool = False,
    ) -> list[dict]: ...


def _parse_version(version_str: str) -> tuple[int, int]:
    """``"MAJOR.MINOR"`` as ``(major, minor)``; ``(0, 0)`` for anything else."""
    try:
        parts = version_str.split(".", 1)
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
        return (major, minor)
    except (ValueError, IndexError):
        return (0, 0)


def _build_arbitrary_message(
    *,
    subject: str,
    workspace_id: str,
    trailers: dict[str, str] | None,
) -> str:
    """Build a commit message for :meth:`SandboxStateRepo.commit_arbitrary`."""
    lines = [
        commit_text(subject),
        "",
        trailer_line(_TRAILER_WORKSPACE, workspace_id),
    ]
    for key, value in (trailers or {}).items():
        lines.append(trailer_line(key, value))
    return "\n".join(lines)


def _map_commit_dict(raw: dict, *, with_files: bool = False) -> CommitInfo:
    """A raw commit dict from ``state_history`` as :class:`CommitInfo`.

    The runtime returns the trailer values flat; nested ``"trailers"`` is the fallback. File counts only when asked for
    and supported (old transports put bare filenames in header-only replies).
    """
    ts_raw = raw.get("committed_at") or raw.get("timestamp") or raw.get("ts")
    if isinstance(ts_raw, (int, float)):
        committed_at = datetime.fromtimestamp(float(ts_raw), tz=timezone.utc)
    elif isinstance(ts_raw, str):
        try:
            committed_at = datetime.fromisoformat(ts_raw)
        except ValueError:
            committed_at = datetime.now(tz=timezone.utc)
    else:
        committed_at = datetime.now(tz=timezone.utc)

    # Prefer the flat fields the runtime populates directly.
    workspace_id: str | None = raw.get("workspace_id") or None
    session_id: str | None = raw.get("session_id") or None
    agent_id: str | None = raw.get("agent_id") or None
    op: str | None = raw.get("op") or None
    tool: str | None = raw.get("tool") or None
    call_id: str | None = raw.get("call_id") or None

    # Fall back to nested trailers dict when the flat fields are absent.
    raw_trailers = raw.get("trailers") or {}
    if raw_trailers:
        trailers: dict[str, str] = {k: str(v) for k, v in raw_trailers.items()}
        if workspace_id is None:
            workspace_id = trailers.get(_TRAILER_WORKSPACE)
        if session_id is None:
            session_id = trailers.get(_TRAILER_SESSION)
        if agent_id is None:
            agent_id = trailers.get(_TRAILER_AGENT)
        if op is None:
            op = trailers.get(_TRAILER_OP)
        if tool is None:
            tool = trailers.get(_TRAILER_TOOL)
        if call_id is None:
            call_id = trailers.get(_TRAILER_CALL)

    return CommitInfo(
        sha=raw.get("sha", ""),
        subject=raw.get("subject", ""),
        committed_at=committed_at,
        workspace_id=workspace_id,
        session_id=session_id,
        agent_id=agent_id,
        op=op,
        tool=tool,
        call_id=call_id,
        files=raw.get("files") if with_files else None,
    )


class SandboxStateRepo:
    """The StateRepo protocol over runtime state ops (no shell access needed); the mutating methods need protocol
    1.1.

    In a turn, a read and a commit of whole files wait for a workspace that is away
    (:func:`~primer.coordinator.outage.until_reachable`): doing them twice changes nothing. They wait outside
    ``_commit_lock``, which other sessions share. A log rewrite is not repeated here but by its caller, who has to read
    the log again.
    """

    def __init__(
        self,
        sandbox: object,
        *,
        state_path: str,
        workspace_id: str,
    ) -> None:
        if not workspace_id:
            raise ValueError("workspace_id must be non-empty")
        self._sandbox = sandbox
        self._state_path = state_path
        self._workspace_id = workspace_id
        self._commit_lock = asyncio.Lock()
        # Serialises a session's messages.jsonl read-and-rewrite against the event-row appends; per session, and not
        # _commit_lock (the rewrite takes that inside).
        self._messages_locks = KeyedLock()
        # session_id -> agent_id cache (populated by create_session /
        # initialize scan; used by commit() to resolve the agent trailer).
        self._agent_by_session: dict[str, str] = {}
        # Steers arriving while a session compacts wait here (FIFO), as in LocalStateRepo. Changed only under the
        # session's messages_lock, which is not reentrant; end_compaction(token) closes only the window that token
        # opened.
        self._compaction_owner: dict[str, int] = {}
        self._compaction_tokens = 0
        self._pending_steers: dict[str, list["Message"]] = {}

    # ---- steer-deferral state (guarded by the caller's messages_lock) -----

    def begin_compaction(self, session_id: str) -> int:
        """Mark ``session_id`` as compacting and return the token of THIS window. Caller MUST hold messages_lock."""
        self._compaction_tokens += 1
        self._compaction_owner[session_id] = self._compaction_tokens
        return self._compaction_tokens

    def end_compaction(self, session_id: str, token: int) -> bool:
        """Close the window ``token`` opened (caller holds messages_lock).

        True: go on to drain the deferred steers. False: another window is open, so the flag and the steers stay with
        it.
        """
        owner = self._compaction_owner.get(session_id)
        if owner is not None and owner != token:
            return False
        self._compaction_owner.pop(session_id, None)
        return True

    def is_compacting(self, session_id: str) -> bool:
        """Whether ``session_id`` is mid-compaction. Caller holds messages_lock."""
        return session_id in self._compaction_owner

    def add_pending_steer(self, session_id: str, message: "Message") -> None:
        """Record a steer deferred during compaction. Caller holds messages_lock."""
        self._pending_steers.setdefault(session_id, []).append(message)

    def peek_pending_steers(self, session_id: str) -> list["Message"]:
        """The pending steers, FIFO, left in place (caller holds messages_lock): persist them, then drain, so a failed
        write loses none.
        """
        return list(self._pending_steers.get(session_id, []))

    def drain_pending_steers(self, session_id: str) -> list["Message"]:
        """Return + clear the pending steers (FIFO). Caller holds messages_lock."""
        return self._pending_steers.pop(session_id, [])

    @property
    def workspace_id(self) -> str:
        return self._workspace_id

    @property
    def state_path(self) -> str:
        return self._state_path

    def messages_lock(self, session_id: str) -> AbstractAsyncContextManager[None]:
        """Mutual exclusion for one session's messages.jsonl writers: the event-row appender and every full rewrite."""
        return self._messages_locks.acquire(session_id)


    def _require_state_ops(self) -> None:
        """Raise ``ValidationError`` (a clean 4xx) if the runtime's protocol is older than 1.1, which has no state
        ops.
        """
        if not isinstance(self._sandbox, _StateCapableSandbox):
            raise ValidationError(
                "The sandbox backend does not support runtime state operations. "
                "Use a WSSandbox-backed SandboxStateRepo (container or k8s workspace)."
            )
        version_str = self._sandbox.protocol_version  # type: ignore[union-attr]
        version = _parse_version(version_str)
        if version < (1, 1):
            raise ValidationError(
                f"workspace runtime image is too old (protocol {version_str!r}); "
                "graph and stateful sessions require runtime protocol >= 1.1; "
                "rebuild the runtime image"
            )

    def _state_sandbox(self) -> _StateCapableSandbox:
        """The sandbox as :class:`_StateCapableSandbox`; call :meth:`_require_state_ops` first."""
        return self._sandbox  # type: ignore[return-value]


    async def initialize(self) -> None:
        """Ensure the state repo exists (idempotent).

        A state-capable sandbox runs git on its own side; only an exec-only sandbox gets ``git init`` through ``exec``.
        """
        # The runtime initialises its own repo: no git from here against in-container paths.
        if isinstance(self._sandbox, _StateCapableSandbox):
            return

        exec_fn = getattr(self._sandbox, "exec", None)
        if exec_fn is None:
            # Non-exec sandbox (e.g. unit-test mock); skip git init.
            return

        state_dir = self._state_path  # e.g. /workspace/.state
        # user.name and user.email are set locally, so a missing global git config cannot fail a commit.
        init_script = (
            f"mkdir -p {state_dir} && "
            f"git -C {state_dir} init --initial-branch=main && "
            f"git -C {state_dir} config user.email 'primer@local' && "
            f"git -C {state_dir} config user.name 'primer'"
        )
        result = await exec_fn(
            ["sh", "-c", init_script],
        )
        if result.exit_code != 0:
            raise RuntimeError(
                f"SandboxStateRepo.initialize: git init failed "
                f"(rc={result.exit_code}): {result.stderr}"
            )


    async def create_session(
        self,
        session_info: SessionInfo,
        agent_binding: AgentBinding,
    ) -> str:
        """Write session.json and agent.json, commit with op ``attach``; returns the SHA."""
        self._require_state_ops()
        session_id = session_info.session_id
        _validate_session_id(session_id)

        # Cache agent_id so commit() can resolve trailers.
        self._agent_by_session[session_id] = agent_binding.agent_id

        files: dict[str, str | bytes] = {
            "session.json": session_info.model_dump_json(indent=2),
            "agent.json": agent_binding.model_dump_json(indent=2),
        }
        try:
            return await self.commit(
                session_id,
                summary=f"{session_id}: attach",
                op="attach",
                files=files,
            )
        except Exception:
            self._agent_by_session.pop(session_id, None)
            raise


    async def delete_session(self, session_id: str) -> None:
        """Remove the session's slot files with a ``git rm`` commit, so a rehydrating list no longer finds it.

        State ops, not ``exec rm`` or a file delete: ``state_read`` reads the runtime's working tree. Idempotent
        (``--ignore-unmatch``, ``--allow-empty``); an unreachable workspace raises, for the caller to log.
        """
        self._require_state_ops()
        _validate_session_id(session_id)
        await self.commit_arbitrary(
            summary=f"{session_id}: detach",
            delete_files=[
                f"sessions/{session_id}/session.json",
                f"sessions/{session_id}/agent.json",
                f"sessions/{session_id}/waiting.json",
            ],
            trailers={_TRAILER_SESSION: session_id},
        )
        # Drop the agent-id cache entry so a stale binding can't linger.
        self._agent_by_session.pop(session_id, None)


    async def commit(
        self,
        session_id: str,
        *,
        summary: str,
        op: Op,
        tool: str | None = None,
        call_id: str | None = None,
        files: dict[str, str | bytes] | None = None,
        delete_files: list[str] | None = None,
        log_rewrite: LogRewrite | None = None,
    ) -> str:
        """Write under ``sessions/<session_id>/``, commit with trailers, return the SHA (serialised by
        ``_commit_lock``).

        This repo cannot append, so the log is written whole: ``log_rewrite`` carries the segment as read and the new
        lines. They go to the active segment as ``existing + new``, or, at ``session_log_segment_bytes``, the new lines
        alone to the next.
        """
        self._require_state_ops()
        _validate_session_id(session_id)
        if op not in _VALID_OPS:
            raise ValueError(f"unknown op: {op!r}")

        agent_id = self._agent_by_session.get(session_id)
        if agent_id is None:
            raise LookupError(
                f"session {session_id!r} unknown to repo "
                "(call create_session first)"
            )

        async def write() -> str:
            return await self._commit(session_id, dict(files or {}), log_rewrite, delete_files, summary, op, tool, call_id, agent_id)

        return await (write() if log_rewrite is not None else until_reachable(write))

    async def _commit(self, session_id, files, log_rewrite, delete_files, summary, op, tool, call_id, agent_id) -> str:
        sandbox = self._state_sandbox()
        async with self._commit_lock:
            if LOG_NAME in files or log_rewrite is not None:
                names = ordered(await self._list_dir(f"sessions/{session_id}"))
                active = names[-1][1] if names else LOG_NAME
                if LOG_NAME in files and active != LOG_NAME:
                    raise ConflictError(f"session {session_id!r} has rotated to {active!r}: rewrite its log with log_rewrite, not files")
                if log_rewrite is not None:
                    if log_rewrite.active_name != active:
                        raise ConflictError(f"the active segment of session {session_id!r} is {active!r}, not {log_rewrite.active_name!r}: read it again")
                    threshold, size = segment_bytes_default(), len(log_rewrite.existing)
                    if threshold > 0 and 0 < size >= threshold:
                        files[segment_name(names[-1][0] + 1 if names else 1)] = log_rewrite.new
                    else:
                        files[active] = log_rewrite.existing + log_rewrite.new
            return await self._commit_files(session_id, files, delete_files, summary, op, tool, call_id, agent_id, sandbox)

    async def _commit_files(self, session_id, files, delete_files, summary, op, tool, call_id, agent_id, sandbox) -> str:
        # Build the file map with paths relative to the state repo root.
        commit_files: dict[str, bytes] = {}
        for rel, content in files.items():
            _validate_relative_path(rel)
            path = f"sessions/{session_id}/{rel}"
            if isinstance(content, str):
                commit_files[path] = content.encode("utf-8")
            else:
                commit_files[path] = content

        deletes: list[str] = []
        for rel in (delete_files or []):
            _validate_relative_path(rel)
            deletes.append(f"sessions/{session_id}/{rel}")

        message = _build_message(
            subject=summary,
            workspace_id=self._workspace_id,
            session_id=session_id,
            agent_id=agent_id,
            op=op,
            tool=tool,
            call_id=call_id,
        )

        sha = await sandbox.state_commit(
            files=commit_files,
            deletes=deletes,
            message=message,
            allow_empty=True,
        )
        logger.debug(
            "SandboxStateRepo committed",
            extra={
                "sha": sha,
                "session_id": session_id,
                "agent_id": agent_id,
                "op": op,
            },
        )
        return sha


    async def commit_arbitrary(
        self,
        *,
        summary: str,
        files: dict[str, str | bytes] | None = None,
        delete_files: list[str] | None = None,
        trailers: dict[str, str] | None = None,
    ) -> str:
        """Commit files relative to the state repo root; returns the SHA (serialised by ``_commit_lock``)."""
        self._require_state_ops()

        commit_files: dict[str, bytes] = {}
        for rel, content in (files or {}).items():
            _validate_relative_path(rel)
            if isinstance(content, str):
                commit_files[rel] = content.encode("utf-8")
            else:
                commit_files[rel] = content

        deletes: list[str] = []
        for rel in (delete_files or []):
            _validate_relative_path(rel)
            deletes.append(rel)

        message = _build_arbitrary_message(
            subject=summary,
            workspace_id=self._workspace_id,
            trailers=trailers,
        )

        sandbox = self._state_sandbox()

        async def write() -> str:
            async with self._commit_lock:
                return await sandbox.state_commit(
                    files=commit_files,
                    deletes=deletes,
                    message=message,
                    allow_empty=True,
                )

        return await until_reachable(write)


    async def history(
        self,
        *,
        session_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 100,
        with_files: bool = False,
    ) -> list[CommitInfo]:
        """Commit headers, and file counts from runtime 1.6 (older: ``files=None``, never a fabricated empty list)."""
        if limit < 1:
            raise ValueError("limit must be >= 1")
        if not isinstance(self._sandbox, _StateCapableSandbox):
            return []
        sandbox = self._state_sandbox()
        from primer.workspace.runtime.runtime_client import ConnectionLost, RuntimeError
        from primer.workspace.runtime.protocol import ErrorCode

        include_files = with_files and _parse_version(sandbox.protocol_version) >= (1, 6)
        try:
            raw_commits = await sandbox.state_history(
                session_id=session_id,
                agent_id=agent_id,
                limit=limit,
                **({"with_files": True} if include_files else {}),
            )
        except ConnectionLost:
            raise  # an unreachable workspace (503), not a request the runtime refused
        except RuntimeError as exc:
            if exc.code == ErrorCode.EPROTOCOL:
                raise ValidationError(str(exc)) from exc
            raise
        return [_map_commit_dict(c, with_files=include_files) for c in raw_commits]


    async def show_commit(self, sha: str) -> dict:
        """Inspect a state commit through the version-gated runtime transport."""
        from primer.workspace.runtime.runtime_client import ConnectionLost, RuntimeError
        from primer.workspace.runtime.protocol import ErrorCode

        _validate_sha(sha)
        show = getattr(self._sandbox, "state_show_commit", None)
        if show is None or _parse_version(getattr(self._sandbox, "protocol_version", "0.0")) < (1, 6):
            raise NotImplementedError("State commit diffs require runtime protocol 1.6 or newer")
        try:
            return await show(sha)
        except ConnectionLost:
            raise
        except RuntimeError as exc:
            if exc.code == ErrorCode.ENOENT:
                raise FileNotFoundError(str(exc)) from exc
            if exc.code == ErrorCode.EUNSUPPORTED:
                raise NotImplementedError(str(exc)) from exc
            if exc.code == ErrorCode.EPROTOCOL:
                raise ValidationError(str(exc)) from exc
            raise


    async def load_session_info(self, session_id: str) -> SessionInfo | None:
        """Read ``sessions/<session_id>/session.json`` if present."""
        _validate_session_id(session_id)
        if not isinstance(self._sandbox, _StateCapableSandbox):
            return None
        raw = await self._read(f"sessions/{session_id}/session.json")
        if raw is None:
            return None
        info = SessionInfo.model_validate_json(raw)
        # Populate cache if not already present.
        self._agent_by_session.setdefault(session_id, info.agent_id)
        return info

    async def load_agent_binding(self, session_id: str) -> AgentBinding | None:
        """Read ``sessions/<session_id>/agent.json`` if present."""
        _validate_session_id(session_id)
        if not isinstance(self._sandbox, _StateCapableSandbox):
            return None
        raw = await self._read(f"sessions/{session_id}/agent.json")
        if raw is None:
            return None
        binding = AgentBinding.model_validate_json(raw)
        self._agent_by_session.setdefault(session_id, binding.agent_id)
        return binding

    async def list_session_ids(self) -> list[str]:
        """Every session id in the runtime's state repo, read from the commit trailers (empty without state ops).

        Rehydrates sessions made by another process or before a restart.
        """
        if not isinstance(self._sandbox, _StateCapableSandbox):
            return []
        sandbox = self._state_sandbox()
        # A high limit, so a session whose only commit is its attach, buried under busier ones, is not missed (newest
        # first).
        raw_commits = await sandbox.state_history(limit=10_000)
        seen: dict[str, None] = {}
        for raw in raw_commits:
            info = _map_commit_dict(raw)
            sid = info.session_id
            if sid and sid not in seen:
                seen[sid] = None
                self._agent_by_session.setdefault(sid, info.agent_id or "")
        return list(seen)

    async def load_waiting_state(self, session_id: str) -> WaitingState | None:
        """Read ``sessions/<session_id>/waiting.json`` if present."""
        _validate_session_id(session_id)
        if not isinstance(self._sandbox, _StateCapableSandbox):
            return None
        raw = await self._read(f"sessions/{session_id}/waiting.json")
        if raw is None:
            return None
        return _waiting_state_adapter.validate_json(raw)

    async def read_state_file(self, path: str) -> bytes | None:
        """The bytes of a file under the state repo root, or ``None`` when absent."""
        _validate_relative_path(path)
        if not isinstance(self._sandbox, _StateCapableSandbox):
            return None
        return await self._read(path)

    async def _read(self, path: str) -> bytes | None:
        sandbox = self._state_sandbox()
        return (await until_reachable(lambda: sandbox.state_read([path]))).get(path)

    async def list_state_dir(self, path: str) -> list[str]:
        """The file names directly under a directory of the state repo, through the sandbox's own ``stat`` and ``list_dir`` (no new runtime
        message); an absent directory lists nothing."""
        return await until_reachable(lambda: self._list_dir(path))

    async def _list_dir(self, path: str) -> list[str]:
        _validate_relative_path(path)
        directory = f"{self._state_path.rstrip('/')}/{path}"
        stat = getattr(self._sandbox, "stat", None)
        list_dir = getattr(self._sandbox, "list_dir", None)
        if list_dir is None or (stat is not None and await stat(directory) is None):
            return []
        return [e.path.rsplit("/", 1)[-1] for e in await list_dir(directory) if e.kind != "dir"]


__all__ = ["SandboxStateRepo"]
