"""LocalWorkspace — one materialised workspace backed by a host directory.

Constructed by :meth:`primer.workspace.local.backend.LocalWorkspaceBackend.create`
and held by the in-process workspace registry. Owns one
:class:`StateRepo`, one :class:`TruncationStore`, the seven concrete
workspace tools, and an in-memory session registry.

See ``docs/superpowers/specs/2026-05-02-workspace-design.md`` and
``docs/superpowers/specs/2026-05-11-workspace-backends-design.md`` §12.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import itertools
import logging
import os
import stat
import tarfile
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, TypeVar

from primer.common.process_group import kill_process_group, start_to_the_end
from primer.int.workspace import Workspace
from primer.model.except_ import BadRequestError, ConflictError, NotFoundError, ProviderError
from primer.model.workspace_session import (
    AgentBinding,
    SessionInfo,
    SessionStatus,
)
from pydantic import SecretStr

from primer.model.workspace import (
    CommitInfo,
    FileEntry,
    WorkspaceDiagnosticResult,
    WorkspaceRuntimeMeta,
    WorkspaceStatus,
    WorkspaceTemplate,
)
from primer.session.write_clock import locked_for_write
from primer.workspace._locks import WorkspaceLockTable
from primer.workspace.local import rooted
from primer.workspace.local.cache import LocalTruncationStore
from primer.workspace.local.confine import (
    ExecUnavailable,
    confine,
    confined_env,
    confinement_applies,
    current_policy,
    prepare_workspace,
    state_folders,
)
from primer.workspace.local.state import LocalStateRepo, _GitCommandError
from primer.workspace.local.tools import Edit, Exec, Glob, Grep, Ls, Read, Write
from primer.workspace.local.tools._common import inside_tree
from primer.workspace.session import AgentSession
from primer.workspace.tool import WorkspaceTool


_TAR_CHUNK_BYTES = 64 * 1024

_T = TypeVar("_T")

# Emit a debug trace when a writer parks longer than this on a busy lock
# (mirrors the runtime's ops.py:_LOCK_WAIT_TRACE_S). Kept at debug level so
# it never adds user-facing noise.
_LOCK_WAIT_TRACE_S = 0.25

logger = logging.getLogger(__name__)


def _generate_session_id() -> str:
    return f"sess-{uuid.uuid4().hex[:16]}"


class LocalWorkspace(Workspace):
    """One materialised workspace backed by a local directory.

    Construct via :meth:`LocalWorkspaceBackend.create`; do not
    instantiate directly outside the provider (or for tests).
    """

    def __init__(
        self,
        *,
        workspace_id: str,
        root: Path,
        template: WorkspaceTemplate,
        env: dict[str, str],
        state_repo: LocalStateRepo,
        truncation_store: LocalTruncationStore,
        tools: list[WorkspaceTool],
        locks: WorkspaceLockTable | None = None,
    ) -> None:
        self._workspace_id = workspace_id
        self._root = root
        #: The folder behind ``root`` when this handle was made; the sandbox is built on it for
        #: the life of the handle.
        self._real_root = Path(os.path.realpath(root))
        self._template = template
        self._env = env
        self._state = state_repo
        self._cache = truncation_store
        self._tools = tools
        self._sessions: dict[str, AgentSession] = {}
        self._lock = asyncio.Lock()
        # The hourly retention sweep of the tool-output store (started by ``materialise``, cancelled by ``aclose``; W41).
        self._cleanup_task: asyncio.Task[None] | None = None
        # ONE shared advisory write-lock table per workspace. The tools built
        # in ``materialise`` are handed the SAME table so an API-side
        # ``write_file``/``move_file`` and a tool ``write``/``exec`` to the
        # same directory serialize. When constructed directly (tests / restore
        # paths) a fresh table is created.
        self._locks = locks if locks is not None else WorkspaceLockTable()
        # No _lock_dir: hold_flock is deliberately not wired into the local
        # write path. See the cross-process LOCAL residual in
        # docs/dev/subsystems/workspaces.md section 11.

    @classmethod
    async def materialise(
        cls,
        *,
        workspace_id: str,
        root: Path,
        template: WorkspaceTemplate,
        env: dict[str, str],
        subprocess_timeout_seconds: float = 120.0,
    ) -> "LocalWorkspace":
        """Build the on-disk pieces (state repo, tmp store, tools).

        ``root`` must already exist. Files / init_commands are NOT run
        here -- the provider does that before calling this constructor
        so it can decide ordering and surface init failures cleanly.

        ``subprocess_timeout_seconds`` is forwarded to
        :class:`LocalStateRepo` so git subprocesses are bounded.
        """
        # The folder as it is now is the one the tools and the sandbox work in from here on; ``root``,
        # which may be a link an operator left, stays the handle's own (see ``real_root``).
        real = Path(os.path.realpath(root))
        if root.is_symlink():
            logger.warning(
                "workspace %s: its folder is a link; commands and file tools work in %s", workspace_id, real,
            )
        repo = await cls.open_state(
            workspace_id=workspace_id,
            root=real,
            template=template,
            subprocess_timeout_seconds=subprocess_timeout_seconds,
        )
        cache = LocalTruncationStore(real / template.tmp_path, workspace_root=real)

        # One shared lock table for the whole workspace: the mutating tools
        # (write/edit/exec) and the workspace's own file mutations
        # (write_file/move_file/...) all take Tier-A/Tier-B locks from it, so
        # a tool write and a same-dir exec / API write serialize.
        locks = WorkspaceLockTable()
        strict = template.strict_write_locking
        # The git-internals directory the agent's write / edit tools must
        # refuse: a file planted there (a git hook, a clobbered config)
        # is executed or parsed by primer's own per-turn commit later.
        # The rest of the state tree (.state/shared/ notes,
        # .state/sessions/<sid>/ state) stays agent-writable.
        git_dir = f"{template.state_path}/.git"
        tools: list[WorkspaceTool] = [
            Ls(real),
            Read(real),
            Write(real, locks=locks, strict=strict, git_dir=git_dir),
            Edit(real, locks=locks, strict=strict, git_dir=git_dir),
            Glob(real),
            Grep(real),
            Exec(real, env=env if env else None, locks=locks, strict=strict, template=template),
        ]
        workspace = cls(
            workspace_id=workspace_id,
            root=root,
            template=template,
            env=env,
            state_repo=repo,
            truncation_store=cache,
            tools=tools,
            locks=locks,
        )
        workspace._cleanup_task = cache.start_background_cleanup()
        return workspace

    @staticmethod
    async def open_state(
        *,
        workspace_id: str,
        root: Path,
        template: WorkspaceTemplate,
        subprocess_timeout_seconds: float,
    ) -> LocalStateRepo:
        """The state repo of the workspace at ``root``, initialised."""
        if any(folder.is_symlink() for folder in state_folders(root, template.state_path)):
            raise BadRequestError("cannot open the workspace state: its state folder is reached through a link")
        repo = LocalStateRepo(
            root / template.state_path,
            workspace_id=workspace_id,
            subprocess_timeout_seconds=subprocess_timeout_seconds,
            root=root,
        )
        # Catch _GitCommandError + OSError so a malformed state_path
        # (deep nesting overflowing MAX_PATH, invalid filename chars,
        # permission denials, etc.) maps to a clean 4xx envelope
        # instead of leaking /errors/internal. The git layer's own
        # stderr (e.g. "Filename too long") is surfaced as the
        # detail so operators can correlate.
        try:
            await repo.initialize()
        except (OSError, _GitCommandError) as exc:
            raise BadRequestError(
                f"cannot initialise workspace state at "
                f"{template.state_path!r}: {exc.strerror or exc}"
                if isinstance(exc, OSError)
                else f"cannot initialise workspace state at "
                f"{template.state_path!r}: {exc}"
            ) from exc
        return repo

    # ---- Workspace ABC --------------------------------------------------

    @property
    def id(self) -> str:
        return self._workspace_id

    @property
    def template(self) -> WorkspaceTemplate:
        return self._template

    @property
    def runtime_meta(self) -> WorkspaceRuntimeMeta:
        """Sentinel runtime meta for the local backend.

        The local backend has no real WebSocket runtime — file/exec ops
        happen in-process against the host filesystem. We return a
        sentinel ``local://<workspace_id>`` URL plus an empty
        :class:`SecretStr` so the workspace row schema (which requires
        ``runtime_meta`` for every backend) stays satisfied while making
        it obvious to readers that no actual transport is wired up.
        """
        return WorkspaceRuntimeMeta(
            url=f"local://{self._workspace_id}",
            token=SecretStr(""),
        )

    @property
    def real_root(self) -> Path:
        """``root`` with links followed, as it was when this handle was made."""
        return self._real_root

    @property
    def root(self) -> Path:
        """The on-disk filesystem root the agent sees as ``/``."""
        return self._root

    @property
    def state_repo(self) -> LocalStateRepo:
        """Override the ABC default (``None``) — local workspaces expose
        their git-backed state repo so the graph executor can commit
        per-graph state via the workspace's ``.state/`` repo. The same
        repo also persists agent-session messages, so graph state and
        agent state share one git history per workspace."""
        return self._state

    def get_tools(self) -> list[WorkspaceTool]:
        return list(self._tools)

    async def start_session(
        self,
        agent_binding: AgentBinding,
        *,
        id: str | None = None,
        instructions: str | None = None,
        parent_session_id: str | None = None,
        name: str | None = None,
    ) -> AgentSession:
        async with self._lock:
            if id is not None and id in self._sessions:
                raise ConflictError(
                    f"session {id!r} already exists on this workspace"
                )
            session_id = id if id is not None else _generate_session_id()
            session = await AgentSession.start(
                session_id=session_id,
                workspace_id=self._workspace_id,
                agent_binding=agent_binding,
                state_repo=self._state,
                truncation_store=self._cache,
                workspace_tools=self._tools,
                instructions=instructions,
                parent_session_id=parent_session_id,
                name=name,
            )
            self._sessions[session_id] = session
            return session

    async def list_sessions(
        self,
        *,
        agent_id: str | None = None,
        status: SessionStatus | None = None,
    ) -> list[SessionInfo]:
        out: list[SessionInfo] = []
        for session in list(self._sessions.values()):
            # Heal cross-process / cross-instance status staleness before
            # filtering / returning (see ``get_session``): a session ended by
            # a worker writes ``session.json`` on disk but leaves this cached
            # handle at RUNNING, so an unrefreshed list would mis-report it. A slot that cannot be read keeps its cached
            # view: it does not stop the listing.
            await self._refresh_cached_session(session, session.session_id)
            info = await session.info()
            if agent_id is not None and info.agent_id != agent_id:
                continue
            if status is not None and info.status != status:
                continue
            out.append(info)
        out.sort(key=lambda i: i.started_at, reverse=True)
        return out

    async def _refresh_cached_session(
        self, session: AgentSession, session_id: str,
    ) -> None:
        """Best-effort re-sync of a cached handle's status from disk.

        Delegates to :meth:`AgentSession.refresh_from_disk`; swallows any
        I/O error so a transient read failure degrades to the (stale but
        present) cached view rather than raising out of ``get_session``.
        """
        try:
            await session.refresh_from_disk()
        except Exception:  # noqa: BLE001 -- advisory freshness, never fatal
            logger.debug(
                "get_session: refresh_from_disk failed for %s", session_id,
                exc_info=True,
            )

    async def get_session(self, session_id: str) -> AgentSession | None:
        cached = self._sessions.get(session_id)
        if cached is not None:
            # Cross-process / cross-instance freshness: a cached handle holds
            # an in-memory ``SessionInfo`` snapshot that goes stale when the
            # turn ran through a DIFFERENT workspace instance (e.g. a worker
            # process, or a worker-mode workspace cache distinct from the API
            # process's). The authoritative status is committed to
            # ``session.json`` on shared disk by the dispatch terminal
            # transition; re-read it and refresh the cached handle when the
            # cached view is still non-terminal but disk has moved on. Skip
            # the disk read entirely once the cached view is already ENDED
            # (terminal is immutable, so it can never go stale).
            await self._refresh_cached_session(cached, session_id)
            return cached
        # Cross-process rehydration: the session may have been created on a
        # different process (e.g. the API process allocated the slot via
        # start_session; a worker process now needs to build its executor and
        # run the turn). The slot is persisted on shared disk under
        # ``.state/sessions/<sid>/`` (session.json + agent.json), so rebuild
        # the in-memory handle from disk. Returns None when no slot exists.
        async with self._lock:
            # Re-check under the lock in case a concurrent caller rehydrated it.
            cached = self._sessions.get(session_id)
            if cached is not None:
                return cached
            info = await self._state.load_session_info(session_id)
            binding = await self._state.load_agent_binding(session_id)
            if info is None or binding is None:
                return None
            session = AgentSession(
                session_info=info,
                agent_binding=binding,
                state_repo=self._state,
                truncation_store=self._cache,
                workspace_tools=self._tools,
            )
            self._sessions[session_id] = session
            return session

    async def remove_session(self, session_id: str) -> bool:
        """Drop the in-memory handle for ``session_id`` and reap its slot.

        Pops the cached handle and best-effort removes the persisted slot
        under ``.state/sessions/<sid>/`` so a rehydrating ``get_session`` /
        ``list_sessions`` no longer resurrects the deleted session. The reap
        lives here (not in the API handler) so each backend removes its OWN
        persisted slot. Returns ``True`` when a cached entry was removed.
        """
        async with self._lock:
            removed = self._sessions.pop(session_id, None) is not None
            # Best-effort, held under the lock so the pop + reap are atomic
            # w.r.t. a concurrent rehydrate. ignore_errors keeps a slow /
            # failed rmtree from wedging the delete.
            slot = self._state.path / "sessions" / session_id
            await asyncio.to_thread(rooted.rmtree, self._real_root, slot, ignore_errors=True)
            return removed

    async def list_files(
        self,
        path: str = ".",
        *,
        recursive: bool = False,
        max_entries: int | None = None,
        skip_reserved: bool = False,
    ) -> list[FileEntry]:
        target = self._locate(path)
        if not stat.S_ISDIR((await self._stat(target, path)).st_mode):
            raise BadRequestError(f"{path!r} is not a directory")

        reserved = _reserved_rel_paths(self._template) if skip_reserved else ()
        try:
            return await asyncio.to_thread(
                _walk_for_user, target, self._real_root,
                recursive=recursive, max_entries=max_entries, reserved=reserved,
            )
        except PermissionError as exc:
            raise BadRequestError(f"cannot list {path!r}: Permission denied") from exc

    async def read_file(self, path: str) -> bytes:
        return await self._read(path, lambda handle: handle.read())

    async def read_file_from(self, path: str, offset: int) -> bytes:
        def _from(handle: BinaryIO) -> bytes:
            handle.seek(offset)
            return handle.read()

        return await self._read(path, _from)

    async def read_file_tail(self, path: str, max_bytes: int) -> tuple[bytes, bool]:
        """The last ``max_bytes`` of a file and whether that is the whole file."""

        def _tail(handle: BinaryIO) -> tuple[bytes, bool]:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - max_bytes))
            return handle.read(), size <= max_bytes

        return await self._read(path, _tail, not_a_file=NotFoundError)

    async def download_archive(
        self,
        paths: list[str] | None = None,
    ) -> AsyncIterator[bytes]:
        """Stream a tar archive of the requested paths.

        Async generator -- callers iterate with ``async for`` directly.
        """
        if paths is None:
            members = await asyncio.to_thread(self._collect_default_members)
        else:
            members = []
            for p in paths:
                resolved = self._resolve_path(p)
                await self._stat(resolved, p)
                members.append(resolved)

        buf = io.BytesIO()
        # Use a non-streaming tar to keep the implementation simple;
        # the buffer is yielded in chunks afterwards. Acceptable for v1
        # because workspaces are bounded in size; a streaming writer can
        # come later if/when archives grow large.
        await asyncio.to_thread(_build_tar, buf, members, self._real_root)
        buf.seek(0)
        while True:
            chunk = buf.read(_TAR_CHUNK_BYTES)
            if not chunk:
                return
            yield chunk

    async def file_info(self, path: str) -> FileEntry:
        target = self._locate(path)
        info = await self._stat(target, path)
        return _make_file_entry(target, info, self._real_root)

    async def write_file(self, path: str, content: bytes) -> None:
        target = self._resolve_path(path)
        # Refuse writes inside the reserved state / tmp paths so the
        # API can't corrupt the backend's bookkeeping. Before the is_dir
        # check, so the error does not reveal what exists there (A-22).
        self._refuse_reserved(target, path)
        _t0 = time.monotonic()
        try:
            async with self._locks.hold_write(self._scope_key(target), str(target)):
                _waited = time.monotonic() - _t0
                if _waited > _LOCK_WAIT_TRACE_S:
                    logger.debug(
                        "write_file waited %.3fs on busy lock for %r",
                        _waited, path,
                    )
                await asyncio.to_thread(rooted.write, self._real_root, target, content, fsync=True)
        except IsADirectoryError as exc:
            raise BadRequestError(f"{path!r} is a directory; cannot overwrite with file content") from exc
        except FileNotFoundError as exc:
            # The workspace tree was removed underneath us (e.g. a concurrent
            # destroy removed the root dir mid-write). Surface as 404
            # (workspace gone) rather than a generic 400, so a caller racing a
            # destroy sees a clean "not found" instead of a bad-request.
            raise NotFoundError(
                f"cannot write {path!r}: workspace path is unavailable "
                "(the workspace may have been destroyed)"
            ) from exc
        except OSError as exc:
            # Map filesystem-rejection errors (invalid filename chars on
            # Windows, MAX_PATH overflow, etc.) to a clean 4xx instead
            # of letting the OSError leak as 500 /errors/internal.
            raise BadRequestError(
                f"cannot write {path!r}: {exc.strerror or exc}"
            ) from exc

    async def make_dir(self, path: str) -> None:
        target = self._resolve_path(path)
        # Refuse creation inside the reserved state / tmp trees so the API
        # can't shadow the backend's bookkeeping.
        self._refuse_reserved(target, path)
        try:
            await asyncio.to_thread(rooted.makedirs, self._real_root, target, exist_ok=False)
        except FileExistsError as exc:
            raise BadRequestError(f"{path!r} already exists") from exc
        except OSError as exc:
            raise BadRequestError(
                f"cannot create directory {path!r}: {exc.strerror or exc}"
            ) from exc

    async def delete_file(self, path: str, *, recursive: bool = False) -> None:
        # An entry that is itself a symlink is deleted AS A LINK: its target (a directory ``rmtree``'d, a file outside the root) is not touched
        # (review of workspaces, W15). Containment is still judged on where the entry lives.
        target = self._resolve_entry(path)
        # Refuse a reserved path BEFORE the existence check: 404-vs-400
        # would tell a caller whether a .state / .tmp file exists (A-22).
        self._refuse_reserved(target, path)
        self._refuse_holding_reserved(target, path)
        if target == self._real_root:
            raise BadRequestError("refusing to delete workspace root")
        kind = (await self._stat(target, path)).st_mode
        _t0 = time.monotonic()
        async with self._locks.hold_write(self._scope_key(target), str(target)):
            _waited = time.monotonic() - _t0
            if _waited > _LOCK_WAIT_TRACE_S:
                logger.debug(
                    "delete_file waited %.3fs on busy lock for %r", _waited, path,
                )
            try:
                if not stat.S_ISDIR(kind):
                    await asyncio.to_thread(rooted.unlink, self._real_root, target)
                elif recursive:
                    await asyncio.to_thread(rooted.rmtree, self._real_root, target)
                else:
                    await asyncio.to_thread(rooted.rmdir, self._real_root, target)  # empty only
            except rooted.Refused as exc:
                raise BadRequestError(f"{path!r} goes through a link") from exc
            except PermissionError as exc:
                raise BadRequestError(f"cannot delete {path!r}: Permission denied") from exc
            except OSError as exc:
                if stat.S_ISDIR(kind) and not recursive:
                    raise BadRequestError(
                        f"directory {path!r} is not empty; pass recursive=true "
                        f"to delete it and its contents"
                    ) from exc
                raise

    async def move_file(self, src: str, dst: str) -> None:
        """Move / rename ``src`` to ``dst`` within the workspace.

        Mirrors :meth:`delete_file`'s safety envelope (root-relative,
        no reserved-tree escapes, no clobber, no dir-into-itself) — see the
        ABC docstring. A rename, so a rename and a cross-directory move share
        one primitive.
        """
        # A symlink endpoint is the link, not its target (review of workspaces, W15): a link moves as a link, and a link at ``dst`` is a taken name.
        src_target = self._resolve_entry(src)
        dst_target = self._resolve_entry(dst)
        # Both endpoints must stay outside the reserved .state / .tmp trees so
        # the API can't shuffle the backend's bookkeeping around. Refused
        # BEFORE the existence check, or 404-vs-400 tells a caller whether a
        # reserved file exists (A-22).
        self._refuse_reserved(src_target, src)
        self._refuse_reserved(dst_target, dst)
        self._refuse_holding_reserved(src_target, src)
        self._refuse_holding_reserved(dst_target, dst)
        if src_target == self._real_root:
            raise BadRequestError("refusing to move workspace root")
        kind = (await self._stat(src_target, src)).st_mode
        try:
            taken = await asyncio.to_thread(rooted.lstat, self._real_root, dst_target)
        except rooted.Refused as exc:
            raise BadRequestError(f"{dst!r} goes through a link") from exc
        except PermissionError as exc:
            raise BadRequestError(f"cannot move to {dst!r}: Permission denied") from exc
        if taken is not None:
            raise ConflictError(
                f"{dst!r} already exists; refusing to overwrite it"
            )
        # A directory may not be moved onto itself or into one of its own
        # descendants (that would orphan the subtree). dst_target need not
        # exist for this pure-path check.
        if stat.S_ISDIR(kind) and dst_target.is_relative_to(src_target):
            raise BadRequestError(
                f"cannot move directory {src!r} into itself or a "
                f"descendant ({dst!r})"
            )
        # A move is a Tier-A writer across TWO directories, so it takes the
        # scope locks for BOTH endpoints (via hold_multi), not just path
        # locks -- otherwise a move into dir D would fail to serialize with a
        # same-dir exec / write. hold_multi acquires sorted scope locks THEN
        # sorted path locks (same global order as hold_write), so it is
        # deadlock-free against every other holder. In strict mode both scope
        # keys collapse to the root and the set de-dupes to one lock.
        scopes = [self._scope_key(src_target), self._scope_key(dst_target)]
        _t0 = time.monotonic()
        try:
            async with self._locks.hold_multi(
                scopes, [str(src_target), str(dst_target)]
            ):
                _waited = time.monotonic() - _t0
                if _waited > _LOCK_WAIT_TRACE_S:
                    logger.debug(
                        "move_file waited %.3fs on busy lock for %r -> %r",
                        _waited, src, dst,
                    )
                await asyncio.to_thread(rooted.rename, self._real_root, src_target, dst_target)
        except OSError as exc:
            raise BadRequestError(
                f"cannot move {src!r} to {dst!r}: {exc.strerror or exc}"
            ) from exc

    async def log(self, *, limit: int = 50, with_files: bool = False) -> list[CommitInfo]:
        try:
            return await self._state.history(limit=limit, with_files=with_files)
        except (OSError, _GitCommandError) as exc:
            # Either the workspace .state directory disappeared
            # mid-read (race with destroy) or git refused to read a
            # partial state. Map to NotFound so the API returns a
            # clean 404 instead of leaking 500 /errors/internal.
            raise NotFoundError(
                f"workspace log unavailable (state repo missing): {exc}"
            ) from exc

    async def status(self) -> WorkspaceStatus:
        if await asyncio.to_thread(self._root.exists):
            return WorkspaceStatus(state="ready", backend="local")
        return WorkspaceStatus(state="destroyed", backend="local")

    async def ping(self) -> bool:
        """In-proc liveness probe: True iff the workspace root still exists.

        No transport involved — the local backend keeps the workspace
        on disk, so root existence is the only meaningful health signal.
        """
        return await asyncio.to_thread(self._root.exists)

    async def diagnostic_exec(
        self,
        command: str | Sequence[str],
        *,
        timeout_seconds: float = 5.0,
    ) -> WorkspaceDiagnosticResult:
        """Run ``command`` as a plain program (``asyncio.create_subprocess_exec``, NO shell) rooted at the workspace path.

        A string is split with ``shlex`` into an argv list; anything a shell would act on (``; & | < > ` $ ( ) \\``, a
        line break) is refused with a ``ValueError`` (:class:`primer.workspace.diagnostic.DiagnosticCommandError`) instead
        of being passed on. The program sees PATH and the workspace's own env only, never the primer process's
        environment. The route restricts WHICH program may run; this method refuses shell syntax whatever the caller
        allows. On timeout the process is killed and the result is returned with ``exit_code=-1``.
        """
        import os
        import signal

        from primer.workspace.diagnostic import parse_diagnostic_command

        argv = parse_diagnostic_command(command)
        program = argv[0]
        start = time.perf_counter()
        # Place the process and its descendants in a new process group so we
        # can kill the whole tree on timeout.
        kwargs: dict = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True
        # The workspace's template env (``self._env`` is already secret-resolved, a plain ``dict[str, str]``) over a
        # minimal base: PATH only. Merging ``os.environ`` here let a diagnostic command read the primer process's secrets.
        proc_env = {"PATH": os.environ.get("PATH") or os.defpath, **self._env}
        # A non-privileged workspace's diagnostic runs in the same sandbox as its commands.
        if confinement_applies(self._template):
            policy = current_policy()
            try:
                argv = confine(
                    argv,
                    workspace_root=self._real_root,
                    policy=policy,
                    shell=False,
                    state_path=self._template.state_path,
                    env=proc_env,
                )
                await asyncio.to_thread(prepare_workspace, self._real_root, policy)
            except ExecUnavailable as exc:
                raise BadRequestError(str(exc)) from exc
            proc_env = confined_env(proc_env, workspace_root=self._real_root, policy=policy)
        try:
            proc = await start_to_the_end(asyncio.create_subprocess_exec(
                *argv,
                cwd=str(self._real_root),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env,
                **kwargs,
            ))
        except (FileNotFoundError, PermissionError, NotADirectoryError) as exc:
            # What a shell reports for a program it cannot run (127: not found, 126: not executable).
            missing = isinstance(exc, FileNotFoundError)
            return WorkspaceDiagnosticResult(
                stdout="",
                stderr=f"{program}: {'command not found' if missing else 'cannot execute'}\n",
                exit_code=127 if missing else 126,
                duration_seconds=time.perf_counter() - start,
            )
        finished = False
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_seconds,
            )
            finished = True
            exit_code = proc.returncode if proc.returncode is not None else -1
            duration = time.perf_counter() - start
        except TimeoutError:
            # Capture the timeout boundary BEFORE we wait on the kill —
            # the duration field reports the deadline, not the cleanup.
            duration = time.perf_counter() - start
            if os.name == "posix":
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
            else:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            # Best-effort drain of whatever was already in the pipes so
            # the asyncio transport can be cleaned up. Cap at 1s so we
            # don't block on a misbehaving child.
            try:
                stdout_b, stderr_b = await asyncio.wait_for(
                    proc.communicate(), timeout=1.0,
                )
            except Exception:  # noqa: BLE001
                stdout_b, stderr_b = b"", b""
            exit_code = -1
        finally:
            # A cancel, the timeout, anything but the command finishing: kill the whole group, as ``exec`` does. A job
            # that a finished command left behind is left alone.
            if not finished:
                await kill_process_group(proc)
        return WorkspaceDiagnosticResult(
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
            exit_code=exit_code,
            duration_seconds=duration,
        )

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        """Append ``line`` to the session's log, to its ACTIVE segment (``messages.jsonl`` until the log has rotated).

        Directory: ``<root>/<template.state_path>/sessions/<session_id>/``

        Uses ``open(path, 'ab')`` for an O_APPEND write, which is atomically
        safe at the OS level for all callers within this process (different
        sessions write to different files) and for single-session sequential
        writers. The trailing newline is enforced here so callers don't need
        to track it.
        """
        if not line:
            return
        if not line.endswith(b"\n"):
            line = line + b"\n"

        slot = self._real_root / self._template.state_path / "sessions" / session_id

        def _append() -> None:
            # The active segment is resolved afresh at every append, under the session's cross-process lock (the one ``LocalStateRepo.commit`` holds
            # around resolve + rotate + append), so a row never lands in a segment a commit has just closed. An event row never rotates the log.
            from primer.workspace.local import state as log_state

            with log_state.log_slot_lock(self._real_root, slot):
                rooted.append(self._real_root, slot / log_state.active_log_name(self._real_root, slot), line)

        # Serialise against this session's messages.jsonl read->rewrite
        # windows (AgentSession.append_instruction, the executor's turn
        # persist) so this O_APPEND event row cannot land in one of those
        # gaps and be truncated by the rewrite. The lock is keyed by
        # session id, so a flush for one session never waits on another
        # session's commit.
        # (locked_for_write tells the message writer when the lock was taken: its write bound starts there, not while a
        # turn persist holds the lock.)
        async with locked_for_write(self._state.messages_lock(session_id)):
            await asyncio.to_thread(_append)

    async def append_state_line(self, relative_path: str, line: bytes) -> None:
        """Append ``line`` to ``<root>/<relative_path>``.

        Path is constrained to live under the workspace root and no link on
        it is followed (:meth:`_own_path`). An O_APPEND write, which is
        atomic at the OS level for distinct files; concurrent callers writing
        to the SAME path are not expected (the turn-log writer is per-session
        / per-node) but the append would still interleave at the line level.
        """
        if not line:
            return
        if not line.endswith(b"\n"):
            line = line + b"\n"

        candidate = self._own_path(relative_path)

        def _append() -> None:
            try:
                rooted.append(self._real_root, candidate, line)
            except rooted.Refused as exc:
                raise BadRequestError(exc.strerror) from exc

        _t0 = time.monotonic()
        async with self._locks.hold_write(
            self._scope_key(candidate), str(candidate)
        ):
            _waited = time.monotonic() - _t0
            if _waited > _LOCK_WAIT_TRACE_S:
                logger.debug(
                    "append_state_line waited %.3fs on busy lock for %r",
                    _waited, relative_path,
                )
            await asyncio.to_thread(_append)

    async def write_state_file(self, relative_path: str, content: bytes) -> None:
        """Overwrite ``<root>/<relative_path>`` (root-contained).

        The privileged, guard-free sibling of :meth:`append_state_line`: mount
        bookkeeping (``.state/mounts.json``) lives inside the reserved ``.state``
        tree that the public :meth:`write_file` refuses to mutate, so it needs
        an overwrite that bypasses ``_refuse_reserved`` while still staying
        within the workspace root.
        """
        candidate = self._own_path(relative_path)
        try:
            await asyncio.to_thread(rooted.write, self._real_root, candidate, content)
        except rooted.Refused as exc:
            raise BadRequestError(exc.strerror) from exc

    async def aclose(self) -> None:
        """Release this handle: forget the cached session handles. Ends NO session.

        Closing a handle is a PROCESS event (API or worker shutdown, a workspace-provider invalidate), not a statement about the sessions
        on it: the durable row is untouched by it, so ending their slots here left a parked or running session with a dead
        ``session.json`` (a wake raised ``ConflictError``, a reclaimed turn refused to run). A fresh handle reads each slot as it was.
        :meth:`end_all_sessions` is the call for a workspace that is going away (architecture review A-24).
        """
        task, self._cleanup_task = self._cleanup_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self._lock:
            self._sessions.clear()

    async def end_all_sessions(self) -> None:
        """End every cached session that is not already ENDED (as ``completed``). For a workspace that is being destroyed.

        One session that cannot be ended (its state repo is already broken) is logged and does not stop the rest, as the sandbox
        variant does.
        """
        async with self._lock:
            for session in list(self._sessions.values()):
                try:
                    await session.aclose()
                except ConflictError:
                    # already ended; fine
                    pass
                except Exception as exc:  # noqa: BLE001 - one broken session must not stop the others from being ended
                    logger.warning(
                        "LocalWorkspace: aclose on session failed",
                        extra={"workspace_id": self.id, "session_id": session.session_id, "error": str(exc)},
                    )

    def _reserved_tree_of_resolved(self, resolved: Path) -> str | None:
        return reserved_tree_of_resolved(
            self._real_root,
            (self._template.state_path, self._template.tmp_path),
            resolved,
        )

    def reserved_tree_of(self, path: str) -> str | None:
        """The reserved tree (``state_path`` / ``tmp_path``) ``path`` lands in
        when :meth:`read_file` resolves it (absolute paths inside the root,
        ``..`` and symlinks included), else ``None``. Raises
        ``BadRequestError`` on an escape, like the readers. Used by the raw
        file routes and tools to refuse non-admins (A-22)."""
        return self._reserved_tree_of_resolved(self._resolve_path(path))

    def _refuse_reserved(self, resolved: Path, original: str) -> None:
        """Block writes / deletes inside ``.state`` and ``.tmp``."""
        reserved_name = self._reserved_tree_of_resolved(resolved)
        if reserved_name is not None:
            raise BadRequestError(
                f"refusing to mutate path inside reserved tree {reserved_name!r}: "
                f"{original!r}"
            )

    def _refuse_holding_reserved(self, target: Path, original: str) -> None:
        """Refuse to delete or move a folder that holds a reserved tree (a ``state_path`` or ``tmp_path`` nested in it)."""
        root_resolved = self._real_root
        if target == root_resolved:
            return  # refused on its own, in its own words
        for name in (self._template.state_path, self._template.tmp_path):
            for folder in state_folders(root_resolved, name)[:-1]:
                with contextlib.suppress(OSError):
                    if os.path.samefile(folder, target):
                        raise BadRequestError(
                            f"refusing to mutate path holding the reserved tree {name!r}: {original!r}"
                        )

    # ---- internals ------------------------------------------------------

    def _scope_key(self, target: Path) -> str:
        """Tier-A/Tier-B scope key for a (resolved) target path.

        The file's parent directory, or the workspace root when the template
        opts into strict write-locking. MUST be derived IDENTICALLY here and
        in the write / edit / exec tools (which use ``str(target.parent)`` /
        ``str(cwd)`` resp.) so a tool write to ``<D>/x`` and an exec with
        workdir ``<D>`` share the SAME scope-lock string and serialize.
        ``target`` is expected to be an already-``resolve()``d path.
        """
        if self._template.strict_write_locking:
            return str(self._real_root)
        return str(target.parent)

    def _resolve_path(self, path: str) -> Path:
        if not path:
            raise BadRequestError("path must be non-empty")
        if "\x00" in path:
            raise BadRequestError("path contains a null byte")
        root_resolved = self._real_root
        candidate = (root_resolved / path).resolve()
        try:
            candidate.relative_to(root_resolved)
        except ValueError as exc:
            raise BadRequestError(
                f"path resolves outside workspace: {path!r}"
            ) from exc
        return candidate

    def _locate(self, path: str) -> Path:
        """What a read of ``path`` opens: resolved and contained in the user's part of the workspace, as written inside
        the reserved trees, where no link is followed."""
        resolved = self._resolve_path(path)
        written = self._own_path(path).relative_to(self._real_root).as_posix()
        if any(written == tree or written.startswith(tree + "/") for tree in _reserved_rel_paths(self._template)):
            return self._own_path(path)
        return resolved

    async def _stat(self, target: Path, path: str) -> os.stat_result:
        """The stat of a located entry; ``NotFoundError`` when there is none."""
        try:
            info = await asyncio.to_thread(rooted.lstat, self._real_root, target)
        except rooted.Refused as exc:
            raise BadRequestError(f"{path!r} goes through a link") from exc
        except PermissionError as exc:
            raise BadRequestError(f"cannot access {path!r}: Permission denied") from exc
        if info is None:
            raise NotFoundError(f"{path!r} not found")
        return info

    async def _read(
        self, path: str, take: Callable[[BinaryIO], _T], *, not_a_file: type[Exception] = BadRequestError,
    ) -> _T:
        """``take`` applied to the regular file ``path`` names, opened without following a link."""
        target = self._locate(path)

        def _open_and_take() -> _T:
            info = rooted.lstat(self._real_root, target)
            if info is not None and not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                # The caller reports this one. The open below still refuses whatever takes the file's place.
                raise not_a_file(f"{path!r} is not a file")
            with rooted.open_read(self._real_root, target) as handle:
                return take(handle)

        try:
            return await asyncio.to_thread(_open_and_take)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise NotFoundError(f"{path!r} not found") from exc
        except (IsADirectoryError, rooted.Refused) as exc:
            raise not_a_file(f"{path!r} is not a file") from exc
        except OSError as exc:
            raise BadRequestError(f"cannot read {path!r}: {exc.strerror or exc}") from exc

    def _own_path(self, relative_path: str) -> Path:
        """A path of the server's own below the root, as written: nothing is resolved, so the helper meets every link."""
        root = self._real_root
        candidate = Path(os.path.normpath(root / relative_path))
        if not candidate.is_relative_to(root):
            raise BadRequestError(f"path resolves outside workspace: {relative_path!r}")
        return candidate

    def _resolve_entry(self, path: str) -> Path:
        """The filesystem entry ``path`` names, for an operation on the entry itself (delete, move).

        Like :meth:`_resolve_path` (root-relative, no escaping the root), except that when the final component is a symlink the entry is the LINK:
        the directory it lives in is resolved and contained, the link's own target is neither followed nor judged.
        """
        if not path:
            raise BadRequestError("path must be non-empty")
        if "\x00" in path:
            raise BadRequestError("path contains a null byte")
        root_resolved = self._real_root
        lexical = Path(os.path.normpath(root_resolved / path))
        if lexical.name in ("", ".", "..") or lexical == root_resolved:
            return self._resolve_path(path)
        entry = lexical.parent.resolve() / lexical.name
        if not os.path.islink(entry):  # unlike Path.is_symlink, never raises; the operation reports a refusal
            return self._resolve_path(path)
        try:
            entry.parent.relative_to(root_resolved)
        except ValueError as exc:
            raise BadRequestError(f"path resolves outside workspace: {path!r}") from exc
        return entry

    def _collect_default_members(self) -> list[Path]:
        """Top-level entries under root EXCEPT .state/ and .tmp/."""
        skip = {self._template.state_path, self._template.tmp_path}
        root = self._real_root
        return [root / name for name, _ in sorted(rooted.listdir(root, root)) if name not in skip]


# ===========================================================================
# File-entry helpers
# ===========================================================================


def _make_file_entry(target: Path, info: os.stat_result, root: Path) -> FileEntry:
    """One :class:`FileEntry` for ``target`` (below the resolved ``root``) from its own stat."""
    kind, size = "file", info.st_size
    if stat.S_ISLNK(info.st_mode):
        kind, size = "symlink", 0
    elif stat.S_ISDIR(info.st_mode):
        kind, size = "dir", 0
    return FileEntry(
        path=target.relative_to(root).as_posix(),
        kind=kind,  # type: ignore[arg-type]
        size_bytes=size,
        modified_at=datetime.fromtimestamp(info.st_mtime, tz=timezone.utc),
    )


def reserved_tree_of_resolved(
    root: Path, reserved_names, resolved: Path
) -> str | None:
    """The reserved tree ``resolved`` lands in, or ``None``.

    ONE membership check for the reserved trees (the template's
    ``state_path`` / ``tmp_path``): a path is reserved when it resolves
    inside one of them. ``reserved_names`` are root-relative paths. Used
    by the workspace's own mutations (``_refuse_reserved``) AND by the
    agent-facing write / edit tools, which resolve the agent's path the
    same way before asking this.
    """
    root_resolved = root.resolve()
    # A link handed in is an entry to delete or move (``_resolve_entry``): where it lives counts, not where it leads.
    if os.path.islink(resolved):
        resolved = resolved.parent
    for reserved_name in reserved_names:
        if reserved_name and inside_tree(root_resolved, reserved_name, resolved):
            return reserved_name
    return None


def _reserved_rel_paths(template) -> tuple[str, ...]:
    """The reserved trees (``state_path``, ``tmp_path``) as root-relative POSIX paths."""
    import posixpath

    return tuple(
        posixpath.normpath(str(raw).replace("\\", "/")).strip("/")
        for raw in (template.state_path, template.tmp_path)
        if raw
    )


def _walk_entries(
    root: Path, target: Path, *, recursive: bool, reserved: tuple[str, ...],
) -> Iterator[tuple[Path, os.stat_result]]:
    """The entries under ``target`` with their own stat, lazily (a cap stops the walk): a link is listed, never entered,
    and the ``reserved`` trees (root-relative) are neither yielded nor entered. A folder that is gone lists nothing and one
    below ``target`` that may not be read shows by name only; ``target`` itself raises PermissionError."""
    stack = [target]
    while stack:
        directory = stack.pop()
        try:
            children = sorted(rooted.listdir(root, directory), key=lambda child: child[0])
        except PermissionError:
            if directory == target:
                raise  # the folder that was asked for: the caller says so
            continue
        except OSError:
            continue
        for name, info in children:
            child = directory / name
            if child.relative_to(root).as_posix() in reserved:
                continue
            yield child, info
            if recursive and stat.S_ISDIR(info.st_mode):
                stack.append(child)


def _walk_for_user(
    target: Path,
    root: Path,
    *,
    recursive: bool,
    max_entries: int | None = None,
    reserved: tuple[str, ...] = (),
) -> list[FileEntry]:
    # A directory that disappears between the check and this walk lists as empty (concurrent PUT/DELETE): callers can
    # re-check existence with /files/info if they need to tell "empty" from "gone". The cap stops the walk itself, not
    # only the result, so a workspace with a large tree costs no more than the caller asked for.
    walk = _walk_entries(root, target, recursive=recursive, reserved=reserved if recursive else ())
    if recursive and max_entries is not None:
        walk = itertools.islice(walk, max_entries)
    out = [_make_file_entry(entry, info, root) for entry, info in walk]
    if recursive:
        out.sort(key=lambda fe: fe.path)
    return out


def _build_tar(buf: io.BytesIO, members: list[Path], root: Path) -> None:
    with tarfile.open(fileobj=buf, mode="w") as tf, rooted.LastFolder(root) as files:
        for member in members:
            _add_to_tar(tf, files, root, member, member.relative_to(root).as_posix())


def _add_to_tar(tf: tarfile.TarFile, files: rooted.LastFolder, root: Path, path: Path, arcname: str) -> None:
    """Add ``path`` and what is under it as it is on disk: a link as a link, a file's bytes through the helper (never
    through a link), nothing for a special file or an entry gone meanwhile."""
    try:
        info = files.lstat(path)
        if info is None:
            return
        if stat.S_ISREG(info.st_mode):
            with files.open_read(path) as handle:
                tf.addfile(tf.gettarinfo(arcname=arcname, fileobj=handle), handle)
            return
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            return
        entry = tarfile.TarInfo(arcname)
        entry.mode, entry.mtime = stat.S_IMODE(info.st_mode), info.st_mtime
        entry.uid, entry.gid = info.st_uid, info.st_gid
        if stat.S_ISLNK(info.st_mode):
            entry.type, entry.linkname = tarfile.SYMTYPE, rooted.readlink(root, path)
            tf.addfile(entry)
            return
        entry.type = tarfile.DIRTYPE
        tf.addfile(entry)
        names = sorted(name for name, _ in rooted.listdir(root, path))
    except (FileNotFoundError, rooted.Refused):
        return  # removed, or swapped for a link, while the archive was built: nothing from elsewhere goes in
    for name in names:
        _add_to_tar(tf, files, root, path / name, f"{arcname}/{name}")


__all__ = ["LocalWorkspace"]
