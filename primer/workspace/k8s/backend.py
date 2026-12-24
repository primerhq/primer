"""KubernetesWorkspaceBackend -- one StatefulSet + PVC per workspace.

Speaks the K8s API via ``kubernetes-asyncio`` directly. Construction
of the K8s client is deferred to :meth:`initialize` so the module
loads cleanly even when ``kubernetes-asyncio`` isn't usable.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import logging
import os
import secrets
import uuid
from collections.abc import Awaitable, Mapping
from types import MappingProxyType
from typing import Any

import aiohttp

from primer.int.workspace import Workspace
from primer.model.except_ import ConfigError, NotFoundError
from pydantic import SecretStr

from primer.model.workspace import (
    DEFAULT_WORKSPACE_ROOT,
    K8sConnectionInCluster,
    K8sConnectionKubeconfig,
    K8sConnectionServiceAccountToken,
    K8sReachabilityGateway,
    K8sReachabilityPortForward,
    KubernetesWorkspaceConfig,
    OLD_DOCKER_RUNTIME_IMAGE,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
    KubernetesTemplateConfig,
    validate_kubernetes_workspace_volume_identity,
    validate_workspace_root,
)
from primer.workspace.base_backend import BaseWorkspaceBackend, close_shielded, end_sessions_shielded, roll_back_shielded
from primer.workspace.env_names import RUNTIME_TOKEN_ENV_NAMES, WORKSPACE_ROOT_ENV_NAME
from primer.workspace.files import FileResolvers
from primer.workspace.k8s.httproute import build_httproute_manifest
from primer.workspace.k8s.naming import k8s_object_name, legacy_k8s_object_name
from primer.workspace.k8s.network_policy import (
    build_default_deny_egress_policy_manifest,
)
from primer.workspace.k8s.port_forward import PortForward
from primer.workspace.runtime.runtime_client import _MAX_WS_MSG_SIZE, RuntimeClient
from primer.workspace.runtime.url import build_runtime_url
from primer.workspace.runtime.ws_sandbox import WSSandbox
from primer.workspace.sandbox.workspace import SandboxWorkspace


logger = logging.getLogger(__name__)

# How long a Running pod is given for its runtime to start listening (ticket 01a11543). A pod is Running once its container has
# STARTED, which is before the runtime process serves; the Docker adapter allows 30 s for its ready marker, a pod on a loaded node
# is slower to start a Python process, and the gateway route may need a moment too.
_RUNTIME_READY_TIMEOUT_S = 60.0
_RUNTIME_READY_POLL_S = 0.25        # the first pause between attempts; it doubles up to the cap below
_RUNTIME_READY_MAX_POLL_S = 2.0

# What a gateway answers while it has not programmed or reached a freshly created backend.
_GATEWAY_NOT_READY_STATUSES = frozenset({404, 502, 503, 504})


def _manifest_field(value: Any, json_name: str, attr_name: str | None = None) -> Any:
    """Read one Kubernetes field from a raw manifest dict or client model."""
    if isinstance(value, dict):
        return value.get(json_name)
    return getattr(value, attr_name or json_name, None)


def _workspace_root_from_statefulset(statefulset: Any) -> str:
    """Return the live runtime root only when the StatefulSet proves it."""
    spec = _manifest_field(statefulset, "spec")
    template = _manifest_field(spec, "template")
    pod_spec = _manifest_field(template, "spec")
    containers = _manifest_field(pod_spec, "containers")
    if not isinstance(containers, (list, tuple)):
        raise ConfigError("StatefulSet has no inspectable workspace container")
    container = next(
        (item for item in containers if _manifest_field(item, "name") == "workspace"),
        None,
    )
    if container is None:
        raise ConfigError("StatefulSet has no named workspace container")

    working_dir = _manifest_field(container, "workingDir", "working_dir")
    try:
        working_dir = validate_workspace_root(working_dir)
    except ValueError as exc:
        raise ConfigError(f"StatefulSet workspace container has an unsafe workingDir: {exc}") from exc

    env = _manifest_field(container, "env") or []
    if not isinstance(env, (list, tuple)):
        raise ConfigError("StatefulSet workspace container has malformed env")
    root_values = [
        _manifest_field(item, "value")
        for item in env
        if _manifest_field(item, "name") == WORKSPACE_ROOT_ENV_NAME
    ]
    if not root_values:
        if working_dir != DEFAULT_WORKSPACE_ROOT:
            raise ConfigError(
                "legacy StatefulSet has no WORKSPACE_ROOT but its workspace container workingDir is "
                f"{working_dir!r}; only the legacy default {DEFAULT_WORKSPACE_ROOT!r} can be recovered safely"
            )
        root = DEFAULT_WORKSPACE_ROOT
    else:
        if len(root_values) != 1:
            raise ConfigError("StatefulSet workspace container has multiple WORKSPACE_ROOT entries")
        try:
            root = validate_workspace_root(root_values[0])
        except ValueError as exc:
            raise ConfigError(f"StatefulSet workspace container has an unsafe WORKSPACE_ROOT: {exc}") from exc
        if root != working_dir:
            raise ConfigError(
                f"StatefulSet WORKSPACE_ROOT {root!r} does not match its workspace container workingDir {working_dir!r}"
            )

    volume_mounts = _manifest_field(container, "volumeMounts", "volume_mounts")
    if not isinstance(volume_mounts, (list, tuple)):
        raise ConfigError("StatefulSet workspace container has no inspectable volumeMounts")
    workspace_mounts = [
        item for item in volume_mounts if _manifest_field(item, "name") == "ws"
    ]
    if len(workspace_mounts) != 1:
        raise ConfigError(
            "StatefulSet workspace container must have exactly one volumeMount named 'ws'"
        )
    mount_path = _manifest_field(workspace_mounts[0], "mountPath", "mount_path")
    try:
        mount_path = validate_workspace_root(mount_path)
    except ValueError as exc:
        raise ConfigError(f"StatefulSet workspace volumeMount has an unsafe mountPath: {exc}") from exc
    if mount_path != root:
        raise ConfigError(
            f"StatefulSet workspace volumeMount path {mount_path!r} does not match WORKSPACE_ROOT {root!r}"
        )
    return root


def _runtime_not_serving_yet(exc: BaseException) -> bool:
    """True when a failed connect means "the runtime is not serving yet", so the same connect may succeed a moment later.

    A refused or dropped connection, a hello that timed out, and a gateway that answers 404/502/503/504 for a backend it has not
    reached yet. NOT a 401/403 (the token is wrong: waiting cannot fix it), a TLS failure, a protocol error (``RuntimeError`` from
    the hello) or anything else: those fail at once with their own error.
    """
    if isinstance(exc, aiohttp.WSServerHandshakeError):
        return exc.status in _GATEWAY_NOT_READY_STATUSES
    if isinstance(exc, aiohttp.ClientSSLError):
        return False
    return isinstance(exc, (aiohttp.ClientConnectionError, ConnectionError, TimeoutError))


def _generate_workspace_id() -> str:
    return f"ws-{uuid.uuid4().hex[:16]}"


def _pvc_name_for(sts_name: str) -> str:
    """StatefulSet's volumeClaimTemplate name is ``ws``; K8s names PVCs
    ``<vct>-<sts>-<ordinal>``. For replicas=1 the only PVC is index 0."""
    return f"ws-{sts_name}-0"


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Merge ``overlay`` onto ``base`` per the workspace-backends spec:
    scalars overlay (overlay wins), dicts recurse, lists extend (base
    first), ``None`` in overlay removes the base key."""
    out = copy.deepcopy(base)
    for k, v in overlay.items():
        if v is None and k in out:
            del out[k]
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        elif isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = list(out[k]) + list(v)
        else:
            out[k] = v
    return out


