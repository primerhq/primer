"""WSSandbox -- Sandbox ABC implementation backed by a RuntimeClient.

Delegates every Sandbox method to the in-container runtime over a
persistent WebSocket connection.  Path resolution is handled internally:
relative paths are prepended with *workspace_root*; absolute paths are
used as-is.

``stop()`` and ``remove()`` are container-orchestration operations that
belong to the backend adapter (Docker / Podman / Containerd), not the
runtime protocol.  If a :class:`ContainerHandle` is provided at
construction time, ``stop()`` and ``remove()`` delegate to it; otherwise
they raise :class:`NotImplementedError`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from primer.int.sandbox import ExecResult, FileStat, Sandbox, SandboxInspectInfo
from primer.workspace.runtime.protocol import ErrorCode
from primer.workspace.runtime.runtime_client import RuntimeClient
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError

if TYPE_CHECKING:
    pass


@runtime_checkable
class ContainerHandle(Protocol):
    """Minimal protocol for container lifecycle operations.

    Backend adapters (Docker / Podman / Containerd) wrap their native
    container handle in an object implementing this protocol and pass it
    to :class:`WSSandbox` so that ``stop()`` and ``remove()`` work
    without any subclassing.
    """

    async def stop(self) -> None: ...
    async def remove(self) -> None: ...


class WSSandbox(Sandbox):
    """Sandbox backed by the workspace runtime WebSocket protocol.

    Parameters
    ----------
    runtime_client:
        A connected (or lazily-connecting) :class:`RuntimeClient` that
        speaks to the in-container runtime server.
    container_id:
        Stable identifier for the underlying container / pod, returned
        by :attr:`id`.
    workspace_root:
        Absolute path inside the container that acts as the root for
        relative path arguments (default ``/workspace``).
    """

    def __init__(
        self,
        *,
        runtime_client: RuntimeClient,
        container_id: str,
        workspace_root: str = "/workspace",
        container_handle: ContainerHandle | None = None,
        machine_isolation_level: str | None = None,
    ) -> None:
        self._client = runtime_client
        self._container_id = container_id
        self._workspace_root = workspace_root.rstrip("/") or "/"
        self._container_handle = container_handle
        self._machine_isolation_level = machine_isolation_level

    # ------------------------------------------------------------------
    # Sandbox.id
    # ------------------------------------------------------------------

    @property
    def id(self) -> str:
        return self._container_id

    @property
    def machine_isolation_level(self) -> str | None:
        """The confinement level this sandbox enforces, as the remote backend decided it (it knows the template):
        for a LOCAL workspace the machine's reported ``report.sandbox``, or ``unavailable`` when the report names
        no level primer can verify (including a privileged template, which runs unwrapped -- primer cannot name
        an enforced confinement there); ``None`` for a container or k8s sandbox (the container is the boundary).
        Readers (the python toolset's per-call runner) use it to label what a call actually enforces; a ``None``
        keeps the ``container`` label."""
        return self._machine_isolation_level

    @property
    def workspace_root(self) -> str:
        """Absolute path the runtime uses for relative workspace operations."""
        return self._workspace_root

    @property
    def gone(self) -> bool:
        """``True`` once the underlying :class:`RuntimeClient` self-evicts.

        The runtime client sets its ``gone`` flag when a reconnect attempt
        is rejected with a 404 handshake (the backend reports the
        workspace/pod no longer exists). A backend cache that holds this
        sandbox MUST evict it rather than handing out the dead handle.
        """
        return self._client.gone

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    async def exec(
        self,
        command: str | list[str],
        *,
        workdir: str = "/workspace",
        env: dict[str, str] | None = None,
        timeout_seconds: float | None = None,
        stdin: bytes | None = None,
        abort: asyncio.Event | None = None,
        access: str = "write",
        writes: list[str] | None = None,
    ) -> ExecResult:
        return await self._client.exec(
            command,
            workdir=workdir,
            env=env,
            timeout_s=timeout_seconds,
            stdin=stdin,
            abort=abort,
            access=access,
            writes=writes,
        )

    async def open_pty(
        self,
        *,
        cmd: list[str] | None = None,
        cols: int = 80,
        rows: int = 24,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
    ):
        """Open an interactive PTY inside the container (Studio terminal).

        Delegates to :meth:`RuntimeClient.open_pty`; the returned
        :class:`~primer.workspace.runtime.runtime_client.RuntimePtyHandle`
        is proxied by the API terminal WS endpoint. ``workdir`` defaults to
        the sandbox workspace root when not given.
        """
        return await self._client.open_pty(
            cmd=cmd,
            cols=cols,
            rows=rows,
            workdir=workdir if workdir is not None else self._workspace_root,
            env=env,
        )

    # ------------------------------------------------------------------
    # File operations
    # ------------------------------------------------------------------

    async def read_file(self, path: str) -> bytes:
        return await self._client.read_file(self._resolve(path))

    @property
    def supports_range_read(self) -> bool:
        """Whether :meth:`read_file_range` is bounded on the wire (a runtime at protocol 1.8 or later).

        Below 1.8 the runtime ignores ``limit`` and sends the whole file (or everything from the offset), so paging
        a big file through it would download it once per page; the sandbox ``read`` tool reads such a file whole,
        once, instead. Known after the first successful hello.
        """
        return self._client._runtime_has((1, 8))

    async def read_file_range(self, path: str, offset: int, limit: int) -> bytes:
        """The ``[offset, offset + limit)`` byte window of *path*.

        The sandbox ``read`` tool uses this to serve any line window of any
        file with bounded memory (the runtime's ``read_file(limit)`` keeps
        each frame small, so a big file cannot drop the connection; review
        2026-11-23, 5.12). A missing file is an ENOENT RuntimeError.
        """
        return await self._client.read_file(self._resolve(path), offset=offset, limit=limit)

    async def walk(
        self,
        path: str,
        *,
        max_entries: int = 25000,
        timeout_s: float = 30.0,
    ) -> tuple[list[dict], bool]:
        """One recursive, capped walk in the runtime (protocol 1.8)."""
        return await self._client.walk(
            self._resolve(path), max_entries=max_entries, timeout_s=timeout_s
        )

    async def search(
        self,
        path: str,
        pattern: str,
        *,
        glob: str | None = None,
        output_mode: str = "files_with_matches",
        context: int = 0,
        multiline: bool = False,
        case_insensitive: bool = False,
        skip: tuple[str, ...] = (),
        max_files: int = 2000,
        max_file_bytes: int = 1 << 20,
        max_matches: int = 5000,
        head_limit: int | None = None,
        max_output_bytes: int | None = None,
        timeout_s: float = 30.0,
    ) -> dict:
        """One recursive regex search in the runtime (protocol 1.8).

        The runtime matches with the ``regex`` library under a per-line
        timeout; output paths are relative to the workspace root and the
        lines are bounded in the runtime by *head_limit* and
        *max_output_bytes*.
        """
        return await self._client.search(
            self._resolve(path),
            pattern,
            glob=glob,
            output_mode=output_mode,
            context=context,
            multiline=multiline,
            case_insensitive=case_insensitive,
            skip=skip,
            max_files=max_files,
            max_file_bytes=max_file_bytes,
            max_matches=max_matches,
            head_limit=head_limit,
            max_output_bytes=max_output_bytes,
            timeout_s=timeout_s,
        )

    async def write_file_cas(
        self,
        path: str,
        expected: bytes,
        content: bytes,
        *,
        mode: int | None = None,
    ) -> bool:
        """Compare-and-swap write in the runtime (protocol 1.8).

        ``True`` when the file's current bytes equaled *expected* (and were
        replaced by *content*); ``False`` when they did not (the file is
        untouched). The sandbox ``edit`` tool uses this to make its
        read-modify-write atomic (review 2026-11-23, 5.9).
        """
        return await self._client.write_file_cas(
            self._resolve(path), expected, content, mode=mode
        )

    async def read_file_from(self, path: str, offset: int) -> bytes:
        return await self._client.read_file(self._resolve(path), offset=offset)

    async def write_file(
        self, path: str, content: bytes, *, mode: int | None = None,
    ) -> None:
        await self._client.write_file(self._resolve(path), content, mode=mode)

    async def append_file(self, path: str, content: bytes) -> None:
        """Append arbitrary bytes via a read-modify-write.

        There is no native atomic op for arbitrary (non-line) content —
        :meth:`append_line` is the atomic primitive and should be used by
        any caller whose content is a single line; this method is the
        read-modify-write fallback for callers that genuinely have
        multi-line or binary content.

        A failed read only defaults to an empty ``existing`` when the
        runtime confirms the file does not exist yet (``ErrorCode.ENOENT``).
        Any other read failure — a dropped connection, a timeout, a
        protocol error — MUST propagate rather than be treated as "empty",
        or the write below would silently replace real, already-durable
        content with just ``content``.
        """
        existing: bytes
        try:
            existing = await self.read_file(path)
        except RuntimeOpError as exc:
            if exc.code != ErrorCode.ENOENT:
                raise
            existing = b""
        await self.write_file(path, existing + content)

    async def append_line(self, path: str, line: bytes) -> int:
        """Atomically append *line* to *path* via the runtime's native op.

        Returns the byte offset at which *line* was written.
        """
        return await self._client.append_line(self._resolve(path), line)

    async def list_dir(self, path: str) -> list[FileStat]:
        return await self._client.list_dir(self._resolve(path))

    async def stat(self, path: str) -> FileStat | None:
        return await self._client.stat(self._resolve(path))

    async def delete(self, path: str) -> None:
        await self._client.delete(self._resolve(path))

    def archive(self, paths: list[str]) -> AsyncIterator[bytes]:
        return self._client.archive([self._resolve(p) for p in paths])

    # ------------------------------------------------------------------
    # State-repo operations (runtime protocol >= 1.1)
    # ------------------------------------------------------------------

    @property
    def protocol_version(self) -> str:
        """The server-negotiated protocol version for the connected runtime.

        Delegates to :attr:`RuntimeClient.negotiated_version`.  Returns
        ``"0.0"`` when the client has never successfully connected.
        """
        return self._client.negotiated_version

    async def state_commit(
        self,
        *,
        files: dict[str, bytes],
        deletes: list[str],
        message: str,
        allow_empty: bool = False,
    ) -> str:
        """Delegate to :meth:`RuntimeClient.state_commit`."""
        return await self._client.state_commit(
            files=files,
            deletes=deletes,
            message=message,
            allow_empty=allow_empty,
        )

    async def state_read(self, paths: list[str]) -> dict[str, bytes | None]:
        """Delegate to :meth:`RuntimeClient.state_read`."""
        return await self._client.state_read(paths)

    async def state_history(
        self,
        *,
        session_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 50,
        with_files: bool = False,
    ) -> list[dict]:
        """Delegate to :meth:`RuntimeClient.state_history`."""
        return await self._client.state_history(
            session_id=session_id,
            agent_id=agent_id,
            limit=limit,
            **({"with_files": True} if with_files else {}),
        )

    async def state_show_commit(self, sha: str) -> dict:
        """Delegate bounded commit inspection to the runtime."""
        return await self._client.state_show_commit(sha)

    # ------------------------------------------------------------------
    # Inspection + lifecycle
    # ------------------------------------------------------------------

    async def inspect(self) -> SandboxInspectInfo:
        """Return a snapshot of the sandbox's runtime health.

        Queries the runtime ``health`` op and maps the result to a
        :class:`SandboxInspectInfo`.  If the health call fails (e.g. the
        runtime is unreachable) a synthetic ``"failed"`` snapshot is
        returned rather than propagating the error.
        """
        from datetime import datetime, timezone

        try:
            result = await self._client._send_request(  # noqa: SLF001
                __import__(
                    "primer.workspace.runtime.protocol",
                    fromlist=["OpName"],
                ).OpName.HEALTH,
                {},
                timeout=RuntimeClient._HEALTH_TIMEOUT_S,  # a runtime that cannot be reached must not hold the caller (review W1)
            )
            return SandboxInspectInfo(
                state="running",
                started_at=datetime.now(tz=timezone.utc),
                detail={
                    "version": result.get("version"),
                    "uptime_s": result.get("uptime_s"),
                    "watches_active": result.get("watches_active"),
                    "execs_running": result.get("execs_running"),
                },
            )
        except Exception:  # noqa: BLE001
            return SandboxInspectInfo(state="unknown")

    @property
    def connected(self) -> bool:
        return self._client.connected

    async def reconnect_now(self) -> None:
        """Connect again without waiting out the back-off: see :meth:`RuntimeClient.reconnect_now`."""
        await self._client.reconnect_now()

    async def ping(self) -> bool:
        """Cheap liveness probe via the underlying :class:`RuntimeClient`.

        Returns True if the runtime responds to a ``health`` request,
        False on any error (disconnected, timeout, protocol error).
        Used by :class:`SandboxWorkspace.ping` and the Phase-7 probe.
        """
        try:
            await self._client.ping()
        except Exception:  # noqa: BLE001
            return False
        return True

    async def stop(self) -> None:
        """Stop the container.

        Delegates to the :class:`ContainerHandle` supplied at construction
        time if one was provided.  Otherwise raises :class:`NotImplementedError`;
        backend adapters that do not supply a handle must subclass and override.
        """
        if self._container_handle is not None:
            await self._container_handle.stop()
        else:
            raise NotImplementedError(
                "WSSandbox.stop() requires a ContainerHandle or a subclass override."
            )

    async def remove(self) -> None:
        """Remove the container and its volumes.

        Delegates to the :class:`ContainerHandle` supplied at construction
        time if one was provided.  Otherwise raises :class:`NotImplementedError`.
        """
        if self._container_handle is not None:
            await self._container_handle.remove()
        else:
            raise NotImplementedError(
                "WSSandbox.remove() requires a ContainerHandle or a subclass override."
            )

    async def aclose(self) -> None:
        """Close the underlying :class:`RuntimeClient`.

        Tears down the persistent WebSocket connection and the aiohttp
        session it owns.  ``stop()`` / ``remove()`` only touch container
        orchestration (the daemon-side container + volume); the in-process
        WS + aiohttp session outlive them unless this is called.  Callers
        rolling back a half-built workspace MUST ``aclose()`` so those
        resources don't leak.
        """
        await self._client.aclose()

    # ------------------------------------------------------------------
    # Path resolution
    # ------------------------------------------------------------------

    def _resolve(self, path: str) -> str:
        """Return an absolute path inside the container.

        If *path* is already absolute (starts with ``/``) it is returned
        unchanged.  Otherwise it is joined with :attr:`_workspace_root`.
        """
        if path.startswith("/"):
            return path
        return f"{self._workspace_root}/{path}"


__all__ = ["ContainerHandle", "WSSandbox"]
