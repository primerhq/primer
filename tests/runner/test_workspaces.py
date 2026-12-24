"""The runner's Docker workspaces: the record file, the per-id locks, the foreign-object rule, the restart path.

The fake adapter mirrors ``tests/workspace/container/test_container_backend.py``'s: sandboxes are tempdir slots, the
adapter tracks containers and volumes by name. Everything here is about what ``MachineWorkspaces`` adds on top of the
backend: the durable record (written before the container, removed after it is gone), the one-lock-per-id ordering,
the refusal of an id whose container or volume belongs to somebody else, and the restart that finds the container
again through ``backend.get``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import pytest
from aiodocker.exceptions import DockerError
from pydantic import BaseModel, ConfigDict, SecretStr

from primer.int.sandbox import Sandbox
from primer.model.except_ import ConfigError, NotFoundError
from primer.model.runner import CreateParams, CreateResult
from primer.model.workspace import (
    ContainerConnectionSocket,
    ContainerMount,
    ContainerReachabilityConfig,
    ContainerReachabilityHostPort,
    ContainerTemplateConfig,
    ContainerWorkspaceConfig,
    LocalTemplateConfig,
    ResourceLimits,
    VolumeMount,
    WorkspaceResourceOverrides,
    WorkspaceTemplate,
)
from primer.runner.kinds.docker import DockerKindDriver
from primer.runner.kinds.kubernetes import KubernetesKindDriver
from primer.runner.policy import NOT_SUPPORTED, KindUnavailable, PolicyRefusal
from primer.runner.settings import ContainerPolicy, RunnerSettings
from primer.runner.workspaces import _KIND_DRIVERS, MachineWorkspaces, WorkspaceRecord
from primer.workspace.container.backend import ContainerWorkspaceBackend
from primer.workspace.runtime.adapter import ContainerRuntimeAdapter
from primer.workspace.sandbox.fake import FakeSandbox

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="git CLI not available on PATH (SandboxStateRepo needs it)",
)


class _TrackingFakeSandbox(FakeSandbox):
    """FakeSandbox that tells its adapter when it is removed or stopped."""

    def __init__(self, root: Path, *, sandbox_id: str, adapter: "_FakeAdapter") -> None:
        super().__init__(root=root, sandbox_id=sandbox_id)
        self._adapter_ref = adapter

    async def remove(self) -> None:
        self._adapter_ref._sandboxes.pop(self._id, None)
        await super().remove()

    async def stop(self) -> None:
        self._adapter_ref._removals.append(self._id + ":stop")
        await super().stop()


class _FakeAdapter(ContainerRuntimeAdapter):
    """Adapter over tempdir slots, with the engine-down and foreign-object knobs the runner tests need."""

    def __init__(self, tmp_path: Path, *, opened: bool = True) -> None:
        # ``opened=True`` (the default) is an engine client that is already open, so engine calls work.
        # ``opened=False`` models a machine that must OPEN the engine itself: every engine call then fails until
        # initialize runs, so a test can count how many times the client was opened.
        self._opened = opened
        self._tmp = tmp_path
        self._sandboxes: dict[str, _TrackingFakeSandbox] = {}
        self._volumes: set[str] = set()
        #: Names that exist on the engine but were made by somebody else (not through create_sandbox).
        self.foreign: set[str] = set()
        self.foreign_volumes: set[str] = set()
        #: Set to make every engine call fail, imitating a Docker engine that is down: the real aiodocker raises
        #: DockerError(900) for a connection failure (aiodocker docker.py, the aiohttp.ClientConnectionError branch).
        self.down = False
        #: Set to make create_sandbox fail after recording the attempt (the backend's rollback then runs).
        self.fail_create = False
        #: Names whose removal fails (the container could not be removed).
        self.stuck: set[str] = set()
        #: A gate the next create_sandbox waits on (the slow create).
        self.create_gate: asyncio.Event | None = None
        #: Names whose container exists but does not answer (paused, will not start, reconnect failed): the real
        #: adapter's get_sandbox returns None for these, which is NOT the same as "the container is gone".
        self.silent: set[str] = set()
        self.version = "27.1.1"
        self._removals: list[str] = []
        #: Counters the "one engine client" tests watch.
        self.inits = 0
        self.closes = 0
        #: The create_sandbox calls, so a test can check the image and sizes the engine was asked for.
        self.created: list[dict] = []

    @property
    def removals(self) -> list[str]:
        return list(self._removals)

    def _check_up(self) -> None:
        if self.down:
            raise DockerError(900, "Cannot connect to Docker Engine via unix:///var/run/docker.sock")
        if not self._opened:
            # Without an open engine client there is nothing to call: the machine opens it on first use.
            raise DockerError(900, "Cannot connect to Docker Engine via unix:///var/run/docker.sock")

    async def initialize(self) -> None:
        self.inits += 1
        self._opened = True
        self._check_up()

    async def aclose(self) -> None:
        self.closes += 1

    async def create_sandbox(
        self, *,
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
        self._check_up()
        if self.create_gate is not None:
            await self.create_gate.wait()
        if self.fail_create:
            raise ConfigError("the engine refused the create")
        self.created.append({
            "name": name, "image": image, "volume_name": volume_name,
            "resources": resources, "user": user, "extra_mounts": extra_mounts,
        })
        root = self._tmp / name
        root.mkdir(parents=True, exist_ok=True)
        sb = _TrackingFakeSandbox(root=root, sandbox_id=name, adapter=self)
        sb.mapped_host_port = 32100
        sb.recovered_token = token
        self._sandboxes[name] = sb
        self._volumes.add(volume_name)
        return sb

    async def get_sandbox(self, name: str) -> Sandbox | None:
        self._check_up()
        if name in self.foreign or name in self.silent:
            return None
        return self._sandboxes.get(name)

    async def stop_sandbox(self, sandbox: Sandbox) -> None:
        return None

    async def list_sandboxes(self) -> list[str]:
        self._check_up()
        return list(self._sandboxes)

    async def remove_volume(self, name: str) -> None:
        self._check_up()
        self._volumes.discard(name)

    async def remove_by_name(self, name: str, volume_name: str) -> bool:
        self._check_up()
        if name in self.stuck:
            raise OSError("the daemon will not remove this container")
        existed = name in self._sandboxes or name in self.foreign
        self._sandboxes.pop(name, None)
        self._volumes.discard(volume_name)
        self.foreign.discard(name)
        return existed

    async def remove_sandbox(self, sandbox: Sandbox) -> None:
        self._check_up()
        name = sandbox._id
        self._removals.append(name)
        if name in self.stuck:
            raise OSError("the daemon will not remove this container")
        self._sandboxes.pop(name, None)
        self._volumes.discard(name + "-data")
        self.foreign.discard(name)

    def _sandbox_name(self, sandbox: Sandbox) -> str:
        return sandbox._id

    async def container_state(self, name: str) -> str | None:
        self._check_up()
        if name in self.foreign:
            return "running"
        sb = self._sandboxes.get(name)
        return "running" if sb is not None else "absent"

    async def volume_exists(self, volume_name: str) -> bool:
        self._check_up()
        return volume_name in self._volumes or volume_name in self.foreign_volumes

    async def container_exists(self, name: str) -> bool:
        self._check_up()
        return name in self._sandboxes or name in self.foreign

    async def engine_version(self) -> str:
        self._check_up()
        return self.version


def _settings(tmp_path: Path, **overrides) -> RunnerSettings:
    container = {k: v for k, v in overrides.items() if k != "max_workspaces"}
    return RunnerSettings(
        primer_url="https://primer.example.com",
        root=tmp_path / "ws",
        max_workspaces=overrides.get("max_workspaces", 20),
        container=ContainerPolicy(**container) if container else ContainerPolicy(),
    )


def _config() -> ContainerWorkspaceConfig:
    return ContainerWorkspaceConfig(
        runtime="docker",
        connection=ContainerConnectionSocket(socket_path=""),
        reachability=ContainerReachabilityHostPort(bind_host="127.0.0.1"),
    )


def _params(workspace_id: str = "ws-1", state_path: str = ".state", tmp_path: str = ".tmp", **backend) -> CreateParams:
    template = WorkspaceTemplate(
        id="t1", provider_id="c1", description="",
        state_path=state_path,
        tmp_path=tmp_path,
        backend=ContainerTemplateConfig(**backend),
    )
    return CreateParams(workspace_id=workspace_id, template=template)


def _machine(tmp_path: Path, adapter: _FakeAdapter | None = None, *, folder: Path | None = None, **settings_kw) -> MachineWorkspaces:
    return MachineWorkspaces(
        _settings(tmp_path, **settings_kw),
        folder or tmp_path,
        adapter=adapter,
    )


async def test_a_local_workspace_is_not_served_on_windows(tmp_path: Path, monkeypatch) -> None:
    """The report says so and a create is refused. It stands here because the module of the local tests, which need
    a sandbox, is skipped on Windows."""
    monkeypatch.setattr(sys, "platform", "win32")  # on Windows itself this changes nothing
    machine = _machine(tmp_path, _FakeAdapter(tmp_path))
    template = WorkspaceTemplate(id="t1", provider_id="c1", description="", backend=LocalTemplateConfig())
    try:
        local = next(kind for kind in await machine.kinds() if kind.kind == "local")
        assert (local.available, local.reason) == (False, NOT_SUPPORTED)
        assert machine.sandbox() == "unavailable"
        with pytest.raises(KindUnavailable):
            await machine.create(CreateParams(workspace_id="ws-a", template=template))
    finally:
        await machine.aclose()


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


async def test_a_repeated_create_gives_the_same_result_and_makes_one_container(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        first = await machine.create(_params())
        again = await machine.create(_params())
        assert first == again
        assert len(adapter._sandboxes) == 1
        assert machine.ids() == ["ws-1"]
    finally:
        await machine.aclose()


async def test_two_creates_of_the_same_id_at_the_same_time_give_one_container(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        results = await asyncio.gather(machine.create(_params()), machine.create(_params()))
        assert results[0] == results[1]
        assert len(adapter._sandboxes) == 1
    finally:
        await machine.aclose()


async def test_the_last_free_place_goes_to_only_one_of_two_different_ids(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter, max_workspaces=1)
    try:
        await machine.create(_params("ws-1"))
        with pytest.raises(PolicyRefusal):
            await machine.create(_params("ws-2"))
        assert machine.ids() == ["ws-1"]
    finally:
        await machine.aclose()


async def test_an_unsafe_id_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        with pytest.raises(ValueError):
            await machine.create(_params("../escape"))
        assert not (tmp_path / "workspaces.json").exists()
        assert adapter._sandboxes == {}
    finally:
        await machine.aclose()


async def test_a_create_that_carries_files_or_init_commands_is_a_value_error(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        params = _params()
        params.template.files = [MagicMockFile()]  # type: ignore[attr-defined]
        with pytest.raises(ValueError):
            await machine.create(params)
        params2 = _params("ws-2", )
        params2.template.init_commands = ["echo hi"]
        with pytest.raises(ValueError):
            await machine.create(params2)
        assert adapter._sandboxes == {}
    finally:
        await machine.aclose()


class MagicMockFile:
    """Stands in for a FileMount: the check must look at the list, not its items."""


async def test_a_foreign_container_makes_create_refuse_and_stays_untouched(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    adapter.foreign = {"workspace-ws-1"}
    machine = _machine(tmp_path, adapter)
    try:
        with pytest.raises(PolicyRefusal):
            await machine.create(_params())
        assert machine.ids() == []
        assert not (tmp_path / "workspaces.json").exists()
        assert "workspace-ws-1" in adapter.foreign
    finally:
        await machine.aclose()


async def test_a_foreign_volume_makes_create_refuse_and_stays_untouched(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    adapter.foreign_volumes = {"workspace-ws-1-data"}
    machine = _machine(tmp_path, adapter)
    try:
        with pytest.raises(PolicyRefusal):
            await machine.create(_params())
        assert "workspace-ws-1-data" in adapter.foreign_volumes
        assert machine.ids() == []
    finally:
        await machine.aclose()


async def test_a_create_cannot_mount_the_runners_folder(tmp_path: Path) -> None:
    """The machine hands its own folder to the Docker policy: the key and the records stay out of containers."""
    adapter = _FakeAdapter(tmp_path)
    own, data = tmp_path / "own", tmp_path / "data"
    own.mkdir()
    data.mkdir()
    machine = _machine(tmp_path, adapter, folder=own, allowed_mounts=[str(tmp_path)])

    def params(workspace_id: str, host: Path) -> CreateParams:
        return _params(workspace_id, extra_mounts=[ContainerMount(host=str(host), container="/data")])

    try:
        await machine.create(params("ws-1", data))  # the control
        with pytest.raises(PolicyRefusal, match="does not allow mounting"):
            await machine.create(params("ws-2", own))
        assert machine.ids() == ["ws-1"]
    finally:
        await machine.aclose()


async def test_a_create_that_fails_removes_its_record_and_keeps_it_when_the_container_survives(
    tmp_path: Path,
) -> None:
    adapter = _FakeAdapter(tmp_path)
    adapter.fail_create = True
    machine = _machine(tmp_path, adapter)
    try:
        with pytest.raises(ConfigError):
            await machine.create(_params())
        assert machine.ids() == []
        assert not (tmp_path / "workspaces.json").exists() or json.loads(
            (tmp_path / "workspaces.json").read_text()
        ) == []
    finally:
        await machine.aclose()

    second = tmp_path / "second"
    second.mkdir()
    adapter2 = _FakeAdapter(second)
    adapter2.fail_create = True
    machine2 = _machine(second, adapter2)
    try:
        with pytest.raises(ConfigError):
            await machine2.create(_params())
        # The create failed before any container existed: the record is gone, the engine untouched.
        assert machine2.ids() == []
        assert adapter2._sandboxes == {}
    finally:
        await machine2.aclose()

    # A create whose container is made but whose later step fails keeps the record when the rollback cannot
    # remove the container: the leftover is listed, never hidden.
    third = tmp_path / "third"
    third.mkdir()
    adapter3 = _FakeAdapter(third)
    started = asyncio.Event()

    async def slow_create(**kwargs):
        sandbox = await _make_sandbox(adapter3, **kwargs)
        started.set()
        await asyncio.sleep(30)  # the create is cancelled here, after the container exists
        return sandbox

    async def _make_sandbox(adapter, **kwargs):
        from runner.test_workspaces import _TrackingFakeSandbox
        name = kwargs["name"]
        root = adapter._tmp / name
        root.mkdir(parents=True, exist_ok=True)
        sb = _TrackingFakeSandbox(root=root, sandbox_id=name, adapter=adapter)
        sb.mapped_host_port = 32100
        sb.recovered_token = kwargs.get("token")
        adapter._sandboxes[name] = sb
        adapter._volumes.add(kwargs["volume_name"])
        return sb

    adapter3.create_sandbox = slow_create  # type: ignore[method-assign]
    machine3 = _machine(third, adapter3)
    task = asyncio.create_task(machine3.create(_params()))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The backend's rollback runs on its own task; it cannot remove the container (stuck), so the record stays.
    adapter3.stuck = {"workspace-ws-1"}
    deadline = asyncio.get_event_loop().time() + 5
    while not adapter3.removals and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.02)
    assert machine3.ids() == ["ws-1"], "the record must stay while the container lives"
    assert "workspace-ws-1" in adapter3._sandboxes
    await machine3.aclose()


async def test_a_create_cancelled_in_the_middle_leaves_no_hidden_container(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        gate = asyncio.Event()
        adapter.create_gate = gate
        task = asyncio.create_task(machine.create(_params()))
        await asyncio.sleep(0.05)  # let the create reach the gate
        gate.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The backend's rollback runs on its own shielded task and outlives the cancel: wait for it (bounded).
        deadline = asyncio.get_event_loop().time() + 5
        while adapter._sandboxes and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.02)
        containers = list(adapter._sandboxes)
        recorded = machine.ids()
        assert not containers, f"the rollback left a container behind: {containers}"
        assert recorded == [], f"the record survived a create that made nothing: {recorded}"
    finally:
        await machine.aclose()


# ---------------------------------------------------------------------------
# destroy
# ---------------------------------------------------------------------------


async def test_destroy_of_an_unknown_id_succeeds_and_touches_nothing(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    adapter.foreign = {"workspace-ws-gone"}
    machine = _machine(tmp_path, adapter)
    try:
        await machine.destroy("ws-gone")  # the foreign container of that name is NOT ours: untouched
        assert "workspace-ws-gone" in adapter.foreign
        await machine.destroy("ws-unknown")
    finally:
        await machine.aclose()


async def test_destroy_during_a_slow_create_waits_and_leaves_nothing(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        gate = asyncio.Event()
        adapter.create_gate = gate
        create = asyncio.create_task(machine.create(_params()))
        await asyncio.sleep(0.05)
        destroy = asyncio.create_task(machine.destroy("ws-1"))
        gate.set()
        await create
        await destroy
        assert machine.ids() == []
        assert adapter._sandboxes == {}
        assert adapter._volumes == set()
    finally:
        await machine.aclose()


async def test_a_destroy_whose_telemetry_cannot_answer_keeps_the_record(tmp_path: Path) -> None:
    """The container is gone but the engine cannot answer the check: the destroy RAISES (never a silent success)
    and the record stays, so the next call retries and the workspace is never silently forgotten."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
        original = adapter.container_exists

        async def blind(name: str) -> bool:
            raise DockerError(500, "the daemon will not answer")

        adapter.container_exists = blind  # type: ignore[method-assign]
        with pytest.raises(ConfigError):
            await machine.destroy("ws-1")
        assert machine.ids() == ["ws-1"], "the record must stay while the engine cannot answer"
        adapter.container_exists = original  # type: ignore[method-assign]
        await machine.destroy("ws-1")
        assert machine.ids() == []
    finally:
        await machine.aclose()


