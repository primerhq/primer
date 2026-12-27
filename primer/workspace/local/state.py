"""Git-backed state store of a local workspace: one repo, each session owning ``sessions/<session_id>/``, one commit per
turn per session.

Commit trailers (``X-Primer-Session``, ``-Agent``, ``-Op``, ...) make the history greppable. A workspace-wide lock
serialises commits, so sessions do not fight over ``.git/index.lock``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import stat
import tempfile
import time
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import TypeAdapter

from primer.common.process_group import _close_the_pipes
from primer.model.except_ import BadRequestError, SubprocessTimeoutError
from primer.model.workspace_session import (
    AgentBinding,
    SessionInfo,
    WaitingState,
)
from primer.model.workspace import CommitFile, CommitInfo, Op
from primer.session.mutation_lock import KeyedLock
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
    grep_literal as _grep_literal,
    trailer_line,
    validate_relative_path as _validate_relative_path,
    validate_session_id as _validate_session_id,
    validate_sha as _validate_sha,
)
from primer.workspace.local import rooted
from primer.workspace.local.tools._common import _curated_subprocess_env


from primer.int.state_repo import LogRewrite
from primer.model.except_ import ConflictError
from primer.workspace.segments import LOG_NAME, ordered, segment_bytes_default, segment_name

try:
    import fcntl
except ImportError:  # a platform without flock (Windows): the log guard degrades to a no-op, see log_slot_lock
    fcntl = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from primer.model.chat import Message


logger = logging.getLogger(__name__)


_AUTHOR_NAME = "primer"
_AUTHOR_EMAIL = "primer@local"

#: The settings a repo found on disk keeps: what git's look at the filesystem decided, and the on-disk format.
_KEPT_FLAGS = re.compile(r"(?im)^\s*(filemode|ignorecase|precomposeunicode|symlinks)\s*=\s*(true|false)\s*$")
_KEPT_FORMATS = re.compile(r"(?im)^\s*(objectformat|refstorage)\s*=\s*(sha256|reftable)\s*$")
#: Files in a repo that bring in settings or objects from outside its config.
_SETTING_FILES = ("config.worktree", "commondir", "info/attributes", "objects/info/alternates")


_waiting_state_adapter: TypeAdapter[WaitingState] = TypeAdapter(WaitingState)


#: Paths per ``git add``.
_ADD_BATCH = 500


class LocalStateRepo:
    """The git-backed state store on the host filesystem. Every commit takes the workspace's commit lock; reads take
    none.
    """

    #: ``commit(appends=...)`` appends to a file; a repo without this attribute is committed whole-file.
    supports_append = True

    def __init__(
        self,
        path: Path,
        *,
        workspace_id: str,
        subprocess_timeout_seconds: float = 120.0,
        root: Path | None = None,
    ) -> None:
        if not workspace_id:
            raise ValueError("workspace_id must be non-empty")
        self._path = Path(path)
        #: The workspace root: file operations below ``.state/`` start there, so no link on the way down is followed.
        self._root = Path(root) if root is not None else self._path.parent
        self._workspace_id = workspace_id
        self._subprocess_timeout_seconds = subprocess_timeout_seconds
        self._commit_lock = asyncio.Lock()
        # Serialises a session's messages.jsonl read-and-rewrite against O_APPEND event rows, so no row lands in the gap
        # and is cut off. Not _commit_lock (the rewrite takes that inside), and per session so one session's flush never
        # waits on another's commit.
        self._messages_locks = KeyedLock()
        # session_id -> agent_id for the commit trailers, filled by create_session and the init scan.
        self._agent_by_session: dict[str, str] = {}
        # While a session is compacting, a new steer is held here and written after the compaction marker (FIFO). These
        # dicts change only under the session's messages_lock, which is not reentrant. begin_compaction returns a token
        # and end_compaction closes only that window, so a late close from a cancelled turn cannot clear a later turn's
        # window.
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

    # ---- public surface --------------------------------------------------

    @property
    def path(self) -> Path:
        """The ``.state/`` directory backing this repo."""
        return self._path

    @property
    def root(self) -> Path:
        """The workspace root the repo lives in."""
        return self._root

    @property
    def workspace_id(self) -> str:
        """The workspace id stamped into every commit's trailer."""
        return self._workspace_id

    def messages_lock(self, session_id: str) -> AbstractAsyncContextManager[None]:
        """Mutual exclusion for one session's messages.jsonl writers: the event-row appender and every full rewrite over
        its read and write.
        """
        return self._messages_locks.acquire(session_id)

    async def initialize(self) -> None:
        """Open or initialise the repo (idempotent) and rebuild the session to agent cache.

        A repo found there gets the server's settings (:func:`_reset_repo`) before git reads it. Refuses a state folder
        or ``.git`` that is not a real folder.
        """
        await asyncio.to_thread(_open_state_folder, self._path)
        if not (self._path / ".git" / "HEAD").is_file():
            await self._run_git("init", "--initial-branch=main")
        await asyncio.to_thread(_exclude_lock_files, self._path)
        await self._scan_existing_sessions()

    async def create_session(
        self,
        session_info: SessionInfo,
        agent_binding: AgentBinding,
    ) -> str:
        """Make the session's slot, write session.json and agent.json, commit; returns the SHA. The id must hold no path
        separators.
        """
        session_id = session_info.session_id
        _validate_session_id(session_id)
        if session_id in self._agent_by_session:
            raise ValueError(f"session already exists: {session_id!r}")

        # Cache up-front so commit() can find the agent id for trailers.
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
            # Roll back the cache entry so a retry can pass through again.
            self._agent_by_session.pop(session_id, None)
            raise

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
        appends: dict[str, bytes] | None = None,
        log_rewrite: LogRewrite | None = None,
    ) -> str:
        """Write under ``sessions/<session_id>/`` and commit with trailers; returns the SHA. ``files``, ``appends`` and
        ``delete_files`` are slot-relative.

        ``"messages.jsonl"`` in ``appends`` (and a ``log_rewrite``) names the session LOG: it goes to the active
        segment, rotated only here. ``appends`` extends a file with O_APPEND, and the caller holds the session's
        messages lock across it.
        """
        _validate_session_id(session_id)
        if op not in _VALID_OPS:
            raise ValueError(f"unknown op: {op!r}")

        agent_id = self._agent_by_session.get(session_id)
        if agent_id is None:
            # The cache is per process and the repo is shared (another pod may have created the session): re-scan before
            # calling it unknown.
            await self._scan_existing_sessions()
            agent_id = self._agent_by_session.get(session_id)
        if agent_id is None:
            raise LookupError(
                f"session {session_id!r} unknown to repo "
                "(call create_session first or initialize() to scan)"
            )

        slot = self._path / "sessions" / session_id
        async with self._commit_lock:
            await asyncio.to_thread(rooted.makedirs, self._root, slot)
            staged_paths: list[str] = []
            files, appends = dict(files or {}), dict(appends or {})
            touches_log = LOG_NAME in files or LOG_NAME in appends or log_rewrite is not None
            # Resolve, rotate and write the log under the session's cross-process lock: another process's event row
            # lands in the old segment before the glob below stages it, or in the new one.
            async with AsyncExitStack() as guard:
                if touches_log:
                    await guard.enter_async_context(alog_slot_lock(self._root, slot))
                if touches_log:
                    active, rotate_to = await asyncio.to_thread(_log_target, self._root, slot, segment_bytes_default())
                    if LOG_NAME in files and active != LOG_NAME:
                        raise ConflictError(f"session {session_id!r} has rotated to {active!r}: rewrite its log with log_rewrite, not files")
                    if log_rewrite is not None:
                        if log_rewrite.active_name != active:
                            raise ConflictError(f"the active segment of session {session_id!r} is {active!r}, not {log_rewrite.active_name!r}: read it again")
                        if rotate_to is None:
                            files[active] = log_rewrite.existing + log_rewrite.new
                        else:
                            files[rotate_to] = log_rewrite.new
                    if LOG_NAME in appends:
                        appends[rotate_to or active] = appends.pop(LOG_NAME)

                # Write files.
                for rel, content in files.items():
                    _validate_relative_path(rel)
                    target = slot / rel
                    await asyncio.to_thread(rooted.write, self._root, target, _as_bytes(content))
                    staged_paths.append(self._repo_relative(target))

                for rel, data in appends.items():
                    _validate_relative_path(rel)
                    target = slot / rel
                    await asyncio.to_thread(rooted.append, self._root, target, data, end_previous_line=True)
                    staged_paths.append(self._repo_relative(target))

            # A commit that touches the log stages every segment: rows appended to the closed one, and what a crashed
            # rotation left.
            if touches_log:
                staged_paths.append(self._repo_relative(slot) + "/messages*.jsonl")
            if staged_paths:
                await self._run_git("add", "--", *staged_paths)

            # --ignore-unmatch: deleting a file that is not there is fine.
            if delete_files:
                rm_paths: list[str] = []
                for rel in delete_files:
                    _validate_relative_path(rel)
                    rm_paths.append(self._repo_relative(slot / rel))
                await self._run_git(
                    "rm", "--quiet", "--ignore-unmatch", "--", *rm_paths
                )

            # Build the commit message.
            message = _build_message(
                subject=summary,
                workspace_id=self._workspace_id,
                session_id=session_id,
                agent_id=agent_id,
                op=op,
                tool=tool,
                call_id=call_id,
            )

            # Commit. ``--allow-empty`` keeps trailer-only commits
            # (e.g. ``status_change`` with no file changes) viable.
            await self._run_git(
                "-c",
                f"user.name={_AUTHOR_NAME}",
                "-c",
                f"user.email={_AUTHOR_EMAIL}",
                "commit",
                "--allow-empty",
                "--quiet",
                "-m",
                message,
            )

            sha_raw, _ = await self._run_git("rev-parse", "HEAD")
            sha = sha_raw.strip()
            logger.debug(
                "LocalStateRepo committed",
                extra={
                    "sha": sha,
                    "session_id": session_id,
                    "agent_id": agent_id,
                    "op": op,
                    "tool": tool,
                    "call_id": call_id,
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
        """Commit files given relative to ``.state/`` (the graph executor's shape), with free-form trailers; same lock
        as :meth:`commit`.
        """
        async with self._commit_lock:
            staged_paths: list[str] = []
            for rel, content in (files or {}).items():
                _validate_relative_path(rel)
                target = self._path / rel
                await asyncio.to_thread(rooted.write, self._root, target, _as_bytes(content))
                staged_paths.append(self._repo_relative(target))

            # In batches: one exec takes about 1 MiB of arguments, and a wide graph fan-out writes a file per copy.
            for start in range(0, len(staged_paths), _ADD_BATCH):
                await self._run_git("add", "--", *staged_paths[start:start + _ADD_BATCH])

            if delete_files:
                rm_paths: list[str] = []
                for rel in delete_files:
                    _validate_relative_path(rel)
                    rm_paths.append(self._repo_relative(self._path / rel))
                await self._run_git(
                    "rm", "--quiet", "--ignore-unmatch", "--", *rm_paths
                )

            # Build commit message: subject + workspace trailer + caller trailers.
            message_lines = [
                commit_text(summary),
                "",
                trailer_line(_TRAILER_WORKSPACE, self._workspace_id),
            ]
            for key, value in (trailers or {}).items():
                message_lines.append(trailer_line(key, value))
            message = "\n".join(message_lines)

            await self._run_git(
                "-c",
                f"user.name={_AUTHOR_NAME}",
                "-c",
                f"user.email={_AUTHOR_EMAIL}",
                "commit",
                "--allow-empty",
                "--quiet",
                "-m",
                message,
            )
            sha_raw, _ = await self._run_git("rev-parse", "HEAD")
            return sha_raw.strip()

    async def history(
        self,
        *,
        session_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 100,
        with_files: bool = False,
    ) -> list[CommitInfo]:
        """Commits, newest first, filtered (AND) by session and agent inside git.

        ``with_files`` adds line deltas from ``--numstat`` on the same log. ``--no-renames``: a rename would print as
        ``old => new``, a path no endpoint takes.
        """
        if limit < 1:
            raise ValueError("limit must be >= 1")

        # The record separator LEADS the format because git prints --numstat after the formatted line; the trailing %x1f
        # gives it its own field.
        args = [
            "log",
            f"--max-count={limit}",
            "--format=%x1e%H%x1f%s%x1f%cI%x1f%(trailers:only,unfold)%x1f",
        ]
        if with_files:
            args += ["--numstat", "--no-renames"]
        if session_id is not None:
            args += ["--grep", f"^{_TRAILER_SESSION}: {_grep_literal(session_id)}$"]
        if agent_id is not None:
            args += ["--grep", f"^{_TRAILER_AGENT}: {_grep_literal(agent_id)}$"]
        # --all-match ANDs the two --grep flags.
        if session_id is not None and agent_id is not None:
            args.append("--all-match")

        stdout, _ = await self._run_git(*args, allow_empty_repo=True)
        return _parse_log_records(stdout)

    async def show_commit(self, sha: str) -> dict:
        """``{subject, body, parent, files: [{path, status, patch}]}`` of one commit; a binary patch reads
        ``<binary>``.
        """
        _validate_sha(sha)
        # 1) Header: subject + parent.
        try:
            head_out, _ = await self._run_git(
                "show",
                "--no-patch",
                "--format=%P%x1f%s%x1f%b",
                sha,
                "--",
            )
        except _GitCommandError as exc:
            stderr = exc.stderr.lower()
            # (Followed by ``--``, git says "bad object"; without it, "unknown revision".)
            if "unknown revision" in stderr or "bad revision" in stderr or "bad object" in stderr or "not a valid object name" in stderr:
                raise FileNotFoundError(f"commit {sha!r} not found") from exc
            raise
        header = head_out.strip("\n")
        parent = subject = body = ""
        if header:
            parts = header.split("\x1f")
            if len(parts) >= 1:
                parent = parts[0].split(" ")[0] if parts[0] else ""
            if len(parts) >= 2:
                subject = parts[1]
            if len(parts) >= 3:
                body = "\x1f".join(parts[2:])
        # 2) Per-file status + patch.
        try:
            ns_out, _ = await self._run_git(
                "diff-tree",
                "--no-commit-id",
                "-r",
                "--name-status",
                sha,
                "--",
            )
        except _GitCommandError:
            ns_out = ""
        files: list[dict] = []
        for line in ns_out.splitlines():
            line = line.rstrip()
            if not line:
                continue
            try:
                status, path = line.split("\t", 1)
            except ValueError:
                continue
            files.append({"path": path, "status": status, "patch": ""})
        # 3) Pull the patch and slot it onto each file entry.
        try:
            patch_out, _ = await self._run_git(
                "show",
                "--format=",
                "--no-color",
                sha,
                "--",
            )
        except _GitCommandError:
            patch_out = ""
        # Split the unified diff by file boundaries (``diff --git`` lines).
        # Each block lists the +++/--- header and the patch hunks.
        cur_path: str | None = None
        cur: list[str] = []
        path_to_patch: dict[str, str] = {}
        for raw in patch_out.splitlines():
            if raw.startswith("diff --git"):
                if cur_path is not None:
                    path_to_patch[cur_path] = "\n".join(cur)
                cur = [raw]
                # diff --git a/<path> b/<path>
                try:
                    cur_path = raw.split(" b/", 1)[1].strip()
                except IndexError:
                    cur_path = None
            else:
                cur.append(raw)
        if cur_path is not None:
            path_to_patch[cur_path] = "\n".join(cur)
        for f in files:
            f["patch"] = path_to_patch.get(f["path"], "")
        return {
            "sha": sha,
            "subject": subject,
            "body": body.strip("\n"),
            "parent": parent or None,
            "files": files,
        }

    async def read_at(self, sha: str, path: str) -> bytes:
        """The bytes of ``path`` (relative to the repo root) at commit ``sha``; ``FileNotFoundError`` when it is not
        there.
        """
        _validate_sha(sha)
        # ``git show`` writes the blob to stdout. We capture as bytes
        # because callers may store binary blobs.
        try:
            stdout_bytes, _ = await self._run_git_bytes("show", f"{sha}:{path}")
        except _GitCommandError as exc:
            stderr = exc.stderr.lower()
            if "exists on disk, but not in" in stderr or "does not exist" in stderr or "not found" in stderr:
                raise FileNotFoundError(f"{path!r} not in {sha}") from exc
            raise
        return stdout_bytes

    async def load_session_info(self, session_id: str) -> SessionInfo | None:
        """Read ``sessions/<session_id>/session.json`` if present."""
        _validate_session_id(session_id)
        raw = await self._read(self._path / "sessions" / session_id / "session.json")
        return None if raw is None else SessionInfo.model_validate_json(raw)

    async def load_agent_binding(self, session_id: str) -> AgentBinding | None:
        """Read ``sessions/<session_id>/agent.json`` if present."""
        _validate_session_id(session_id)
        raw = await self._read(self._path / "sessions" / session_id / "agent.json")
        return None if raw is None else AgentBinding.model_validate_json(raw)

    async def load_waiting_state(self, session_id: str) -> WaitingState | None:
        """The session's ``waiting.json``, or ``None`` when there is none (the normal case); an ill-formed file raises
        ``ValidationError``.
        """
        _validate_session_id(session_id)
        raw = await self._read(self._path / "sessions" / session_id / "waiting.json")
        return None if raw is None else _waiting_state_adapter.validate_json(raw)

    async def read_state_file(self, path: str) -> bytes | None:
        """The bytes of a file at a forward-slash path under ``.state/``, or ``None``."""
        _validate_relative_path(path)
        return await self._read(self._path / path)

    async def stat_state_file(self, path: str) -> tuple[int, int] | None:
        """``(size, mtime_ns)`` of a file under ``.state/``, or ``None`` when it is absent: a cheap way to tell that a file read before is unchanged."""
        _validate_relative_path(path)
        try:
            info = await asyncio.to_thread(rooted.lstat, self._root, self._path / path)
        except rooted.Refused:
            return None
        if info is None or not stat.S_ISREG(info.st_mode):
            return None
        return info.st_size, info.st_mtime_ns

    async def list_state_dir(self, path: str) -> list[str]:
        """The file names directly under a directory of ``.state/`` (the segmented session log asks); an absent directory lists nothing."""
        _validate_relative_path(path)

        def _names() -> list[str]:
            try:
                return [name for name, info in rooted.listdir(self._root, self._path / path) if stat.S_ISREG(info.st_mode)]
            except (FileNotFoundError, NotADirectoryError, rooted.Refused):
                return []

        return await asyncio.to_thread(_names)

    # ---- internals -------------------------------------------------------

    def _repo_relative(self, p: Path) -> str:
        """Return ``p`` as a forward-slash path relative to the repo root (as written: nothing is resolved)."""
        return p.relative_to(self._path).as_posix()

    async def _read(self, path: Path) -> bytes | None:
        """A file under ``.state/``; ``None`` when there is none, or when it is not a regular file reached without a link
        (the helper logs that)."""
        try:
            return await asyncio.to_thread(rooted.read_bytes, self._root, path)
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError, rooted.Refused):
            return None

    async def _scan_existing_sessions(self) -> None:
        """Rebuild the session_id -> agent_id cache from disk. One unreadable slot does not stop the others."""
        sessions_dir = self._path / "sessions"
        try:
            entries = await asyncio.to_thread(rooted.listdir, self._root, sessions_dir)
        except (FileNotFoundError, NotADirectoryError, rooted.Refused):
            return
        for name, info in entries:
            if not stat.S_ISDIR(info.st_mode):
                continue
            agent_path = sessions_dir / name / "agent.json"
            try:
                raw = await self._read(agent_path)
                if raw is None:
                    continue
                binding = AgentBinding.model_validate_json(raw)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "LocalStateRepo: skipping unreadable agent.json",
                    extra={"path": str(agent_path), "error": str(exc)},
                )
                continue
            self._agent_by_session[name] = binding.agent_id

    async def _run_git(
        self,
        *args: str,
        allow_empty_repo: bool = False,
    ) -> tuple[str, str]:
        """Run ``git -C <path> <args...>`` and return (stdout, stderr) as text."""
        stdout_bytes, stderr_bytes = await self._run_git_bytes(
            *args, allow_empty_repo=allow_empty_repo
        )
        return (
            stdout_bytes.decode("utf-8", errors="replace"),
            stderr_bytes.decode("utf-8", errors="replace"),
        )

    async def _run_git_bytes(
        self,
        *args: str,
        allow_empty_repo: bool = False,
    ) -> tuple[bytes, bytes]:
        """Run git in the repo, stdout as bytes; killed with :class:`SubprocessTimeoutError` after the configured
        timeout.
        """
        try:
            return await self._run_git_once(args, allow_empty_repo=allow_empty_repo)
        except _GitCommandError as exc:
            # A lock left by a git that was killed outright (a crashed pod, an older SIGKILL) is older than any git could still be holding it.
            if "index.lock" not in exc.stderr or not self._remove_stale_index_lock():
                raise
        return await self._run_git_once(args, allow_empty_repo=allow_empty_repo)

    def _remove_stale_index_lock(self) -> bool:
        """Remove ``.git/index.lock`` when it is older than the subprocess timeout (no live git holds a lock that long); True when removed."""
        lock = self._path / ".git" / "index.lock"
        try:
            found = rooted.lstat(self._root, lock)
            if found is None:
                return True
            age = time.time() - found.st_mtime
            if age <= self._subprocess_timeout_seconds:
                return False
            rooted.unlink(self._root, lock)
        except FileNotFoundError:
            return True  # gone since the failure: the retry may proceed
        except OSError:
            return False
        logger.warning("removed a stale %s (%.0fs old)", lock, age)
        return True

    async def _run_git_once(self, args: tuple[str, ...], *, allow_empty_repo: bool) -> tuple[bytes, bytes]:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(self._path),
            # This repo and no other: without these git looks for one in the folders above.
            "--git-dir=.git",
            "--work-tree=.",
            # The repo's settings are reset when it is opened (_reset_repo); these three hold whatever it says.
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "commit.gpgsign=false",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Never the API process's environment (it holds passwords and keys), and only the repo's own settings, not
            # the user's or the system's.
            env={**_curated_subprocess_env(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=self._subprocess_timeout_seconds,
            )
        except TimeoutError as exc:
            # SIGTERM first: git removes its lockfiles on it. SIGKILL leaves ``.git/index.lock`` behind and wedges every later commit.
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_GRACE_SECONDS)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            # A program git started may live on and hold them.
            _close_the_pipes(proc)
            raise SubprocessTimeoutError(
                f"git {' '.join(args)} timed out after "
                f"{self._subprocess_timeout_seconds}s"
            ) from exc
        if proc.returncode != 0:
            stderr_text = stderr.decode("utf-8", errors="replace")
            # ``git log`` on a brand-new repo with no commits exits 128
            # with "does not have any commits yet". Treat as empty.
            if (
                allow_empty_repo
                and proc.returncode == 128
                and "does not have any commits yet" in stderr_text
            ):
                return b"", stderr
            raise _GitCommandError(args, proc.returncode or -1, stderr_text)
        return stdout, stderr


