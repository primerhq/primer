"""The runner's Kubernetes workspaces: the foreign-name rule, the record, destroy, reaching the pod, and the report.

The real :class:`KubernetesWorkspaceBackend` runs over a fake API server that answers like ``kubernetes_asyncio``; only
the runtime connection is stood in for. Nothing here touches a cluster.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from kubernetes_asyncio.client.exceptions import ApiException
from kubernetes_asyncio.config.config_exception import ConfigException

from primer.common import process_group
from primer.model.except_ import ConfigError, NotFoundError
from primer.model.runner import CreateParams
from primer.model.workspace import (
    KubernetesTemplateConfig,
    ResourceLimits,
    WorkspaceResourceOverrides,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.runner.kinds import kubernetes as k8s_kind
from primer.runner.kinds.kubernetes import KubernetesKindDriver
from primer.runner.policy import KindUnavailable, PolicyRefusal
from primer.runner.settings import KubernetesPolicy, RunnerSettings
from primer.runner.workspaces import MachineWorkspaces
from primer.workspace.k8s import backend as k8s_backend
from primer.workspace.k8s.backend import KubernetesWorkspaceBackend
from primer.workspace.k8s.port_forward import PortForward
from primer.workspace.remote.backend import _sizes

_GIB = 1024**3

_OBJ = "primer-ws-ws-1"
_PVC = f"ws-{_OBJ}-0"
_ALL = {
    ("StatefulSet", _OBJ),
    ("Service", _OBJ),
    ("Secret", _OBJ),
    ("PersistentVolumeClaim", _PVC),
    ("Pod", f"{_OBJ}-0"),
}


def _answer(status: int, message: str | None = None) -> ApiException:
    exc = ApiException(status=status, reason={403: "Forbidden", 404: "Not Found", 409: "Conflict"}.get(status, "Error"))
    exc.headers = {"Audit-Id": "made-up-audit-id"}
    if message is not None:
        exc.body = json.dumps({"kind": "Status", "message": message})
    return exc


class _Cluster:
    """The API server's objects by (kind, name). Stands in for both CoreV1Api and AppsV1Api."""

    def __init__(self) -> None:
        self.api_client = SimpleNamespace(configuration=SimpleNamespace(host="https://10.1.2.3:6443"))
        self.objects: dict[tuple[str, str], dict] = {}
        self.calls: list[str] = []
        self.errors: dict[str, Exception] = {}
        self.down = False
        self.hang = False
        #: Deleted objects of these kinds stay (a finalizer holds them).
        self.stuck: set[str] = set()
        #: Deleted objects of these kinds stay for this many more reads.
        self.linger: dict[str, int] = {}
        self._leaving: dict[tuple[str, str], int] = {}

    async def _call(self, verb: str) -> None:
        self.calls.append(verb)
        if self.hang:
            await asyncio.Event().wait()
        if self.down:
            raise aiohttp.ClientConnectionError("Cannot connect to host 10.1.2.3:6443")
        if verb in self.errors:
            raise self.errors[verb]

    async def _create(self, kind: str, body: dict) -> None:
        await self._call(f"create {kind}")
        key = (kind, body["metadata"]["name"])
        if key in self.objects:
            raise _answer(409)
        self.objects[key] = body
        if kind == "StatefulSet":
            self.objects.setdefault(("PersistentVolumeClaim", f"ws-{key[1]}-0"), {})
            self.objects[("Pod", f"{key[1]}-0")] = {}

    async def _read(self, kind: str, name: str) -> dict:
        await self._call(f"read {kind}")
        key = (kind, name)
        if key in self._leaving:
            self._leaving[key] -= 1
            if self._leaving[key] < 0:
                del self._leaving[key], self.objects[key]
        if key not in self.objects:
            raise _answer(404)
        return self.objects[key]

    async def _delete(self, kind: str, name: str) -> None:
        await self._call(f"delete {kind}")
        key = (kind, name)
        if key not in self.objects:
            raise _answer(404)
        if kind in self.stuck:
            return
        if kind in self.linger:
            self._leaving[key] = self.linger[kind]
            return
        del self.objects[key]
        if kind == "StatefulSet":
            self.objects.pop(("Pod", f"{name}-0"), None)

    async def create_namespaced_secret(self, namespace, body):
        await self._create("Secret", body)

    async def create_namespaced_service(self, namespace, body):
        await self._create("Service", body)

    async def create_namespaced_stateful_set(self, namespace, body):
        await self._create("StatefulSet", body)

    async def read_namespaced_stateful_set(self, name, namespace):
        return await self._read("StatefulSet", name)

    async def read_namespaced_service(self, name, namespace):
        return await self._read("Service", name)

    async def read_namespaced_secret(self, name, namespace):
        body = await self._read("Secret", name)
        return SimpleNamespace(data=None, string_data=body.get("stringData", {}))

    async def read_namespaced_persistent_volume_claim(self, name, namespace):
        return await self._read("PersistentVolumeClaim", name)

    async def read_namespaced_pod(self, name, namespace):
        await self._read("Pod", name)
        return SimpleNamespace(status=SimpleNamespace(phase="Running"))

    async def delete_namespaced_stateful_set(self, name, namespace):
        await self._delete("StatefulSet", name)

    async def delete_namespaced_service(self, name, namespace):
        await self._delete("Service", name)

    async def delete_namespaced_secret(self, name, namespace):
        await self._delete("Secret", name)

    async def delete_namespaced_persistent_volume_claim(self, name, namespace):
        await self._delete("PersistentVolumeClaim", name)


