"""The machine's own settings: ``runner.yaml``, read at start, in a file primer cannot change (spec 5.8).

The file is the machine owner's contract with primer. Everything in it is refused with ONE ``ValueError`` that
names the file and the key in plain words, never a pydantic dump: a bad line must be findable by the owner, and the
error text must not carry a validation tree or an input value (which may hold a secret) into the logs.

``~`` expands in ``root``, ``ca_file`` and every ``allowed_mounts`` entry. ``primer_url`` must be ``https://``, or
``http://`` only for a loopback host (localhost, 127.0.0.0/8, ::1), mirroring the control connection's own rule.
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

_SETTINGS_FILE = "runner.yaml"


class LocalPolicy(BaseModel):
    """What primer may do with LOCAL workspaces on this machine (spec 5.7, 5.8).

    ``allow_privileged`` unlocks the unwrapped (``privileged``) templates, which need a sandbox the machine may not
    have; it stays off unless the owner turns it on.
    """

    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    allow_privileged: bool = False


class ContainerPolicy(BaseModel):
    """What primer may do with DOCKER workspaces on this machine (spec 5.8).

    ``allowed_mounts`` are the only host folders a template may mount (resolved, containment, see
    :mod:`primer.runner.policy`); an empty list allows no mount at all. ``allowed_images`` is ``None`` or empty for
    any image, otherwise an exact list. ``max_cpu_cores`` and ``max_memory_gb`` cap each workspace and apply when
    the template sets no limit; ``join`` fills them with half the machine's cores and memory.
    """

    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    allowed_mounts: list[str] = Field(default_factory=list)
    allowed_images: list[str] | None = None
    max_cpu_cores: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    max_memory_gb: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class KubernetesPolicy(BaseModel):
    """What primer may do with KUBERNETES workspaces on this machine.

    Off by default: turning it on lends primer the machine user's cluster credentials (spec 5.8).
    """

    model_config = ConfigDict(extra="forbid")
    enabled: bool = False


class RunnerSettings(BaseModel):
    """The whole of ``runner.yaml``: where primer is, where workspaces go, and the three kind policies."""

    model_config = ConfigDict(extra="forbid")
    primer_url: str
    root: Path
    max_workspaces: int = Field(default=20, ge=1)
    ca_file: Path | None = None
    local: LocalPolicy = Field(default_factory=LocalPolicy)
    container: ContainerPolicy = Field(default_factory=ContainerPolicy)
    kubernetes: KubernetesPolicy = Field(default_factory=KubernetesPolicy)


def _expand(value: str) -> str:
    return str(Path(value).expanduser())


def _is_loopback_host(host: str) -> bool:
    """localhost, any 127.0.0.0/8 address, and ::1. urlsplit drops the brackets of an IPv6 literal, so the
    bracketed form is restored before parsing; ipaddress parses dotted quads without them."""
    if host == "localhost":
        return True
    if ":" in host:
        try:
            return ipaddress.IPv6Address(host).is_loopback
        except ValueError:
            return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_primer_url(value: Any) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError("primer_url must be a non-empty string like https://primer.example.com")
    parts = urlsplit(value)
    if not parts.hostname:
        raise ValueError("primer_url must name a host, like https://primer.example.com")
    if parts.scheme == "https":
        return
    if parts.scheme == "http" and _is_loopback_host(parts.hostname):
        return
    raise ValueError(
        "primer_url must be https://, or http:// only for a loopback address (localhost, 127.0.0.1, ::1)"
    )


def _load_yaml(folder: Path) -> dict[str, Any]:
    path = folder / _SETTINGS_FILE
    if not path.is_file():
        raise ValueError(f"{_SETTINGS_FILE} not found in {folder}; run 'primer-runner join <primer-url>' first")
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ValueError(f"{_SETTINGS_FILE} in {folder} is not valid YAML: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{_SETTINGS_FILE} in {folder} must be a mapping of settings, not a {type(data).__name__}")
    return data


def load_settings(folder: Path) -> RunnerSettings:
    """Read ``folder/runner.yaml``; every problem raises one ``ValueError`` naming the file and the key."""
    data = _load_yaml(folder)

    primer_url = data.get("primer_url")
    try:
        _check_primer_url(primer_url)
    except ValueError as exc:
        raise ValueError(f"{_SETTINGS_FILE}: primer_url: {exc}") from exc

    try:
        root = data.get("root")
        if not isinstance(root, str) or not root:
            raise ValueError("root must be a non-empty path")
        if not Path(_expand(root)).is_absolute():
            raise ValueError(
                f"root must be an absolute path (after ~ is expanded), got {root!r}; "
                "a relative path would mean the folder the program was started in"
            )
        ca_file = data.get("ca_file")
        if ca_file is not None:
            if not isinstance(ca_file, str) or not ca_file:
                raise ValueError("ca_file must be a non-empty path or null")
            if not Path(_expand(ca_file)).is_absolute():
                raise ValueError(
                    f"ca_file must be an absolute path (after ~ is expanded), got {ca_file!r}"
                )
        max_workspaces = data.get("max_workspaces", 20)
        if isinstance(max_workspaces, bool) or not isinstance(max_workspaces, int) or max_workspaces < 1:
            raise ValueError("max_workspaces must be an integer of at least 1")
        container = data.get("container", {})
        if not isinstance(container, dict):
            raise ValueError("container must be a mapping")
        allowed_mounts = container.get("allowed_mounts", [])
        if not isinstance(allowed_mounts, list) or not all(isinstance(m, str) and m for m in allowed_mounts):
            raise ValueError("container.allowed_mounts must be a list of non-empty paths")
        for entry in allowed_mounts:
            if not Path(_expand(entry)).is_absolute():
                raise ValueError(
                    f"container.allowed_mounts entries must be absolute paths (after ~ is expanded), "
                    f"got {entry!r}"
                )
    except ValueError as exc:
        raise ValueError(f"{_SETTINGS_FILE}: {exc}") from exc

    try:
        settings = RunnerSettings(
            primer_url=primer_url,
            root=Path(_expand(root)),
            max_workspaces=max_workspaces,
            ca_file=Path(_expand(ca_file)) if ca_file is not None else None,
            local=data.get("local") or {},
            container={**container, "allowed_mounts": [_expand(m) for m in allowed_mounts]},
            kubernetes=data.get("kubernetes") or {},
            **{
                key: value
                for key, value in data.items()
                if key not in {
                    "primer_url", "root", "max_workspaces", "ca_file", "local", "container", "kubernetes",
                }
            },
        )
    except ValidationError as exc:
        first = exc.errors()[0]
        key = ".".join(str(part) for part in first.get("loc", ())) or _SETTINGS_FILE
        message = first.get("msg", "invalid value")
        if first.get("type") == "extra_forbidden":
            message = "is not a known setting"
        raise ValueError(f"{_SETTINGS_FILE}: {key}: {message}") from exc
    return settings


__all__ = [
    "ContainerPolicy",
    "KubernetesPolicy",
    "LocalPolicy",
    "RunnerSettings",
    "load_settings",
]