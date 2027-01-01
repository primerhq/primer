"""The Workspace and WorkspaceBackend ABCs; ``AgentSession`` is a forward string, so this module imports on its own."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence
from typing import Any, TYPE_CHECKING

from primer.model.workspace_session import AgentBinding, SessionInfo, SessionStatus
from primer.model.workspace import (
    FileEntry,
    WorkspaceDiagnosticResult,
    WorkspaceRuntimeMeta,
    WorkspaceStatus,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)


if TYPE_CHECKING:
    # Imported only for typing, so this module stays importable on its own.
    from primer.workspace.browser_link import BrowserLink
    from primer.workspace.session import AgentSession
    from primer.model.workspace import CommitInfo
    from primer.workspace.tool import WorkspaceTool
    from primer.workspace.files import FileResolvers

#: How much of a file is moved at a time.
STREAM_CHUNK = 1 << 20


class Workspace(ABC):
    """One materialised sandbox + ``.state`` + ``.tmp`` + session registry.

    Multiple :class:`AgentSession` instances can run concurrently. The
    workspace is the user-facing handle: it lets the user list
    sessions, append instructions (via the returned session handles),
    browse / download files, and inspect history. It does NOT drive
    sessions -- the agent runtime calls into the workspace to start
    sessions and update their state.
    """

    @property
    @abstractmethod
    def id(self) -> str:
        """Stable identifier of this workspace."""

    @property
    @abstractmethod
    def template(self) -> WorkspaceTemplate:
        """The template this workspace was materialised from."""

    @property
    @abstractmethod
    def runtime_meta(self) -> WorkspaceRuntimeMeta:
        """The runtime's URL and token, kept on the workspace row for re-attach (a ``SecretStr``); the local backend
        returns a ``local://`` sentinel.
        """

    @property
    def state_repo(self) -> "Any | None":
        """The workspace's state repository, or ``None`` (a caller that needs it must raise); consumers use this, not
        private attributes.
        """
        return None

    @property
    def gone(self) -> bool:
        """True once the runtime confirmed the workspace destroyed; a caching backend MUST evict such a handle, never
        return it.
        """
        return False

    @property
    def connected(self) -> bool:
        """Whether its runtime can be asked now; a workspace without one always can."""
        return True

    # ---------- A session's browser: none unless a backend shows one ------

    async def browser_answers(self, session_id: str) -> bool:
        """Whether the session's browser serves a live view; starts nothing."""
        return False

    async def open_browser(self, session_id: str) -> "BrowserLink | None":
        """A live link to the session's browser, ``None`` where none is open."""
        return None

    def sign_in_path(self) -> str:
        """The file of the browser's sign-ins, as a command in the workspace names it; empty where there is none."""
        return ""

    async def clear_sign_ins(self) -> None:  # noqa: B027 - a workspace with no browser has none to forget
        """Forget every saved sign-in."""

    async def protect_sign_ins(self) -> None:  # noqa: B027 - and none to keep to its owner
        """Keep the saved file to its owner, after a save."""

    # ---------- Tool surface ----------------------------------------------

    @abstractmethod
    def get_tools(self) -> list["WorkspaceTool"]:
        """The workspace tools (``ls``, ``read``, ``write``, ``edit``, ``glob``, ``grep``, ``exec``): workspace-local,
        they need an :class:`AgentSession`.
        """

    # ---------- Session lifecycle -----------------------------------------

    @abstractmethod
    async def start_session(
        self,
        agent_binding: AgentBinding,
        *,
        id: str | None = None,
        instructions: str | None = None,
        parent_session_id: str | None = None,
        name: str | None = None,
    ) -> "AgentSession":
        """Start a ``RUNNING`` session: state slot, ``session.json``, ``agent.json``, cache dir, an ``attach`` commit,
        ``instructions`` as first user message.

        ``id`` lets the API allocate it so row and slot share it; a parent session passes no state to its child.
        """

    @abstractmethod
    async def list_sessions(
        self,
        *,
        agent_id: str | None = None,
        status: SessionStatus | None = None,
    ) -> list[SessionInfo]:
        """Sessions from the in-memory registry, filters AND-ed, most recent first."""

    @abstractmethod
    async def get_session(self, session_id: str) -> "AgentSession | None":
        """Return the live session handle, or ``None`` if no such session."""

    async def remove_session(self, session_id: str) -> bool:
        """Forget the cached handle once the row and slot are gone; True if one was removed."""
        del session_id  # default no-op
        return False

    # ---------- File browsing for users ----------------------------------

    @abstractmethod
    async def list_files(
        self,
        path: str = ".",
        *,
        recursive: bool = False,
        max_entries: int | None = None,
        skip_reserved: bool = False,
    ) -> list[FileEntry]:
        """Entries for a UI, not the ``ls`` tool; ``max_entries`` stops a recursive walk early (None: unbounded).

        ``skip_reserved`` must not DESCEND into ``.state`` / ``.tmp`` (the non-admin listing): pruning afterwards would
        let git objects fill a capped walk.
        """

    @abstractmethod
    async def read_file(self, path: str) -> bytes:
        """Raw bytes for download, bypassing the truncation cache."""

    async def read_file_from(self, path: str, offset: int) -> bytes:
        """Bytes from ``offset`` (empty past the end), for log tailing; a seeking backend overrides the read-and-slice
        default.
        """
        return (await self.read_file(path))[offset:]

    async def read_file_stream(self, path: str) -> AsyncIterator[bytes]:
        """The file in pieces of :data:`STREAM_CHUNK`, so a big one is never held in memory. For copies out of the workspace, so
        a file in ``.state`` or ``.tmp`` is refused, also behind a link. This default reads the file whole and checks nothing."""
        yield await self.read_file(path)

    @abstractmethod
    def download_archive(
        self,
        paths: list[str] | None = None,
    ) -> AsyncIterator[bytes]:
        """A tar stream of ``paths`` (None: all but ``.state`` and ``.tmp``); implementations are async generators, so
        this is a plain ``def``.
        """

    @abstractmethod
    async def file_info(self, path: str) -> FileEntry:
        """One path's :class:`FileEntry`; ``NotFoundError`` if absent, ``BadRequestError`` if it escapes the root."""

    @abstractmethod
    async def write_file(self, path: str, content: bytes) -> None:
        """Create or replace, with parents; ``BadRequestError`` for an invalid path (null byte, escape, a directory)."""

    async def write_file_stream(self, path: str, chunks: AsyncIterator[bytes]) -> int:
        """:meth:`write_file` from pieces; returns the size. The file appears whole or not at all. This default collects the pieces."""
        content = b"".join([chunk async for chunk in chunks])
        await self.write_file(path, content)
        return len(content)

    @abstractmethod
    async def make_dir(self, path: str) -> None:
        """Create with parents; ``BadRequestError`` if it exists, is invalid or is inside ``.state`` / ``.tmp``."""

    @abstractmethod
    async def delete_file(self, path: str, *, recursive: bool = False) -> None:
        """Delete; a non-empty directory needs ``recursive``; never the root or ``.state`` / ``.tmp``; ``NotFoundError``
        if absent.
        """

    async def move_file(self, src: str, dst: str) -> None:
        """Rename or move: both ends inside the root and outside ``.state`` / ``.tmp``, no overwrite, no directory into
        itself.

        Not abstract (the default raises ``NotImplementedError``), so older backends still instantiate.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement move_file"
        )

    @abstractmethod
    async def log(
        self, *, limit: int = 50, with_files: bool = False
    ) -> "list[CommitInfo]":
        """Up to ``limit`` commits of ``.state``, newest first, with trailers; ``with_files`` adds line deltas, ``None``
        (never ``[]``) if unavailable.
        """

    @abstractmethod
    async def status(self) -> WorkspaceStatus:
        """A runtime health snapshot; ``backend`` names the materialising backend."""

    @abstractmethod
    async def ping(self) -> bool:
        """Fast liveness probe for the ~30 s probe task; no retries beyond the connection's own timeout."""

    async def diagnostic_exec(
        self,
        command: str | Sequence[str],
        *,
        timeout_seconds: float = 5.0,
    ) -> WorkspaceDiagnosticResult:
        """Run a short read-only command (the route allowlists the program) as a plain argv, never through a shell:
        shell syntax is a ``ValueError``.

        MUST enforce ``timeout_seconds`` (``exit_code=-1`` on overrun) and never hand it primer's environment. Parse
        with ``primer.workspace.diagnostic``.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement diagnostic_exec"
        )

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        """Append ``line`` (newline ensured) to the session's ``messages.jsonl``.

        Must be safe for concurrent callers with distinct session ids; one session's writes are sequential. The default
        raises ``NotImplementedError``.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement append_message_line"
        )

    async def log_holds(self, session_id: str, lines: bytes) -> bool:
        """Whether ``lines`` are near the end of the session's log (:func:`primer.workspace.segments.log_holds`)."""
        from primer.workspace.segments import log_holds, session_log_for

        return await log_holds(session_log_for(self, session_id), lines)

    @property
    def state_path(self) -> str:
        """The template's ``state_path`` (normally ``.state``); use this, not ``_template``."""
        return self.template.state_path

    async def append_state_line(self, relative_path: str, line: bytes) -> None:
        """Append to a file that MUST stay inside the root (turn logs and the like); the default raises
        ``NotImplementedError`` and dispatch no-ops.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement append_state_line"
        )

    @abstractmethod
    async def aclose(self) -> None:
        """Release the handle; whether data survives is the backend's choice, and one that destroys it MUST say so in
        its config.
        """


class WorkspaceBackend(ABC):
    """Backend-agnostic factory and lifecycle for :class:`Workspace`, one per execution backend."""

    @abstractmethod
    async def initialize(self) -> None:
        """Open backend connections / pools. Idempotent."""

    @abstractmethod
    async def aclose(self) -> None:
        """Close backend connections / pools. Idempotent."""

    @abstractmethod
    async def create(
        self,
        template: WorkspaceTemplate,
        *,
        overrides: WorkspaceTemplateOverrides | None = None,
        workspace_id: str | None = None,
        resolvers: "FileResolvers | None" = None,
    ) -> Workspace:
        """Materialise from ``template``; a given ``workspace_id`` MUST be used exactly, so re-attach (:meth:`get`)
        works after a cache eviction.

        Overrides merge then extend; without ``resolvers``, document and secret mounts raise.
        """

    @abstractmethod
    async def get(
        self,
        workspace_id: str,
        *,
        template: WorkspaceTemplate | None = None,
    ) -> Workspace | None:
        """The workspace or ``None``; ``template`` lets a backend re-attach after a restart (the local backend ignores
        it).
        """

    def held(self, workspace_id: str) -> Workspace | None:
        """The handle this process already holds, without attaching or starting anything."""
        return None

    @abstractmethod
    async def list(self) -> list[str]:
        """Return ids of every workspace this provider currently manages."""

    async def check_reachable(self) -> None:  # noqa: B027 - an optional hook: a backend that is always at hand does nothing
        """Raise ``MachineOfflineError`` if unreachable; a delete asks first, so a refused one changes nothing.

        Remote backends raise it from methods, never :meth:`initialize`: ``destroy`` reads a refusal there as "drop the
        row".
        """

    @abstractmethod
    async def destroy(self, workspace_id: str) -> None:
        """Remove backend resources and state (:meth:`Workspace.aclose` only releases the handle); ``NotFoundError`` if
        absent.
        """


__all__ = [
    "Workspace",
    "WorkspaceBackend",
]