class _Client:
    gone = False

    async def aclose(self) -> None:
        pass


class _Backend(KubernetesWorkspaceBackend):
    """The real backend over the fake cluster; the runtime is not dialled."""

    async def _connect_runtime(self, url, token, *, workspace_id):
        return _Client()


class _Workspace:
    gone = False

    def __init__(self, workspace_id, sandbox, runtime_meta) -> None:
        self.id, self.sandbox, self.runtime_meta = workspace_id, sandbox, runtime_meta

    async def aclose(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _no_runtime(monkeypatch) -> None:
    async def materialise(*, workspace_id, sandbox, runtime_meta, **_):
        return _Workspace(workspace_id, sandbox, runtime_meta)

    monkeypatch.setattr(k8s_backend.SandboxWorkspace, "materialise", materialise)
    monkeypatch.setattr(k8s_kind.shutil, "which", lambda name: f"/usr/bin/{name}")


def _settings(tmp_path: Path, *, max_workspaces: int = 20, **kubernetes) -> RunnerSettings:
    policy = {"enabled": True, "namespace": "ws", "kubeconfig": str(tmp_path / "kc"), **kubernetes}
    return RunnerSettings(
        primer_url="https://primer.example.com",
        root=tmp_path / "ws",
        max_workspaces=max_workspaces,
        kubernetes=KubernetesPolicy(**policy),
    )


class _Rig:
    """A machine whose Kubernetes driver talks to *cluster*; ``backends`` holds every backend it made."""

    def __init__(self, tmp_path: Path, cluster: _Cluster | None = None, *, driver_kw=None, **settings_kw) -> None:
        self.cluster = cluster or _Cluster()
        self.custom = AsyncMock()
        self.backends: list[_Backend] = []
        settings = _settings(tmp_path, **settings_kw)
        self.driver = KubernetesKindDriver(
            settings, backend_factory=self._backend, **{"gone_seconds": 0, "poll_seconds": 0, **(driver_kw or {})}
        )
        self.machine = MachineWorkspaces(settings, tmp_path)
        self.machine._drivers["kubernetes"] = self.driver

    def _backend(self, config):
        backend = _Backend(config, core_v1=self.cluster, apps_v1=self.cluster, custom_objects=self.custom)
        self.backends.append(backend)
        return backend

    def manifest(self) -> dict:
        return self.cluster.objects[("StatefulSet", _OBJ)]

    def creates(self) -> list[str]:
        return [call for call in self.cluster.calls if call.startswith("create")]


def _params(workspace_id: str = "ws-1", *, env=None, resources=None, **backend) -> CreateParams:
    backend.setdefault("image", "primer-runtime:1")
    template = WorkspaceTemplate(
        id="t", provider_id="p", description="", backend=KubernetesTemplateConfig(**backend)
    )
    return CreateParams(
        workspace_id=workspace_id, template=template, env=env or {}, resources=resources or ResourceLimits()
    )


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


async def test_a_create_makes_the_workspaces_objects_and_records_it(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    result = await rig.machine.create(_params())

    assert (result.instance_id, result.workspace_root) == ("ws-1", "/workspace")
    assert set(rig.cluster.objects) == _ALL
    assert rig.machine._records["ws-1"].kind == "kubernetes"


async def test_a_repeated_create_gives_the_same_result_and_makes_nothing(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    first = await rig.machine.create(_params())
    made = rig.creates()

    assert await rig.machine.create(_params()) == first
    assert rig.creates() == made


async def test_the_environment_sizes_and_timeout_reach_the_pod(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, max_cpu_cores=2, max_memory_gb=1)
    await rig.machine.create(_params(env={"A": "b"}, resources=ResourceLimits(cpu_cores=8)))

    container = rig.manifest()["spec"]["template"]["spec"]["containers"][0]
    env = {item["name"]: item["value"] for item in container["env"]}
    assert (env["A"], env["PRIMER_SUBPROCESS_TIMEOUT_SECONDS"]) == ("b", "120")
    assert container["resources"]["limits"] == {"cpu": "2.0", "memory": str(1024**3)}


async def test_a_create_size_reaches_the_pvc_claim(tmp_path: Path) -> None:
    """One create goes the whole way from primer's side to the claim: the size chosen at create
    (``overrides.resources``) is what ``RemoteWorkspaceBackend._sizes`` puts on the wire, and the machine's
    policy then asks the cluster for that size in the StatefulSet's claim (the wire half alone is
    tests/workspace/remote/test_backend.py)."""
    overrides = WorkspaceTemplateOverrides(resources=WorkspaceResourceOverrides(disk_bytes=20 * _GIB))
    wire = CreateParams(
        workspace_id="ws-1",
        template=_params().template,
        resources=_sizes(overrides),
    )
    rig = _Rig(tmp_path)
    await rig.machine.create(wire)

    claim = rig.manifest()["spec"]["volumeClaimTemplates"][0]
    assert claim["spec"]["resources"]["requests"]["storage"] == "20Gi"


async def test_pull_secrets_and_the_egress_rule_come_from_the_machine_only(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, image_pull_secrets=["reg"], default_deny_egress=True, allow_cluster_options=True)
    with pytest.raises(ConfigError, match="imagePullSecrets"):
        await rig.machine.create(_params("ws-2", pod_overrides={"imagePullSecrets": [{"name": "theirs"}]}))
    assert rig.creates() == []

    await rig.machine.create(_params())
    assert rig.manifest()["spec"]["template"]["spec"]["imagePullSecrets"] == [{"name": "reg"}]
    rig.custom.create_namespaced_custom_object.assert_awaited_once()


async def test_a_template_the_policy_refuses_never_reaches_the_cluster(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    with pytest.raises(PolicyRefusal) as excinfo:
        await rig.machine.create(_params(service_account_name="builder"))

    assert excinfo.value.setting == "kubernetes.allow_cluster_options"
    assert rig.cluster.calls == [] and rig.machine.ids() == []


@pytest.mark.parametrize("kind", sorted({kind for kind, _ in _ALL}))
async def test_a_name_somebody_else_holds_is_refused_before_anything_is_written(tmp_path: Path, kind: str) -> None:
    rig = _Rig(tmp_path)
    key = next(key for key in _ALL if key[0] == kind)
    rig.cluster.objects[key] = {"theirs": True}

    with pytest.raises(PolicyRefusal) as excinfo:
        await rig.machine.create(_params())

    assert excinfo.value.setting == "workspace_id"
    assert key[1] in str(excinfo.value) and kind in str(excinfo.value)
    assert rig.creates() == [] and rig.machine.ids() == []
    assert rig.cluster.objects == {key: {"theirs": True}}


async def test_a_cluster_that_does_not_answer_is_unavailable_and_writes_nothing(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    rig.cluster.down = True

    with pytest.raises(KindUnavailable) as excinfo:
        await rig.machine.create(_params())

    assert "10.1.2.3" not in str(excinfo.value)
    assert rig.machine.ids() == []


async def test_a_cluster_answer_is_passed_on_in_words_without_the_environment(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    rig.cluster.errors["create StatefulSet"] = _answer(403, "exceeded quota for value made-up-secret-value")

    with pytest.raises(ConfigError) as excinfo:
        await rig.machine.create(_params(env={"KEY": "made-up-secret-value"}))

    said = str(excinfo.value)
    assert "403 Forbidden" in said and "exceeded quota" in said
    assert "made-up-secret-value" not in said and "made-up-audit-id" not in said
    # Nothing it made is left, so the record goes too.
    assert rig.cluster.objects == {} and rig.machine.ids() == []


async def test_a_create_that_leaves_something_keeps_the_record(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    rig.cluster.errors["create StatefulSet"] = _answer(500)
    rig.cluster.stuck.add("Secret")

    with pytest.raises(ConfigError):
        await rig.machine.create(_params())

    assert rig.machine.ids() == ["ws-1"]


async def test_a_workspace_whose_statefulset_was_never_made_is_made_again(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())
    # A crash between the Secret and Service and the StatefulSet: only those two are there.
    for key in _ALL - {("Secret", _OBJ), ("Service", _OBJ)}:
        del rig.cluster.objects[key]
    rig.backends[0]._workspaces.clear()

    await rig.machine.create(_params())

    assert set(rig.cluster.objects) == _ALL


async def test_a_workspace_whose_volume_is_still_there_is_never_made_over(tmp_path: Path) -> None:
    """A failed re-create would delete the volume with it, so the machine refuses instead."""
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())
    del rig.cluster.objects[("StatefulSet", _OBJ)], rig.cluster.objects[("Pod", f"{_OBJ}-0")]
    rig.backends[0]._workspaces.clear()
    made = rig.creates()

    with pytest.raises(ConfigError, match="volume"):
        await rig.machine.create(_params())

    assert rig.creates() == made
    assert ("PersistentVolumeClaim", _PVC) in rig.cluster.objects and rig.machine.ids() == ["ws-1"]


# ---------------------------------------------------------------------------
# destroy
# ---------------------------------------------------------------------------


async def test_destroy_removes_that_workspaces_objects_and_no_others(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())
    await rig.machine.create(_params("ws-2"))

    await rig.machine.destroy("ws-1")

    assert rig.machine.ids() == ["ws-2"]
    assert all("ws-2" in name for _, name in rig.cluster.objects) and len(rig.cluster.objects) == 5


async def test_destroy_of_an_unknown_id_touches_nothing(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    rig.cluster.objects[("StatefulSet", _OBJ)] = {"theirs": True}

    await rig.machine.destroy("ws-1")

    assert rig.cluster.calls == [] and rig.cluster.objects == {("StatefulSet", _OBJ): {"theirs": True}}


async def test_destroy_waits_until_the_volume_is_gone(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, driver_kw={"gone_seconds": 60})
    await rig.machine.create(_params())
    rig.cluster.linger["PersistentVolumeClaim"] = 3

    await rig.machine.destroy("ws-1")

    assert rig.cluster.objects == {} and rig.machine.ids() == []


@pytest.mark.parametrize("kind", ["Secret", "Service", "PersistentVolumeClaim"])
async def test_a_destroy_that_cannot_be_confirmed_raises_and_keeps_the_record(tmp_path: Path, kind: str) -> None:
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())
    rig.cluster.stuck.add(kind)

    with pytest.raises(ConfigError, match="could not be removed completely"):
        await rig.machine.destroy("ws-1")

    assert rig.machine.ids() == ["ws-1"]


async def test_a_destroy_that_cannot_reach_the_cluster_keeps_the_record(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())
    rig.cluster.down = True

    with pytest.raises(KindUnavailable):
        await rig.machine.destroy("ws-1")

    assert rig.machine.ids() == ["ws-1"]


# ---------------------------------------------------------------------------
# reaching the runtime
# ---------------------------------------------------------------------------


async def test_with_a_kubeconfig_the_pod_is_reached_through_kubectl(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, context="kind-x")
    await rig.machine.create(_params())
    config = rig.backends[0]._config
    assert (config.connection.path, config.connection.context) == (str(tmp_path / "kc"), "kind-x")
    assert config.reachability.kind == "port_forward"

    ports = iter(["ws://127.0.0.1:40001/", "ws://127.0.0.1:40002/"])  # a restarted kubectl, a new port

    async def url():
        return next(ports)

    rig.backends[0]._port_forwards["ws-1"] = SimpleNamespace(url=url, aclose=AsyncMock())
    token = rig.cluster.objects[("Secret", _OBJ)]["stringData"]["PRIMER_RUNTIME_TOKEN"]
    assert await rig.machine.runtime("ws-1", {}) == ("ws://127.0.0.1:40001/", token)
    assert await rig.machine.runtime("ws-1", {}) == ("ws://127.0.0.1:40002/", token)


async def test_inside_the_cluster_the_pod_is_reached_directly(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(k8s_kind.shutil, "which", lambda name: None)  # kubectl is not needed here
    rig = _Rig(tmp_path, kubeconfig=None)
    await rig.machine.create(_params())
    config = rig.backends[0]._config
    assert (config.connection.kind, config.reachability.kind) == ("in_cluster", "in_cluster")

    url, _token = await rig.machine.runtime("ws-1", {})
    assert url == f"ws://{_OBJ}-0.{_OBJ}.ws.svc.cluster.local:5959/"


async def test_a_restarted_runner_finds_the_workspace_and_the_same_token(tmp_path: Path) -> None:
    first = _Rig(tmp_path, kubeconfig=None)
    await first.machine.create(_params(workdir="/srv/app"))
    before = await first.machine.runtime("ws-1", {})

    again = _Rig(tmp_path, first.cluster, kubeconfig=None)

    assert await again.machine.runtime("ws-1", {}) == before


async def test_a_workspace_removed_from_the_cluster_is_not_found(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, kubeconfig=None)
    await rig.machine.create(_params())
    rig.cluster.objects.clear()
    rig.backends[0]._workspaces.clear()

    with pytest.raises(NotFoundError):
        await rig.machine.runtime("ws-1", {})


async def test_a_switched_off_kind_reaches_nothing(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())
    off = _Rig(tmp_path, rig.cluster, enabled=False)

    with pytest.raises(PolicyRefusal) as excinfo:
        await off.machine.runtime("ws-1", {})

    assert excinfo.value.setting == "kubernetes.enabled"


# ---------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------


async def test_a_cluster_that_answers_is_available(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    assert await rig.driver.available() is None
    kinds = {k.kind: k for k in await rig.machine.kinds()}
    assert kinds["kubernetes"].available is True
    assert rig.creates() == []
    await rig.machine.aclose()  # the report asks Docker too, whose client stays open until then


async def test_a_switched_off_kind_is_not_asked_about(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, enabled=False)
    assert await rig.driver.available() == "Switched off by the owner of this machine (kubernetes.enabled)"
    assert rig.cluster.calls == []


async def test_a_machine_without_kubectl_says_so_and_makes_nothing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(k8s_kind.shutil, "which", lambda name: None)
    rig = _Rig(tmp_path)

    assert await rig.driver.available() == "kubectl is not installed on this machine"
    with pytest.raises(KindUnavailable, match="kubectl is not installed"):
        await rig.machine.create(_params())
    assert rig.cluster.calls == [] and rig.machine.ids() == []


@pytest.mark.parametrize(
    ("error", "words"),
    [
        (_answer(401, "Unauthorized at https://10.1.2.3:6443"), "did not accept this machine's credentials"),
        (_answer(403, "User system:x cannot get at https://10.1.2.3:6443"), "does not let this machine's account"),
        (_answer(500, "https://10.1.2.3:6443 is broken"), "answered 500"),
        (ApiException(status=0, reason="SSLError 10.1.2.3:6443"), "does not answer"),
        (aiohttp.ClientConnectionError("Cannot connect to host 10.1.2.3:6443"), "does not answer"),
        (ConfigException("Invalid kube-config file at https://10.1.2.3:6443"), "kubeconfig cannot be used"),
        (RuntimeError("something at https://10.1.2.3:6443"), "cannot be used (RuntimeError)"),
    ],
    ids=["401", "403", "500", "tls", "down", "kubeconfig", "other"],
)
async def test_the_reason_is_in_words_without_an_address(tmp_path: Path, error, words) -> None:
    rig = _Rig(tmp_path)
    rig.cluster.errors["read StatefulSet"] = error

    reason = await rig.driver.available()

    assert words in reason
    assert "10.1.2.3" not in reason and len(reason) <= 300


_KUBECONFIG = """\
apiVersion: v1
kind: Config
current-context: made-up
contexts: [{name: made-up, context: {cluster: made-up, user: made-up}}]
clusters: [{name: made-up, cluster: {server: "http://127.0.0.1:1"}}]
users: [{name: made-up, user: {token: made-up-token}}]
"""


@pytest.mark.parametrize(
    ("kubeconfig", "words"),
    [(None, "kubeconfig cannot be used"), (_KUBECONFIG, "does not answer")],
    ids=["no-file", "closed-port"],
)
async def test_the_real_client_reads_only_the_named_file(tmp_path: Path, monkeypatch, kubeconfig, words) -> None:
    """No fake here: the client itself, on a file that is not there and on one that names a closed loopback port."""
    path = tmp_path / "kc"
    if kubeconfig is not None:
        path.write_text(kubeconfig)
    monkeypatch.setenv("KUBECONFIG", "/nonexistent/none")
    driver = KubernetesKindDriver(_settings(tmp_path, kubeconfig=str(path)))
    try:
        reason = await driver.available()
    finally:
        await driver.aclose()

    assert words in reason
    assert "127.0.0.1" not in reason and "made-up-token" not in reason


async def test_a_cluster_that_hangs_is_given_up_on(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, driver_kw={"ask_seconds": 0.05})
    rig.cluster.hang = True

    assert "does not answer" in await rig.driver.available()


async def test_without_the_kubernetes_library_the_reason_says_what_to_install(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "kubernetes_asyncio", None)
    rig = _Rig(tmp_path)

    assert "primer-ai[runner]" in await rig.driver.available()


async def test_closing_the_machine_closes_the_backend(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())

    await rig.machine.aclose()

    assert rig.backends[0]._workspaces == {} and rig.backends[0]._initialised is False


async def test_a_refusal_while_connecting_is_named_in_the_report(tmp_path: Path) -> None:
    """``default_deny_egress`` writes a rule when the connection opens; an account that may not is told why."""
    rig = _Rig(tmp_path, default_deny_egress=True)
    rig.custom.create_namespaced_custom_object.side_effect = _answer(403, "networkpolicies is forbidden")

    assert "does not let this machine's account" in await rig.driver.available()


# ---------------------------------------------------------------------------
# destroy, the unusual cases
# ---------------------------------------------------------------------------


async def test_destroy_of_a_workspace_already_gone_from_the_cluster_drops_the_record(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())
    rig.cluster.objects.clear()
    rig.backends[0]._workspaces.clear()

    await rig.machine.destroy("ws-1")

    assert rig.machine.ids() == []


async def test_a_switched_off_kind_still_destroys(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())

    await _Rig(tmp_path, rig.cluster, enabled=False).machine.destroy("ws-1")

    assert rig.cluster.objects == {}


async def test_a_switched_off_kind_without_a_namespace_keeps_the_record_and_says_why(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())
    off = _Rig(tmp_path, rig.cluster, enabled=False, namespace=None)

    with pytest.raises(KindUnavailable, match="kubernetes.namespace"):
        await off.machine.destroy("ws-1")

    assert off.machine.ids() == ["ws-1"]


# ---------------------------------------------------------------------------
# the cluster and namespace a workspace was made in
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("moved", ["namespace", "server"])
@pytest.mark.parametrize("name", ["create", "runtime", "destroy"])
async def test_a_workspace_of_another_cluster_or_namespace_is_left_alone(
    tmp_path: Path, moved: str, name: str
) -> None:
    """A destroy there would find nothing, call it gone and forget the record while the volume stays behind."""
    first = _Rig(tmp_path)
    await first.machine.create(_params())
    elsewhere = _Cluster()
    if moved == "server":
        elsewhere.api_client.configuration.host = "https://10.9.9.9:6443"
    again = _Rig(tmp_path, elsewhere, namespace="other" if moved == "namespace" else "ws")
    calls = {
        "create": lambda: again.machine.create(_params()),
        "runtime": lambda: again.machine.runtime("ws-1", {}),
        "destroy": lambda: again.machine.destroy("ws-1"),
    }

    with pytest.raises(ConfigError) as excinfo:
        await calls[name]()

    said = str(excinfo.value)
    assert "kubernetes.namespace" in said and "kubernetes.context" in said and "10." not in said
    assert elsewhere.calls == [] and again.machine.ids() == ["ws-1"]
    await _Rig(tmp_path, first.cluster).machine.destroy("ws-1")  # put back, it is destroyed
    assert first.cluster.objects == {}


async def test_the_record_keeps_the_server_and_the_namespace(tmp_path: Path) -> None:
    rig = _Rig(tmp_path)
    await rig.machine.create(_params())

    place = json.loads((tmp_path / "workspaces.json").read_text())[0]["place"]
    assert "https://10.1.2.3:6443" in place and "ws" in place
    if sys.platform != "win32":
        assert (tmp_path / "workspaces.json").stat().st_mode & 0o777 == 0o600


async def test_a_cluster_that_cannot_say_its_place_keeps_the_record(tmp_path: Path) -> None:
    first = _Rig(tmp_path)
    await first.machine.create(_params())
    again = _Rig(tmp_path, first.cluster, default_deny_egress=True)  # connecting writes the rule, and cannot
    again.custom.create_namespaced_custom_object.side_effect = aiohttp.ClientConnectionError("10.1.2.3")

    with pytest.raises(KindUnavailable, match="does not answer"):
        await again.machine.destroy("ws-1")

    assert again.machine.ids() == ["ws-1"]


async def test_a_kubectl_that_ends_is_a_config_error_where_there_are_no_process_groups(monkeypatch) -> None:
    """Windows has no process group to signal: the port forwarder ends kubectl itself there. The interpreter stands
    in for a kubectl that fails: it does not know these arguments and ends at once."""
    monkeypatch.delattr(os, "killpg", raising=False)
    monkeypatch.setattr(process_group, "os", SimpleNamespace(name="nt"))
    forward = PortForward(kubectl=sys.executable, kubeconfig=None, context=None, namespace="ws", pod_name="p")
    try:
        with pytest.raises(ConfigError, match="could not reach pod 'p'"):
            await forward.url()
    finally:
        await forward.aclose()