# What a template's Kubernetes overlays may set (security review 2026-10-08, INJ-02). An ALLOWLIST: the denylist it
# replaced let Secret, PVC and projected volume sources, a service account, node pinning and extra containers through.
# Each spec maps a key to ``None`` (a plain scalar value), a nested spec (a mapping checked the same way) or a one-item
# list holding the spec every list element must match, or a ``frozenset`` of the only values allowed. It holds for
# every caller, admins included; there is no per-template way around it.
_SCALAR = None
_VOLUME_ALLOWED: dict[str, Any] = {
    "name": _SCALAR,
    "emptyDir": {"medium": _SCALAR, "sizeLimit": _SCALAR},
    "configMap": {
        "name": _SCALAR, "defaultMode": _SCALAR, "optional": _SCALAR,
        "items": [{"key": _SCALAR, "path": _SCALAR, "mode": _SCALAR}],
    },
}
_VOLUME_MOUNT_ALLOWED: dict[str, Any] = {
    "name": _SCALAR, "mountPath": _SCALAR, "readOnly": _SCALAR, "subPath": _SCALAR,
}
# Pod-level keys. ``shareProcessNamespace`` is here because the manifest sets it and a template may turn it off;
# ``dnsPolicy`` / ``restartPolicy`` / ``terminationGracePeriodSeconds`` are pod behaviour with no host or cluster reach.
# ``automountServiceAccountToken`` and the pod ``securityContext`` (security review 2026-11-23, 5.2): the manifest now
# writes its own safe defaults (no service-account token, the container securityContext below), and an admin may
# adjust them through these keys. The host-namespace keys (hostNetwork, hostPID, hostIPC) and the service account stay
# off the list, so no overlay reaches the host or the cluster.
# A ``frozenset`` spec is a closed choice: the value must be one of its members (matching type, so ``0`` is not
# ``False``). Security review 2026-11-23 (5.2, fix round 1): the allowlist binds admins too, so a security key admits
# only values that keep the pod at or above the Pod Security Standard "baseline": never ``privileged``, never
# privilege escalation, never an unmasked /proc, never an Unconfined seccomp or AppArmor profile, and only the baseline
# capability adds. ``seLinuxOptions``, ``windowsOptions`` and ``sysctls`` are not on the list at all.
_ONLY_FALSE = frozenset({False})
_CONFINED_PROFILE_TYPES = frozenset({"RuntimeDefault", "Localhost"})
_BASELINE_CAPABILITIES = frozenset({
    "AUDIT_WRITE", "CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "MKNOD", "NET_BIND_SERVICE", "SETFCAP",
    "SETGID", "SETPCAP", "SETUID", "SYS_CHROOT",
})
_SECCOMP_PROFILE_ALLOWED: dict[str, Any] = {"type": _CONFINED_PROFILE_TYPES, "localhostProfile": _SCALAR}
# ``drop`` only narrows, so any name is fine there; ``add`` is held to the baseline set.
_CAPABILITIES_ALLOWED: dict[str, Any] = {"add": [_BASELINE_CAPABILITIES], "drop": [_SCALAR]}
_APPARMOR_PROFILE_ALLOWED: dict[str, Any] = {
    "type": _CONFINED_PROFILE_TYPES, "localhostProfile": _SCALAR, "localhost": _SCALAR,
}
# The v1 SecurityContext / PodSecurityContext surface that stays admin-adjustable. The pod form adds ``fsGroup`` /
# ``supplementalGroups`` (a container cannot set them).
_POD_SECURITY_CONTEXT_ALLOWED: dict[str, Any] = {
    "runAsUser": _SCALAR,
    "runAsGroup": _SCALAR,
    "runAsNonRoot": _SCALAR,
    "fsGroup": _SCALAR,
    "supplementalGroups": [_SCALAR],
    "seccompProfile": _SECCOMP_PROFILE_ALLOWED,
}
_CONTAINER_SECURITY_CONTEXT_ALLOWED: dict[str, Any] = {
    "allowPrivilegeEscalation": _ONLY_FALSE,
    "apparmorProfile": _APPARMOR_PROFILE_ALLOWED,
    "appArmorProfile": _APPARMOR_PROFILE_ALLOWED,
    "capabilities": _CAPABILITIES_ALLOWED,
    "privileged": _ONLY_FALSE,
    "procMount": frozenset({"Default"}),
    "readOnlyRootFilesystem": _SCALAR,
    "runAsGroup": _SCALAR,
    "runAsNonRoot": _SCALAR,
    "runAsUser": _SCALAR,
    "seccompProfile": _SECCOMP_PROFILE_ALLOWED,
}
_POD_OVERRIDES_ALLOWED: dict[str, Any] = {
    "shareProcessNamespace": _SCALAR,
    "dnsPolicy": _SCALAR,
    "restartPolicy": _SCALAR,
    "terminationGracePeriodSeconds": _SCALAR,
    "automountServiceAccountToken": _SCALAR,
    "securityContext": _POD_SECURITY_CONTEXT_ALLOWED,
}
# The container securityContext every workspace pod ships with (security review 2026-11-23, 5.2, ruling R8): no
# privilege escalation, no capabilities (the runtime needs none: it binds port 5959, above 1024, and does no
# chown/setuid/mount) and the kernel's default seccomp filter. The runtime image runs as root (its Dockerfile sets no
# USER), so ``runAsNonRoot`` is deliberately NOT set: it would make the pod unrunnable. An admin's
# ``container_security_context_overrides`` (the v1 surface, allowlisted above) is deep-merged OVER this, so it may add
# a capability back or loosen a field, but it is validated before it reaches the manifest.
_BASE_CONTAINER_SECURITY_CONTEXT: dict[str, Any] = {
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "seccompProfile": {"type": "RuntimeDefault"},
}


def _assert_allowlisted(value: Any, spec: Any, *, source: str, path: str = "") -> None:
    """Refuse ``value`` unless every key in it is on ``spec`` (see :data:`_POD_OVERRIDES_ALLOWED`).

    Raises :class:`ConfigError` naming the offending key and its dotted path.
    """
    where = path or "<root>"
    if isinstance(spec, frozenset):
        # Capability names may arrive lower-case or CAP_-prefixed; compare the canonical form.
        checked = value
        if spec is _BASELINE_CAPABILITIES and isinstance(value, str):
            if not value.isascii():
                # str.upper is Unicode-aware (U+212A folds to "K", the fi ligature to "FI"): a non-ASCII name could
                # pass the baseline comparison while the manifest carries the raw name (X3.3).
                raise ConfigError(
                    f"{source} sets {where} to {value!r}, a capability name with non-ASCII characters; "
                    "capability names are ASCII. Refused for safety."
                )
            checked = value.upper().removeprefix("CAP_")
        if not any(checked == a and type(checked) is type(a) for a in spec):
            allowed = ", ".join(sorted(map(str, spec)))
            raise ConfigError(
                f"{source} sets {where} to {value!r}, which is not permitted (allowed: {allowed}). "
                "Refused for safety."
            )
        return
    if spec is _SCALAR:
        if isinstance(value, (dict, list)):
            raise ConfigError(
                f"{source} sets {where} to a structured value; only a plain value is allowed there. Refused for safety."
            )
        return
    if isinstance(spec, list):
        if not isinstance(value, list):
            raise ConfigError(f"{source} sets {where} to a non-list value. Refused for safety.")
        for i, item in enumerate(value):
            _assert_allowlisted(item, spec[0], source=source, path=f"{path}[{i}]")
        return
    if not isinstance(value, dict):
        raise ConfigError(f"{source} sets {where} to a non-object value. Refused for safety.")
    for k, v in value.items():
        if k not in spec:
            allowed = ", ".join(sorted(spec)) or "nothing"
            raise ConfigError(
                f"{source} sets K8s field {k!r} (at {where}.{k}), which is not on the allowlist "
                f"(allowed here: {allowed}). Refused for safety."
            )
        _assert_allowlisted(v, spec[k], source=source, path=f"{path}.{k}")


