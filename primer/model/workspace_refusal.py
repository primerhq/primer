"""The refusal of a workspace the topology forbids, in its own module so the error map need not load the workspace
runtime.
"""

from __future__ import annotations

from datetime import datetime

from primer.model.except_ import ConflictError, PrimerError


class WorkspaceRefusedError(ConflictError):
    """A local-provider workspace where none may be used: its write lock exists in one process only.

    A refusal, not a loss: the workspace and sessions are intact. Never treat it as ``workspace_lost``; leave the
    session resumable.
    """

    def __init__(
        self,
        message: str,
        *,
        provider_id: str | None = None,
        workspace_id: str | None = None,
        signals: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.provider_id = provider_id
        self.workspace_id = workspace_id
        self.signals = signals

    def for_workspace(self, workspace_id: str) -> "WorkspaceRefusedError":
        """The same refusal, naming the workspace the caller was resolving (the gate itself only sees a provider)."""
        return WorkspaceRefusedError(
            f"workspace {workspace_id!r}: {self.message}",
            provider_id=self.provider_id,
            workspace_id=workspace_id,
            signals=self.signals,
        )

    @property
    def problem_extensions(self) -> dict[str, object]:
        """Structured fields the RFC7807 envelope carries, so a client can tell this 409 from any other."""
        extensions: dict[str, object] = {"signals": list(self.signals)}
        if self.provider_id is not None:
            extensions["provider_id"] = self.provider_id
        if self.workspace_id is not None:
            extensions["workspace_id"] = self.workspace_id
        return extensions


class MachineOfflineError(WorkspaceRefusedError):
    """The machine is offline or cannot do it now (``reason``); the workspace is intact.

    A ``WorkspaceRefusedError`` (never ``workspace_lost``) that answers 503, not 409. The backend's methods raise it,
    never ``get_backend``: ``destroy`` would drop the row.
    """

    #: A turn this ends records it on the session row: its error record cannot be written, being on the machine.
    ended_detail_code = "machine_offline"

    def __init__(
        self,
        machine_name: str,
        *,
        last_seen_at: datetime | None,
        provider_id: str | None = None,
        workspace_id: str | None = None,
        reason: str | None = None,
    ) -> None:
        if reason is None:
            last_seen = last_seen_at.isoformat() if last_seen_at is not None else "never"
            message = f"machine {machine_name!r} is offline (last seen {last_seen})"
        else:
            # The machine may well be online: what it was asked for cannot be done now.
            message = f"machine {machine_name!r} cannot be used now: {reason}"
        super().__init__(message, provider_id=provider_id, workspace_id=workspace_id)
        self.machine_name = machine_name
        self.last_seen_at = last_seen_at
        self.reason = reason

    def for_workspace(self, workspace_id: str) -> "MachineOfflineError":
        """Name the workspace, keeping this subclass (the inherited method builds the base, which would turn the 503
        into a 409).
        """
        clone = MachineOfflineError(
            self.machine_name,
            last_seen_at=self.last_seen_at,
            provider_id=self.provider_id,
            workspace_id=workspace_id,
            reason=self.reason,
        )
        clone.message = f"workspace {workspace_id!r}: {self.message}"
        return clone

    @property
    def problem_extensions(self) -> dict[str, object]:
        extensions = dict(super().problem_extensions)
        extensions["machine_name"] = self.machine_name
        extensions["last_seen_at"] = self.last_seen_at.isoformat() if self.last_seen_at is not None else None
        if self.reason is not None:
            extensions["reason"] = self.reason
        return extensions


class ReservedWorkspaceError(PrimerError):
    """The default workspace cannot be deleted (REST 403 ``reserved_workspace``, tool ``forbidden``); raised before the
    row or backend is touched.
    """

    def __init__(self, workspace_id: str) -> None:
        super().__init__(f"workspace {workspace_id!r} is the default workspace (prime) and cannot be deleted")
        self.workspace_id = workspace_id

    @property
    def problem_extensions(self) -> dict[str, object]:
        """Structured fields for the RFC7807 envelope, so a client can tell this refusal from any other 403."""
        return {"error": "reserved_workspace", "workspace_id": self.workspace_id}


#: The words REST (501) and the ``create_workspace`` tool answer for a provider variant the platform does not build.
AGENT_SANDBOX_NOT_IMPLEMENTED = (
    "K8s provider variant=agent_sandbox is reserved "
    "(see redesign spec \u00a79). Implementation lands in a "
    "follow-up engagement; switch the provider variant to "
    "'system' to use the StatefulSet+Service path."
)


class WorkspaceNotImplementedError(PrimerError):
    """A provider variant the platform does not build yet (``agent_sandbox``), raised before any backend is built, so
    nothing is left behind.
    """

    def __init__(self, provider_id: str) -> None:
        super().__init__(AGENT_SANDBOX_NOT_IMPLEMENTED)
        self.provider_id = provider_id


__all__ = [
    "AGENT_SANDBOX_NOT_IMPLEMENTED",
    "MachineOfflineError",
    "ReservedWorkspaceError",
    "WorkspaceNotImplementedError",
    "WorkspaceRefusedError",
]
