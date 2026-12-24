"""ContainerRuntimeAdapter: the OCI-style runtime abstraction (Docker, Podman, containerd).

``reachability`` picks how primer reaches the runtime: publish 5959 (``host_port``) or join a bridge network
(``bridge_network``).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

from primer.int.sandbox import Sandbox
from primer.model.workspace import (
    ContainerReachabilityConfig,
    ResourceLimits,
    VolumeMount,
)


class ContainerRuntimeAdapter(ABC):
    """Abstract OCI-runtime adapter. One impl per backend (Docker / Podman / CRI)."""

    @abstractmethod
    async def initialize(self) -> None: ...

    @abstractmethod
    async def aclose(self) -> None: ...

    @abstractmethod
    async def create_sandbox(
        self,
        *,
        name: str,
        image: str,
        command: list[str],
        env: dict[str, str],
        workdir: str,
        volume_name: str,
        volume_target: str,
        extra_mounts: list[VolumeMount],
        user: str | None,
        resources: ResourceLimits,
        network: Literal["none", "egress", "full"],
        pull_policy: Literal["always", "if_missing", "never"],
        reachability: ContainerReachabilityConfig,
        token: str,
    ) -> Sandbox:
        """Pull, create the volume and container, start, and return the Sandbox.

        ``image`` must hold the workspace runtime (empty: the built-in one); a silent runtime is a ``ConfigError``
        naming it. ``token`` goes in as ``PRIMER_RUNTIME_TOKEN``; in ``host_port`` mode the sandbox MUST expose
        ``mapped_host_port``.
        """

    @abstractmethod
    async def get_sandbox(self, name: str) -> Sandbox | None:
        """A sandbox by name (started if stopped), or ``None``; a NEW connection each call, which the caller must
        ``aclose``.
        """

    @abstractmethod
    async def list_sandboxes(self) -> list[str]:
        """Return names of sandboxes created by this adapter (typically
        filtered by the configured ``name_prefix`` label)."""

    @abstractmethod
    async def remove_volume(self, name: str) -> None:
        """Remove a named volume. Called from
        :meth:`ContainerWorkspaceBackend.destroy` after sandbox removal."""

    async def remove_by_name(self, name: str, volume_name: str) -> bool:
        """Remove the sandbox and volume by name, any state, so a same-id create cannot reuse them; True when either
        existed.
        """
        return False


__all__ = ["ContainerRuntimeAdapter"]