def _log_target(root: Path, slot: Path, threshold: int) -> tuple[str, str | None]:
    """``(active segment name, next segment name or None)`` for a commit to the session log: the next one when rotation is on and the active
    segment (not empty) has reached ``threshold`` bytes."""
    try:
        sizes = {name: info.st_size for name, info in rooted.listdir(root, slot) if stat.S_ISREG(info.st_mode)}
    except (FileNotFoundError, NotADirectoryError):
        sizes = {}
    names = ordered(sizes)
    if not names:
        return LOG_NAME, None
    index, name = names[-1]
    size = sizes[name]
    return name, (segment_name(index + 1) if threshold > 0 and size > 0 and size >= threshold else None)


#: The per-session advisory lock file next to the log segments, kept out of git through the repo's ``.git/info/exclude``.
LOCK_NAME = ".log.lock"
_EXCLUDE_LINE = f"sessions/*/{LOCK_NAME}"
_warned_no_flock = False


def active_log_name(root: Path, slot: Path) -> str:
    """The segment an event row is appended to right now: the newest one in the slot, or ``messages.jsonl`` when the session has no log yet."""
    return _log_target(root, slot, 0)[0]


@contextmanager
def log_slot_lock(root: Path, slot: Path):
    """Exclusive ``flock`` on the session's ``.log.lock`` around "resolve the active segment, rotate, append", across
    processes.

    Blocking: call it from a thread (:func:`alog_slot_lock` does). Without ``fcntl`` it is a no-op with one warning.
    """
    global _warned_no_flock
    if fcntl is None:
        if not _warned_no_flock:
            _warned_no_flock = True
            logger.warning("flock is not available on this platform: event-row appends and log rotation are not serialised across processes")
        yield
        return
    try:
        fd = rooted.open_file(root, slot / LOCK_NAME, os.O_RDWR | os.O_CREAT, create_parents=True)
    except rooted.Refused:
        # The lock file is the server's alone: a link or a FIFO left in its place is replaced.
        rooted.unlink(root, slot / LOCK_NAME)
        fd = rooted.open_file(root, slot / LOCK_NAME, os.O_RDWR | os.O_CREAT, create_parents=True)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


