"""The machine's gate on a Docker workspace template (spec 5.8).

``check_container_template`` applies the owner's ``container`` policy to a create request: the kind must be enabled,
the machine must have room for one more workspace, every host mount must resolve to a path inside one
``allowed_mounts`` entry and must not reach the runner's folder or the workspaces folder, the image must be on
``allowed_images`` (``None`` means any image, an empty list means none), and the sizes are the smaller of what was
asked and what the machine allows.

The check returns a COPY of the template, never the one it got, with each mount's host replaced by the resolved
path, so Docker mounts exactly what was checked. Every refusal is a :class:`PolicyRefusal` whose message names the
setting in brackets, for example ``"This machine does not allow mounting /etc (container.allowed_mounts)"``. The
message never contains environment values.

KNOWN LIMIT: a workspace that can write inside an allowed folder can still replace a subfolder with a symlink
between this check and the moment Docker mounts it, so the mount could then follow the link outside. Stated, not
solved here.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from primer.model.runner import CreateParams
from primer.model.workspace import (
    ContainerTemplateConfig,
    WorkspaceResourceOverrides,
    WorkspaceTemplate,
)
from primer.runner.settings import RunnerSettings
from primer.workspace.local.confine import holds


#: The runner's Windows rules ask this, so that they are checked on every system.
WINDOWS = sys.platform == "win32"


def outside_own_profile(folder: Path) -> bool:
    """On Windows, whether *folder* is not below the user's own profile; False everywhere else.

    The runner's folders must be there: a new one gets owner-only rights from ``mkdir(mode=0o700)``, but the rights of
    a folder that is already there are not ours to change.
    """
    if not WINDOWS:
        return False
    home, resolved = Path.home().resolve(), folder.resolve()
    return resolved == home or not resolved.is_relative_to(home)


class PolicyRefusal(Exception):
    """The machine's policy said no. ``str()`` is the message the owner sees; ``setting`` names the config key."""

    def __init__(self, setting: str, message: str) -> None:
        super().__init__(message)
        self.setting = setting
        self.message = message

    def __str__(self) -> str:
        return self.message


class KindUnavailable(Exception):
    """This kind cannot run right now (the Docker engine is down). The control layer turns it into an
    ``unavailable`` answer; the machine may come back without a restart."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


#: The one text for "this machine cannot run that kind of workspace right now" (the control layer's
#: ``unavailable`` answer; the machine may come back without a restart).
NOT_SUPPORTED = "Not supported by this version of primer-runner"


#: Every field of :class:`~primer.model.workspace.ContainerTemplateConfig`, mapped to "checked" (the policy looks at
#: it) or the reason it is free. A test compares the keys with ``ContainerTemplateConfig.model_fields``.
FIELD_RULES: dict[str, str] = {
    "kind": "checked",  # a non-container template cannot run here (KindUnavailable, NOT_SUPPORTED)
    "image": "checked",  # container.allowed_images
    "cpu_cores": "checked",  # capped by container.max_cpu_cores
    "memory_bytes": "checked",  # capped by container.max_memory_gb
    "extra_mounts": "checked",  # container.allowed_mounts
    "entrypoint": "free: the Docker adapter ignores it (kept so rows written before the 2026-10 revamp load)",
    "user": "checked",
    "workdir": "free: a path inside the container, never on the host",
    "network": "free: ignored by every backend (kept so rows written before the 2026-10 revamp load)",
}

_GIB = 1024**3


def _resolve_host(path_text: str) -> Path:
    """The host path of a mount, resolved with links and ``..`` followed (without strict, so the caller can tell
    "outside" from "missing inside"). Refuses a relative path and any resolve failure: a link to itself, a NUL
    character, a path too long. These all come from another machine, so they are all PolicyRefusals."""
    path = Path(path_text)
    if not path.is_absolute():
        raise PolicyRefusal(
            "container.allowed_mounts",
            f"A mount host path must be absolute, got {path_text!r} (container.allowed_mounts)",
        )
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise PolicyRefusal(
            "container.allowed_mounts",
            f"This machine does not allow mounting {path_text} (container.allowed_mounts)",
        ) from exc


def _reaches(host: Path, closed: Path) -> bool:
    """*host* is *closed*, lies in it or holds it, by name or as the disk knows them."""
    return holds(closed, host) or holds(host, closed)


def _own_user() -> str | None:
    """The runner's own "uid:gid", or None where os.getuid does not exist (Windows)."""
    try:
        return f"{os.getuid()}:{os.getgid()}"
    except AttributeError:
        return None


