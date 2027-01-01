"""WSSandbox: a Sandbox over a :class:`RuntimeClient` (relative paths go under *workspace_root*).

``stop()`` and ``remove()`` are the backend's container operations: they use the :class:`ContainerHandle` if one was
given, else raise ``NotImplementedError``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from primer.int.sandbox import ExecResult, FileStat, Sandbox, SandboxInspectInfo
from primer.workspace.runtime.protocol import ErrorCode
from primer.workspace.runtime.runtime_client import RuntimeClient
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError

if TYPE_CHECKING:
    pass


@runtime_checkable
class ContainerHandle(Protocol):
    """Container lifecycle operations a backend adapter supplies so ``stop()`` and ``remove()`` work."""

    async def stop(self) -> None: ...
    async def remove(self) -> None: ...


class WSSandbox(Sandbox):
    """A Sandbox over the runtime WebSocket protocol.

    ``container_id`` is returned by :attr:`id`; ``workspace_root`` (default ``/workspace``) roots relative paths.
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


    @property
    def id(self) -> str:
        return self._container_id

    @property
    def machine_isolation_level(self) -> str | None:
        """The confinement this sandbox enforces, as the remote backend decided: the machine's ``report.sandbox``, or
        ``unavailable`` when primer cannot verify one (also a privileged template); ``None`` for container and k8s
        sandboxes.
        """
        return self._machine_isolation_level

    @property
    def workspace_root(self) -> str:
        """Absolute path the runtime uses for relative workspace operations."""
        return self._workspace_root

    @property
    def gone(self) -> bool:
        """True once the runtime client dropped on a 404 handshake; a cache must evict the dead handle."""
        return self._client.gone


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
        browser_session: str | None = None,
        browser_state: str | None = None,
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
            browser_session=browser_session,
            browser_state=browser_state,
        )

    async def converse(
        self,
        command: list[str],
        *,
        first: bytes,
        answer: Callable[[bytes], Awaitable[bytes]],
        timeout_seconds: float,
        env: dict[str, str] | None = None,
    ) -> ExecResult | None:
        return await self._client.converse(
            command, first=first, answer=answer, timeout_s=timeout_seconds, workdir=self._workspace_root, env=env,
        )

    @property
    def speaks_browser(self) -> bool:
        """Whether the runtime passes a browser on (protocol 1.9); known after the first hello."""
        return self._client._runtime_has((1, 9))

    async def browser_answers(self, session_id: str) -> bool:
        return await self._client.browser_answers(session_id)

    async def open_browser(self, session_id: str):
        return await self._client.open_browser(session_id)

    async def open_pty(
        self,
        *,
        cmd: list[str] | None = None,
        cols: int = 80,
        rows: int = 24,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
    ):
        """Open an interactive PTY in the container (``workdir`` defaults to the root); see
        :meth:`RuntimeClient.open_pty`.
        """
        return await self._client.open_pty(
            cmd=cmd,
            cols=cols,
            rows=rows,
            workdir=workdir if workdir is not None else self._workspace_root,
            env=env,
        )


    async def read_file(self, path: str) -> bytes:
        return await self._client.read_file(self._resolve(path))

    @property
    def supports_range_read(self) -> bool:
        """Whether :meth:`read_file_range` is bounded on the wire (protocol 1.8); known after the first hello."""
        return self._client._runtime_has((1, 8))

    async def read_file_range(self, path: str, offset: int, limit: int) -> bytes:
        """The ``[offset, offset + limit)`` bytes of *path*, each frame small; a missing file is an ENOENT
        RuntimeError.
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
        """One regex search in the runtime (protocol 1.8) under a per-line timeout; lines bounded there, paths
        workspace-relative.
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
        """Compare-and-swap write (protocol 1.8): False when the bytes differ from *expected* (file untouched)."""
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
        """Append bytes by read-modify-write, for multi-line or binary content (a single line uses :meth:`append_line`).

        Only ENOENT reads as empty; any other read failure propagates, or the write would replace durable content.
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
        """Atomically append *line* with the runtime's native op; returns its offset."""
        return await self._client.append_line(self._resolve(path), line)

    async def list_dir(self, path: str) -> list[FileStat]:
        return await self._client.list_dir(self._resolve(path))

    async def stat(self, path: str) -> FileStat | None:
        return await self._client.stat(self._resolve(path))

    async def resolve(self, path: str) -> str | None:
        """See :meth:`RuntimeClient.resolve`."""
        return await self._client.resolve(self._resolve(path))

    async def delete(self, path: str) -> None:
        await self._client.delete(self._resolve(path))

    def archive(self, paths: list[str]) -> AsyncIterator[bytes]:
        return self._client.archive([self._resolve(p) for p in paths])


    @property
    def protocol_version(self) -> str:
        """The server's protocol version (``"0.0"`` until connected)."""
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


    async def inspect(self) -> SandboxInspectInfo:
        """Runtime health from the ``health`` op; a failed call gives a synthetic ``"failed"`` snapshot."""
        from datetime import datetime, timezone

        try:
            result = await self._client._send_request(  # noqa: SLF001
                __import__(
                    "primer.workspace.runtime.protocol",
                    fromlist=["OpName"],
                ).OpName.HEALTH,
                {},
                timeout=RuntimeClient._HEALTH_TIMEOUT_S,  # a runtime that cannot be reached must not hold the caller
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
        """True when a ``health`` request answers, False on any error."""
        try:
            await self._client.ping()
        except Exception:  # noqa: BLE001
            return False
        return True

    async def stop(self) -> None:
        """Stop the container through the :class:`ContainerHandle`, else ``NotImplementedError``."""
        if self._container_handle is not None:
            await self._container_handle.stop()
        else:
            raise NotImplementedError(
                "WSSandbox.stop() requires a ContainerHandle or a subclass override."
            )

    async def remove(self) -> None:
        """Remove the container and its volumes through the :class:`ContainerHandle`, else ``NotImplementedError``."""
        if self._container_handle is not None:
            await self._container_handle.remove()
        else:
            raise NotImplementedError(
                "WSSandbox.remove() requires a ContainerHandle or a subclass override."
            )

    async def aclose(self) -> None:
        """Close the runtime client: ``stop()`` and ``remove()`` leave the WS and aiohttp session open.

        A rollback of a half-built workspace MUST call it.
        """
        await self._client.aclose()


    def _resolve(self, path: str) -> str:
        """*path* as an absolute path in the container (absolute paths unchanged)."""
        if path.startswith("/"):
            return path
        return f"{self._workspace_root}/{path}"


__all__ = ["ContainerHandle", "WSSandbox"]
