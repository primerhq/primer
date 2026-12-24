"""The machine's gate on a Kubernetes workspace template (spec 5.8).

``check_kubernetes_template`` applies the owner's ``kubernetes`` policy to a create request: the kind must be enabled,
the machine must have room for one more workspace, the image must be on ``allowed_images`` (``None`` means any image,
an empty list means none), the template fields that reach the cluster beyond the workspace's own pod need
``allow_cluster_options``, and the sizes are the smaller of what was asked and what the machine allows.

The check returns a COPY of the template, never the one it got. Every refusal is a :class:`PolicyRefusal` whose
message names the setting in brackets. The message never contains environment values.
"""

from __future__ import annotations

from primer.model.runner import CreateParams
from primer.model.workspace import (
    DEFAULT_GPU_RESOURCE_NAME,
    KubernetesTemplateConfig,
    WorkspaceResourceOverrides,
    WorkspaceTemplate,
    parse_k8s_quantity,
)
from primer.runner.policy import NOT_SUPPORTED, KindUnavailable, PolicyRefusal, _smaller, check_room
from primer.runner.settings import RunnerSettings

#: The fields that reach the cluster beyond the workspace's own pod (its account, its reserved nodes, volumes of the
#: cluster, the pod's own settings). ``gpu`` joins them when it names a resource other than the default one.
_CLUSTER_OPTIONS = (
    "service_account_name",
    "tolerations",
    "extra_volumes",
    "extra_volume_mounts",
    "pod_overrides",
    "container_security_context_overrides",
)

#: Every field of :class:`~primer.model.workspace.KubernetesTemplateConfig`, mapped to "checked" (the policy looks at
#: it) or the reason it is free. A test compares the keys with ``KubernetesTemplateConfig.model_fields``.
FIELD_RULES: dict[str, str] = {
    "kind": "checked",  # a template of another kind cannot run here
    "image": "checked",  # kubernetes.allowed_images
    **{name: "checked" for name in _CLUSTER_OPTIONS},  # kubernetes.allow_cluster_options
    "gpu": "checked",  # a resource name other than the default needs kubernetes.allow_cluster_options
    "entrypoint": "free: the command of the workspace's own container",
    "args": "free: the arguments of that command",
    "workdir": "free: a path inside the container, where the workspace volume is mounted",
    "cpu_request": "free: ignored by the manifest builder",
    "cpu_limit": "free: ignored by the manifest builder",
    "memory_request": "free: ignored by the manifest builder",
    "memory_limit": "free: ignored by the manifest builder",
    "network_policy_name": "free: ignored by the manifest builder",
    "pvc_size": "checked",  # kubernetes.max_disk_gb caps the volume (and it is checked as a quantity)
    "pvc_access_modes": "free: one of two access modes of the workspace's own volume",
    "storage_class": "free: names a StorageClass the cluster offers",
    "node_selector": "free: picks among nodes the pod may run on anyway",
    "image_pull_policy": "free: when the image is pulled",
}

_GIB = 1024**3


def check_kubernetes_template(
    settings: RunnerSettings,
    params: CreateParams,
    *,
    existing: int,
) -> tuple[WorkspaceTemplate, WorkspaceResourceOverrides]:
    """Apply the machine's Kubernetes policy to one create request.

    Returns a COPY of ``params.template`` and the sizes to apply. Raises :class:`PolicyRefusal` for a policy breach
    and :class:`KindUnavailable` (``NOT_SUPPORTED``) for a template that is not a Kubernetes template.
    """
    template = params.template
    config = template.backend
    if not isinstance(config, KubernetesTemplateConfig):
        raise KindUnavailable(NOT_SUPPORTED)

    policy = settings.kubernetes
    if not policy.enabled:
        raise PolicyRefusal(
            "kubernetes.enabled", "This machine does not allow Kubernetes workspaces (kubernetes.enabled)"
        )

    check_room(settings, existing=existing)

    # Image: null means any; an empty list means none; otherwise the exact list.
    if policy.allowed_images is not None and config.image not in policy.allowed_images:
        raise PolicyRefusal(
            "kubernetes.allowed_images",
            f"This machine does not allow the image {config.image} (kubernetes.allowed_images)",
        )

    if not policy.allow_cluster_options:
        asked = [name for name in _CLUSTER_OPTIONS if getattr(config, name)]
        if config.gpu is not None and config.gpu.resource_name != DEFAULT_GPU_RESOURCE_NAME:
            asked.append("gpu")
        if asked:
            raise PolicyRefusal(
                "kubernetes.allow_cluster_options",
                f"This machine does not allow a template that sets {', '.join(asked)} "
                "(kubernetes.allow_cluster_options)",
            )

    # Sizes: a create's size REPLACES the template's, then the smaller of that wanted value and the machine's cap.
    wanted_cpu = params.resources.cpu_cores or template.resources.cpu_cores
    wanted_mem = params.resources.memory_bytes or template.resources.memory_bytes
    cap_mem = int(policy.max_memory_gb * _GIB) if policy.max_memory_gb is not None else None
    cap_disk = int(policy.max_disk_gb * _GIB) if policy.max_disk_gb is not None else None
    # The disk a machine can cap is bytes: with a cap set, the wanted size is the create's or the template's
    # ``pvc_size`` (a quantity; its default covers a machine that set no cap), and one it cannot read is a refusal,
    # never a pass. Without a cap the size stays the backend's to read.
    wanted_disk = params.resources.disk_bytes
    if cap_disk is not None and wanted_disk is None:
        amount = parse_k8s_quantity(config.pvc_size)
        if amount is None or amount < 1:
            raise PolicyRefusal(
                "kubernetes.max_disk_gb",
                f"This machine caps each workspace's disk at {policy.max_disk_gb:g} GiB but cannot read this "
                f"template's pvc_size {config.pvc_size!r} as a disk of at least one byte (kubernetes.max_disk_gb)",
            )
        wanted_disk = int(amount)
    sizes = WorkspaceResourceOverrides(
        cpu_cores=_smaller(policy.max_cpu_cores, wanted_cpu),
        memory_bytes=_smaller(cap_mem, wanted_mem),
        disk_bytes=_smaller(cap_disk, wanted_disk),
    )
    return template.model_copy(deep=True), sizes


__all__ = ["FIELD_RULES", "check_kubernetes_template"]