def _check_user(config: ContainerTemplateConfig, has_mounts: bool) -> None:
    """A template that mounts a folder and names a user other than the runner's own is refused: the container
    would write into the allowed folder as that user (root on Linux), outside the runner's own permissions.
    Without mounts any user is free; where os.getuid does not exist the rule is skipped."""
    own = _own_user()
    if own is None or config.user is None or not has_mounts:
        return
    if config.user != own:
        raise PolicyRefusal(
            "container.allowed_mounts",
            "This machine does not allow a template that mounts a folder to choose its own user "
            "(container.allowed_mounts)",
        )


def check_room(settings: RunnerSettings, *, existing: int) -> None:
    """One limit for every kind together: ``existing`` counts the workspaces of all of them."""
    if existing >= settings.max_workspaces:
        raise PolicyRefusal(
            "max_workspaces",
            f"This machine already has {existing} workspaces and allows at most {settings.max_workspaces} "
            "(max_workspaces)",
        )


def _smaller(cap: float | None, wanted: float | None) -> float | None:
    if cap is None:
        return wanted
    if wanted is None:
        return cap
    return min(cap, wanted)


def check_container_template(
    settings: RunnerSettings,
    params: CreateParams,
    *,
    existing: int,
    folder: Path,
) -> tuple[WorkspaceTemplate, WorkspaceResourceOverrides]:
    """Apply the machine's container policy to one create request.

    Returns a COPY of ``params.template`` (the input is never changed) with every mount host resolved, and the
    sizes to apply. Raises :class:`PolicyRefusal` for a policy breach and :class:`KindUnavailable` (the one
    ``NOT_SUPPORTED`` text) for a template that is not a container template: this runner cannot run that kind.
    """
    template = params.template
    config = template.backend
    if not isinstance(config, ContainerTemplateConfig):
        raise KindUnavailable(NOT_SUPPORTED)

    policy = settings.container
    if not policy.enabled:
        raise PolicyRefusal(
            "container.enabled",
            "This machine does not allow Docker workspaces (container.enabled)",
        )

    check_room(settings, existing=existing)

    # Mounts: resolve each host now, so the copy Docker gets carries the very path that was checked.
    allowed = [Path(entry).resolve() for entry in policy.allowed_mounts if Path(entry).exists()]
    closed = (folder.resolve(), settings.root.resolve())
    _check_user(config, bool(config.extra_mounts))
    checked = template.model_copy(deep=True)
    for mount in checked.backend.extra_mounts:
        host = _resolve_host(mount.host)
        if not any(host.is_relative_to(entry) for entry in allowed) or any(_reaches(host, own) for own in closed):
            # Outside every allowed folder, or reaching the runner's own: one text, whether the path exists or not,
            # so the message never tells a template author what is on the machine.
            raise PolicyRefusal(
                "container.allowed_mounts",
                f"This machine does not allow mounting {mount.host} (container.allowed_mounts)",
            )
        try:
            exists = host.exists()
        except OSError as exc:
            # A name too long or a folder this user may not read: both come from another machine, so both are
            # refusals, never raw errors.
            raise PolicyRefusal(
                "container.allowed_mounts",
                f"This machine cannot read {mount.host} (container.allowed_mounts)",
            ) from exc
        if not exists:
            # Inside an allowed folder the owner already knows about: here the existence is their own information.
            raise PolicyRefusal(
                "container.allowed_mounts",
                f"A mount host path does not exist: {mount.host} (container.allowed_mounts)",
            )
        mount.host = str(host)

    # Image: null means any; an empty list means none; otherwise the exact list.
    if policy.allowed_images is not None and config.image not in policy.allowed_images:
        raise PolicyRefusal(
            "container.allowed_images",
            f"This machine does not allow the image {config.image} (container.allowed_images)",
        )

    # Sizes: a create's size REPLACES the template's (it is never compared with it), then the smaller of that
    # wanted value and the machine's cap. Memory works in bytes throughout.
    wanted_cpu = params.resources.cpu_cores if params.resources.cpu_cores is not None else config.cpu_cores
    wanted_mem = (
        params.resources.memory_bytes if params.resources.memory_bytes is not None else config.memory_bytes
    )
    cap_cpu = policy.max_cpu_cores
    cap_mem = int(policy.max_memory_gb * _GIB) if policy.max_memory_gb is not None else None
    sizes = WorkspaceResourceOverrides(
        cpu_cores=_smaller(cap_cpu, wanted_cpu),
        memory_bytes=_smaller(cap_mem, wanted_mem),
    )
    return checked, sizes