# ---------------------------------------------------------------------------
# runtime
# ---------------------------------------------------------------------------


async def test_runtime_of_an_unknown_id_is_not_found(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        with pytest.raises(NotFoundError):
            await machine.runtime("ws-nope", {})
    finally:
        await machine.aclose()


async def test_runtime_returns_the_url_and_token_and_never_logs_them(tmp_path: Path, caplog) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
        with caplog.at_level("DEBUG"):
            url, token = await machine.runtime("ws-1", {"K": "MADE-UP-SECRET"})
        assert url.startswith("ws://127.0.0.1:")
        assert token and "MADE-UP-SECRET" not in token
        text = caplog.text
        assert token not in text and "MADE-UP-SECRET" not in text
    finally:
        await machine.aclose()


async def test_a_new_machine_workspaces_on_the_same_folder_finds_the_container_and_the_same_token(
    tmp_path: Path,
) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    await machine.create(_params())
    url1, token1 = await machine.runtime("ws-1", {})
    await machine.aclose()
    fresh = _machine(tmp_path, adapter)  # a restart: no cache, only the record file
    try:
        url2, token2 = await fresh.runtime("ws-1", {})
        assert url2 == url1
        assert token2 == token1, "the token must come back the same after a restart"
        assert fresh.ids() == ["ws-1"]
    finally:
        await fresh.aclose()


# ---------------------------------------------------------------------------
# the engine down
# ---------------------------------------------------------------------------


async def test_an_engine_that_is_down_makes_every_call_unavailable_and_keeps_the_record(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
        adapter.down = True
        with pytest.raises(KindUnavailable):
            await machine.runtime("ws-1", {})
        # The engine stays down: the destroy answers unavailable and the record is not lost.
        with pytest.raises(KindUnavailable):
            await machine.destroy("ws-1")
        assert machine.ids() == ["ws-1"], "the record is not lost when the engine is down"
        kinds = await machine.kinds()
        container = next(k for k in kinds if k.kind == "container")
        assert container.available is False
        assert container.reason == "Docker is not running on this machine"
        # The engine comes back: the workspace is still there and usable.
        adapter.down = False
        await machine.destroy("ws-1")
        assert machine.ids() == []
    finally:
        await machine.aclose()


async def test_a_create_with_the_engine_down_is_unavailable_and_writes_no_record(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    adapter.down = True
    machine = _machine(tmp_path, adapter)
    try:
        with pytest.raises(KindUnavailable):
            await machine.create(_params())
        assert machine.ids() == []
    finally:
        await machine.aclose()


# ---------------------------------------------------------------------------
# the five last faults (leader's read of c3aa525df)
# ---------------------------------------------------------------------------


async def test_a_repeated_create_of_a_known_id_on_a_full_machine_is_allowed(tmp_path: Path) -> None:
    """The first policy check counts the OTHER records, not this id's own: a repeated create of a known id on a
    full machine must not be refused for using up its own place."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter, max_workspaces=1)
    try:
        await machine.create(_params())
        again = await machine.create(_params())
        assert again.instance_id == "ws-1"
        assert len(adapter._sandboxes) == 1
    finally:
        await machine.aclose()


async def test_the_engine_dying_during_a_create_keeps_the_record_and_the_honest_answer(tmp_path: Path) -> None:
    """The engine dies mid-create: the honest answer (unavailable) goes on, the record is kept, and the engine's
    own error does not replace it."""
    adapter = _FakeAdapter(tmp_path)
    real_create = adapter.create_sandbox

    async def dies(**kwargs):
        adapter.down = True
        raise DockerError(900, "Cannot connect to Docker Engine")

    adapter.create_sandbox = dies  # type: ignore[method-assign]
    machine = _machine(tmp_path, adapter)
    try:
        with pytest.raises(KindUnavailable):
            await machine.create(_params())
        assert machine.ids() == ["ws-1"], "the record is kept: the container may have survived"
    finally:
        adapter.create_sandbox = real_create  # type: ignore[method-assign]
        await machine.aclose()


async def test_a_cancel_while_the_engine_is_down_stays_a_cancel(tmp_path: Path) -> None:
    """A cancelled create whose cleanup check cannot reach the engine keeps the record and lets the
    CancelledError go on: the cancel is never replaced by the engine's error."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        gate = asyncio.Event()
        adapter.create_gate = gate
        task = asyncio.create_task(machine.create(_params()))
        await asyncio.sleep(0.05)  # let the create reach the gate
        adapter.down = True
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert machine.ids() == ["ws-1"], "the record is kept: the cancel is not lost"
    finally:
        await machine.aclose()


async def test_a_silent_container_is_a_failure_not_gone_and_not_the_whole_kind(tmp_path: Path) -> None:
    """A container that exists but does not answer (paused, will not start, reconnect failed) is NOT "gone", and
    it is one workspace's trouble, not Docker's: runtime() fails, and a repeated create makes no second container. The check matters on a fresh
    machine (a restart): a cached handle answers without asking the engine."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
    finally:
        await machine.aclose()
    adapter.silent = {"workspace-ws-1"}
    fresh = _machine(tmp_path, adapter)
    try:
        with pytest.raises(ConfigError) as excinfo:
            await fresh.runtime("ws-1", {})
        assert "does not answer" in str(excinfo.value)
        assert fresh.ids() == ["ws-1"], "the record stays: the container may come back"
        made_before = len(adapter.created)
        with pytest.raises(ConfigError):
            await fresh.create(_params())
        assert len(adapter.created) == made_before, "a second container was made over a silent one"
    finally:
        await fresh.aclose()


async def test_a_really_absent_container_is_still_not_found(tmp_path: Path) -> None:
    """NotFoundError only when the container is really absent: a record whose container was removed by hand."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
        adapter._sandboxes.pop("workspace-ws-1")
        with pytest.raises(NotFoundError):
            await machine.runtime("ws-1", {})
    finally:
        await machine.aclose()


async def test_an_engine_that_goes_away_after_the_first_look_is_named_for_runtime(tmp_path: Path) -> None:
    """The container-existence check after a None ``get`` sits outside ``get``'s own error handling: if the engine
    goes away between the two questions, the failure is named honestly (unavailable, not a raw DockerError)."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
    finally:
        await machine.aclose()
    adapter.silent = {"workspace-ws-1"}  # get_sandbox -> None, then the existence check runs
    fresh = _machine(tmp_path, adapter)
    try:
        original = adapter.container_exists

        async def down(name: str) -> bool:
            raise DockerError(900, "Cannot connect to Docker Engine")

        adapter.container_exists = down  # type: ignore[method-assign]
        with pytest.raises(KindUnavailable) as excinfo:
            await fresh.runtime("ws-1", {})
        assert "Docker is not running" in str(excinfo.value)
        adapter.container_exists = original  # type: ignore[method-assign]
    finally:
        await fresh.aclose()


async def test_an_engine_that_goes_away_after_the_first_look_is_named_for_a_repeated_create(tmp_path: Path) -> None:
    """The same for a repeated create of a known id: the existence check is named honestly when the engine is
    gone, never a raw DockerError, and the record is kept."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
    finally:
        await machine.aclose()
    adapter.silent = {"workspace-ws-1"}
    fresh = _machine(tmp_path, adapter)
    try:
        original = adapter.container_exists

        async def down(name: str) -> bool:
            raise DockerError(900, "Cannot connect to Docker Engine")

        adapter.container_exists = down  # type: ignore[method-assign]
        with pytest.raises(KindUnavailable):
            await fresh.create(_params())
        adapter.container_exists = original  # type: ignore[method-assign]
        assert fresh.ids() == ["ws-1"], "the record is kept: the engine failure is not the workspace's fault"
    finally:
        await fresh.aclose()


async def test_an_engine_that_answers_with_an_error_after_the_first_look_is_named_for_runtime(tmp_path: Path) -> None:
    """A 500 from the engine between the two questions is a ConfigError naming the answer, not a raw DockerError
    and not "not found"."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
    finally:
        await machine.aclose()
    adapter.silent = {"workspace-ws-1"}
    fresh = _machine(tmp_path, adapter)
    try:
        original = adapter.container_exists

        async def answer(name: str) -> bool:
            raise DockerError(500, "no space left on device")

        adapter.container_exists = answer  # type: ignore[method-assign]
        with pytest.raises(ConfigError) as excinfo:
            await fresh.runtime("ws-1", {})
        assert "no space left on device" in str(excinfo.value)
        adapter.container_exists = original  # type: ignore[method-assign]
    finally:
        await fresh.aclose()


async def test_client_connection_error_subclasses_count_as_no_docker() -> None:
    """_no_docker decides by isinstance, so ClientConnectorError and ServerDisconnectedError (subclasses of
    ClientConnectionError) count as "the engine is not there", not as a real failure."""
    import aiohttp

    from primer.runner.kinds.docker import _no_docker

    assert _no_docker(aiohttp.ClientConnectorError(None, OSError(61, "Connection refused")))
    assert _no_docker(aiohttp.ServerDisconnectedError())
    assert not _no_docker(ConfigError("a real failure"))
    assert not _no_docker(DockerError(500, "no space left on device"))


# ---------------------------------------------------------------------------
# the record file
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits (st_mode is not a mode on Windows)")
async def test_the_record_file_holds_no_secret_and_is_mode_600(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
        url, token = await machine.runtime("ws-1", {})
        path = tmp_path / "workspaces.json"
        text = path.read_text()
        assert token not in text and url not in text and "MADE-UP" not in text
        assert oct(path.stat().st_mode)[-3:] == "600"
        record = json.loads(text)[0]
        assert set(record) == {"id", "kind", "workdir", "state_path", "tmp_path", "created_at", "place"}
        assert record["place"] == ""  # Docker has one place
        assert "MADE-UP" not in repr(machine)
    finally:
        await machine.aclose()


async def test_a_broken_record_file_is_an_error_that_names_the_file(tmp_path: Path) -> None:
    (tmp_path / "workspaces.json").write_text("{not json")
    adapter = _FakeAdapter(tmp_path)
    with pytest.raises(ValueError) as excinfo:
        _machine(tmp_path, adapter)
    assert "workspaces.json" in str(excinfo.value)


async def test_a_record_file_that_is_not_a_list_of_records_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "workspaces.json").write_text(json.dumps({"id": "ws-1"}))
    adapter = _FakeAdapter(tmp_path)
    with pytest.raises(ValueError) as excinfo:
        _machine(tmp_path, adapter)
    assert "workspaces.json" in str(excinfo.value)


# ---------------------------------------------------------------------------
# kinds
# ---------------------------------------------------------------------------


async def test_kinds_reports_the_engine_version_when_it_answers(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        kinds = {k.kind: k for k in await machine.kinds()}
        assert kinds["container"].available is True
        assert kinds["container"].reason is None
        # Local workspaces have their own tests (test_local_workspaces.py).
        assert kinds["kubernetes"].available is False
        assert kinds["kubernetes"].reason == "Switched off by the owner of this machine (kubernetes.enabled)"
    finally:
        await machine.aclose()


async def test_a_switched_off_container_kind_says_so(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter, enabled=False)
    try:
        kinds = {k.kind: k for k in await machine.kinds()}
        assert kinds["container"].available is False
        assert kinds["container"].reason == "Switched off by the owner of this machine (container.enabled)"
    finally:
        await machine.aclose()


async def test_the_engine_version_is_asked_with_a_deadline(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)

    async def slow_version() -> str:
        await asyncio.sleep(30)
        return "27.1.1"

    adapter.engine_version = slow_version  # type: ignore[method-assign]
    machine = _machine(tmp_path, adapter)
    try:
        kinds = {k.kind: k for k in await asyncio.wait_for(machine.kinds(), timeout=10)}
        assert kinds["container"].available is False
        assert kinds["container"].reason == "Docker is not running on this machine"
    finally:
        await machine.aclose()


# ---------------------------------------------------------------------------
# the nine review fixes (leader's read of b5b317ebd)
# ---------------------------------------------------------------------------


async def test_a_known_id_whose_container_is_gone_is_rebuilt_through_the_policy(tmp_path: Path) -> None:
    """The remake path (a crash between the record and the container) runs the SAME policy check as a fresh
    create: a forbidden image is refused, and the container that does get made carries the template's image and
    the machine's size cap."""
    adapter = _FakeAdapter(tmp_path)
    (tmp_path / "workspaces.json").write_text(
        json.dumps([
            WorkspaceRecord(
                id="ws-1", kind="container", workdir="/workspace", state_path=".state",
                tmp_path=".tmp", created_at=datetime.now(timezone.utc),
            ).model_dump(mode="json"),
        ])
    )
    machine = _machine(tmp_path, adapter, max_cpu_cores=2, allowed_images=["mine:7"])
    try:
        with pytest.raises(PolicyRefusal) as excinfo:
            await machine.create(_params("ws-1", image="bad:1"))
        assert excinfo.value.setting == "container.allowed_images"
        # The refusal leaves the record: the leftover is listed, and the next create retries.
        assert machine.ids() == ["ws-1"]
        assert adapter._sandboxes == {}

        made = await machine.create(_params("ws-1", image="mine:7", cpu_cores=64))
        assert made.instance_id == "ws-1"
        assert adapter.created, "the remake never reached the engine"
        spec = adapter.created[-1]
        assert spec["image"] == "mine:7", f"the remake used {spec['image']!r}, not the template's"
        assert spec["resources"].cpu_cores == 2, "the machine's size cap was not applied on the remake"
    finally:
        await machine.aclose()


async def test_a_restart_keeps_the_state_and_tmp_paths_of_the_record(tmp_path: Path) -> None:
    """After a restart the re-attach template carries the record's state_path and tmp_path, so the state repo is
    opened in the folder the workspace was created with."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params(state_path=".mystate", tmp_path=".mytmp"))
    finally:
        await machine.aclose()
    fresh = _machine(tmp_path, adapter)
    try:
        url, token = await fresh.runtime("ws-1", {})
        assert url and token
    finally:
        await fresh.aclose()
    # The re-attach template built from the record carries the record's paths (the backend caches by id, so a
    # fresh machine's get is the restart path itself).
    template = fresh._docker()._record_template(  # noqa: SLF001 -- the record IS the durable contract
        WorkspaceRecord.model_validate(
            json.loads((tmp_path / "workspaces.json").read_text())[0]
        )
    )
    assert template.state_path == ".mystate"
    assert template.tmp_path == ".mytmp"


class _CountingAdapter(_FakeAdapter):
    """A fake adapter that counts how many times the machine opens the engine client (initialize)."""

    async def initialize(self) -> None:
        self.inits += 1
        await super().initialize()


async def test_the_engine_client_is_opened_once_and_kept_for_many_calls(tmp_path: Path) -> None:
    """The engine client is opened once, under one lock, and kept: aiodocker connects per request, so an engine
    that comes back works with the same client. A supplied adapter IS the engine and is never reopened."""
    adapter = _CountingAdapter(tmp_path, opened=True)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
        for _ in range(5):
            await machine.runtime("ws-1", {})
            await machine.kinds()
        assert adapter.inits == 0, f"the engine client was opened {adapter.inits} times"
        assert adapter.closes == 0
    finally:
        await machine.aclose()


async def test_a_supplied_adapter_is_the_engine_and_is_not_reopened(tmp_path: Path) -> None:
    """The test hook: a supplied adapter IS the engine. The machine wraps it in a backend without initializing
    it again, so one machine never opens the client twice."""
    adapter = _CountingAdapter(tmp_path, opened=True)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
        await machine.runtime("ws-1", {})
        await machine.kinds()
        assert adapter.inits == 0, "the supplied adapter was initialized again"
        assert adapter.closes == 0
    finally:
        await machine.aclose()


async def test_a_failing_call_does_not_close_the_client_under_a_running_create(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        gate = asyncio.Event()
        adapter.create_gate = gate
        slow = asyncio.create_task(machine.create(_params("ws-slow")))
        await asyncio.sleep(0.05)

        original = adapter.container_exists

        async def down(name: str) -> bool:
            raise DockerError(900, "Cannot connect to Docker Engine")

        adapter.container_exists = down  # type: ignore[method-assign]
        with pytest.raises(KindUnavailable):
            await machine.create(_params("ws-x"))
        adapter.container_exists = original  # type: ignore[method-assign]
        gate.set()
        result = await slow
        assert result.instance_id == "ws-slow"
        assert adapter.closes == 0, "a failing call closed the client a running create still uses"
    finally:
        await machine.aclose()


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (500, "no space left on device"),
        (500, "OCI runtime create failed: exec: no such file or directory"),
        (400, "bad mount"),
    ],
)
async def test_an_engine_that_answers_with_an_error_is_not_reported_as_down(
    tmp_path: Path, status: int, message: str
) -> None:
    """Only the connection-failure type (DockerError 900, ClientConnectionError, the constructor's ValueError)
    is KindUnavailable. Any other DockerError is ConfigError naming the engine's answer, cut to 500 characters."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        boom = DockerError(status, message)

        async def fail(**kwargs):
            raise boom

        adapter.create_sandbox = fail  # type: ignore[method-assign]
        with pytest.raises(ConfigError) as excinfo:
            await machine.create(_params())
        text = str(excinfo.value)
        assert "Docker is not running" not in text
        assert message[:60] in text
        assert len(text) < 700, f"the error text is not cut to 500 characters: {len(text)}"
    finally:
        await machine.aclose()


async def test_no_docker_at_all_is_unavailable(tmp_path: Path) -> None:
    """The constructor's ValueError (no socket found anywhere) is caught only around initialize: the machine
    builds its own adapter (the real DockerRuntimeAdapter), whose initialize raises that ValueError."""
    machine = _machine(tmp_path)

    class NoDockerAdapter:
        async def initialize(self) -> None:
            raise ValueError(
                "Missing valid docker_host. Either DOCKER_HOST or local sockets are not available."
            )

        async def aclose(self) -> None:
            return None

    machine._docker()._build_adapter = lambda: NoDockerAdapter()  # type: ignore[method-assign]
    try:
        with pytest.raises(KindUnavailable):
            await machine.create(_params())
        assert machine.ids() == []
    finally:
        await machine.aclose()


async def test_a_destroy_that_cannot_be_confirmed_raises_and_keeps_the_record(tmp_path: Path) -> None:
    """A destroy the engine cannot confirm is an error, never a silent success: primer keeps its row and the
    next destroy retries."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())

        async def cannot(volume_name: str) -> bool:
            raise DockerError(500, "busy")

        adapter.volume_exists = cannot  # type: ignore[method-assign]
        with pytest.raises((KindUnavailable, ConfigError)):
            await machine.destroy("ws-1")
        assert machine.ids() == ["ws-1"], "the record must stay while the destroy is unconfirmed"
    finally:
        await machine.aclose()


async def test_a_destroy_that_cannot_reach_the_engine_raises_unavailable(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        await machine.create(_params())
        adapter.down = True
        with pytest.raises(KindUnavailable):
            await machine.destroy("ws-1")
        assert machine.ids() == ["ws-1"]
    finally:
        await machine.aclose()


async def test_a_switched_off_machine_refuses_before_asking_the_engine(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter, enabled=False)
    try:
        with pytest.raises(PolicyRefusal) as excinfo:
            await machine.create(_params())
        assert excinfo.value.setting == "container.enabled"
        assert adapter.inits == 0, "the engine was asked before the policy refused"
        # The runtime switch is asked of the RECORD's kind, after the record is read: an id with no record is
        # "not found" whatever the switch says, so a workspace of another kind is never refused by Docker.
        with pytest.raises(NotFoundError):
            await machine.runtime("ws-no-record", {})
        # A RECORDED Docker workspace on this switched-off machine is still refused by the switch, not run.
        machine._records["ws-1"] = _record("container")
        with pytest.raises(PolicyRefusal) as excinfo:
            await machine.runtime("ws-1", {})
        assert excinfo.value.setting == "container.enabled"
    finally:
        await machine.aclose()


async def test_a_switched_off_machine_still_destroys(tmp_path: Path) -> None:
    adapter = _FakeAdapter(tmp_path)
    await _machine(tmp_path, adapter).create(_params())
    off = _machine(tmp_path, adapter, enabled=False)
    try:
        await off.destroy("ws-1")
        assert off.ids() == []
    finally:
        await off.aclose()


async def test_a_template_of_a_kind_with_no_driver_is_not_supported(tmp_path: Path, monkeypatch) -> None:
    from primer.model.workspace import LocalTemplateConfig

    monkeypatch.delitem(_KIND_DRIVERS, "local")
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    try:
        params = CreateParams(
            workspace_id="ws-1",
            template=WorkspaceTemplate(id="t", provider_id="p", description="", backend=LocalTemplateConfig()),
        )
        with pytest.raises(KindUnavailable) as excinfo:
            await machine.create(params)
        assert str(excinfo.value) == "Not supported by this version of primer-runner"
        assert machine.ids() == []
        assert adapter.inits == 0, "the engine was asked about a template it cannot run"
    finally:
        await machine.aclose()


# ---------------------------------------------------------------------------
# WorkspaceRecord
# ---------------------------------------------------------------------------


def test_a_record_holds_nothing_secret() -> None:
    record = WorkspaceRecord(
        id="ws-1", kind="container", workdir="/workspace", state_path=".state", tmp_path=".tmp",
        created_at=datetime.now(tz=timezone.utc),
    )
    assert record.model_dump() == {
        "id": "ws-1", "kind": "container", "workdir": "/workspace", "state_path": ".state",
        "tmp_path": ".tmp", "created_at": record.created_at, "place": "",
    }


def test_recent_ids_covers_the_last_ten_minutes_and_a_clock_set_back(tmp_path: Path) -> None:
    """``recent_ids`` is the subset made within the last 10 minutes, by the machine's own clock. A ``created_at``
    in the future (a clock set back) counts as recent, so a fresh create is never mistaken for a leftover."""
    now = datetime.now(tz=timezone.utc)
    machine = _machine(tmp_path)
    machine._records = {
        "ws-fresh": WorkspaceRecord(
            id="ws-fresh", kind="container", workdir="/w", state_path=".s", tmp_path=".t",
            created_at=now - timedelta(minutes=1),
        ),
        "ws-old": WorkspaceRecord(
            id="ws-old", kind="container", workdir="/w", state_path=".s", tmp_path=".t",
            created_at=now - timedelta(minutes=11),
        ),
        "ws-clock-back": WorkspaceRecord(
            id="ws-clock-back", kind="container", workdir="/w", state_path=".s", tmp_path=".t",
            created_at=now + timedelta(minutes=5),
        ),
    }
    assert machine.recent_ids() == ["ws-clock-back", "ws-fresh"]
    assert machine.ids() == ["ws-clock-back", "ws-fresh", "ws-old"]


# ---------------------------------------------------------------------------
# one driver per kind: the kind of a workspace picks its driver everywhere
# ---------------------------------------------------------------------------


class _MadeUpTemplateConfig(BaseModel):
    """A template config of a kind that does not exist: the stand-in driver's own kind marker."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["made-up"] = "made-up"
    workdir: str = "/made-up-root"


class _MadeUpDriver:
    """A stand-in driver for a kind that does not exist: it records every call and does none of Docker's work.
    ``off`` switches it off the way ``container.enabled`` switches Docker off."""

    def __init__(self, settings=None) -> None:
        self.calls: list[str] = []
        self.off = False
        self.here = "here"

    async def place(self) -> str:
        self.calls.append("place")
        return self.here

    def check_policy(self, params, *, existing):
        self.calls.append("check_policy")
        if self.off:
            raise PolicyRefusal("made-up.enabled", "Switched off by the owner of this machine (made-up.enabled)")
        return params.template, params.resources

    def check_switch(self) -> None:
        self.calls.append("check_switch")
        if self.off:
            raise PolicyRefusal("made-up.enabled", "Switched off by the owner of this machine (made-up.enabled)")

    async def open_engine(self) -> None:
        self.calls.append("open_engine")

    async def check_foreign(self, workspace_id) -> None:
        self.calls.append("check_foreign")

    async def resolve(self, workspace_id, record):
        self.calls.append("resolve")
        return None

    async def create(self, workspace_id, params, *, checked, sizes):
        self.calls.append("create")
        return CreateResult(instance_id=workspace_id, workspace_root=checked.backend.workdir)

    async def confirm_gone(self, workspace_id) -> bool:
        self.calls.append("confirm_gone")
        return True

    async def destroy(self, workspace_id) -> None:
        self.calls.append("destroy")

    async def runtime(self, workspace_id, record, env):
        self.calls.append("runtime")
        return ("http://made-up:5959", "made-up-token")

    async def available(self):
        self.calls.append("available")
        return None

    async def aclose(self) -> None:
        self.calls.append("aclose")


def _made_up_params(workspace_id: str = "ws-1") -> CreateParams:
    # ``model_construct`` skips validation: the backend union admits only the three real kinds, and these tests
    # are about the machine's routing, not the template model.
    template = WorkspaceTemplate.model_construct(
        id="t", provider_id="p", description="",
        backend=_MadeUpTemplateConfig(),
        files=[], init_commands=[], env={}, state_path=".state", tmp_path=".tmp",
    )
    return CreateParams(workspace_id=workspace_id, template=template)


def _record(kind: str, workspace_id: str = "ws-1") -> WorkspaceRecord:
    return WorkspaceRecord(
        id=workspace_id, kind=kind, workdir="/w", state_path=".s", tmp_path=".t",
        created_at=datetime.now(timezone.utc),
    )


def _with_made_up_kind(monkeypatch, driver: type) -> None:
    """Register *driver* as the "made-up" kind in the machine's kind table (monkeypatched, so the table is
    restored after the test)."""
    monkeypatch.setitem(_KIND_DRIVERS, "made-up", driver)


async def test_a_second_kind_gets_its_own_driver_and_the_docker_engine_is_never_asked(
    tmp_path: Path, monkeypatch
) -> None:
    """A made-up kind in the driver table gets its own create, runtime and destroy, and the Docker engine is
    never asked: the machine picks the driver by the template's kind for a new id and by the record's kind for a
    known id, so a made-up workspace never reaches the Docker adapter, the fake engine or its counters."""
    docker_adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, docker_adapter)
    _with_made_up_kind(monkeypatch, _MadeUpDriver)
    try:
        # create of a made-up template: the engine open, the policy call, the foreign check and the make all go
        # to the made-up driver; the record carries the made-up kind.
        result = await machine.create(_made_up_params())
        assert result.instance_id == "ws-1"
        assert machine._records["ws-1"].kind == "made-up"
        made_up = machine._drivers["made-up"]
        # The policy check runs twice, as it always has: once before the lock (a switched-off kind never asks the
        # engine) and once inside the make, with no await between that check and the record write.
        assert made_up.calls == [
            "check_policy", "open_engine", "check_foreign", "place", "check_policy", "create",
        ], made_up.calls

        # runtime of the made-up id: the switch is asked of the record's kind, the answer is the made-up
        # driver's.
        url, token = await machine.runtime("ws-1", {})
        assert (url, token) == ("http://made-up:5959", "made-up-token")
        assert "check_switch" in made_up.calls
        assert "runtime" in made_up.calls

        # destroy of the made-up id goes to the made-up driver, and the record drops.
        await machine.destroy("ws-1")
        assert "destroy" in made_up.calls
        assert machine.ids() == []

        # The Docker engine was never asked: the fake adapter never opened, never created, never removed.
        assert docker_adapter.inits == 0, "the Docker engine client was opened for a made-up kind"
        assert docker_adapter.created == [], "Docker was asked to create a workspace"
        assert docker_adapter.removals == [], "Docker was asked to remove a workspace"

        # aclose reaches every registered driver, the made-up one included.
        await machine.aclose()
        assert "aclose" in made_up.calls
    finally:
        await machine.aclose()


async def test_a_made_up_kind_still_answers_when_docker_is_switched_off(tmp_path: Path, monkeypatch) -> None:
    """Docker switched off does not refuse a workspace of another kind: runtime asks the switch of the RECORD's
    kind, so a made-up kind answers even when ``container.enabled`` is false, and Docker stays untouched."""
    docker_adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, docker_adapter, enabled=False)
    _with_made_up_kind(monkeypatch, _MadeUpDriver)
    try:
        await machine.create(_made_up_params())
        # Docker is switched off: a container create is refused by the Docker check, before the engine.
        with pytest.raises(PolicyRefusal):
            await machine.create(_params())

        # The made-up workspace still answers, and its switch is the made-up kind's own, which is on.
        url, token = await machine.runtime("ws-1", {})
        assert (url, token) == ("http://made-up:5959", "made-up-token")

        # Switch the made-up kind off too: now its own workspace is refused, by its own setting.
        machine._drivers["made-up"].off = True
        with pytest.raises(PolicyRefusal) as excinfo:
            await machine.runtime("ws-1", {})
        assert excinfo.value.setting == "made-up.enabled"

        assert docker_adapter.inits == 0, "Docker was asked about a workspace of another kind"
    finally:
        await machine.aclose()


async def test_a_known_id_is_not_made_again_as_another_kind(tmp_path: Path, monkeypatch) -> None:
    """The policy that is checked and the driver that makes the workspace must be of one kind."""
    machine = _machine(tmp_path, _FakeAdapter(tmp_path))
    _with_made_up_kind(monkeypatch, _MadeUpDriver)
    await machine.create(_made_up_params())
    driver = machine._drivers["made-up"]
    driver.calls.clear()

    with pytest.raises(ConfigError, match="another kind"):
        await machine.create(_params("ws-1"))

    assert driver.calls == []
    assert machine._records["ws-1"].kind == "made-up"


async def test_the_kinds_are_asked_together(tmp_path: Path, monkeypatch) -> None:
    """Each engine may take its whole deadline to answer, and primer waits 10 s for the report as a whole."""
    waiting = asyncio.Barrier(2)

    async def silent(self) -> str:
        await waiting.wait()  # goes on only once the other kind is asked too
        return "silent"

    monkeypatch.setattr(DockerKindDriver, "available", silent)
    monkeypatch.setattr(KubernetesKindDriver, "available", silent)

    async with asyncio.timeout(5):
        kinds = await _machine(tmp_path, _FakeAdapter(tmp_path)).kinds()

    assert [kind.kind for kind in kinds] == ["local", "container", "kubernetes"]
    assert [kind.reason for kind in kinds[1:]] == ["silent", "silent"]


async def test_a_record_of_a_kind_without_a_driver_raises_on_create_and_keeps_the_record(
    tmp_path: Path,
) -> None:
    """Somebody went back to an older runner: a record of a kind this runner has no driver for refuses a create
    with an error that names the kind, and the record STAYS (a driverless kind must never be guessed at)."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    machine._records["ws-1"] = _record("made-up")
    machine._persist()
    try:
        with pytest.raises(ConfigError) as excinfo:
            await machine.create(_params())
        assert "made-up" in str(excinfo.value)
        assert machine.ids() == ["ws-1"], "the record of a driverless kind stays"
        assert adapter.inits == 0, "the engine was asked about a record with no driver"
    finally:
        await machine.aclose()


async def test_a_record_of_a_kind_without_a_driver_raises_on_runtime_and_keeps_the_record(
    tmp_path: Path,
) -> None:
    """The same record answers runtime with the error that names the kind, and the record stays."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    machine._records["ws-1"] = _record("made-up")
    machine._persist()
    try:
        with pytest.raises(ConfigError) as excinfo:
            await machine.runtime("ws-1", {})
        assert "made-up" in str(excinfo.value)
        assert machine.ids() == ["ws-1"], "the record of a driverless kind stays"
    finally:
        await machine.aclose()


async def test_a_record_of_a_kind_without_a_driver_raises_on_destroy_and_keeps_the_record(
    tmp_path: Path,
) -> None:
    """Destroy does not hear "not found" from a kind it cannot drive: the error names the kind and the record
    stays, so the leftover is listed and never hidden."""
    adapter = _FakeAdapter(tmp_path)
    machine = _machine(tmp_path, adapter)
    machine._records["ws-1"] = _record("made-up")
    machine._persist()
    try:
        with pytest.raises(ConfigError) as excinfo:
            await machine.destroy("ws-1")
        assert "made-up" in str(excinfo.value)
        assert machine.ids() == ["ws-1"], "the record of a driverless kind stays"
        assert adapter.removals == [], "Docker was asked to remove a workspace of another kind"
    finally:
        await machine.aclose()

# ---------------------------------------------------------------------------
# a workspace remembers where it was made
# ---------------------------------------------------------------------------


def _call(machine: MachineWorkspaces, name: str):
    """One of the three calls a known id takes."""
    if name == "create":
        return machine.create(_made_up_params())
    if name == "runtime":
        return machine.runtime("ws-1", {})
    return machine.destroy("ws-1")


@pytest.mark.parametrize("name", ["create", "runtime", "destroy"])
async def test_a_workspace_made_elsewhere_is_left_alone(tmp_path: Path, monkeypatch, name: str) -> None:
    machine = _machine(tmp_path, _FakeAdapter(tmp_path))
    _with_made_up_kind(monkeypatch, _MadeUpDriver)
    await machine.create(_made_up_params())
    assert machine._records["ws-1"].place == "here"
    driver = machine._drivers["made-up"]
    driver.here = "there"
    driver.calls.clear()

    with pytest.raises(ConfigError, match="made elsewhere"):
        await _call(machine, name)

    assert not {"resolve", "create", "runtime", "destroy"} & set(driver.calls), driver.calls
    assert machine.ids() == ["ws-1"]
    driver.here = "here"
    await _call(machine, name)  # put back, the call goes through


async def test_a_record_without_a_place_is_not_refused_and_gets_one_when_made_again(
    tmp_path: Path, monkeypatch
) -> None:
    machine = _machine(tmp_path, _FakeAdapter(tmp_path))
    _with_made_up_kind(monkeypatch, _MadeUpDriver)
    await machine.create(_made_up_params())
    machine._records["ws-1"] = machine._records["ws-1"].model_copy(update={"place": ""})

    await machine.runtime("ws-1", {})
    await machine.create(_made_up_params())  # the stand-in's workspace is always gone, so it is made again

    assert machine._records["ws-1"].place == "here"