@asynccontextmanager
async def alog_slot_lock(root: Path, slot: Path):
    """:func:`log_slot_lock` for the event loop: acquired and released off it, held across the awaits in between."""
    lock = log_slot_lock(root, slot)
    await asyncio.to_thread(lock.__enter__)
    try:
        yield
    finally:
        await asyncio.to_thread(lock.__exit__, None, None, None)


def _real_folder(path: Path) -> bool:
    """False when nothing is there; refuses anything that is not a real folder."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise BadRequestError(f"cannot open the workspace state: {path.name!r} is not a real folder")
    return True


def _open_state_folder(path: Path) -> None:
    """The state folder, ready for git: made if missing, a repo found in it reset."""
    if not _real_folder(path):
        path.mkdir(parents=True, exist_ok=True)
    if _real_folder(path / ".git"):
        _reset_repo(path / ".git")


def _reset_repo(git_dir: Path) -> None:
    """Give a repo found on disk the server's settings, before git reads it.

    The server's repo holds plain files and folders only, takes no settings or
    objects from elsewhere, and its config is the one written here.
    """
    for folder, folders, files in os.walk(git_dir):
        for name in (*folders, *files):
            entry = Path(folder) / name
            with suppress(FileNotFoundError):  # another process's git removes its temp files
                mode = entry.lstat().st_mode
                if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    entry.unlink()
    for name in _SETTING_FILES:
        extra = git_dir / name
        if extra.is_dir():
            shutil.rmtree(extra)
        else:
            extra.unlink(missing_ok=True)
    try:
        found = (git_dir / "config").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        found = ""
    flags = {"filemode": "false" if os.name == "nt" else "true", "bare": "false", "logallrefupdates": "true"}
    flags.update((key.lower(), value.lower()) for key, value in _KEPT_FLAGS.findall(found))
    formats = {key.lower(): value.lower() for key, value in _KEPT_FORMATS.findall(found)}
    lines = ["[core]", f"\trepositoryformatversion = {1 if formats else 0}"]
    lines += [f"\t{key} = {value}" for key, value in flags.items()]
    if formats:
        lines += ["[extensions]", *(f"\t{key} = {value}" for key, value in formats.items())]
    # A temp name of its own: the same repo can be opened twice at once.
    handle, fresh = tempfile.mkstemp(prefix=".config.", dir=git_dir)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        out.write("\n".join(lines) + "\n")
    os.chmod(fresh, 0o644)  # git's own mode for it; mkstemp makes 0600
    os.replace(fresh, git_dir / "config")


def _exclude_lock_files(repo: Path) -> None:
    """Add the lock files to ``.git/info/exclude`` (idempotent), so no ``git add`` of a slot ever picks one up."""
    if not (repo / ".git").is_dir():
        return
    info = repo / ".git" / "info"
    info.mkdir(exist_ok=True)
    exclude = info / "exclude"
    text = exclude.read_text() if exclude.exists() else ""
    if _EXCLUDE_LINE not in text.splitlines():
        exclude.write_text(text + ("" if not text or text.endswith("\n") else "\n") + _EXCLUDE_LINE + "\n")


# How long a git that timed out gets to clean up after SIGTERM before SIGKILL.
_TERMINATE_GRACE_SECONDS = 2.0


def _as_bytes(content: str | bytes) -> bytes:
    return content if isinstance(content, bytes) else content.encode("utf-8")


class _GitCommandError(RuntimeError):
    """Raised when a git subprocess exits non-zero."""

    def __init__(self, args: tuple[str, ...], code: int, stderr: str) -> None:
        self.args_used = args
        self.returncode = code
        self.stderr = stderr
        super().__init__(
            f"git {' '.join(args)} exited {code}: {stderr.strip()}"
        )


# ``_validate_session_id`` / ``_validate_relative_path`` / ``_build_message``
# are imported from :mod:`primer.workspace.state_helpers` at module top.


_RECORD_SEP = "\x1e"
_FIELD_SEP = "\x1f"


def _parse_log_records(stdout: str) -> list[CommitInfo]:
    """Parse the output of our ``git log --format=...`` invocation."""
    out: list[CommitInfo] = []
    for record in stdout.split(_RECORD_SEP):
        record = record.strip("\n")
        if not record:
            continue
        parts = record.split(_FIELD_SEP)
        if len(parts) < 4:
            continue
        sha, subject, committed_at_iso, trailer_block = parts[0], parts[1], parts[2], parts[3]
        trailers = _parse_trailers(trailer_block)
        # parts[4] is the --numstat block; absent means not requested (None), not an empty commit ([]).
        files = _parse_numstat(parts[4]) if len(parts) > 4 and parts[4].strip() else None
        out.append(
            CommitInfo(
                sha=sha,
                subject=subject,
                committed_at=datetime.fromisoformat(committed_at_iso),
                workspace_id=trailers.get(_TRAILER_WORKSPACE),
                session_id=trailers.get(_TRAILER_SESSION),
                agent_id=trailers.get(_TRAILER_AGENT),
                op=trailers.get(_TRAILER_OP),
                tool=trailers.get(_TRAILER_TOOL),
                call_id=trailers.get(_TRAILER_CALL),
                files=files,
            )
        )
    return out


def _parse_numstat(block: str) -> list[CommitFile]:
    """Parse ``--numstat`` lines (added, deleted, path); ``-`` marks a binary file, and a path may hold a tab (split at
    most twice).
    """
    files: list[CommitFile] = []
    for line in block.splitlines():
        line = line.rstrip("\n")
        if not line.strip():
            continue
        bits = line.split("\t", 2)
        if len(bits) != 3:
            continue
        adds_raw, dels_raw, path = bits
        if not path:
            continue
        binary = adds_raw == "-" or dels_raw == "-"
        try:
            adds = 0 if binary else int(adds_raw)
            dels = 0 if binary else int(dels_raw)
        except ValueError:
            # Not a numstat line at all (defensive: never let one odd line
            # take out the whole page of history).
            continue
        files.append(
            CommitFile(path=path, additions=adds, deletions=dels, binary=binary)
        )
    return files


def _parse_trailers(block: str) -> dict[str, str]:
    """Parse ``Key: value`` lines from a trailer block."""
    result: dict[str, str] = {}
    for line in block.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        result[key.strip()] = value.strip()
    return result


__all__ = [
    "LocalStateRepo",
]
