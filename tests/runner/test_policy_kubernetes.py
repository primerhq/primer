"""``check_kubernetes_template`` is the machine's gate on a Kubernetes workspace template (spec 5.8).

Every refusal names the setting it came from, so the owner can find the line in ``runner.yaml`` that said no. Each
rule has a control (allowed) and a refused case.
"""

from __future__ import annotations

import pytest

from primer.model.common import STORAGE_LOAD_CONTEXT
from primer.model.runner import CreateParams
from primer.model.workspace import (
    DEFAULT_GPU_RESOURCE_NAME,
    ContainerTemplateConfig,
    K8sGpu,
    K8sToleration,
    K8sVolume,
    K8sVolumeMount,
    KubernetesTemplateConfig,
    ResourceLimits,
    WorkspaceTemplate,
)
from primer.runner.policy import NOT_SUPPORTED, KindUnavailable, PolicyRefusal
from primer.runner.policy_kubernetes import FIELD_RULES, check_kubernetes_template
from primer.runner.settings import KubernetesPolicy, RunnerSettings

_GIB = 1024**3

#: Each field of a template that reaches the cluster beyond the workspace's own pod, with a value that sets it.
_CLUSTER_OPTIONS = {
    "service_account_name": "builder",
    "tolerations": [K8sToleration(operator="Exists")],
    "extra_volumes": [K8sVolume(name="extra", emptyDir={})],
    "extra_volume_mounts": [K8sVolumeMount(name="extra", mountPath="/extra")],
    "pod_overrides": {"dnsPolicy": "Default"},
    "container_security_context_overrides": {"runAsUser": 1000},
    "gpu": K8sGpu(count=1, resource_name="amd.com/gpu"),
}


def _settings(*, max_workspaces: int = 20, **kubernetes) -> RunnerSettings:
    policy = {"enabled": True, "namespace": "ws", "kubeconfig": "/k", **kubernetes}
    return RunnerSettings(
        primer_url="https://primer.example.com",
        root="/srv/ws",
        max_workspaces=max_workspaces,
        kubernetes=KubernetesPolicy(**policy),
    )


def _params(
    *, resources: ResourceLimits | None = None, template_resources: ResourceLimits | None = None, **backend
) -> CreateParams:
    backend.setdefault("image", "primer-runtime:1")
    template = WorkspaceTemplate(
        provider_id="remote-1",
        description="",
        backend=KubernetesTemplateConfig(**backend),
        resources=template_resources or ResourceLimits(),
    )
    return CreateParams(workspace_id="ws-1", template=template, resources=resources or ResourceLimits())


def _refused(settings: RunnerSettings, params: CreateParams, *, existing: int = 0) -> PolicyRefusal:
    with pytest.raises(PolicyRefusal) as excinfo:
        check_kubernetes_template(settings, params, existing=existing)
    return excinfo.value


def test_an_ordinary_template_passes_and_comes_back_as_a_copy() -> None:
    params = _params()
    checked, _sizes = check_kubernetes_template(_settings(), params, existing=0)
    assert checked == params.template
    assert checked is not params.template
    assert checked.backend is not params.template.backend


def test_a_switched_off_kind_refuses() -> None:
    refusal = _refused(_settings(enabled=False), _params())
    assert refusal.setting == "kubernetes.enabled"
    assert str(refusal) == "This machine does not allow Kubernetes workspaces (kubernetes.enabled)"


def test_the_last_place_is_allowed_and_one_more_is_not() -> None:
    check_kubernetes_template(_settings(max_workspaces=2), _params(), existing=1)
    assert _refused(_settings(max_workspaces=2), _params(), existing=2).setting == "max_workspaces"


@pytest.mark.parametrize("allowed", [None, ["primer-runtime:1"]], ids=["null", "listed"])
def test_an_allowed_image_passes(allowed) -> None:
    check_kubernetes_template(_settings(allowed_images=allowed), _params(), existing=0)


def test_an_image_that_is_not_listed_is_refused() -> None:
    refusal = _refused(_settings(allowed_images=["other:1"]), _params())
    assert refusal.setting == "kubernetes.allowed_images"
    assert "primer-runtime:1" in str(refusal)


def test_an_empty_image_list_refuses_every_image() -> None:
    """An empty list is a refusal of every image, not a pass (None means any image)."""
    refusal = _refused(_settings(allowed_images=[]), _params())
    assert refusal.setting == "kubernetes.allowed_images"
    assert "primer-runtime:1" in str(refusal)


@pytest.mark.parametrize("field", sorted(_CLUSTER_OPTIONS))
def test_a_cluster_option_is_refused_unless_the_machine_allows_them(field: str) -> None:
    value = _CLUSTER_OPTIONS[field]
    refusal = _refused(_settings(), _params(**{field: value}))
    assert refusal.setting == "kubernetes.allow_cluster_options"
    assert field in str(refusal)

    checked, _sizes = check_kubernetes_template(
        _settings(allow_cluster_options=True), _params(**{field: value}), existing=0
    )
    assert getattr(checked.backend, field) == value


