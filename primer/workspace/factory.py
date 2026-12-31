"""Build a :class:`WorkspaceBackend` from a provider config."""

from __future__ import annotations

import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from primer.int.workspace import WorkspaceBackend
from primer.model.except_ import ConfigError
from primer.model.workspace import (
    LocalWorkspaceConfig,
    WorkspaceProvider,
    WorkspaceProviderType,
)
from primer.workspace.local import LocalWorkspaceBackend

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


@dataclass(frozen=True)
class RemoteDeps:
    """What a ``remote`` provider's backend needs from its process."""

    storage_provider: StorageProvider
    secret: str = field(repr=False)  # signs the tickets of the internal routes
    owner_url: Callable[[], str]  # this process's own advertised address
    local_url: str | None = None  # where this process reaches itself; None when it serves no API
    tls: ssl.SSLContext | None = field(default=None, repr=False)  # whom to trust when another process is called over https


class WorkspaceBackendFactory:
    """Construct a :class:`WorkspaceBackend` from a config entry."""

    @staticmethod
    def create(
        config: WorkspaceProvider,
        *,
        subprocess_timeout_seconds: float = 120.0,
        remote: RemoteDeps | None = None,
    ) -> WorkspaceBackend:
        """Build the backend for ``config.provider``; ``subprocess_timeout_seconds`` bounds local git and init, and
        reaches the container and Kubernetes runtime as its default exec deadline.
        """
        if config.provider == WorkspaceProviderType.LOCAL:
            if not isinstance(config.config, LocalWorkspaceConfig):
                raise ConfigError(
                    "provider='local' requires a LocalWorkspaceConfig"
                )
            return LocalWorkspaceBackend(
                root=Path(config.config.root_path),
                subprocess_timeout_seconds=subprocess_timeout_seconds,
            )
        if config.provider == WorkspaceProviderType.CONTAINER:
            from primer.common.optional import require_extra

            # Before the backend import: a core-only install then names the extra to install, not a missing module.
            require_extra("docker", "the container workspace backend")
            from primer.model.workspace import ContainerWorkspaceConfig
            from primer.workspace.container.backend import (
                ContainerWorkspaceBackend,
            )
            if not isinstance(config.config, ContainerWorkspaceConfig):
                raise ConfigError(
                    "provider='container' requires a ContainerWorkspaceConfig"
                )
            return ContainerWorkspaceBackend(
                config.config,
                subprocess_timeout_seconds=subprocess_timeout_seconds,
            )
        if config.provider == WorkspaceProviderType.KUBERNETES:
            from primer.common.optional import require_extra

            require_extra("kubernetes", "the Kubernetes workspace backend")
            from primer.model.workspace import KubernetesWorkspaceConfig
            from primer.workspace.k8s.backend import (
                KubernetesWorkspaceBackend,
            )
            if not isinstance(config.config, KubernetesWorkspaceConfig):
                raise ConfigError(
                    "provider='kubernetes' requires a KubernetesWorkspaceConfig"
                )
            return KubernetesWorkspaceBackend(
                config.config,
                subprocess_timeout_seconds=subprocess_timeout_seconds,
            )
        if config.provider == WorkspaceProviderType.REMOTE:
            from primer.model.workspace import RemoteWorkspaceConfig
            from primer.workspace.remote.backend import RemoteWorkspaceBackend
            from primer.workspace.remote.link import MachineLink

            if remote is None:
                raise ConfigError("provider='remote' needs this process's link to the remote machines")
            if not isinstance(config.config, RemoteWorkspaceConfig):
                raise ConfigError("provider='remote' requires a RemoteWorkspaceConfig")
            link = MachineLink(
                remote.storage_provider,
                provider_id=config.id,
                machine_name=config.config.machine_name,
                secret=remote.secret,
                owner_url=remote.owner_url,
                local_url=remote.local_url,
                tls=remote.tls,
            )
            return RemoteWorkspaceBackend(link, subprocess_timeout_seconds=subprocess_timeout_seconds)
        raise ConfigError(
            f"no backend wired for WorkspaceProviderType {config.provider!r}"
        )


__all__ = [
    "RemoteDeps",
    "WorkspaceBackendFactory",
]
