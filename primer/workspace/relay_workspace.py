"""RelayWorkspace — the user-facing handle of a workspace on a remote relay.

The workspace's files, sessions and shell live on the remote machine,
behind the relay. This handle is the platform-side projection: it knows
the workspace id, the template it was materialised from and the relay's
answer about it, and it forwards file / session operations to the relay
through the backend's connection.

The handle is intentionally thin: the relay protocol is request /
response, so every operation is one round trip. The full workspace tool
surface (ls / read / write / edit / glob / grep / exec) is served by the
relay's own runtime once the workspace is materialised; this handle
covers the lifecycle and the platform-facing reads.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from primer.int.workspace import Workspace
from primer.model.workspace import (
    FileEntry,
    WorkspaceRuntimeMeta,
    WorkspaceStatus,
    WorkspaceTemplate,
    WorkspaceStatus as _Status,
)

if TYPE_CHECKING:
    from primer.workspace.relay.backend import RelayWorkspaceBackend


class RelayWorkspace(Workspace):
    """One workspace on a remote relay."""

    def __init__(
        self,
        *,
        workspace_id: str,
        backend: "RelayWorkspaceBackend",
        template: WorkspaceTemplate | None,
        relay_result: dict[str, Any],
    ) -> None:
        self._id = workspace_id
        self._backend = backend
        self._template = template
        self._relay_result = relay_result

    @property
    def id(self) -> str:
        return self._id

    @property
    def template(self) -> WorkspaceTemplate:
        if self._template is None:
            raise ValueError("RelayWorkspace has no template")
        return self._template

    @property
    def runtime_meta(self) -> WorkspaceRuntimeMeta:
        # The relay names where the workspace lives; the platform reaches
        # it through the relay's endpoint (the relay forwards).
        return WorkspaceRuntimeMeta(
            url=self._relay_result.get("url", f"relay://{self._backend.relay_id}/{self._id}"),
            token=self._relay_result.get("token", ""),
        )

    @property
    def relay_result(self) -> dict[str, Any]:
        """The relay's last answer about this workspace (root, container, pod)."""
        return self._relay_result

    def get_tools(self) -> list[Any]:
        # The relay serves the tool surface through its own runtime; the
        # platform-side handle composes no tools of its own.
        return []

    async def start_session(self, agent_binding, *, id=None, instructions=None, parent_session_id=None, name=None):
        # Sessions on a relay workspace are started by the relay's runtime;
        # the platform asks the relay to start one.
        payload = await self._backend._request(
            self._backend._endpoint() + "/sessions/start",
            {"workspace_id": self._id, "agent_binding": agent_binding.model_dump(mode="json")},
        )
        from primer.model.workspace_session import AgentSession

        return AgentSession(
            session_id=payload.get("session_id", id or ""),
            workspace_id=self._id,
            agent_binding=agent_binding,
        )

    async def list_sessions(self, *, agent_id=None, status=None):
        payload = await self._backend._request(
            self._backend._endpoint() + "/sessions/list", {"workspace_id": self._id},
        )
        return payload.get("sessions", [])

    async def get_session(self, session_id):
        payload = await self._backend._request(
            self._backend._endpoint() + "/sessions/get",
            {"workspace_id": self._id, "session_id": session_id},
        )
        return payload.get("session")

    async def remove_session(self, session_id) -> bool:
        await self._backend._request(
            self._backend._endpoint() + "/sessions/remove",
            {"workspace_id": self._id, "session_id": session_id},
        )
        return True

    async def list_files(self, path=".", *, recursive=False, max_entries=None, skip_reserved=False):
        payload = await self._backend._request(
            self._backend._endpoint() + "/files/list",
            {"workspace_id": self._id, "path": path, "recursive": recursive},
        )
        return [FileEntry(**entry) for entry in payload.get("entries", [])]

    async def read_file(self, path) -> bytes:
        payload = await self._backend._request(
            self._backend._endpoint() + "/files/read",
            {"workspace_id": self._id, "path": path},
        )
        import base64

        return base64.b64decode(payload.get("content", ""))

    async def file_info(self, path) -> FileEntry:
        payload = await self._backend._request(
            self._backend._endpoint() + "/files/info",
            {"workspace_id": self._id, "path": path},
        )
        return FileEntry(**payload)

    async def write_file(self, path, content: bytes) -> None:
        import base64

        await self._backend._request(
            self._backend._endpoint() + "/files/write",
            {"workspace_id": self._id, "path": path, "content": base64.b64encode(content).decode()},
        )

    async def make_dir(self, path) -> None:
        await self._backend._request(
            self._backend._endpoint() + "/files/mkdir",
            {"workspace_id": self._id, "path": path},
        )

    async def delete_file(self, path, *, recursive=False) -> None:
        await self._backend._request(
            self._backend._endpoint() + "/files/delete",
            {"workspace_id": self._id, "path": path, "recursive": recursive},
        )

    async def log(self, *, limit=50, with_files=False):
        payload = await self._backend._request(
            self._backend._endpoint() + "/log",
            {"workspace_id": self._id, "limit": limit},
        )
        return payload.get("commits", [])

    async def status(self) -> WorkspaceStatus:
        alive = await self._backend.ping_relay()
        return WorkspaceStatus(
            backend="remote",
            healthy=alive,
            detail={"relay": self._backend.relay_id, "workspace": self._id},
        )

    async def ping(self) -> bool:
        return await self._backend.ping_relay()

    async def aclose(self) -> None:
        # Releasing the handle ends no session on the relay (the workspace
        # is durable there); the backend's connection is closed by the
        # backend's own aclose.
        return None


__all__ = ["RelayWorkspace"]