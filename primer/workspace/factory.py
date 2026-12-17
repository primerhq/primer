"""Factory for instantiating :class:`WorkspaceBackend`s from config.

Mirrors the :class:`primer.storage.factory.StorageProviderFactory` /
:class:`primer.vector.factory.VectorStoreProviderFactory` pattern.

Phase A wires only the Local provider. Container / Kubernetes raise
:class:`ConfigError` until phases B and C land.

Usage::

    config = WorkspaceProvider(
        id="local-1",
        provider=WorkspaceProviderType.LOCAL,
        config=LocalWorkspaceConfig(root_path="/var/lib/primer/workspaces"),
    )
    backend = WorkspaceBackendFactory.create(config)
    await backend.initialize()
"""

from __future__ import annotations

from pathlib import Path

from primer.int.workspace import WorkspaceBackend
from primer.model.except_ import ConfigError
from primer.model.workspace import (
    LocalWorkspaceConfig,
    WorkspaceProvider,
    WorkspaceProviderType,
)
from primer.workspace.local import LocalWorkspaceBackend


class WorkspaceBackendFactory:
    """Construct a :class:`WorkspaceBackend` from a config entry."""

    @staticmethod
    def create(
        config: WorkspaceProvider,
        *,
        subprocess_timeout_seconds: float = 120.0,
    ) -> WorkspaceBackend:
        """Dispatch on ``config.provider`` and build the matching backend.

        ``subprocess_timeout_seconds`` is forwarded to the local, container and
        Kubernetes backends: the local backend bounds every git / init_command
        subprocess with it, and the container / Kubernetes backends inject it
        into the workspace env as ``PRIMER_SUBPROCESS_TIMEOUT_SECONDS`` so the
        runtime's default exec deadline matches (review 2026-11-23, 5.5).

        The Kubernetes backend's default-deny egress NetworkPolicy is read from
        the provider's own config (``KubernetesWorkspaceConfig.default_deny_egress``),
        not passed here: it is a property of the provider, not of the deployment.

        Raises :class:`ConfigError` when the provider enum is recognised
        but no backend has been wired yet for it (Container/Kubernetes
        in Phase A).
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

            # Guard BEFORE the backend import: without it an operator on a
            # core-only install gets a ModuleNotFoundError naming aiodocker,
            # which does not tell them which extra to install.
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
            from primer.workspace.relay.backend import (
                RelayWorkspaceBackend,
            )
            if not isinstance(config.config, RemoteWorkspaceConfig):
                raise ConfigError(
                    "provider='remote' requires a RemoteWorkspaceConfig"
                )
            return RelayWorkspaceBackend(config.config)
        raise ConfigError(
            f"no backend wired for WorkspaceProviderType {config.provider!r}"
        )


__all__ = [
    "WorkspaceBackendFactory",
]
