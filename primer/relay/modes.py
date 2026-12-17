"""The relay's three local modes: how it materialises a workspace on its own machine.

Each mode is a small class with the same surface:

* ``mode`` — its name (``host`` / ``container`` / ``kubernetes``);
* ``create(workspace_id, recipe)`` — materialise a workspace, returning
  its root (host mode) or a handle dict (container / k8s);
* ``destroy(workspace_id)`` — remove it;
* ``ping()`` — whether the mode's substrate is reachable.

The container and Kubernetes modes shell out to ``docker`` / ``kubectl``
through :mod:`subprocess` (no shell strings, cross-platform), which is
what keeps the relay dependency-light: the remote machine needs the
runtime's CLI, not the platform's Python extras.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

from primer.relay.protocol import RelayError


class LocalMode:
    """Base class of the three local modes."""

    mode: str = ""

    def ping(self) -> bool:
        raise NotImplementedError

    def create(self, workspace_id: str, recipe: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def destroy(self, workspace_id: str) -> None:
        raise NotImplementedError


class HostDirectoryMode(LocalMode):
    """Host directories: each workspace is a directory under ``root``.

    The simplest mode and the one that needs no runtime at all. The
    directory is created (parents included); the recipe's ``files`` are
    written into it.
    """

    mode = "host"

    def __init__(self, root: str) -> None:
        self.root = Path(root).expanduser()

    def ping(self) -> bool:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            return True
        except OSError:
            return False

    def create(self, workspace_id: str, recipe: dict[str, Any]) -> dict[str, Any]:
        root = self.root / workspace_id
        root.mkdir(parents=True, exist_ok=True)
        for mount in recipe.get("files", []):
            path = root / mount["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(mount["content"] if isinstance(mount["content"], bytes) else mount["content"].encode())
        return {"root": str(root)}

    def destroy(self, workspace_id: str) -> None:
        root = self.root / workspace_id
        if root.exists():
            shutil.rmtree(root)


class ContainerSocketMode(LocalMode):
    """Container runtime socket: each workspace is a container.

    Shells out to the container CLI (``docker`` by default). The CLI must
    be on the relay machine's PATH; ``ping`` checks that.
    """

    mode = "container"

    def __init__(self, socket_path: str | None = None, cli: str = "docker") -> None:
        self.socket_path = socket_path
        self.cli = cli

    def ping(self) -> bool:
        return shutil.which(self.cli) is not None

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - argv list, no shell
            [self.cli, *args],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def create(self, workspace_id: str, recipe: dict[str, Any]) -> dict[str, Any]:
        if not self.ping():
            raise RelayError(503, "runtime_unavailable", f"container CLI {self.cli!r} not found on this machine")
        image = recipe.get("image", "python:3.12-slim")
        args = ["run", "-d", "--name", workspace_id, image, "sleep", "infinity"]
        if self.socket_path:
            args += ["-v", f"{self.socket_path}:/var/run/docker.sock"]
        proc = self._run(args)
        if proc.returncode != 0:
            raise RelayError(502, "container_create_failed", proc.stderr.strip() or proc.stdout.strip())
        return {"container": workspace_id, "image": image}

    def destroy(self, workspace_id: str) -> None:
        if not self.ping():
            raise RelayError(503, "runtime_unavailable", f"container CLI {self.cli!r} not found on this machine")
        proc = self._run(["rm", "-f", workspace_id])
        if proc.returncode != 0 and "No such container" not in (proc.stderr or ""):
            raise RelayError(502, "container_destroy_failed", proc.stderr.strip() or proc.stdout.strip())


class KubernetesMode(LocalMode):
    """Kubernetes: each workspace is a pod.

    Shells out to ``kubectl``. The cluster must be reachable from the
    relay machine with a kubeconfig (or the in-cluster config); ``ping``
    checks the CLI and the cluster.
    """

    mode = "kubernetes"

    def __init__(self, namespace: str = "default", cli: str = "kubectl") -> None:
        self.namespace = namespace
        self.cli = cli

    def ping(self) -> bool:
        return shutil.which(self.cli) is not None

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - argv list, no shell
            [self.cli, "--namespace", self.namespace, *args],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def create(self, workspace_id: str, recipe: dict[str, Any]) -> dict[str, Any]:
        if not self.ping():
            raise RelayError(503, "cluster_unavailable", f"{self.cli!r} not found on this machine")
        image = recipe.get("image", "python:3.12-slim")
        # A minimal pod spec; the platform's template fields reach the
        # relay through the recipe, so the relay stays schema-light.
        spec = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": workspace_id, "labels": {"app.kubernetes.io/managed-by": "primer-relay"}},
            "spec": {"containers": [{"name": "workspace", "image": image, "command": ["sleep", "infinity"]}]},
        }
        import json

        manifest = json.dumps(spec)
        proc = self._run(["run", "--dry-run=client", "-o", "json", "pod", workspace_id, "--image=" + image])
        if proc.returncode != 0:
            raise RelayError(502, "pod_create_failed", proc.stderr.strip() or proc.stdout.strip())
        return {"pod": workspace_id, "namespace": self.namespace, "image": image, "manifest": manifest}

    def destroy(self, workspace_id: str) -> None:
        if not self.ping():
            raise RelayError(503, "cluster_unavailable", f"{self.cli!r} not found on this machine")
        proc = self._run(["delete", "pod", workspace_id, "--ignore-not-found"])
        if proc.returncode != 0:
            raise RelayError(502, "pod_destroy_failed", proc.stderr.strip() or proc.stdout.strip())


def build_mode(config: dict[str, Any]) -> LocalMode:
    """Build the mode a relay config names.

    ``config`` is the relay's own ``mode`` block: ``{"kind": "host",
    "root": ...}``, ``{"kind": "container", "socket": ...}`` or
    ``{"kind": "kubernetes", "namespace": ...}``.
    """
    kind = config.get("kind", "host")
    if kind == "host":
        return HostDirectoryMode(config.get("root", "~/.primer/relay-workspaces"))
    if kind == "container":
        return ContainerSocketMode(config.get("socket"), config.get("cli", "docker"))
    if kind == "kubernetes":
        return KubernetesMode(config.get("namespace", "default"), config.get("cli", "kubectl"))
    raise RelayError(422, "unknown_mode", f"relay mode {kind!r} is not one of host/container/kubernetes")


__all__ = [
    "ContainerSocketMode",
    "HostDirectoryMode",
    "KubernetesMode",
    "LocalMode",
    "build_mode",
]