def _validate_template_overrides(template: WorkspaceTemplate) -> None:
    """Refuse a template whose Kubernetes overlays leave the allowlist. Called before the manifest is built, and by the
    template write paths, so a template that would produce a privileged or cluster-reaching Pod fails loudly."""
    if not isinstance(template.backend, KubernetesTemplateConfig):
        return
    tcfg = template.backend
    try:
        validate_kubernetes_workspace_volume_identity(
            tcfg.extra_volumes,
            tcfg.extra_volume_mounts,
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    _assert_allowlisted(tcfg.pod_overrides or {}, _POD_OVERRIDES_ALLOWED, source="pod_overrides")
    _assert_allowlisted(
        [vol.model_dump(exclude_none=True) for vol in tcfg.extra_volumes], [_VOLUME_ALLOWED],
        source="extra_volumes",
    )
    _assert_allowlisted(
        [vm.model_dump(exclude_none=True) for vm in tcfg.extra_volume_mounts], [_VOLUME_MOUNT_ALLOWED],
        source="extra_volume_mounts",
    )
    _assert_allowlisted(
        tcfg.container_security_context_overrides or {}, _CONTAINER_SECURITY_CONTEXT_ALLOWED,
        source="container_security_context_overrides",
    )


# The two keys of the per-workspace Secret (see ``_create_secret``). The container ``envFrom``s that Secret, and an explicit ``env``
# entry beats ``envFrom`` in Kubernetes, so a template or override that set either name would replace the token the platform
# dials the runtime with. The token comes only from the Secret: neither source is taken for these names. ``WorkspaceRegistry
# .materialise`` refuses such a name with a 422 that names it (``primer.workspace.env_names``, lead ruling 17), so this drop is
# the safety net for a caller that reaches the backend another way.
_RUNTIME_TOKEN_ENV_NAMES: frozenset[str] = RUNTIME_TOKEN_ENV_NAMES

_GIB = 2**30
_MIB = 2**20


def _bytes_to_quantity(n: int) -> str:
    """A Kubernetes quantity for ``n`` bytes: ``<n>Gi`` when it is whole GiB, ``<n>Mi`` when whole MiB, else the plain number."""
    if n % _GIB == 0:
        return f"{n // _GIB}Gi"
    if n % _MIB == 0:
        return f"{n // _MIB}Mi"
    return str(n)


def _build_statefulset_manifest(
    *,
    sts_name: str,
    namespace: str,
    workspace_id: str,
    template: WorkspaceTemplate,
    provider_cfg: KubernetesWorkspaceConfig,
    obj_name: str | None = None,
    overrides: WorkspaceTemplateOverrides | None = None,
    subprocess_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Compose the StatefulSet body for a workspace Pod.

    ``obj_name`` is the per-workspace object name (Secret + Headless
    Service share it; see :func:`primer.workspace.k8s.naming.k8s_object_name`).
    The container ``envFrom``s this Secret to inherit ``RUNTIME_TOKEN``,
    and ``spec.serviceName`` is set to ``obj_name`` so the STS binds to
    the matching Headless Service. ``workspace-id=<id>`` lands on the pod
    template labels to match the Service selector.

    ``overrides`` are this workspace's own tweaks (platform revamp 2026-10): their ``env`` goes on top of the template's in
    the container's ``env`` (never the runtime token names), and ``resources`` replaces the template's CPU and memory (and
    the GPU, when the template has one, is added) and the PVC request. The template's placement fields land on the pod:
    ``nodeSelector``, ``tolerations``, ``serviceAccountName`` and, on the container, ``imagePullPolicy``. They are set
    BEFORE ``pod_overrides`` is merged, which cannot set any of them (see :data:`_POD_OVERRIDES_ALLOWED`).

    The pod ships ``automountServiceAccountToken: false`` (a named service account opts back in) and the container
    ships :data:`_BASE_CONTAINER_SECURITY_CONTEXT`; both are written BEFORE the allowlisted overlays are merged, so an
    admin may adjust them through ``pod_overrides`` / ``container_security_context_overrides`` (security review
    2026-11-23, 5.2).

    ``subprocess_timeout_seconds`` (the deployment's ``AppConfig`` deadline) is
    injected as ``PRIMER_SUBPROCESS_TIMEOUT_SECONDS`` so the runtime's default
    exec deadline matches the local backend's bound (review 2026-11-23, 5.5:
    the runtime reads the env var, defaulting to 120 s when unset).
    """
    assert isinstance(template.backend, KubernetesTemplateConfig)
    _validate_template_overrides(template)
    tcfg = template.backend
    if obj_name is None:
        from primer.workspace.k8s.naming import k8s_object_name
        obj_name = k8s_object_name(workspace_id)

    merged = BaseWorkspaceBackend.merge_overrides(template, overrides)
    refused_env = sorted(name for name in merged.env if name in _RUNTIME_TOKEN_ENV_NAMES)
    if refused_env:
        logger.warning(
            "workspace %s: not setting env %s from the template or overrides; the runtime token comes only from "
            "the workspace Secret", workspace_id, ", ".join(refused_env),
        )
    size = overrides.resources if overrides is not None else None
    runtime_env = {
        key: value
        for key, value in merged.env_unwrapped().items()
        if key not in _RUNTIME_TOKEN_ENV_NAMES
    }
    runtime_env[WORKSPACE_ROOT_ENV_NAME] = tcfg.workdir
    if subprocess_timeout_seconds is not None and subprocess_timeout_seconds > 0:
        runtime_env["PRIMER_SUBPROCESS_TIMEOUT_SECONDS"] = f"{subprocess_timeout_seconds:g}"

    base_container: dict[str, Any] = {
        "name": "workspace",
        "image": tcfg.image,
        "workingDir": tcfg.workdir,
        "volumeMounts": [
            {"name": "ws", "mountPath": tcfg.workdir},
        ] + [vm.model_dump(exclude_none=True) if hasattr(vm, "model_dump") else dict(vm) for vm in tcfg.extra_volume_mounts],
        "env": [
            {"name": k, "value": v}
            for k, v in runtime_env.items()
        ],
        "envFrom": [
            {"secretRef": {"name": obj_name}},
        ],
        "ports": [
            {"name": "runtime", "containerPort": 5959},
        ],
    }
    if template.strict_write_locking:
        base_container["env"].append(
            {"name": "PRIMER_STRICT_WRITE_LOCKING", "value": "1"}
        )
    if tcfg.entrypoint is not None:
        base_container["command"] = list(tcfg.entrypoint)
    else:
        base_container["command"] = ["python", "-m", "primer_runtime.server"]
    if tcfg.args is not None:
        base_container["args"] = list(tcfg.args)
    if tcfg.image == OLD_DOCKER_RUNTIME_IMAGE:
        # A name for an image built by hand: it runs where a node has it, whatever the template's own policy says.
        base_container["imagePullPolicy"] = "Never"
    elif tcfg.image_pull_policy is not None:
        base_container["imagePullPolicy"] = tcfg.image_pull_policy
    # Requests = limits. A per-workspace size wins over the template's, field by field.
    cpu_cores = size.cpu_cores if size is not None and size.cpu_cores is not None else template.resources.cpu_cores
    memory_bytes = (
        size.memory_bytes if size is not None and size.memory_bytes is not None else template.resources.memory_bytes
    )
    limits: dict[str, str] = {}
    if cpu_cores is not None:
        limits["cpu"] = str(cpu_cores)
    if memory_bytes is not None:
        limits["memory"] = str(memory_bytes)
    if tcfg.gpu is not None:
        limits[tcfg.gpu.resource_name] = str(tcfg.gpu.count)
    if limits:
        base_container["resources"] = {"limits": limits, "requests": dict(limits)}

    # The built-in safe container securityContext (see :data:`_BASE_CONTAINER_SECURITY_CONTEXT`); an admin's
    # allowlisted overrides are deep-merged over it (validated by ``_validate_template_overrides`` above).
    base_container["securityContext"] = copy.deepcopy(_BASE_CONTAINER_SECURITY_CONTEXT)
    if tcfg.container_security_context_overrides:
        base_container["securityContext"] = _deep_merge(
            base_container["securityContext"], tcfg.container_security_context_overrides,
        )

    container = base_container

    base_pod: dict[str, Any] = {
        "containers": [container],
        # The container always gets a ``command`` above, and a Kubernetes ``command`` replaces the image's ENTRYPOINT,
        # so the init baked into the runtime image (tini) never runs in a workspace pod. With a shared process
        # namespace the pod's pause container is PID 1 and reaps the processes an exec leaves orphaned (without an init
        # they stay zombies for the life of the pod). A template can turn it off through ``pod_overrides``.
        "shareProcessNamespace": True,
        "volumes": [v.model_dump(exclude_none=True) if hasattr(v, "model_dump") else dict(v) for v in tcfg.extra_volumes],
    }
    if provider_cfg.image_pull_secrets:
        base_pod["imagePullSecrets"] = [
            {"name": n} for n in provider_cfg.image_pull_secrets
        ]
    if tcfg.node_selector:
        base_pod["nodeSelector"] = dict(tcfg.node_selector)
    if tcfg.tolerations:
        base_pod["tolerations"] = [t.model_dump(exclude_none=True) for t in tcfg.tolerations]
    if tcfg.service_account_name is not None:
        # A named service account mounts its token: the operator chose that SA (security review 2026-11-23, 5.2).
        base_pod["serviceAccountName"] = tcfg.service_account_name
    else:
        # No service account: the pod needs no token (the platform dials it; it dials nothing in-cluster), so keep
        # the namespace default's token out of it. An admin may set the flag either way through pod_overrides.
        base_pod["automountServiceAccountToken"] = False

    pod = _deep_merge(base_pod, tcfg.pod_overrides or {})

    labels = {
        "primer.workspace.id": workspace_id,
        "workspace-id": workspace_id,
        "app.kubernetes.io/managed-by": "primer",
    }
    annotations: dict[str, str] = {}

    disk_bytes = size.disk_bytes if size is not None else None
    pvc_spec: dict[str, Any] = {
        "accessModes": list(tcfg.pvc_access_modes),
        "resources": {
            "requests": {"storage": _bytes_to_quantity(disk_bytes) if disk_bytes is not None else tcfg.pvc_size},
        },
    }
    if tcfg.storage_class is not None:
        pvc_spec["storageClassName"] = tcfg.storage_class

    return {
        "apiVersion": "apps/v1",
        "kind": "StatefulSet",
        "metadata": {
            "name": sts_name,
            "namespace": namespace,
            "labels": labels,
            "annotations": annotations,
        },
        "spec": {
            "replicas": 1,
            "serviceName": obj_name,
            "selector": {"matchLabels": {"workspace-id": workspace_id}},
            "template": {
                "metadata": {
                    "labels": labels,
                    "annotations": annotations,
                },
                "spec": pod,
            },
            "volumeClaimTemplates": [
                {
                    "metadata": {"name": "ws"},
                    "spec": pvc_spec,
                },
            ],
        },
    }


class KubernetesWorkspaceBackend(BaseWorkspaceBackend):
    """Materialises workspaces as single-replica StatefulSets."""

    # What ``initialize`` built and ``aclose`` must release (review W20): the API client (an aiohttp session) and the service
    # account's CA bundle written to a temp file. None when the APIs were injected.
    _api_client: Any = None
    _ca_file: str | None = None
    # The aiohttp session every port-forward dial shares (``port_forward`` reachability only); closed in ``aclose``.
    _ws_session: aiohttp.ClientSession | None = None
    # An empty, immutable default for a backend built without ``__init__`` (the tests build one with
    # ``__new__``); it cannot be written to, so nothing is shared between backends. ``__init__`` sets its own dict.
    _port_forwards: Mapping[str, PortForward] = MappingProxyType({})

    def __init__(
        self,
        config: KubernetesWorkspaceConfig,
        *,
        core_v1=None,
        apps_v1=None,
        custom_objects=None,
        ws_api=None,
        subprocess_timeout_seconds: float | None = None,
    ) -> None:
        super().__init__()
        self._config = config
        # The deployment's subprocess deadline (AppConfig.subprocess_timeout_seconds):
        # injected into every pod's env so the runtime's default exec deadline
        # matches the local backend's bound (the runtime reads
        # PRIMER_SUBPROCESS_TIMEOUT_SECONDS, defaulting to 120 s when unset).
        self._subprocess_timeout_seconds = subprocess_timeout_seconds
        # Apply the namespace's default-deny egress NetworkPolicy at backend
        # start (this provider config's default_deny_egress): no egress for
        # the workspace pods unless the operator adds allow rules.
        self._k8s_default_deny_egress = config.default_deny_egress
        self._core_v1 = core_v1
        self._apps_v1 = apps_v1
        self._custom_objects = custom_objects
        self._ws_api = ws_api
        self._workspaces: dict[str, SandboxWorkspace] = {}
        # One ``PortForward`` per workspace, when the provider reaches pods through ``kubectl port-forward``:
        # created on first connect, closed on destroy, roll back and ``aclose``.
        self._port_forwards: dict[str, PortForward] = {}
        self._check_port_forward_connection()

    def _check_port_forward_connection(self) -> None:
        """Refuse ``port_forward`` reachability without a ``kubeconfig`` connection, with a sentence that names the
        setting. kubectl would need the token in a file or an argument for an in-cluster or
        service-account-token connection, so the form is refused instead."""
        reachability = self._config.reachability
        if isinstance(reachability, K8sReachabilityPortForward) and not isinstance(
            self._config.connection, K8sConnectionKubeconfig
        ):
            raise ConfigError(
                "port_forward reachability needs a kubeconfig connection: with an in-cluster or "
                "service-account-token connection kubectl would need the token in a file or an argument"
            )

    def _port_forward_for(self, workspace_id: str, pod_name: str) -> PortForward | None:
        """The ``PortForward`` for a workspace, created on first use when the provider reaches pods through kubectl."""
        reachability = self._config.reachability
        if not isinstance(reachability, K8sReachabilityPortForward):
            return None
        connection = self._config.connection
        assert isinstance(connection, K8sConnectionKubeconfig)  # refused at construction without one
        pf = self._port_forwards.get(workspace_id)
        if pf is None:
            pf = PortForward(
                kubectl=reachability.kubectl,
                kubeconfig=connection.path,
                context=connection.context,
                namespace=self._config.namespace,
                pod_name=pod_name,
            )
            self._port_forwards[workspace_id] = pf
        return pf

    async def _close_port_forward(self, workspace_id: str) -> None:
        # The immutable default (a backend built without ``__init__``) has no entry to pop; guard before the pop so it
        # never tries to write to the mapping.
        if workspace_id in self._port_forwards:
            pf = self._port_forwards.pop(workspace_id, None)
            if pf is not None:
                await close_shielded(pf, what=f"port-forward of workspace {workspace_id}")

    def _runtime_client(self, url: str, token: str, *, workspace_id: str) -> RuntimeClient:
        """A ``RuntimeClient`` for a workspace: over ``url`` normally, or over a ``dial`` that asks the workspace's
        ``PortForward`` for its address each time, so a reconnect finds the new port when kubectl was restarted
       ."""
        if not isinstance(self._config.reachability, K8sReachabilityPortForward):
            return RuntimeClient(url=url, token=token)
        return RuntimeClient(
            url=url, token=token,
            dial=functools.partial(self._dial_port_forward, workspace_id, token),
        )

    def _session(self) -> aiohttp.ClientSession:
        """One session shared by every port-forward dial of this backend (closed in :meth:`aclose`)."""
        if self._ws_session is None or self._ws_session.closed:
            self._ws_session = aiohttp.ClientSession()
        return self._ws_session

    async def _dial_port_forward(
        self, workspace_id: str, token: str,
    ) -> aiohttp.ClientWebSocketResponse:
        """Open the WS through the workspace's ``PortForward``, with the token and the size limit exactly as
        :meth:`RuntimeClient._do_connect` sends them (the token is never logged).

        A failed dial ends the ``PortForward`` before raising, so the next attempt starts a NEW kubectl (the old one
        may be forwarding to a pod that has moved, or its port is stale).
        """
        pf = self._port_forwards.get(workspace_id)
        if pf is None:
            raise ConfigError(f"no port-forward for workspace {workspace_id!r}")
        url = await pf.url()
        try:
            return await self._session().ws_connect(
                url, headers={"Authorization": f"Bearer {token}"}, max_msg_size=_MAX_WS_MSG_SIZE,
            )
        except BaseException:
            await pf.aclose()
            raise

    async def initialize(self) -> None:
        if self._initialised:
            return
        if self._core_v1 is None or self._apps_v1 is None or self._custom_objects is None:
            from kubernetes_asyncio import client, config as kconfig

            conn = self._config.connection
            if isinstance(conn, K8sConnectionInCluster):
                kconfig.load_incluster_config()
                api_client = client.ApiClient()
            elif isinstance(conn, K8sConnectionKubeconfig):
                await kconfig.load_kube_config(
                    config_file=conn.path,
                    context=conn.context,
                )
                api_client = client.ApiClient()
            elif isinstance(conn, K8sConnectionServiceAccountToken):
                cfg = client.Configuration()
                cfg.host = conn.apiserver_url
                cfg.api_key = {
                    "authorization": f"Bearer {conn.token.get_secret_value()}",
                }
                # Trust the supplied PEM bundle for the apiserver.
                import tempfile
                ca_file = tempfile.NamedTemporaryFile(
                    mode="w", suffix=".pem", delete=False,
                )
                ca_file.write(conn.ca_data)
                ca_file.close()
                self._ca_file = ca_file.name
                cfg.ssl_ca_cert = ca_file.name
                api_client = client.ApiClient(configuration=cfg)
            else:
                raise ConfigError(
                    f"unknown k8s connection kind {conn.kind!r}"
                )
            self._api_client = api_client
            if self._core_v1 is None:
                self._core_v1 = client.CoreV1Api(api_client)
            if self._apps_v1 is None:
                self._apps_v1 = client.AppsV1Api(api_client)
            if self._custom_objects is None:
                self._custom_objects = client.CustomObjectsApi(api_client)
        if self._k8s_default_deny_egress:
            await self._ensure_default_deny_egress_policy()
        self._initialised = True

    async def _ensure_default_deny_egress_policy(self) -> None:
        """Apply the namespace's default-deny egress NetworkPolicy (opt-in).

        Idempotent: a 409 (the policy already exists - a second replica, a
        previous run, or the operator created it) is the success case. The
        success check is the exception's STATUS, not a text match: a
        different failure whose message happens to carry "409" must
        propagate, or the backend would start with the egress hole open. The
        backend never deletes the policy: removing it while a workspace pod
        still runs would open the egress the flag closes, so the operator
        owns its lifecycle (see primer.workspace.k8s.network_policy). A
        failure that is NOT a 409 (e.g. the service account lacks the
        networkpolicies grant) propagates: the opt-in was asked for, and
        starting up with the egress hole open silently would be worse.
        """
        assert self._custom_objects is not None
        try:
            await self._custom_objects.create_namespaced_custom_object(
                group="networking.k8s.io",
                version="v1",
                namespace=self._config.namespace,
                plural="networkpolicies",
                body=build_default_deny_egress_policy_manifest(self._config.namespace),
            )
            logger.info(
                "workspace namespace %r: applied the default-deny egress NetworkPolicy",
                self._config.namespace,
            )
        except Exception as exc:
            # The status code, not the text (the house idiom of _tracked): a different failure whose
            # message happens to carry "409" must not read as "already exists" and leave the egress
            # hole open (X3 round 1, M2).
            status = getattr(exc, "status", None)
            if isinstance(status, int) and status == 409:
                return  # already applied
            raise

    async def aclose(self) -> None:
        async with self._lock:
            for ws in list(self._workspaces.values()):
                try:
                    await ws.aclose()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("aclose on workspace failed: %s", exc)
                # The handle's aclose only releases it; the runtime connection is its sandbox's (review W20).
                await close_shielded(ws.sandbox, what=f"workspace {ws.id} runtime client on backend close")
            self._workspaces.clear()
            # Every kubectl port-forward process ends here: none may outlive the backend.
            for workspace_id in list(self._port_forwards):
                await self._close_port_forward(workspace_id)
            if self._ws_session is not None:
                try:
                    await self._ws_session.close()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("closing the port-forward WS session failed: %s", exc)
                self._ws_session = None
            if self._api_client is not None:
                try:
                    await self._api_client.close()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("closing the kubernetes API client failed: %s", exc)
                # The APIs were built on it: a later initialize builds them again.
                self._api_client = self._core_v1 = self._apps_v1 = self._custom_objects = None
            if self._ca_file is not None:
                try:
                    os.unlink(self._ca_file)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    logger.warning("removing the kubernetes CA file %s failed: %s", self._ca_file, exc)
                self._ca_file = None
            self._initialised = False

    async def create(
        self,
        template: WorkspaceTemplate,
        *,
        overrides: WorkspaceTemplateOverrides | None = None,
        workspace_id: str | None = None,
        resolvers: FileResolvers | None = None,
    ) -> Workspace:
        """Materialise a workspace as Secret + Headless Service + StatefulSet
        and wire a :class:`SandboxWorkspace` over a :class:`WSSandbox` over
        :class:`RuntimeClient`.

        ``workspace_id`` is generated when not supplied so this matches the
        :class:`WorkspaceBackend` ABC signature; callers (and tests) may pin
        the id for predictable K8s object names.
        """
        if not isinstance(template.backend, KubernetesTemplateConfig):
            raise ConfigError(
                f"KubernetesWorkspaceBackend requires template backend kind "
                f"'kubernetes', got {template.backend.kind!r}"
            )
        # Refuse templates whose override passthrough dicts leave the allowlist.
        _validate_template_overrides(template)
        if not self._initialised:
            await self.initialize()
        assert self._core_v1 is not None and self._apps_v1 is not None

        if workspace_id is None:
            workspace_id = _generate_workspace_id()
        obj_name = k8s_object_name(workspace_id)

        # What THIS create has made in the cluster, so a rollback deletes only that (never the objects of a live workspace that
        # already holds the name: its Secret create answers 409 and nothing is recorded).
        created: list[str] = []
        try:
            return await self._build(
                template, overrides=overrides, workspace_id=workspace_id, obj_name=obj_name, resolvers=resolvers,
                created=created,
            )
        except BaseException:
            # BaseException, not Exception: a cancel or a caller's ``asyncio.timeout`` (the pod wait is up to 2 minutes) left
            # the Secret, Service, StatefulSet and its PVC behind with nothing pointing at them, and so did a plain failure
            # after the first object (a StatefulSet the API refused, a pod that never ran, an init command that failed).
            # Nothing else reclaims them: no orphan sweep, and a caller that did not pin the id never learns the generated
            # one. The rollback runs on its own task and the wait for it is bounded: see ``roll_back_shielded``.
            if created:
                await roll_back_shielded(
                    self._roll_back_create(obj_name, created), what=f"k8s create rollback of {workspace_id}",
                )
            # The kubectl port-forward process (if one was started) ends with the create.
            await self._close_port_forward(workspace_id)
            raise

    @staticmethod
    async def _tracked(created: list[str], kind: str, call: Awaitable[Any]) -> Any:
        """Await ``call`` (the create of one cluster object) and record ``kind`` in ``created``.

        Recorded BEFORE the request is awaited: a cancel or a timeout that lands while it is in flight may have created the
        object server side. Withdrawn again only when the API server DEFINITIVELY refused it: an error carrying a 4xx
        ``status`` (a 409 because a live workspace already holds the name, a 403, a 422). A client-side timeout or a dropped
        connection is not a refusal (the request may have been carried out), so the record stays and the rollback's delete,
        which tolerates a 404, is the safe side.
        """
        created.append(kind)
        try:
            return await call
        except Exception as exc:
            status = getattr(exc, "status", None)
            if isinstance(status, int) and 400 <= status < 500:
                created.remove(kind)
            raise

    async def _build(
        self,
        template: WorkspaceTemplate,
        *,
        overrides: WorkspaceTemplateOverrides | None,
        workspace_id: str,
        obj_name: str,
        resolvers: FileResolvers | None,
        created: list[str],
    ) -> Workspace:
        """The body of :meth:`create`: the cluster objects, the pod wait, the runtime connection. ``created`` is filled in as
        the objects are made, for the rollback."""
        assert self._core_v1 is not None and self._apps_v1 is not None

        # 1. Per-workspace Secret with RUNTIME_TOKEN -- the STS will envFrom
        #    this Secret so the runtime container inherits the bearer token
        #    on start-up.
        token = await self._tracked(created, "secret", self._create_secret(workspace_id, obj_name))
        # 2. Headless Service -- gives the Pod stable DNS
        #    (<obj_name>-0.<obj_name>.<ns>.svc.cluster.local).
        await self._tracked(created, "service", self._create_service(workspace_id, obj_name))
        # 3. StatefulSet bound to the Service (serviceName=obj_name) with
        #    envFrom the Secret and workspace-id label on the pod template
        #    so the Service selector matches.
        manifest = _build_statefulset_manifest(
            sts_name=obj_name,
            namespace=self._config.namespace,
            workspace_id=workspace_id,
            template=template,
            provider_cfg=self._config,
            obj_name=obj_name,
            overrides=overrides,
            subprocess_timeout_seconds=self._subprocess_timeout_seconds,
        )
        await self._tracked(created, "statefulset", self._apps_v1.create_namespaced_stateful_set(
            namespace=self._config.namespace,
            body=manifest,
        ))

        # 3b. For gateway_httproute reachability, create the per-workspace
        #     HTTPRoute so the platform can dial the pod through the Gateway.
        #     Done before the pod-wait so a route failure surfaces fast. A
        #     failure rolls back the Secret/Service/StatefulSet just created
        #     (in ``create``) so a bad route does not orphan workspace objects.
        if isinstance(self._config.reachability, K8sReachabilityGateway):
            await self._tracked(created, "httproute", self._create_httproute(workspace_id, obj_name))

        # 4. Wait for the Pod to be Running (pod name is <sts>-0).
        pod_name = f"{obj_name}-0"
        await self._wait_for_pod_running(pod_name)

        # 5. Open the runtime WebSocket and wrap as a Sandbox + Workspace.
        url, client = await self._connect_runtime_for_workspace(
            workspace_id, token, obj_name=obj_name, pod_name=pod_name,
        )
        cached = False
        try:
            sandbox = WSSandbox(
                runtime_client=client,
                container_id=obj_name,
                workspace_root=template.backend.workdir,
            )
            # Resolve every FileSource variant (inline/url/document/secret)
            # up-front via the shared helper; the sandbox writes the
            # resulting bytes via the WS runtime.
            merged = self.merge_overrides(template, overrides)
            workdir = template.backend.workdir

            async def _write(rf):
                await sandbox.write_file(
                    f"{workdir}/{rf.path}",
                    rf.content,
                    mode=int(rf.mode, 8) if rf.mode else None,
                )

            await self.materialize_files_on_backend(
                merged.files, _write, resolvers=resolvers,
            )
            # Run template init_commands in the pod, mirroring the
            # container backend: files land first, then each init command
            # execs via the same runtime client; a non-zero exit surfaces
            # as a ConfigError rather than being silently swallowed.
            init_cmds = merged.init_commands
            env_str = merged.env_unwrapped()
            for cmd in init_cmds:
                res = await sandbox.exec(
                    cmd, workdir=workdir, env=env_str,
                )
                if res.exit_code != 0:
                    raise ConfigError(
                        f"init command failed (rc={res.exit_code}): "
                        f"{cmd!r}\nstderr: {res.stderr}"
                    )
            runtime_meta = WorkspaceRuntimeMeta(
                url=url,
                token=SecretStr(token),
                k8s_object_name=obj_name,
            )
            ws = await SandboxWorkspace.materialise(
                workspace_id=workspace_id,
                template=template,
                sandbox=sandbox,
                backend_kind="kubernetes",
                runtime_meta=runtime_meta,
                workspace_root=template.backend.workdir,
            )
            async with self._lock:
                self._workspaces[workspace_id] = ws
                cached = True
            return ws
        except BaseException:
            # Anything that ends the build before the workspace is cached (a failure, a cancel, a caller's timeout) leaves
            # the connection open and nothing to close it: it is ours to release.
            if not cached:
                await close_shielded(client, what="rollback runtime client")
            raise

    async def _delete_best_effort(
        self, delete_call: Any, name: str, kind: str, *, during: str,
    ) -> None:
        """Delete one namespaced object; a 404 is fine and any other failure is logged, never raised."""
        try:
            await delete_call(name=name, namespace=self._config.namespace)
        except Exception as exc:  # noqa: BLE001
            if "404" not in str(exc):
                logger.warning("%s: %s delete for %r failed: %s", during, kind, name, exc)

    async def _roll_back_create(self, obj_name: str, created: list[str]) -> None:
        """Delete the cluster objects a ``create`` that did not finish made (``created``), newest first.

        Each on its own, so one that fails (logged) does not skip the next, and a 404 is fine; never raises. The PVC is made by
        the StatefulSet's volume claim template, so it goes with the StatefulSet.
        """
        assert self._core_v1 is not None and self._apps_v1 is not None
        made = set(created)
        if "httproute" in made:
            await self._destroy_httproute(obj_name)
        if "statefulset" in made:
            await self._delete_best_effort(
                self._apps_v1.delete_namespaced_stateful_set, obj_name, "statefulset", during="create rollback",
            )
            await self._delete_best_effort(
                self._core_v1.delete_namespaced_persistent_volume_claim, _pvc_name_for(obj_name), "pvc",
                during="create rollback",
            )
        if "service" in made:
            await self._delete_best_effort(
                self._core_v1.delete_namespaced_service, obj_name, "service", during="create rollback",
            )
        if "secret" in made:
            await self._delete_best_effort(
                self._core_v1.delete_namespaced_secret, obj_name, "secret", during="create rollback",
            )

    async def _create_secret(
        self, workspace_id: str, obj_name: str,
    ) -> str:
        """Create the per-workspace Secret holding ``RUNTIME_TOKEN``.

        Returns the freshly-generated bearer token so the caller can both
        wire it into the StatefulSet (``envFrom`` -> Secret) and hand it
        to the platform-side ``RuntimeClient``. The token never leaves
        this process except via the Secret object, which lives in the
        same namespace as the workspace Pod.
        """
        token = secrets.token_urlsafe(32)
        body = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": obj_name,
                "namespace": self._config.namespace,
                "labels": {
                    "workspace-id": workspace_id,
                    "app.kubernetes.io/managed-by": "primer",
                },
            },
            # The runtime container reads ``PRIMER_RUNTIME_TOKEN`` (see
            # primer_runtime.server.build_app); ``RUNTIME_TOKEN`` is the
            # operator-facing alias. The StatefulSet ``envFrom``s this Secret,
            # so every key becomes an env var -- carry both so the runtime
            # starts without the operator having to remap the name (mirrors
            # primer/workspace/runtime/docker.py).
            "stringData": {
                "PRIMER_RUNTIME_TOKEN": token,
                "RUNTIME_TOKEN": token,
            },
        }
        assert self._core_v1 is not None
        await self._core_v1.create_namespaced_secret(
            namespace=self._config.namespace,
            body=body,
        )
        return token

    async def _create_service(
        self, workspace_id: str, obj_name: str,
    ) -> None:
        """Create a Headless Service (``clusterIP: None``) selecting the
        workspace's Pod via ``workspace-id=<id>``.

        Gives each Pod a stable DNS name of the form
        ``<obj_name>-0.<obj_name>.<ns>.svc.cluster.local`` -- required by
        the in-cluster reachability mode so the platform can reach the
        workspace-runtime without relying on Pod IPs.

        Idempotent enough for retry: assumes the caller catches
        ``Conflict`` (409) on re-create.
        """
        assert self._core_v1 is not None
        body = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": obj_name,
                "namespace": self._config.namespace,
                "labels": {
                    "workspace-id": workspace_id,
                    "app.kubernetes.io/managed-by": "primer",
                },
            },
            "spec": {
                "clusterIP": "None",  # headless
                "selector": {"workspace-id": workspace_id},
                "ports": [
                    {"name": "runtime", "port": 5959, "targetPort": 5959},
                ],
            },
        }
        await self._core_v1.create_namespaced_service(
            namespace=self._config.namespace,
            body=body,
        )

    async def _create_httproute(
        self, workspace_id: str, obj_name: str,
    ) -> None:
        """Create the per-workspace Gateway API HTTPRoute routing external
        traffic to the workspace's headless Service (gateway_httproute mode)."""
        assert isinstance(self._config.reachability, K8sReachabilityGateway)
        assert self._custom_objects is not None
        body = build_httproute_manifest(
            reachability=self._config.reachability,
            workspace_id=workspace_id,
            obj_name=obj_name,
            namespace=self._config.namespace,
        )
        await self._custom_objects.create_namespaced_custom_object(
            group="gateway.networking.k8s.io",
            version="v1",
            namespace=self._config.namespace,
            plural="httproutes",
            body=body,
        )

    async def _destroy_httproute(self, obj_name: str) -> None:
        """Best-effort delete of the per-workspace HTTPRoute; 404-tolerant."""
        if self._custom_objects is None:
            return
        try:
            await self._custom_objects.delete_namespaced_custom_object(
                group="gateway.networking.k8s.io",
                version="v1",
                namespace=self._config.namespace,
                plural="httproutes",
                name=obj_name,
            )
        except Exception as exc:  # noqa: BLE001
            if "404" not in str(exc):
                logger.warning(
                    "destroy: httproute delete for %r failed: %s", obj_name, exc,
                )

    async def _connect_runtime_for_workspace(
        self, workspace_id: str, token: str, *, obj_name: str, pod_name: str,
    ) -> tuple[str, RuntimeClient]:
        """The URL and a connected client for a workspace, over the reachability the provider names.

        ``port_forward`` has no static URL: the kubectl process picks the loopback port, so the URL is a placeholder
        and the client's ``dial`` asks the workspace's :class:`PortForward` for the address each time.
        Every other form derives the URL with :func:`build_runtime_url`.
        """
        if isinstance(self._config.reachability, K8sReachabilityPortForward):
            self._port_forward_for(workspace_id, pod_name)
            url = f"port-forward://{self._config.namespace}/{workspace_id}"
            client = await self._connect_runtime(url, token, workspace_id=workspace_id)
            return url, client
        url = build_runtime_url(
            provider_config=self._config,
            workspace_id=workspace_id,
            k8s_object_name=obj_name,
        )
        client = await self._connect_runtime(url, token, workspace_id=workspace_id)
        return url, client

    async def _connect_runtime(self, url: str, token: str, *, workspace_id: str) -> RuntimeClient:
        """A connected :class:`RuntimeClient`, waiting for the runtime in a Running pod to start listening (ticket 01a11543).

        ``_wait_for_pod_running`` returns when the container has STARTED, before the runtime process serves, so the first connect
        can be refused (the first real ``materialise`` on k3s died with ``connect refused :5959``). The connect is retried while the
        failure means "not serving yet" (:func:`_runtime_not_serving_yet`), with a growing pause, until
        ``_RUNTIME_READY_TIMEOUT_S`` has passed; then a :class:`ConfigError` names the workspace and the last error, like the pod wait
        does. Anything else fails at once with its own error.

        Each attempt uses a FRESH client: a failed ``connect`` leaves its aiohttp session behind (and, after a hello timeout, maybe a
        half-open socket), and reusing the client would leak or reuse that. A failed attempt's client is closed before the next, and on a
        cancel; the one returned is the caller's to close (both callers do, on every path that does not cache it).
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _RUNTIME_READY_TIMEOUT_S
        pause = _RUNTIME_READY_POLL_S
        attempt = 0
        while True:
            attempt += 1
            client = self._runtime_client(url, token, workspace_id=workspace_id)
            try:
                await client.connect()
                if attempt > 1:
                    logger.info("workspace %s: the runtime accepted a connection on attempt %d", workspace_id, attempt)
                return client
            except BaseException as exc:
                await close_shielded(client, what=f"runtime client of workspace {workspace_id} (attempt {attempt})")
                if not isinstance(exc, Exception) or not _runtime_not_serving_yet(exc):
                    raise
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise ConfigError(
                        f"the runtime of workspace {workspace_id!r} did not accept a connection within "
                        f"{_RUNTIME_READY_TIMEOUT_S:g}s after its pod was Running ({attempt} attempts; last error: "
                        f"{type(exc).__name__}: {exc}); the runtime may be crash-looping or the gateway route may be missing, "
                        "check the pod's logs and the HTTPRoute"
                    ) from exc
                logger.info(
                    "workspace %s: the runtime is not serving yet (attempt %d: %s: %s); retrying in %.2fs",
                    workspace_id, attempt, type(exc).__name__, exc, min(pause, remaining),
                )
            await asyncio.sleep(min(pause, remaining))
            pause = min(pause * 2, _RUNTIME_READY_MAX_POLL_S)

    async def _wait_for_pod_running(
        self, pod_name: str, *, timeout_seconds: float = 120.0,
    ) -> None:
        deadline = asyncio.get_event_loop().time() + timeout_seconds
        assert self._core_v1 is not None
        while True:
            try:
                pod = await self._core_v1.read_namespaced_pod(
                    pod_name, self._config.namespace,
                )
                phase = pod.status.phase if pod.status else None
                if phase == "Running":
                    return
                if phase in ("Failed", "Succeeded"):
                    raise ConfigError(
                        f"Pod {pod_name!r} reached phase {phase!r} before Running"
                    )
            except Exception as exc:  # noqa: BLE001
                if "404" not in str(exc) and asyncio.get_event_loop().time() > deadline:
                    raise
            if asyncio.get_event_loop().time() > deadline:
                raise ConfigError(
                    f"timed out waiting for Pod {pod_name!r} to enter Running"
                )
            await asyncio.sleep(1.0)

    async def _object_name_in_cluster(self, workspace_id: str) -> str:
        """The object name a workspace lives under: the current one, or the one an id of 43 to 53 characters was created under before the
        StatefulSet name limit was honoured (:func:`~primer.workspace.k8s.naming.legacy_k8s_object_name`) when only that StatefulSet exists."""
        current = k8s_object_name(workspace_id)
        legacy = legacy_k8s_object_name(workspace_id)
        if legacy is None or legacy == current:
            return current
        assert self._apps_v1 is not None
        try:
            await self._apps_v1.read_namespaced_stateful_set(current, self._config.namespace)
            return current
        except Exception as exc:  # noqa: BLE001 - only "absent" lets the old name be tried
            if "404" not in str(exc):
                return current
        try:
            await self._apps_v1.read_namespaced_stateful_set(legacy, self._config.namespace)
        except Exception:  # noqa: BLE001
            return current
        return legacy

    @property
    def api_server(self) -> str:
        """The address of the API server the opened client talks to."""
        assert self._core_v1 is not None
        return self._core_v1.api_client.configuration.host

    async def object_in_cluster(self, workspace_id: str) -> str | None:
        """The first of the objects ``create`` makes for ``workspace_id`` that the cluster holds, as
        ``"<Kind> <name>"``, or None when none of them is there. Only a 404 counts as absent; any other answer raises."""
        await self.initialize()
        assert self._core_v1 is not None and self._apps_v1 is not None
        name = k8s_object_name(workspace_id)
        for kind, read, object_name in (
            ("StatefulSet", self._apps_v1.read_namespaced_stateful_set, name),
            ("Service", self._core_v1.read_namespaced_service, name),
            ("Secret", self._core_v1.read_namespaced_secret, name),
            ("PersistentVolumeClaim", self._core_v1.read_namespaced_persistent_volume_claim, _pvc_name_for(name)),
            ("Pod", self._core_v1.read_namespaced_pod, f"{name}-0"),
        ):
            try:
                await read(name=object_name, namespace=self._config.namespace)
            except Exception as exc:  # noqa: BLE001 -- only "not found" is an answer here
                if getattr(exc, "status", None) == 404:
                    continue
                raise
            return f"{kind} {object_name}"
        return None

    async def clear_for_recreate(self, workspace_id: str) -> None:
        """Before a workspace whose StatefulSet is gone is made again: remove its Secret and Service, on which a new
        create would answer 409. Refused while its volume is still there: a create that failed would delete it."""
        await self.initialize()
        assert self._core_v1 is not None
        name = k8s_object_name(workspace_id)
        pvc = _pvc_name_for(name)
        try:
            await self._core_v1.read_namespaced_persistent_volume_claim(name=pvc, namespace=self._config.namespace)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) != 404:
                raise
        else:
            raise ConfigError(
                f"the StatefulSet of workspace {workspace_id!r} is gone from the cluster but its volume {pvc} is still "
                "there; destroy the workspace to remove it"
            )
        await self._delete_best_effort(self._core_v1.delete_namespaced_secret, name, "secret", during="re-create")
        await self._delete_best_effort(self._core_v1.delete_namespaced_service, name, "service", during="re-create")

    async def runtime_url(self, workspace: SandboxWorkspace) -> str:
        """The address to dial for ``workspace``'s runtime now. With ``port_forward`` that is kubectl's loopback port (a
        kubectl that died is started again); the URL the workspace was made with is only a placeholder there."""
        pf = self._port_forwards.get(workspace.id)
        return await pf.url() if pf is not None else workspace.runtime_meta.url

    async def _reattach(
        self,
        workspace_id: str,
        template: WorkspaceTemplate | None,
    ) -> Workspace | None:
        """Re-attach to a workspace's StatefulSet after a cache miss.

        Called by :meth:`BaseWorkspaceBackend.get` only once the cache
        lookup (with gone-eviction) misses. The StatefulSet may exist from
        a previous process. We need the workspace's template snapshot to
        materialise the SandboxWorkspace wrapper; without one, return None.
        """
        if template is None:
            return None
        if not isinstance(template.backend, KubernetesTemplateConfig):
            raise ConfigError(
                f"re-attach for workspace {workspace_id!r}: template "
                f"backend kind is {template.backend.kind!r}, expected "
                "'kubernetes'"
            )
        if not self._initialised:
            await self.initialize()
        assert self._core_v1 is not None and self._apps_v1 is not None
        obj_name = await self._object_name_in_cluster(workspace_id)
        try:
            statefulset = await self._apps_v1.read_namespaced_stateful_set(
                obj_name, self._config.namespace,
            )
        except Exception as exc:  # noqa: BLE001
            if "404" in str(exc):
                return None
            raise
        workspace_root = _workspace_root_from_statefulset(statefulset)
        if workspace_root != template.backend.workdir:
            raise ConfigError(
                f"StatefulSet workspace root {workspace_root!r} does not match the template snapshot workdir "
                f"{template.backend.workdir!r}"
            )
        pod_name = f"{obj_name}-0"
        # Make sure the Pod is up (the StatefulSet may have been scaled
        # to 0 between sessions).
        try:
            await self._wait_for_pod_running(pod_name)
        except ConfigError:
            # Scaled down -- bring it back up.
            await self._apps_v1.patch_namespaced_stateful_set_scale(
                obj_name, self._config.namespace,
                {"spec": {"replicas": 1}},
            )
            await self._wait_for_pod_running(pod_name)

        # Recover RUNTIME_TOKEN from the per-workspace Secret. Persisted
        # runtime_meta on the workspace row (Task 6.3) will eventually
        # subsume this; until then the Secret is the source of truth
        # because the platform doesn't keep tokens in process memory
        # across restarts.
        token = await self._read_runtime_token(obj_name)

        pf = self._port_forward_for(workspace_id, pod_name)  # None unless the provider reaches pods through kubectl
        url, client = await self._connect_runtime_for_workspace(
            workspace_id, token, obj_name=obj_name, pod_name=pod_name,
        )
        released = False            # the client is no longer this function's to close: cached, or already being closed
        try:
            sandbox = WSSandbox(
                runtime_client=client,
                container_id=obj_name,
                workspace_root=workspace_root,
            )
            reattach_meta = WorkspaceRuntimeMeta(
                url=url,
                token=SecretStr(token),
                k8s_object_name=obj_name,
            )
            ws = await SandboxWorkspace.materialise(
                workspace_id=workspace_id,
                template=template,
                sandbox=sandbox,
                backend_kind="kubernetes",
                runtime_meta=reattach_meta,
                workspace_root=workspace_root,
            )
            async with self._lock:
                existing = self._workspaces.get(workspace_id)
                if existing is None:
                    self._workspaces[workspace_id] = ws
                    released = True                     # the cache owns the client now
                    return ws
            # Another caller materialised first: its workspace wins and OUR client is closed, outside the lock. Marked
            # released first, so a cancel that lands during the close does not close it a second time below.
            released = True
            await close_shielded(client, what="redundant runtime client")
            return existing
        except BaseException:
            # A failure, a cancel or a caller's timeout anywhere between connect() and the cache insert (including the wait
            # for the lock) leaves the connection open and uncached, and the next call connects and leaks another one.
            if not released:
                await close_shielded(client, what="re-attach runtime client")
            # The kubectl port-forward process ends with a failed re-attach, as it does with a failed create.
            if pf is not None and not released:
                await self._close_port_forward(workspace_id)
            raise

    async def _read_runtime_token(self, obj_name: str) -> str:
        """Fetch ``RUNTIME_TOKEN`` out of the per-workspace Secret.

        Used by :meth:`get` to re-attach without holding the token in
        process memory. The Secret's ``stringData`` round-trips through
        the API server as base64 ``data``, so decode if needed.
        """
        assert self._core_v1 is not None
        secret = await self._core_v1.read_namespaced_secret(
            name=obj_name, namespace=self._config.namespace,
        )
        # kubernetes_asyncio returns a V1Secret with .data (b64-encoded)
        # and optionally .string_data on write. Some fakes round-trip via
        # .string_data only.
        data = getattr(secret, "data", None) or {}
        string_data = getattr(secret, "string_data", None) or {}
        # Prefer the canonical key the runtime reads; fall back to the alias
        # for Secrets minted before both keys were written.
        for key in ("PRIMER_RUNTIME_TOKEN", "RUNTIME_TOKEN"):
            if key in string_data:
                return string_data[key]
        import base64
        for key in ("PRIMER_RUNTIME_TOKEN", "RUNTIME_TOKEN"):
            raw = data.get(key)
            if raw is not None:
                return base64.b64decode(raw).decode("utf-8")
        raise ConfigError(
            f"Secret {obj_name!r} missing PRIMER_RUNTIME_TOKEN key"
        )

    async def list(self) -> list[str]:
        """Enumerate every workspace this backend manages.

        Reads the live StatefulSets in the configured namespace (label
        selector ``app.kubernetes.io/managed-by=primer``) and maps each one
        back to its workspace id via its ``primer.workspace.id`` label.
        This survives the API/worker process split and platform restarts:
        a workspace materialised by another process (or a previous run of
        this one) still appears, instead of only the in-memory handles this
        process happens to hold -- bringing K8s ``list()`` to parity with
        the container backend (which lists by container label) and the
        local backend's on-disk durability.

        Falls back to the in-memory set if the cluster query fails so a
        transient API error does not erase locally-known workspaces.
        """
        try:
            if not self._initialised:
                await self.initialize()
            assert self._apps_v1 is not None
            resp = await self._apps_v1.list_namespaced_stateful_set(
                namespace=self._config.namespace,
                label_selector="app.kubernetes.io/managed-by=primer",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "KubernetesWorkspaceBackend.list: cluster query failed; "
                "falling back to in-memory set: %s", exc,
            )
            return list(self._workspaces)
        ids: dict[str, None] = {}
        # Seed with in-memory handles so a workspace mid-create (STS not yet
        # visible) is not dropped from the listing.
        for wid in self._workspaces:
            ids[wid] = None
        for sts in getattr(resp, "items", []) or []:
            metadata = getattr(sts, "metadata", None)
            labels = getattr(metadata, "labels", None) or {}
            wid = (
                labels.get("primer.workspace.id")
                or labels.get("workspace-id")
            )
            if wid:
                ids[wid] = None
        return list(ids)

    async def destroy(self, workspace_id: str) -> None:
        """Tear down a workspace's Pod, Service, Secret, STS and PVC.

        Best-effort: missing objects are silently skipped so partial
        creates roll back cleanly, and a Service or Secret delete that
        fails is logged; a PVC delete that fails raises. Raises
        :class:`NotFoundError` only when the StatefulSet itself doesn't
        exist (the canonical existence signal), after deleting the rest.
        """
        if not self._initialised:
            await self.initialize()
        assert self._core_v1 is not None and self._apps_v1 is not None

        async with self._lock:
            ws = self._workspaces.pop(workspace_id, None)
        if ws is not None:
            # The workspace is going away, so the sessions still on it end with it: that is this call's job, by name, because the
            # workspace's own ``aclose`` only releases the handle (ending them there ended every live session at every shutdown,
            # architecture review A-24). It commits ``session.json`` over the runtime connection, so it is bounded like the closes.
            await end_sessions_shielded(ws, what=f"sessions of workspace {workspace_id} during destroy")
            # Close the runtime WS first so reconnect attempts don't fire
            # while we tear the Pod down underneath them. The workspace's own
            # ``aclose`` releases its handle; the
            # connection itself is its sandbox's client, which nothing else
            # closes, and one left open keeps reconnecting to a pod that no
            # longer exists (only a 404 handshake makes it give up). Both
            # closes are bounded: a silent peer must not hold up the teardown.
            await close_shielded(ws, what=f"workspace {workspace_id} during destroy")
            await close_shielded(ws.sandbox, what=f"workspace {workspace_id} runtime client during destroy")
        # The kubectl port-forward process ends with the workspace, even when it was not cached.
        await self._close_port_forward(workspace_id)

        obj_name = await self._object_name_in_cluster(workspace_id)
        ns = self._config.namespace
        sts_gone = False
        try:
            await self._apps_v1.delete_namespaced_stateful_set(
                name=obj_name, namespace=ns,
            )
        except Exception as exc:  # noqa: BLE001
            if "404" not in str(exc):
                raise
            sts_gone = ws is None
        # The rest is deleted even when the StatefulSet was already gone (review W51): a Secret left behind fails a same-id
        # create with a 409. The Service and the Secret are best effort; a PVC that could not be deleted fails the destroy,
        # because the workspace's data would outlive its row.
        for delete_call, name, kind in (
            (self._core_v1.delete_namespaced_service, obj_name, "service"),
            (self._core_v1.delete_namespaced_secret, obj_name, "secret"),
        ):
            await self._delete_best_effort(delete_call, name, kind, during="destroy")
        pvc_error: Exception | None = None
        try:
            await self._core_v1.delete_namespaced_persistent_volume_claim(name=_pvc_name_for(obj_name), namespace=ns)
        except Exception as exc:  # noqa: BLE001 -- raised below, after the HTTPRoute
            if "404" not in str(exc):
                pvc_error = exc

        # Best-effort cleanup of the per-workspace HTTPRoute (gateway mode).
        if isinstance(self._config.reachability, K8sReachabilityGateway):
            await self._destroy_httproute(obj_name)
        if pvc_error is not None:
            raise pvc_error
        if sts_gone:
            raise NotFoundError(f"workspace {workspace_id!r} not found")


__all__ = ["KubernetesWorkspaceBackend"]
