"""Which workspace template fields only an admin may write: those that reach the host or cluster, or read operator
secrets.

Container ``extra_mounts``; the Kubernetes overlays, ``service_account_name``, ``tolerations`` and a non-default
``gpu.resource_name``; the local ``privileged`` flag; and ``kind=secret`` file sources (also in per-workspace
overrides). A non-admin write that sets or changes one is refused (403), and a template that HOLDS one is not
user-editable or deletable. That does not stop a user creating a workspace FROM it, so an admin must not put
host-privileged mounts, secrets or a service account with real permissions in a template ordinary users may
instantiate. Kubernetes overlays are also allowlisted for every caller (``primer.workspace.k8s.backend``).
"""

from __future__ import annotations

from typing import Any

from primer.model.workspace import (
    DEFAULT_GPU_RESOURCE_NAME,
    ContainerTemplateConfig,
    FileMount,
    KubernetesTemplateConfig,
    LocalTemplateConfig,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)

_K8S_FIELDS = (
    "extra_volumes",
    "extra_volume_mounts",
    "pod_overrides",
    "container_security_context_overrides",
    "service_account_name",
    "tolerations",
)

#: The admin-only part of ``gpu``; not in :data:`_K8S_FIELDS` (whole fields, mirrored by the console).
_GPU_RESOURCE_NAME_FIELD = "backend.gpu.resource_name"


def _secret_sources(files: list[FileMount]) -> list[tuple[str, str, str | None]]:
    return sorted(
        (fm.path, fm.source.name, fm.mode) for fm in files if getattr(fm.source, "kind", None) == "secret"
    )


def _gated_values(template: WorkspaceTemplate | None) -> dict[str, Any]:
    """The admin-only fields of ``template``, each normalised so an absent or empty value compares equal to ``None``."""
    out: dict[str, Any] = {"backend.extra_mounts": None, "backend.privileged": None, "files.secret": None}
    out.update({f"backend.{f}": None for f in _K8S_FIELDS})
    out[_GPU_RESOURCE_NAME_FIELD] = None
    if template is None:
        return out
    backend = template.backend
    if isinstance(backend, ContainerTemplateConfig):
        out["backend.extra_mounts"] = [m.model_dump(mode="json") for m in backend.extra_mounts] or None
    elif isinstance(backend, LocalTemplateConfig):
        out["backend.privileged"] = backend.privileged or None
    elif isinstance(backend, KubernetesTemplateConfig):
        for f in _K8S_FIELDS:
            value = getattr(backend, f)
            if isinstance(value, list):
                value = [v.model_dump(mode="json") for v in value]
            out[f"backend.{f}"] = value or None
        gpu = backend.gpu
        if gpu is not None and gpu.resource_name != DEFAULT_GPU_RESOURCE_NAME:
            out[_GPU_RESOURCE_NAME_FIELD] = gpu.resource_name
    out["files.secret"] = _secret_sources(template.files) or None
    return out


def admin_only_template_changes(new: WorkspaceTemplate, existing: WorkspaceTemplate | None) -> list[str]:
    """The admin-only fields ``new`` sets or changes relative to ``existing`` (``None`` on create)."""
    before = _gated_values(existing)
    after = _gated_values(new)
    return [field for field, value in after.items() if value != before[field]]


def admin_only_settings_held(template: WorkspaceTemplate | None) -> list[str]:
    """The admin-only fields ``template`` holds: a non-admin may not update it (their image or commands would run with
    them).
    """
    return [field for field, value in _gated_values(template).items() if value is not None]


def held_refusal_message(fields: list[str], action: str = "update") -> str:
    return (
        f"this template holds admin-only settings ({', '.join(fields)}); only an admin may {action} it"
    )


def admin_only_override_fields(overrides: WorkspaceTemplateOverrides | None) -> list[str]:
    """The admin-only fields a per-workspace override sets (today: a secret file source)."""
    if overrides is not None and _secret_sources(overrides.files):
        return ["overrides.files.secret"]
    return []


def refusal_message(fields: list[str]) -> str:
    return (
        f"only an admin may set or change {', '.join(fields)} (a privileged local template, host mounts, Kubernetes "
        "overlays, service accounts, tolerations, GPU resource names other than the default and secret file sources "
        "reach the host, the cluster or operator secrets)"
    )


__all__ = [
    "admin_only_override_fields",
    "admin_only_settings_held",
    "admin_only_template_changes",
    "held_refusal_message",
    "refusal_message",
]
