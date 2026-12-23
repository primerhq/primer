"""A remote provider accepts templates of all three kinds, so the per-workspace size rule that applies is the
TEMPLATE's backend kind, not the provider's own "remote" kind (spec 2026-12-22-remote-workspace-provider-design,
5.6), and its WorkspaceProviderChoice reads its RunnerMachine for the kinds it currently offers (spec 5.1, 5.11).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from primer.api.registries import WorkspaceRegistry
from primer.model.runner import RunnerMachine, RunnerReport
from primer.model.workspace import (
    ContainerTemplateConfig,
    KubernetesTemplateConfig,
    MachineKind,
    RemoteWorkspaceConfig,
    WorkspaceProvider,
    WorkspaceProviderType,
    WorkspaceResourceOverrides,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.workspace.provider_choices import provider_choice
from primer.workspace.size_overrides import ResourceOverrideRefused
from tests.api.test_workspaces import _FakeBackend, _SP

_DOCKER_DISK = "Docker cannot limit a workspace's disk. Remove this override."


def _remote_provider(provider_id: str = "p-remote") -> WorkspaceProvider:
    return WorkspaceProvider(
        id=provider_id, provider=WorkspaceProviderType.REMOTE, config=RemoteWorkspaceConfig(machine_name="office-pc"),
    )


@pytest.fixture
async def world():
    sp = _SP()
    await sp.get_storage(WorkspaceProvider).create(_remote_provider())
    return sp, WorkspaceRegistry(sp, factory=lambda provider: _FakeBackend(provider))


async def test_a_disk_override_on_a_remote_provider_follows_the_template_kind(world):
    """A container-kind template on a remote provider is refused the same disk override, with the same text, a
    Docker (container) provider would refuse -- not silently accepted because the PROVIDER's kind is "remote"."""
    _, registry = world
    template = WorkspaceTemplate(
        id="tpl-remote-container", description="t", provider_id="p-remote", backend=ContainerTemplateConfig(),
    )
    overrides = WorkspaceTemplateOverrides(resources=WorkspaceResourceOverrides(disk_bytes=10 * 2**30))

    with pytest.raises(ResourceOverrideRefused) as exc:
        await registry.create(template=template, overrides=overrides, person=None)

    assert exc.value.provider_kind == "container"
    assert exc.value.fields == ["disk_bytes"]
    assert _DOCKER_DISK in exc.value.message


async def test_a_cpu_override_on_a_remote_kubernetes_template_is_not_refused(world):
    """Kubernetes honours every size field, so the same override on a kubernetes-kind template passes."""
    sp, registry = world
    await sp.get_storage(WorkspaceProvider).create(_remote_provider("p-remote-2"))
    template = WorkspaceTemplate(
        id="tpl-remote-k8s", description="t", provider_id="p-remote-2",
        backend=KubernetesTemplateConfig(image="img"),
    )
    overrides = WorkspaceTemplateOverrides(resources=WorkspaceResourceOverrides(cpu_cores=1.5))

    row = await registry.create(template=template, overrides=overrides, workspace_id="w-k8s", person=None)

    assert row.provider_id == "p-remote-2"


def test_provider_choice_reads_the_machine_for_kinds_and_online():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    row = _remote_provider()
    machine = RunnerMachine(
        id="p-remote", connection_id="c-1", last_seen_at=now,
        report=RunnerReport(
            runner_version="1.0.0", os="linux", arch="x86_64",
            kinds=[MachineKind(kind="local", available=True), MachineKind(kind="container", available=True)],
        ),
    )

    choice = provider_choice(row, machine, now=now)

    assert choice.kind == "remote"
    assert choice.label == "Remote machine"
    assert choice.online is True
    assert [k.kind for k in choice.machine_kinds] == ["local", "container"]


def test_provider_choice_handles_a_remote_row_with_no_machine_yet():
    """A remote provider just created, before its machine has ever joined: no RunnerMachine row to read yet."""
    choice = provider_choice(_remote_provider())

    assert choice.kind == "remote"
    assert choice.online is False
    assert choice.machine_kinds is None
