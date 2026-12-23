"""The typed refusal of a workspace the deployment's topology forbids (ticket 01a1072f).

Its own leaf module so the API's error map can import it without loading the workspace
runtime, and so :mod:`primer.model.except_` (a CRLF file) stays untouched.
"""

from __future__ import annotations

from datetime import datetime

from primer.model.except_ import ConflictError, PrimerError


class WorkspaceRefusedError(ConflictError):
    """A workspace on a local provider was asked for where no local workspace may be used.

    A local workspace's write lock exists only inside one process, so an API process and a worker
    process (or two workers) writing the same directory would not exclude each other. The deployment
    refuses to hand one out instead of letting that happen quietly.

    This is a REFUSAL, not a loss: the workspace and its sessions are intact on disk and become usable
    again once the workspace moves to a docker or kubernetes provider (or the deployment is single
    process). Nothing that catches it may treat it as ``workspace_lost``: the probe must not count it
    as a miss, and a turn that meets it must leave its session resumable.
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
    """A remote workspace was asked for while its machine is offline, or cannot do it now (Docker stopped or switched off
    on it: ``reason``) (spec 2026-12-22-remote-workspace-provider-design, 5.9).

    A ``WorkspaceRefusedError`` too (never ``workspace_lost``: the workspace is intact on the machine and becomes
    usable again once the machine reconnects), but it needs its own entry in the API's error map and answers 503,
    not its parent's 409, so a client can tell "retry later" from "move this workspace to another provider". The
    remote backend's methods raise it directly, never ``get_backend``, because ``WorkspaceRegistry.destroy`` would
    read a refusal there as "drop the row".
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
        """The same refusal, naming the workspace the caller was resolving.

        Overridden so the result is still a ``MachineOfflineError``: the inherited method
        (:meth:`WorkspaceRefusedError.for_workspace`) builds the base class, which would lose
        the type the 503 error-map entry dispatches on and silently turn this into a 409.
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
    """The default workspace (prime) was asked to be deleted.

    Raised by :meth:`primer.api.registries.workspace_registry.WorkspaceRegistry.destroy`, the one funnel every workspace delete
    passes, before it reads the row or touches a backend. The REST route turns it into a 403 ``reserved_workspace`` and the
    ``delete_workspace`` tool into a ``forbidden`` result; neither lets it escape (it is not in the API's error map, so an
    uncaught one would be a 500). Nothing is torn down and no session is ended when it is raised.

    The default workspace is the one the console opens on first login and the home of the prime operator, so it is protected
    for as long as it is the default. Renaming it stays allowed: only the delete is refused.
    """

    def __init__(self, workspace_id: str) -> None:
        super().__init__(f"workspace {workspace_id!r} is the default workspace (prime) and cannot be deleted")
        self.workspace_id = workspace_id

    @property
    def problem_extensions(self) -> dict[str, object]:
        """Structured fields for the RFC7807 envelope, so a client can tell this refusal from any other 403."""
        return {"error": "reserved_workspace", "workspace_id": self.workspace_id}


#: What a create on a provider variant the platform does not build answers, from REST (501 ``not_implemented``) and the ``create_workspace`` tool
#: (``type=not-implemented``) alike: the words the REST route has always used.
AGENT_SANDBOX_NOT_IMPLEMENTED = (
    "K8s provider variant=agent_sandbox is reserved "
    "(see redesign spec \u00a79). Implementation lands in a "
    "follow-up engagement; switch the provider variant to "
    "'system' to use the StatefulSet+Service path."
)


class WorkspaceNotImplementedError(PrimerError):
    """A workspace was asked of a provider variant the platform does not build yet: a Kubernetes provider with ``variant: agent_sandbox``.

    The variant is accepted when the provider is created, but no backend materialises it. Raised by
    :meth:`primer.api.registries.workspace_registry.WorkspaceRegistry.materialise`, the one point every create passes (the REST route, the
    ``create_workspace`` tool and the bootstrap seed), before any backend is built, so a refused create builds and leaves nothing. The REST route
    answers 501 ``not_implemented`` and the tool ``type=not-implemented``, both in :data:`AGENT_SANDBOX_NOT_IMPLEMENTED`'s words.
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