def test_the_default_gpu_name_and_empty_cluster_options_are_allowed() -> None:
    check_kubernetes_template(
        _settings(),
        _params(gpu=K8sGpu(count=2, resource_name=DEFAULT_GPU_RESOURCE_NAME), pod_overrides={}, tolerations=[]),
        existing=0,
    )


@pytest.mark.parametrize(
    ("wanted", "template_cpu", "cap", "expected"),
    [
        (8.0, None, 2.0, 2.0),  # more than the cap
        (1.0, None, 2.0, 1.0),  # less than the cap
        (None, 4.0, 2.0, 2.0),  # the template's size, capped
        (None, 1.0, 2.0, 1.0),  # the template's size, under the cap
        (None, None, 2.0, 2.0),  # nothing asked: the cap applies
        (8.0, None, None, 8.0),  # no cap
        (None, None, None, None),
        (1.0, 4.0, None, 1.0),  # the create's size replaces the template's
    ],
)
def test_the_cpu_is_the_smaller_of_what_is_asked_and_the_cap(wanted, template_cpu, cap, expected) -> None:
    _checked, sizes = check_kubernetes_template(
        _settings(max_cpu_cores=cap),
        _params(
            resources=ResourceLimits(cpu_cores=wanted), template_resources=ResourceLimits(cpu_cores=template_cpu)
        ),
        existing=0,
    )
    assert sizes.cpu_cores == expected


def test_the_memory_cap_is_in_gibibytes() -> None:
    _checked, sizes = check_kubernetes_template(
        _settings(max_memory_gb=1.5),
        _params(template_resources=ResourceLimits(memory_bytes=8 * _GIB)),
        existing=0,
    )
    assert sizes.memory_bytes == int(1.5 * _GIB)


@pytest.mark.parametrize(
    ("wanted", "template_disk", "cap_gb", "expected"),
    [
        (20 * _GIB, "10Gi", 5, 5 * _GIB),  # the create's size, capped
        (3 * _GIB, "10Gi", 5, 3 * _GIB),  # the create's size, under the cap
        (None, "10Gi", 5, 5 * _GIB),  # the template's pvc_size, capped
        (None, "2Gi", 5, 2 * _GIB),  # the template's pvc_size, under the cap
        (None, "10Gi", None, None),  # no cap: the machine leaves the size to the backend
        (None, None, 5, 5 * _GIB),  # nothing asked at create: the template's default pvc_size is wanted, capped
    ],
)
def test_the_disk_cap_is_the_smaller_of_what_is_asked_and_the_cap(wanted, template_disk, cap_gb, expected) -> None:
    backend = {"pvc_size": "10Gi"}
    if template_disk is not None:
        backend["pvc_size"] = template_disk
    _checked, sizes = check_kubernetes_template(
        _settings(max_disk_gb=cap_gb),
        _params(resources=ResourceLimits(disk_bytes=wanted), **backend),
        existing=0,
    )
    assert sizes.disk_bytes == expected


def test_a_pvc_size_that_cannot_be_read_under_a_cap_is_refused() -> None:
    """A row stored before the quantity rules may hold a ``pvc_size`` the parser cannot read (the read path is
    tolerant, the write path is not). With a cap set the machine cannot bound it, so it refuses instead of
    passing the size through."""
    dumped = _params().template.model_dump()
    dumped["backend"]["pvc_size"] = "lots"
    template = WorkspaceTemplate.model_validate(dumped, context=STORAGE_LOAD_CONTEXT)
    params = CreateParams(workspace_id="ws-1", template=template, resources=ResourceLimits())
    refusal = _refused(_settings(max_disk_gb=5), params)
    assert refusal.setting == "kubernetes.max_disk_gb"
    assert "lots" in str(refusal)


def test_a_template_of_another_kind_is_not_supported() -> None:
    template = WorkspaceTemplate(
        provider_id="remote-1", description="", backend=ContainerTemplateConfig(image="primer-runtime:1")
    )
    with pytest.raises(KindUnavailable) as excinfo:
        check_kubernetes_template(_settings(), CreateParams(workspace_id="ws-1", template=template), existing=0)
    assert str(excinfo.value) == NOT_SUPPORTED


def test_every_template_field_has_a_rule() -> None:
    missing = set(KubernetesTemplateConfig.model_fields) - set(FIELD_RULES)
    extra = set(FIELD_RULES) - set(KubernetesTemplateConfig.model_fields)
    assert not missing, f"FIELD_RULES is missing: {sorted(missing)}"
    assert not extra, f"FIELD_RULES has extra names: {sorted(extra)}"
    assert all(reason == "checked" or reason.startswith("free: ") for reason in FIELD_RULES.values())


def test_the_checked_fields_are_the_ones_a_case_above_refuses() -> None:
    checked = {name for name, rule in FIELD_RULES.items() if rule == "checked"}
    assert checked == {"kind", "image", "pvc_size", *_CLUSTER_OPTIONS}
