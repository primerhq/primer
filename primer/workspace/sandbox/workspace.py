"""The :class:`Workspace` of the container and Kubernetes backends: file and exec operations go to a
:class:`Sandbox`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import stat
import time
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import TYPE_CHECKING, Literal

from primer.coordinator.outage import until_reachable, without_waiting
from primer.int.sandbox import FileStat, Sandbox
from primer.int.workspace import STREAM_CHUNK, Workspace
from primer.model.except_ import BadRequestError, ConflictError, NotFoundError
from primer.model.workspace_session import (
    AgentBinding,
    SessionInfo,
    SessionStatus,
)
from primer.model.workspace import (
    FileEntry,
    WorkspaceDiagnosticResult,
    WorkspaceRuntimeMeta,
    WorkspaceStatus,
    WorkspaceTemplate,
)
from primer.session.write_clock import locked_for_write
from primer.storage._locking import drain_cleanup
from primer.workspace.runtime.runtime_client import ConnectionLost
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError
from primer.workspace.sandbox.browser import SandboxBrowser, exec_tool
from primer.workspace.sandbox.cache import SandboxTruncationStore
from primer.workspace.sandbox.state import SandboxStateRepo
from primer.workspace.sandbox.tools import (
    SandboxEdit,
    SandboxGlob,
    SandboxGrep,
    SandboxLs,
    SandboxRead,
    SandboxWrite,
)
from primer.workspace.segments import LOG_NAME, ordered
from primer.workspace.session import AgentSession
from primer.workspace.tool import WorkspaceTool


if TYPE_CHECKING:
    from primer.model.workspace import CommitInfo


logger = logging.getLogger(__name__)


def _generate_session_id() -> str:
    return f"sess-{uuid.uuid4().hex[:16]}"


_INSPECT_TO_STATUS: dict[str, str] = {
    "running": "ready",
    "created": "starting",
    "stopped": "stopped",
    "exited": "stopped",
    "failed": "unreachable",
    "unknown": "unreachable",
}


# How long a listing reuses the last session-id list, and how long an id without a slot is left alone.
_SESSION_IDS_TTL_SECONDS = 5.0
_SLOTLESS_TTL_SECONDS = 300.0


async def _pieces(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """The same bytes in pieces of ``STREAM_CHUNK``; the last may be shorter, and there is always one."""
    held = bytearray()
    async for chunk in chunks:
        held += chunk
        while len(held) > STREAM_CHUNK:
            yield bytes(held[:STREAM_CHUNK])
            del held[:STREAM_CHUNK]
    yield bytes(held)


_DISCARD_SECONDS = 5.0


@contextlib.contextmanager
def _said_by_the_runtime(doing: str) -> Iterator[None]:
    """A refusal of the runtime (no permission, disk full) as an error the caller reads. A lost connection stays what it is."""
    try:
        yield
    except ConnectionLost:
        raise
    except RuntimeOpError as exc:
        raise BadRequestError(f"cannot {doing}: {exc.message}") from exc


class SandboxWorkspace(SandboxBrowser, Workspace):
    """Workspace backed by a :class:`Sandbox`. Shared by Container + K8s."""

    def __init__(
        self,
        *,
        workspace_id: str,
        template: WorkspaceTemplate,
        sandbox: Sandbox,
        state_repo: SandboxStateRepo,
        truncation_store: SandboxTruncationStore,
        tools: list[WorkspaceTool],
        backend_kind: Literal["local", "container", "kubernetes"],
        runtime_meta: WorkspaceRuntimeMeta,
        workspace_root: str = "/workspace",
    ) -> None:
        self._workspace_id = workspace_id
        self._template = template
        self._sandbox = sandbox
        self._state_repo = state_repo
        self._cache = truncation_store
        self._tools = tools
        self._backend_kind = backend_kind
        self._runtime_meta = runtime_meta
        self._workspace_root = workspace_root.rstrip("/")
        self._sessions: dict[str, AgentSession] = {}
        self._lock = asyncio.Lock()
        # A session listing costs a history read and two RPCs per id, so the id list is reused for a few seconds and a
        # slotless (deleted) id is not asked about again for a while.
        self._ids_cache: tuple[float, list[str]] | None = None
        self._slotless_until: dict[str, float] = {}

    @classmethod
    async def materialise(
        cls,
        *,
        workspace_id: str,
        template: WorkspaceTemplate,
        sandbox: Sandbox,
        backend_kind: Literal["local", "container", "kubernetes"],
        runtime_meta: WorkspaceRuntimeMeta,
        workspace_root: str = "/workspace",
    ) -> "SandboxWorkspace":
        """Build the in-sandbox state repo + cache + tools and return a
        ready :class:`SandboxWorkspace`."""
        state_repo = SandboxStateRepo(
            sandbox,
            state_path=f"{workspace_root}/{template.state_path}",
            workspace_id=workspace_id,
        )
        await state_repo.initialize()
        cache = SandboxTruncationStore(
            sandbox, root=f"{workspace_root}/{template.tmp_path}",
        )
        tools: list[WorkspaceTool] = [
            SandboxLs(sandbox, workspace_root=workspace_root),
            SandboxRead(sandbox, workspace_root=workspace_root),
            SandboxWrite(sandbox, workspace_root=workspace_root),
            SandboxEdit(sandbox, workspace_root=workspace_root),
            SandboxGlob(sandbox, workspace_root=workspace_root),
            SandboxGrep(
                sandbox, workspace_root=workspace_root,
                reserved_trees=(template.state_path, template.tmp_path),
            ),
            exec_tool(sandbox, workspace_root, template, backend_kind),
        ]
        return cls(
            workspace_id=workspace_id,
            template=template,
            sandbox=sandbox,
            state_repo=state_repo,
            truncation_store=cache,
            tools=tools,
            backend_kind=backend_kind,
            runtime_meta=runtime_meta,
            workspace_root=workspace_root,
        )

    # ---- Workspace ABC --------------------------------------------------

    @property
    def id(self) -> str:
        return self._workspace_id

    @property
    def template(self) -> WorkspaceTemplate:
        return self._template

    @property
    def runtime_meta(self) -> WorkspaceRuntimeMeta:
        return self._runtime_meta

    @property
    def gone(self) -> bool:
        """The sandbox's ``gone`` flag (True once its runtime client dropped on a 404 handshake); the cache evicts such
        a workspace.
        """
        return bool(getattr(self._sandbox, "gone", False))

    @property
    def sandbox(self) -> Sandbox:
        """The underlying :class:`Sandbox`, for backend teardown."""
        return self._sandbox

    @property
    def state_repo(self) -> SandboxStateRepo:
        """The sandbox-backed state repo (the ABC default is ``None``)."""
        return self._state_repo

    def get_tools(self) -> list[WorkspaceTool]:
        return list(self._tools)

    @contextlib.asynccontextmanager
    async def _locked(self) -> AsyncIterator[None]:
        """``_lock``. Every session of the workspace needs it, so nothing waits for an outage while it holds it."""
        async with self._lock:
            with without_waiting():
                yield

    async def start_session(
        self,
        agent_binding: AgentBinding,
        *,
        id: str | None = None,
        instructions: str | None = None,
        parent_session_id: str | None = None,
        name: str | None = None,
    ) -> AgentSession:
        async with self._locked():
            if id is not None and id in self._sessions:
                raise ConflictError(f"session {id!r} already exists on this workspace")
            session_id = id if id is not None else _generate_session_id()
            session = await AgentSession.start(
                session_id=session_id,
                workspace_id=self._workspace_id,
                agent_binding=agent_binding,
                state_repo=self._state_repo,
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
        # Sessions made by another process or before a restart are rebuilt from the state repo's commit history first.
        await self._rehydrate_all_sessions()
        out: list[SessionInfo] = []
        for session in self._sessions.values():
            info = await session.info()
            if agent_id is not None and info.agent_id != agent_id:
                continue
            if status is not None and info.status != status:
                continue
            out.append(info)
        out.sort(key=lambda i: i.started_at, reverse=True)
        return out

    async def get_session(self, session_id: str) -> AgentSession | None:
        cached = self._sessions.get(session_id)
        if cached is not None:
            return cached
        # Another process, or an earlier run, may have created the session: rebuild it from its slot (None when there is
        # none).
        return await until_reachable(lambda: self._rebuild_session(session_id))

    async def _rebuild_session(self, session_id: str) -> AgentSession | None:
        async with self._locked():
            # Re-check under the lock in case a concurrent caller rehydrated.
            cached = self._sessions.get(session_id)
            if cached is not None:
                return cached
            return await self._rehydrate_locked(session_id)

    async def remove_session(self, session_id: str) -> bool:
        """Drop the cached handle and remove the slot from the pod's state repo, so a rehydrating read cannot bring it
        back.

        True when a cached entry was removed.
        """
        async with self._lock:
            removed = self._sessions.pop(session_id, None) is not None
        self._ids_cache = None
        # Outside the lock and best-effort: a runtime round-trip must not wedge the registry or fail the delete.
        try:
            await self._state_repo.delete_session(session_id)
        except Exception:  # noqa: BLE001
            logger.debug(
                "SandboxWorkspace.remove_session: slot reap failed for %s",
                session_id,
                exc_info=True,
            )
        return removed

    async def _build_session(self, session_id: str) -> AgentSession | None:
        """Rebuild one session handle from persisted state (two runtime RPCs; needs no lock). ``None`` when no slot is persisted."""
        info = await self._state_repo.load_session_info(session_id)
        binding = await self._state_repo.load_agent_binding(session_id)
        if info is None or binding is None:
            return None
        return AgentSession(
            session_info=info,
            agent_binding=binding,
            state_repo=self._state_repo,
            truncation_store=self._cache,
            workspace_tools=self._tools,
        )

    async def _rehydrate_locked(self, session_id: str) -> AgentSession | None:
        """Rebuild one session handle from persisted state. Caller holds
        ``self._lock``. Returns ``None`` when no slot is persisted."""
        session = await self._build_session(session_id)
        if session is not None:
            self._sessions[session_id] = session
        return session

    async def _rehydrate_all_sessions(self) -> None:
        """Rebuild a handle for every persisted session not cached; a slot that cannot be read (mid-write) is
        skipped.
        """
        now = time.monotonic()
        if self._ids_cache is not None and self._ids_cache[0] > now:
            session_ids = self._ids_cache[1]
        else:
            try:
                session_ids = await self._state_repo.list_session_ids()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "SandboxWorkspace: list_session_ids failed during rehydrate",
                    extra={"workspace_id": self._workspace_id, "error": str(exc)},
                )
                return
            self._ids_cache = (now + _SESSION_IDS_TTL_SECONDS, session_ids)
        # The runtime round-trips happen OUTSIDE the lock: a slow runtime must not stall every other call on this workspace.
        built: dict[str, AgentSession] = {}
        for sid in session_ids:
            if sid in self._sessions or self._slotless_until.get(sid, 0.0) > now:
                continue
            try:
                session = await self._build_session(sid)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "SandboxWorkspace: skipping unrehydratable session",
                    extra={"workspace_id": self._workspace_id, "session_id": sid, "error": str(exc)},
                )
                continue
            if session is None:
                self._slotless_until[sid] = now + _SLOTLESS_TTL_SECONDS
            else:
                built[sid] = session
        if built:
            async with self._lock:
                for sid, session in built.items():
                    self._sessions.setdefault(sid, session)

    # ---- File browsing for users ----------------------------------------

    def _resolve_path(self, path: str) -> str:
        if not path:
            raise BadRequestError("path must be non-empty")
        if "\x00" in path:
            raise BadRequestError("path contains a null byte")
        if path == "." or path == "":
            return self._workspace_root
        parts: list[str] = []
        for part in path.replace("\\", "/").split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if not parts:
                    raise BadRequestError(f"path resolves outside workspace: {path!r}")
                parts.pop()
            else:
                parts.append(part)
        return f"{self._workspace_root}/{'/'.join(parts)}" if parts else self._workspace_root

    def reserved_tree_of(self, path: str) -> str | None:
        """The reserved tree ``path`` lands in as :meth:`_resolve_path` resolves it, else ``None``; ``BadRequestError``
        on an escape.
        """
        resolved = self._resolve_path(path)
        prefix = self._workspace_root.rstrip("/") + "/"
        rel = resolved[len(prefix):] if resolved.startswith(prefix) else ""
        return self._reserved_tree_at(rel)

    def _reserved_tree_at(self, rel: str) -> str | None:
        """The reserved tree the workspace-relative *rel* is in. Letter case does not count: a joined Mac or Windows
        machine opens ``.state`` as ``.STATE`` too."""
        rel = rel.casefold()
        for r in (self._template.state_path, self._template.tmp_path):
            tree = r.replace("\\", "/").strip("/").casefold()
            if rel == tree or rel.startswith(f"{tree}/"):
                return r
        return None

    async def reserved_tree_of_resolved(self, path: str) -> str | None:
        """The reserved tree ``path`` reaches once the RUNTIME resolves it (links followed), else ``None``.

        The string check alone misses a link into the state tree.
        """
        resolved = await self._resolved(path)
        return None if resolved is None else self._reserved_tree_at(resolved)

    async def _resolved(self, path: str) -> str | None:
        """``path`` below the root, once the RUNTIME resolves it, whether or not it exists. ``None`` outside the workspace, which
        the runtime itself refuses. An older runtime cannot say where a link to nothing leads, and it counts as a new file.
        """
        probe = self._resolve_path(path)
        resolve = getattr(self._sandbox, "resolve", None)
        real = await resolve(probe) if resolve is not None else None
        if real is not None:
            return await self._below_root(real)
        rest: list[str] = []
        while True:
            info = await self._sandbox.stat(probe)
            if info is not None:
                break
            if probe == self._workspace_root or "/" not in probe:
                return None
            probe, _, leaf = probe.rpartition("/")
            rest.insert(0, leaf)
        found = await self._below_root(info.path)
        return None if found is None else "/".join(part for part in [found, *rest] if part)

    async def _below_root(self, real: str) -> str | None:
        """What the runtime resolved a path to, below the root: empty for the root itself, ``None`` outside."""
        root = self._workspace_root.rstrip("/")
        if real.startswith("/") and not f"{real}/".startswith(f"{root}/"):
            # The root can be a link itself, and the runtime answers from where that leads.
            top = await self._sandbox.stat(self._workspace_root)
            root = top.path.rstrip("/") if top is not None else root
        if real in (root, "", "."):
            return ""
        if real.startswith(root + "/"):
            return real[len(root) + 1:]
        return None if real.startswith("/") else real.strip("/")

    async def _refuse_reserved_resolved(self, path: str) -> str:
        """:meth:`_refuse_reserved` for the path as the runtime resolves it (a symlink into a reserved tree is refused too).
        Returns that path, absolute.
        """
        self._refuse_reserved(path)
        resolved = await self._resolved(path)
        if resolved is None:
            return self._resolve_path(path)
        r = self._reserved_tree_at(resolved)
        if r is not None:
            raise BadRequestError(f"refusing to mutate path inside reserved tree {r!r}: {path!r}")
        return f"{self._workspace_root.rstrip('/')}/{resolved}".rstrip("/")

    def _refuse_reserved(self, path: str) -> None:
        # Classify the RESOLVED path, never the raw string.
        r = self.reserved_tree_of(path)
        if r is not None:
            raise BadRequestError(f"refusing to mutate path inside reserved tree {r!r}: {path!r}")

    def _file_entry_from_stat(
        self, fs: FileStat, abs_path: str,
    ) -> FileEntry:
        if abs_path == self._workspace_root:
            rel = "."
        elif abs_path.startswith(self._workspace_root + "/"):
            rel = abs_path[len(self._workspace_root) + 1:]
        else:
            rel = abs_path
        return FileEntry(
            path=rel or ".",
            kind=fs.kind,
            size_bytes=fs.size_bytes,
            modified_at=fs.modified_at,
        )

    async def list_files(
        self, path: str = ".", *, recursive: bool = False,
        max_entries: int | None = None, skip_reserved: bool = False,
    ) -> list[FileEntry]:
        target = self._resolve_path(path)
        info = await self._sandbox.stat(target)
        if info is None:
            raise NotFoundError(f"{path!r} not found")
        if info.kind != "dir":
            raise BadRequestError(f"{path!r} is not a directory")

        out: list[FileEntry] = []
        if recursive:
            # As the walk names them: below ``path``, which can be a link to a folder that holds the trees.
            real = await self._below_root(info.path)
            above = f"{real}/" if real else ""
            trees = [r.replace("\\", "/").strip("/") for r in (self._template.state_path, self._template.tmp_path) if r]
            skip = frozenset(f"{target}/{tree[len(above):]}" for tree in trees if skip_reserved and tree.startswith(above))
            await self._walk(target, out, max_entries=max_entries, skip=skip)
            out.sort(key=lambda fe: fe.path)
            return out
        for fs in await self._sandbox.list_dir(target):
            # The real runtime returns absolute entry paths and a runtime may answer basenames: take the basename,
            # or the root is anchored twice.
            name = fs.path.rsplit("/", 1)[-1]
            child = f"{target}/{name}"
            out.append(self._file_entry_from_stat(fs, child))
        return out

    async def _walk(
        self, dir_abs: str, out: list[FileEntry], *, max_entries: int | None = None, skip: frozenset[str] = frozenset(),
    ) -> None:
        # max_entries stops the descent as well as the appending, so the walk itself costs no more than asked.
        for fs in await self._sandbox.list_dir(dir_abs):
            if max_entries is not None and len(out) >= max_entries:
                return
            name = fs.path.rsplit("/", 1)[-1]
            child = f"{dir_abs}/{name}"
            if child in skip:  # a reserved tree: neither listed nor descended into
                continue
            out.append(self._file_entry_from_stat(fs, child))
            if fs.kind == "dir":
                await self._walk(child, out, max_entries=max_entries, skip=skip)

    async def _readable(self, path: str) -> str:
        """The absolute path of a file that can be read, links followed."""
        target = self._resolve_path(path)
        info = await self._sandbox.stat(target)
        if info is None:
            raise NotFoundError(f"{path!r} not found")
        if info.kind != "file":
            raise BadRequestError(f"{path!r} is not a file")
        # Only a regular file is read: a FIFO would block the runtime, and a socket or device is no content. The runtime
        # checks the opened descriptor again, for a file swapped in between.
        if not stat.S_ISREG(info.mode):
            kind = "a FIFO" if stat.S_ISFIFO(info.mode) else "not a regular file (a socket or a device)"
            raise BadRequestError(f"{path!r} is {kind} and cannot be read")
        real = await self._below_root(info.path)
        return f"{self._workspace_root.rstrip('/')}/{real}" if real else target

    async def read_file(self, path: str) -> bytes:
        return await self._sandbox.read_file(await self._readable(path))

    async def read_file_from(self, path: str, offset: int) -> bytes:
        """:meth:`read_file` from byte ``offset``: the same checks, then the sandbox's ranged read (a runtime at protocol 1.5 sends only the tail)."""
        return await self._sandbox.read_file_from(await self._readable(path), offset)

    async def read_file_stream(self, path: str) -> AsyncIterator[bytes]:
        with _said_by_the_runtime(f"read {path!r}"):
            target = await self._readable(path)
            if self._reserved_tree_at(target.removeprefix(f"{self._workspace_root.rstrip('/')}/")) is not None:
                raise BadRequestError(f"{path!r} is inside primer's own files")
            read = getattr(self._sandbox, "read_file_range", None)
            if read is None or getattr(self._sandbox, "supports_range_read", True) is False:
                yield await self._sandbox.read_file(target)     # an older runtime sends the whole file whatever is asked
                return
            offset = 0
            while chunk := await read(target, offset, STREAM_CHUNK):
                yield chunk
                offset += len(chunk)

    async def _writable(self, path: str) -> tuple[str, FileStat | None]:
        """The absolute path of a file that can be written, links followed, and what is there now."""
        target = await self._refuse_reserved_resolved(path)
        info = await self._sandbox.stat(target)
        if info is not None and stat.S_ISFIFO(info.mode):
            raise BadRequestError(f"{path!r} is a FIFO and cannot be overwritten with file content")
        if info is not None and info.kind == "dir":
            raise BadRequestError(f"{path!r} is a directory; cannot overwrite with file content")
        return target, info

    async def write_file(self, path: str, content: bytes) -> None:
        target, _ = await self._writable(path)
        await self._sandbox.write_file(target, content)

    async def write_file_stream(self, path: str, chunks: AsyncIterator[bytes]) -> int:
        """The runtime replaces a file in one step but cannot add to one, so commands in the workspace put a bigger one together next to
        the target. It needs ``sh``, ``cat`` and ``mv`` there.
        """
        with _said_by_the_runtime(f"write {path!r}"):
            target, old = await self._writable(path)
            pieces = _pieces(chunks)
            first = await anext(pieces)
            if len(first) < STREAM_CHUNK:
                await self._sandbox.write_file(target, first)
                return len(first)
            temp = f"{target.rpartition('/')[0]}/.{secrets.token_hex(6)}.tmp"
            size = len(first)
            try:
                await self._sandbox.write_file(temp, first, mode=stat.S_IMODE(old.mode) if old else None)
                async for piece in pieces:
                    await self._shell('cat >> "$1"', temp, stdin=piece)
                    size += len(piece)
                await self._shell('if [ -d "$2" ]; then echo "a folder is there now" >&2; exit 1; fi; mv -f "$1" "$2"', temp, target)
            except BaseException:
                await drain_cleanup(self._discard(temp))
                raise
        return size

    async def _shell(self, script: str, *paths: str, stdin: bytes | None = None) -> None:
        """Run a small script on files of this workspace. They are its arguments, relative to the root, so no name is read as code."""
        relative = [f"./{path[len(self._workspace_root) + 1:]}" for path in paths]
        result = await self._sandbox.exec(
            ["sh", "-c", script, "sh", *relative], workdir=self._workspace_root, stdin=stdin, writes=list(paths),
        )
        if result.exit_code != 0:
            raise BadRequestError(f"cannot write the file: {result.stderr.strip() or 'the command failed'}")

    async def _discard(self, path: str) -> None:
        # No longer than this: when the connection is gone, a Stop would wait with it until it comes back.
        with contextlib.suppress(Exception):    # it may not be there, and the failure to report is the write's own
            async with asyncio.timeout(_DISCARD_SECONDS):
                await self._sandbox.delete(path)

    async def make_dir(self, path: str) -> None:
        await self._refuse_reserved_resolved(path)
        target = self._resolve_path(path)
        if await self._sandbox.stat(target) is not None:
            raise BadRequestError(f"{path!r} already exists")
        try:
            await self._sandbox.make_dir(target)
        except OSError as exc:
            raise BadRequestError(f"cannot create directory {path!r}: {exc}") from exc

    async def delete_file(self, path: str, *, recursive: bool = False) -> None:
        await self._refuse_reserved_resolved(path)
        target = self._resolve_path(path)
        if target == self._workspace_root:
            # '.', '/', 'x/..' all normalise here; a recursive delete would take .state and .tmp
            # with it. LocalWorkspace refuses the root the same way.
            raise BadRequestError("refusing to delete workspace root")
        info = await self._sandbox.stat(target)
        if info is None:
            raise NotFoundError(f"{path!r} not found")
        if info.kind == "dir":
            children = await self._sandbox.list_dir(target)
            if children and not recursive:
                raise BadRequestError(f"directory {path!r} is not empty; pass recursive=true to delete it and its contents")
            # The runtime's delete removes a file or an EMPTY directory only, so empty the tree child-first.
            await self._delete_tree(target)
        else:
            await self._sandbox.delete(target)

    async def _delete_tree(self, target: str) -> None:
        """Delete ``target`` and everything under it, depth first (the runtime's delete is not recursive)."""
        for fs in await self._sandbox.list_dir(target):
            name = fs.path.rsplit("/", 1)[-1]
            child = f"{target}/{name}"
            if fs.kind == "dir":
                await self._delete_tree(child)
            else:
                await self._sandbox.delete(child)
        await self._sandbox.delete(target)

    async def file_info(self, path: str) -> FileEntry:
        target = self._resolve_path(path)
        info = await self._sandbox.stat(target)
        if info is None:
            raise NotFoundError(f"{path!r} not found")
        return self._file_entry_from_stat(info, target)

    async def download_archive(
        self, paths: list[str] | None = None,
    ) -> AsyncIterator[bytes]:
        if paths is None:
            resolved = [self._workspace_root]
        else:
            resolved = [self._resolve_path(p) for p in paths]
        async for chunk in self._sandbox.archive(resolved):
            yield chunk

    async def log(self, *, limit: int = 50, with_files: bool = False) -> "list[CommitInfo]":
        return await self._state_repo.history(limit=limit, with_files=with_files)

    async def status(self) -> WorkspaceStatus:
        info = await self._sandbox.inspect()
        return WorkspaceStatus(
            state=_INSPECT_TO_STATUS.get(info.state, "unreachable"),  # type: ignore[arg-type]
            backend=self._backend_kind,
            detail=info.detail,
        )

    async def ping(self) -> bool:
        """A ``health`` probe through the sandbox; False on any error (read as "transport unhealthy")."""
        ping = getattr(self._sandbox, "ping", None)
        if ping is None:
            return False
        try:
            return await ping()
        except Exception:  # noqa: BLE001
            return False

    async def diagnostic_exec(
        self,
        command: str | Sequence[str],
        *,
        timeout_seconds: float = 5.0,
    ) -> WorkspaceDiagnosticResult:
        """Run a plain program through :meth:`Sandbox.exec` as an argv LIST; a timeout returns ``exit_code=-1``.

        A string would be run by ``/bin/sh -c``, so it is split with ``shlex`` and shell syntax is refused with
        ``ValueError``.
        """
        from primer.workspace.diagnostic import parse_diagnostic_command

        argv = parse_diagnostic_command(command)
        start = asyncio.get_event_loop().time()
        try:
            result = await self._sandbox.exec(
                argv,
                workdir=self._workspace_root,
                timeout_seconds=timeout_seconds,
            )
        except TimeoutError:
            return WorkspaceDiagnosticResult(
                stdout="",
                stderr=f"command timed out after {timeout_seconds}s",
                exit_code=-1,
                duration_seconds=asyncio.get_event_loop().time() - start,
            )
        return WorkspaceDiagnosticResult(
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
            duration_seconds=result.duration_seconds,
        )

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        """Append ``line`` (no trailing newline: :meth:`Sandbox.append_line` adds one) to the session log's active
        segment.
        """
        if not line:
            return
        line = line[:-1] if line.endswith(b"\n") else line

        slot = f"{self._workspace_root}/{self._template.state_path}/sessions/{session_id}"
        # The session's messages lock keeps this append out of a read-and-rewrite gap; per session, so no session waits
        # on another. locked_for_write starts the writer's time bound when the lock is taken, not while a turn persist
        # holds it.
        async with locked_for_write(self._state_repo.messages_lock(session_id)):
            # The active segment is listed afresh for every flush (the writer flushes at most every 100 ms); an event row never rotates the log.
            await self._sandbox.append_line(f"{slot}/{await self._active_log_name(slot)}", line)

    async def _active_log_name(self, slot: str) -> str:
        """The session log's newest segment: ``messages.jsonl`` only when the session folder is ABSENT.

        A listing that fails raises, because segment 0 of a rotated log would put the row in a closed segment.
        """
        if await self._sandbox.stat(slot) is None:
            return LOG_NAME
        found = ordered(e.path.rsplit("/", 1)[-1] for e in await self._sandbox.list_dir(slot))
        return found[-1][1] if found else LOG_NAME

    async def append_state_line(self, relative_path: str, line: bytes) -> None:
        """Append ``line`` to ``<workspace_root>/<relative_path>`` with :meth:`Sandbox.append_line`."""
        if not line:
            return
        line = line[:-1] if line.endswith(b"\n") else line
        path = f"{self._workspace_root}/{relative_path}"
        await self._sandbox.append_line(path, line)

    async def write_state_file(self, relative_path: str, content: bytes) -> None:
        """Overwrite a file in the workspace root without the reserved-tree refusal (the mount sidecar is in
        ``.state``).

        ``_resolve_path`` still rejects ``..`` and absolute escapes.
        """
        target = self._resolve_path(relative_path)
        await self._sandbox.write_file(target, content)

    async def aclose(self) -> None:
        """Forget the cached session handles; ends no session (:meth:`end_all_sessions` does, for a workspace going
        away).
        """
        async with self._lock:
            self._sessions.clear()

    async def end_all_sessions(self) -> None:
        """End every cached session that is not already ENDED. Errors from any one session must not skip the rest: log and continue."""
        async with self._lock:
            for session in list(self._sessions.values()):
                try:
                    await session.aclose()
                except ConflictError:
                    # Already ended; benign.
                    pass
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "SandboxWorkspace: aclose on session failed",
                        extra={
                            "workspace_id": self._workspace_id,
                            "session_id": session.session_id,
                            "error": str(exc),
                        },
                    )


__all__ = ["SandboxWorkspace"]
