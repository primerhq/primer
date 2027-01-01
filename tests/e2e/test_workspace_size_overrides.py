"""Per-workspace ``overrides.env`` and ``overrides.resources`` reach the workspace, or are a 422 naming the field.

The Kubernetes test needs a platform inside the cluster: ``PRIMER_E2E_BASE_URL``, ``PRIMER_K8S_RUNTIME_IMAGE`` or
``PRIMER_K8S_REGISTRY``, ``PRIMER_K8S_NAMESPACE``. The Docker test needs a daemon and the runtime image; the refusal
tests need only the server. Never run any alongside another e2e run.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess

import pytest

from primer.model.workspace import DOCKER_RUNTIME_IMAGE
from tests._support.testconfig import requires

pytestmark = pytest.mark.asyncio


def _k8s_runtime_image(tag: str) -> str:
    """Cluster-pullable workspace-runtime image for the k8s lane (the same rule as ``test_smk_workspaces``)."""
    explicit = os.environ.get("PRIMER_K8S_RUNTIME_IMAGE")
    if explicit:
        return explicit
    registry = os.environ.get("PRIMER_K8S_REGISTRY", "localhost:30500")
    return f"{registry}/primer/workspace-runtime:{tag}"


def _kubectl_json(kind: str, name: str, namespace: str) -> dict | None:
    """``kubectl get`` as JSON. None when it fails or ``PRIMER_TEST_K8S_KUBECONFIG`` is unset, as it would ask the
    default.
    """
    kubeconfig = os.environ.get("PRIMER_TEST_K8S_KUBECONFIG")
    if not kubeconfig or shutil.which("kubectl") is None:
        return None
    try:
        out = subprocess.run(
            ["kubectl", "--kubeconfig", kubeconfig, "get", kind, name, "-n", namespace, "-o", "json"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return json.loads(out.stdout) if out.returncode == 0 and out.stdout.strip() else None


_QUANTITY_SUFFIXES = {"m": 1e-3, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}


def _quantity(text: str) -> float:
    """A Kubernetes quantity as a number, so ``500m`` equals ``0.5`` in whatever form the API server reports."""
    for suffix, factor in _QUANTITY_SUFFIXES.items():
        if text.endswith(suffix):
            return float(text[: -len(suffix)]) * factor
    return float(text)


@requires("workspace:kubernetes")
async def test_kubernetes_override_env_and_size_reach_the_pod(authed_client, unique_suffix):
    namespace = os.environ.get("PRIMER_K8S_NAMESPACE", "primer-workspaces")
    wp = f"wpo-{unique_suffix}"
    tpl = f"tplo-{unique_suffix}"
    wid: str | None = None

    rp = await authed_client.post(
        "/v1/workspace_providers",
        json={
            "id": wp,
            "provider": "kubernetes",
            "config": {
                "kind": "kubernetes",
                "connection": {"kind": "in_cluster"},
                "namespace": namespace,
                "reachability": {"kind": "in_cluster"},
            },
        },
    )
    assert rp.status_code in (200, 201), rp.text

    rt = await authed_client.post(
        "/v1/workspace_templates",
        json={
            "id": tpl,
            "description": "plan 08 size and env overrides",
            "provider_id": wp,
            "backend": {
                "kind": "kubernetes",
                "image": _k8s_runtime_image("1.0"),
                # Without an entrypoint the backend runs `sleep infinity` and the runtime never starts.
                "entrypoint": ["python", "-m", "primer_runtime.server"],
                "pvc_size": "1Gi",
            },
        },
    )
    assert rt.status_code in (200, 201), rt.text

    try:
        rw = await authed_client.post(
            "/v1/workspaces",
            json={
                "template_id": tpl,
                "overrides": {
                    "env": {"PLAN08_ENV": "from-override"},
                    "resources": {"cpu_cores": 0.5, "memory_bytes": 268435456, "disk_bytes": 2147483648},
                },
            },
        )
        assert rw.status_code in (200, 201), rw.text
        body = rw.json()
        wid = body["id"]
        obj_name = body["runtime_meta"]["k8s_object_name"]
        assert body["overrides"]["resources"] == {"cpu_cores": 0.5, "memory_bytes": 268435456, "disk_bytes": 2147483648}

        phase = None
        for _ in range(120):
            got = await authed_client.get(f"/v1/workspaces/{wid}")
            assert got.status_code == 200, got.text
            phase = got.json().get("phase")
            if phase == "running":
                break
            assert phase not in ("failed", "error"), got.text
            await asyncio.sleep(1.0)
        assert phase == "running", f"workspace never reached running: phase={phase!r}"

        # The override env is in the pod's own environment, not only in the init commands'.
        diag = await authed_client.post(
            f"/v1/workspaces/{wid}/diagnostic", json={"command": "printenv PLAN08_ENV", "timeout_seconds": 30},
        )
        assert diag.status_code in (200, 201), diag.text
        result = diag.json()
        assert result["exit_code"] == 0, result
        assert result["stdout"].strip() == "from-override", result

        # The size is on the container and the PVC; a quantity may come back in another form, so compare numbers.
        pod = _kubectl_json("pod", f"{obj_name}-0", namespace)
        if pod is not None:
            resources = pod["spec"]["containers"][0]["resources"]
            for section in ("limits", "requests"):
                assert _quantity(resources[section]["cpu"]) == pytest.approx(0.5), resources
                assert _quantity(resources[section]["memory"]) == 268435456, resources
        pvc = _kubectl_json("pvc", f"ws-{obj_name}-0", namespace)
        if pvc is not None:
            assert _quantity(pvc["spec"]["resources"]["requests"]["storage"]) == 2147483648, pvc
    finally:
        if wid is not None:
            d = await authed_client.delete(f"/v1/workspaces/{wid}")
            assert d.status_code in (204, 404), d.text
        await authed_client.delete(f"/v1/workspace_templates/{tpl}")
        await authed_client.delete(f"/v1/workspace_providers/{wp}")


async def _provider_and_template(authed_client, *, wp: str, tpl: str, provider: dict, backend: dict) -> None:
    rp = await authed_client.post("/v1/workspace_providers", json={"id": wp, **provider})
    assert rp.status_code in (200, 201), rp.text
    rt = await authed_client.post(
        "/v1/workspace_templates",
        json={"id": tpl, "description": "plan 08 size refusal", "provider_id": wp, "backend": backend},
    )
    assert rt.status_code in (200, 201), rt.text


async def _drop(authed_client, *, wp: str, tpl: str) -> None:
    await authed_client.delete(f"/v1/workspace_templates/{tpl}")
    await authed_client.delete(f"/v1/workspace_providers/{wp}")


async def test_a_local_workspace_cannot_be_sized(authed_client, unique_suffix, tmp_path):
    """A Local workspace runs on the server itself: any size field is a 422 naming it, and nothing is created."""
    wp, tpl = f"wpl-{unique_suffix}", f"tpll-{unique_suffix}"
    await _provider_and_template(
        authed_client, wp=wp, tpl=tpl,
        provider={"provider": "local", "config": {"kind": "local", "root_path": str(tmp_path)}},
        backend={"kind": "local"},
    )
    try:
        r = await authed_client.post(
            "/v1/workspaces", json={"template_id": tpl, "overrides": {"resources": {"cpu_cores": 1}}},
        )
        assert r.status_code == 422, r.text
        body = r.json()
        assert body["type"] == "/errors/validation-error", body
        assert body["extensions"]["errors"][0]["loc"] == ["body", "overrides", "resources", "cpu_cores"], body
        assert body["extensions"]["errors"][0]["type"] == "unsupported_by_provider", body
        listing = await authed_client.get("/v1/workspaces")
        assert not [w for w in listing.json()["items"] if w.get("template_id") == tpl], listing.text
    finally:
        await _drop(authed_client, wp=wp, tpl=tpl)


async def test_a_docker_disk_override_is_refused(authed_client, unique_suffix):
    """Docker has no disk quota. The check runs before the backend builds, so no daemon is needed."""
    wp, tpl = f"wpd-{unique_suffix}", f"tpld-{unique_suffix}"
    await _provider_and_template(
        authed_client, wp=wp, tpl=tpl,
        provider={
            "provider": "container",
            "config": {
                "kind": "container", "runtime": "docker",
                "connection": {"kind": "socket", "socket_path": "/var/run/docker.sock"},
                "reachability": {"kind": "host_port", "bind_host": "127.0.0.1"},
            },
        },
        backend={"kind": "container", "image": DOCKER_RUNTIME_IMAGE},
    )
    try:
        r = await authed_client.post(
            "/v1/workspaces", json={"template_id": tpl, "overrides": {"resources": {"disk_bytes": 10737418240}}},
        )
        assert r.status_code == 422, r.text
        errors = r.json()["extensions"]["errors"]
        assert [e["loc"] for e in errors] == [["body", "overrides", "resources", "disk_bytes"]], errors
        assert errors[0]["msg"] == "Docker cannot limit a workspace's disk. Remove this override.", errors
    finally:
        await _drop(authed_client, wp=wp, tpl=tpl)


async def test_an_absurd_size_override_is_a_422_not_a_500(authed_client, unique_suffix):
    """The model refuses the number before any backend runs, so no cluster is needed."""
    wp, tpl = f"wpk-{unique_suffix}", f"tplk-{unique_suffix}"
    await _provider_and_template(
        authed_client, wp=wp, tpl=tpl,
        provider={
            "provider": "kubernetes",
            "config": {
                "kind": "kubernetes", "connection": {"kind": "in_cluster"}, "namespace": "primer-workspaces",
                "reachability": {"kind": "in_cluster"},
            },
        },
        backend={"kind": "kubernetes", "image": DOCKER_RUNTIME_IMAGE},
    )
    try:
        for field, absurd in (("cpu_cores", 1e308), ("memory_bytes", 10**30), ("disk_bytes", 10**30)):
            r = await authed_client.post(
                "/v1/workspaces", json={"template_id": tpl, "overrides": {"resources": {field: absurd}}},
            )
            assert r.status_code == 422, (field, r.text)
            errors = r.json()["extensions"]["errors"]
            assert [e["loc"] for e in errors] == [["body", "overrides", "resources", field]], (field, errors)
    finally:
        await _drop(authed_client, wp=wp, tpl=tpl)


async def test_a_bad_environment_variable_name_is_a_422_that_names_it(authed_client, unique_suffix, tmp_path):
    """Bad names and the platform's own two are refused before anything is built; the value, perhaps a secret, is not
    echoed.
    """
    wp, tpl = f"wpe-{unique_suffix}", f"tple-{unique_suffix}"
    await _provider_and_template(
        authed_client, wp=wp, tpl=tpl,
        provider={"provider": "local", "config": {"kind": "local", "root_path": str(tmp_path)}},
        backend={"kind": "local"},
    )
    try:
        for name, kind in (("1BAD", "invalid_env_name"), ("a b", "invalid_env_name"), ("RUNTIME_TOKEN", "reserved_env_name")):
            r = await authed_client.post(
                "/v1/workspaces", json={"template_id": tpl, "overrides": {"env": {name: "plan08-secret-value"}}},
            )
            assert r.status_code == 422, (name, r.text)
            error = r.json()["extensions"]["errors"][0]
            assert error["loc"] == ["body", "overrides", "env", name] and error["type"] == kind, (name, error)
            assert "plan08-secret-value" not in r.text, name
        listing = await authed_client.get("/v1/workspaces")
        assert not [w for w in listing.json()["items"] if w.get("template_id") == tpl], listing.text
    finally:
        await _drop(authed_client, wp=wp, tpl=tpl)


def _docker_inspect(name: str) -> dict | None:
    """``docker inspect <name>`` parsed (the first object), or None when docker is not on the path or the container is not there."""
    if shutil.which("docker") is None:
        return None
    try:
        out = subprocess.run(["docker", "inspect", name], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    parsed = json.loads(out.stdout)
    return parsed[0] if parsed else None


@requires("workspace:container")
async def test_a_docker_workspace_gets_its_cpu_and_memory(authed_client, unique_suffix):
    """The override replaces the template's CPU and memory on the container, and the template's image runs."""
    wp, tpl = f"wpdk-{unique_suffix}", f"tpldk-{unique_suffix}"
    wid: str | None = None
    await _provider_and_template(
        authed_client, wp=wp, tpl=tpl,
        provider={
            "provider": "container",
            "config": {
                "kind": "container", "runtime": "docker",
                "connection": {"kind": "socket", "socket_path": "/var/run/docker.sock"},
                "reachability": {"kind": "host_port", "bind_host": "127.0.0.1"},
            },
        },
        backend={"kind": "container", "image": DOCKER_RUNTIME_IMAGE, "cpu_cores": 1, "memory_bytes": 536870912},
    )
    try:
        rw = await authed_client.post(
            "/v1/workspaces",
            json={"template_id": tpl, "overrides": {"resources": {"cpu_cores": 0.5, "memory_bytes": 268435456}}},
        )
        assert rw.status_code in (200, 201), rw.text
        wid = rw.json()["id"]
        info = _docker_inspect(f"workspace-{wid}")
        assert info is not None, "workspace:container is enabled, but docker inspect could not read the workspace container"
        assert info["HostConfig"]["NanoCpus"] == 500000000, info["HostConfig"]
        assert info["HostConfig"]["Memory"] == 268435456, info["HostConfig"]
        assert info["Config"]["Image"] == DOCKER_RUNTIME_IMAGE, info["Config"]["Image"]
        assert info["Config"]["Labels"]["primer.workspace.template.image"] == DOCKER_RUNTIME_IMAGE
    finally:
        if wid is not None:
            d = await authed_client.delete(f"/v1/workspaces/{wid}")
            assert d.status_code in (204, 404), d.text
        await _drop(authed_client, wp=wp, tpl=tpl)


async def test_provider_choices_list_the_local_provider(authed_client):
    """Every provider's id, kind and label and none of its configuration; ``local`` is seeded on boot."""
    r = await authed_client.get("/v1/workspace_providers/_choices")

    assert r.status_code == 200, r.text
    items = r.json()["items"]
    local = {"id": "local", "kind": "local", "label": "Local", "default_image": None, "browser_image": None, "machine_kinds": None, "online": None}
    assert [i for i in items if i["id"] == "local"] == [local], items
    assert all(set(i) == set(local) for i in items), items
    assert [i["id"] for i in items] == sorted(i["id"] for i in items), "sorted by id"
