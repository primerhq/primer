"""The machine's gate on a local workspace template (spec 5.7, 5.8).

``check_local_template`` applies the owner's ``local`` policy to a create request and returns a COPY of the
template that also says where the workspace goes on this machine. Every refusal is a :class:`PolicyRefusal` whose
message names the setting in brackets.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from primer.model.runner import CreateParams
from primer.model.workspace import LocalTemplateConfig, WorkspaceResourceOverrides, WorkspaceTemplate
from primer.runner import policy
from primer.runner.policy import NOT_SUPPORTED, KindUnavailable, PolicyRefusal, check_room
from primer.runner.settings import RunnerSettings

#: Every field of :class:`~primer.model.workspace.LocalTemplateConfig`, mapped to "checked" or the reason it is free.
#: A test compares the keys with the model's fields.
FIELD_RULES: dict[str, str] = {
    "kind": "checked",  # a template of another kind is not served here
    "privileged": "checked",  # local.allow_privileged, and the only kind of template a machine without a sandbox takes
}


class PlacedLocalConfig(LocalTemplateConfig):
    """A checked local template, with the folder of its workspace on this machine."""

    workdir: str


def check_local_template(
    settings: RunnerSettings,
    params: CreateParams,
    *,
    root: Path,
    existing: int,
    sandboxed: bool,
) -> tuple[WorkspaceTemplate, WorkspaceResourceOverrides]:
    """Apply the machine's local policy to one create. ``root`` is the resolved workspaces folder, ``sandboxed``
    whether this machine has a working sandbox."""
    template = params.template
    config = template.backend
    if not isinstance(config, LocalTemplateConfig):
        raise KindUnavailable(NOT_SUPPORTED)
    if not settings.local.enabled:
        raise PolicyRefusal("local.enabled", "This machine does not allow local workspaces (local.enabled)")
    check_room(settings, existing=existing)
    if config.privileged and not settings.local.allow_privileged:
        raise PolicyRefusal(
            "local.allow_privileged", "This machine does not allow privileged workspaces (local.allow_privileged)"
        )
    if not config.privileged and not sandboxed:
        raise PolicyRefusal(
            "local.allow_privileged",
            "There is no sandbox on Windows: use a privileged template, and allow privileged workspaces "
            "(local.allow_privileged)"
            if policy.WINDOWS
            else "This machine has no working sandbox, so it takes privileged templates only; set one up, or use a "
            "privileged template (local.allow_privileged)",
        )
    for sizes in (template.resources, params.resources):
        if sizes.cpu_cores is not None or sizes.memory_bytes is not None:
            raise PolicyRefusal(
                "local",
                "This machine cannot limit the CPU or memory of a local workspace; remove the sizes (local)",
            )
    for name, value in (("state_path", template.state_path), ("tmp_path", template.tmp_path)):
        _check_inside(name, value)
    placed = PlacedLocalConfig(privileged=config.privileged, workdir=str(root / params.workspace_id))
    return template.model_copy(deep=True, update={"backend": placed}), WorkspaceResourceOverrides()


def _check_inside(name: str, value: str) -> None:
    """The template's paths are folders below the workspace, and here they are folders of this machine. The model
    refuses an absolute path and ``..``; the workspace itself and what a sandbox rule cannot quote are refused here."""
    if not PurePosixPath(value).parts or "\\" in value or '"' in value:
        raise PolicyRefusal(name, f"The template's {name} must be a folder inside the workspace ({name})")


__all__ = ["FIELD_RULES", "PlacedLocalConfig", "check_local_template"]
