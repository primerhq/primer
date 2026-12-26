"""Workspace-template features across every backend: local, container, kubernetes via a gateway, and in-cluster.

A target skips when its capability (or, in-cluster, its platform) is missing; see :data:`TARGETS`.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import threading
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from collections.abc import Callable

import httpx
import pytest
import pytest_asyncio

from primer.model.workspace import DOCKER_RUNTIME_IMAGE
from tests._support.testconfig import caps

pytestmark = pytest.mark.asyncio


# The same operator user as conftest.py.
_E2E_USER = {"username": "e2e", "password": "e2e-password-123"}

# Generous: a fresh container or pod may pull an image and boot.
_RUNNING_TIMEOUT_S = 180.0
_POLL_INTERVAL_S = 1.0


def _host_base_url() -> str:
    return os.environ.get("PRIMER_E2E_BASE_URL", "http://127.0.0.1:8765").rstrip("/")


def _incluster_base_url() -> str:
    # From the environment, so no node address is in the repository; the in-cluster lane needs a real deployment.
    return os.environ.get(
        "PRIMER_K8S_INCLUSTER_BASE_URL", "http://localhost:30876"
    ).rstrip("/")


def _kubeconfig_path() -> str:
    """Read ONLY from ``PRIMER_TEST_K8S_KUBECONFIG``, with no fallback.

    Without it the k8s targets skip, so the tests never contact whatever cluster the machine's default settings name.
    """
    return os.environ.get("PRIMER_TEST_K8S_KUBECONFIG", "")


async def _authenticate(client: httpx.AsyncClient) -> None:
    """Register (a duplicate is ignored) and log in, which sets the session cookie, on either platform."""
    with contextlib.suppress(Exception):
        await client.post("/v1/auth/register", json=_E2E_USER)
        await client.post("/v1/auth/login", json=_E2E_USER)


@dataclass(frozen=True)
class Target:
    """One backend target: the POST bodies of its workspace provider ``config`` and template ``backend``."""

    name: str
    platform: str  # "host" | "incluster"
    requires: str | None  # cap that must be present, or None (always available)
    provider: str  # workspace_providers `provider` discriminator
    _config: Callable[[str, str], dict[str, Any]]
    _backend: Callable[[], dict[str, Any]]

    def provider_config(self, suffix: str, kubeconfig: str) -> dict[str, Any]:
        return self._config(suffix, kubeconfig)

    def backend_recipe(self) -> dict[str, Any]:
        return self._backend()


def _local_config(suffix: str, kubeconfig: str) -> dict[str, Any]:
    # A unique root per workspace, so concurrent targets cannot collide.
    root = Path(os.environ.get("TMPDIR", "/tmp")) / f"primer-wsp-tpl-{suffix}"
    root.mkdir(parents=True, exist_ok=True)
    return {"kind": "local", "root_path": str(root)}


def _local_backend() -> dict[str, Any]:
    return {"kind": "local"}


def _container_config(suffix: str, kubeconfig: str) -> dict[str, Any]:
    return {
        "kind": "container",
        # `runtime` is required: without it the API answers 422.
        "runtime": "docker",
        "connection": {"kind": "socket", "socket_path": "/var/run/docker.sock"},
        "reachability": {"kind": "host_port", "bind_host": "127.0.0.1"},
    }


def _container_backend() -> dict[str, Any]:
    return {
        "kind": "container",
        "image": DOCKER_RUNTIME_IMAGE,
        "entrypoint": ["python", "-m", "primer_runtime.server"],
    }


def _k8s_gateway_config(suffix: str, kubeconfig: str) -> dict[str, Any]:
    return {
        "kind": "kubernetes",
        "connection": {"kind": "kubeconfig", "path": kubeconfig},
        "namespace": "primer-workspaces",
        "reachability": {
            "kind": "gateway_httproute",
            "scheme": "ws",
            "external_port": 32045,
            "gateway": {"name": "primer-gw", "namespace": "primer-gateway"},
            "routing": {
                "kind": "hostname",
                "hostname_template": "{workspace_id}.ws.local",
            },
        },
    }


def _k8s_incluster_config(suffix: str, kubeconfig: str) -> dict[str, Any]:
    return {
        "kind": "kubernetes",
        "connection": {"kind": "in_cluster"},
        "namespace": "primer-workspaces",
        "reachability": {"kind": "in_cluster"},
    }


def _k8s_runtime_image(tag: str = "1.0") -> str:
    """``PRIMER_K8S_RUNTIME_IMAGE`` overrides the whole reference; else ``PRIMER_K8S_REGISTRY`` (default
    ``localhost:30500``) plus the tag.
    """
    explicit = os.environ.get("PRIMER_K8S_RUNTIME_IMAGE")
    if explicit:
        return explicit
    registry = os.environ.get("PRIMER_K8S_REGISTRY", "localhost:30500")
    return f"{registry}/primer/workspace-runtime:{tag}"


def _k8s_backend() -> dict[str, Any]:
    return {
        "kind": "kubernetes",
        "image": _k8s_runtime_image(),
        "entrypoint": ["python", "-m", "primer_runtime.server"],
        "pvc_size": "1Gi",
    }


TARGETS: list[Target] = [
    Target(
        name="local",
        platform="host",
        requires=None,
        provider="local",
        _config=_local_config,
        _backend=_local_backend,
    ),
    Target(
        name="container",
        platform="host",
        requires="workspace:container",
        provider="container",
        _config=_container_config,
        _backend=_container_backend,
    ),
    Target(
        name="kubernetes-gateway",
        platform="host",
        requires="workspace:kubernetes",
        provider="kubernetes",
        _config=_k8s_gateway_config,
        _backend=_k8s_backend,
    ),
    Target(
        name="kubernetes-incluster",
        platform="incluster",
        requires="workspace:kubernetes",
        provider="kubernetes",
        _config=_k8s_incluster_config,
        _backend=_k8s_backend,
    ),
]


def _base_url_for(target: Target) -> str:
    if target.platform == "incluster":
        return _incluster_base_url()
    return _host_base_url()


@pytest_asyncio.fixture(params=TARGETS, ids=[t.name for t in TARGETS])
async def platform_client(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[httpx.AsyncClient, Target]]:
    """An authenticated client and its Target; skips when the capability or the in-cluster platform is missing."""
    target: Target = request.param

    if target.requires is not None and not caps().has(target.requires):
        pytest.skip(
            f"target {target.name!r} requires capability {target.requires!r} "
            f"(testconfig workspace_backends), which is not available"
        )

    if target.provider == "kubernetes" and not os.environ.get("PRIMER_TEST_K8S_KUBECONFIG"):
        pytest.skip(
            "PRIMER_TEST_K8S_KUBECONFIG is not set: this target contacts a real cluster and reads its kubeconfig "
            "path only from that variable, with no fallback to KUBECONFIG or ~/.kube/config"
        )

    base_url = _base_url_for(target)

    if target.platform == "incluster":
        # A separate deployment: skip, not fail, when it is unreachable.
        try:
            async with httpx.AsyncClient(
                base_url=base_url, timeout=httpx.Timeout(5.0, connect=5.0)
            ) as probe:
                health = await probe.get("/v1/health")
            if health.status_code != 200:
                pytest.skip(
                    f"in-cluster platform health at {base_url} returned "
                    f"{health.status_code}"
                )
        except httpx.HTTPError as exc:
            pytest.skip(f"in-cluster platform at {base_url} unreachable: {exc!r}")

    client = httpx.AsyncClient(
        base_url=base_url, timeout=httpx.Timeout(60.0, connect=10.0)
    )
    try:
        await _authenticate(client)
        yield client, target
    finally:
        await client.aclose()


@dataclass
class _Created:
    """What a builder created, for teardown."""

    client: httpx.AsyncClient
    workspace_id: str | None = None
    template_id: str | None = None
    provider_id: str | None = None

    async def cleanup(self) -> None:
        # Delete in dependency order: workspace -> template -> provider.
        if self.workspace_id is not None:
            with contextlib.suppress(Exception):
                await self.client.delete(f"/v1/workspaces/{self.workspace_id}")
        if self.template_id is not None:
            with contextlib.suppress(Exception):
                await self.client.delete(
                    f"/v1/workspace_templates/{self.template_id}"
                )
        if self.provider_id is not None:
            with contextlib.suppress(Exception):
                await self.client.delete(
                    f"/v1/workspace_providers/{self.provider_id}"
                )


async def make_template_workspace(
    client: httpx.AsyncClient,
    target: Target,
    suffix: str,
    *,
    files: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    init_commands: list[str] | None = None,
    resources: dict[str, Any] | None = None,
    entrypoint: list[str] | None = None,
    workdir: str | None = None,
    track: list[_Created] | None = None,
) -> str:
    """Provision provider, template and workspace, wait until running, return the workspace id.

    Cleanup happens only for entities registered on ``track``; without it nothing is removed. ``entrypoint`` and
    ``workdir`` override the recipe's.
    """
    created = _Created(client=client)
    if track is not None:
        track.append(created)

    wp = f"wp-{target.name}-{suffix}"
    tpl = f"tpl-{target.name}-{suffix}"

    rp = await client.post(
        "/v1/workspace_providers",
        json={
            "id": wp,
            "provider": target.provider,
            "config": target.provider_config(suffix, _kubeconfig_path()),
        },
    )
    assert rp.status_code in (200, 201), rp.text
    created.provider_id = wp

    backend = target.backend_recipe()
    if entrypoint is not None:
        backend["entrypoint"] = entrypoint
    if workdir is not None:
        backend["workdir"] = workdir

    template_body: dict[str, Any] = {
        "id": tpl,
        "description": f"wsp-template feature harness ({target.name})",
        "provider_id": wp,
        "backend": backend,
    }
    if files is not None:
        template_body["files"] = files
    if env is not None:
        template_body["env"] = env
    if init_commands is not None:
        template_body["init_commands"] = init_commands
    if resources is not None:
        template_body["resources"] = resources

    rt = await client.post("/v1/workspace_templates", json=template_body)
    assert rt.status_code in (200, 201), rt.text
    created.template_id = tpl

    rw = await client.post("/v1/workspaces", json={"template_id": tpl})
    assert rw.status_code in (200, 201), rw.text
    wid = rw.json()["id"]
    assert wid and wid.startswith("ws-"), rw.text
    created.workspace_id = wid

    # Image pull and pod scheduling can be slow on a cold node.
    import asyncio

    phase = None
    deadline = asyncio.get_event_loop().time() + _RUNNING_TIMEOUT_S
    while asyncio.get_event_loop().time() < deadline:
        got = await client.get(f"/v1/workspaces/{wid}")
        assert got.status_code == 200, got.text
        phase = got.json().get("phase")
        if phase == "running":
            break
        assert phase not in ("failed", "error"), got.text
        await asyncio.sleep(_POLL_INTERVAL_S)
    assert phase == "running", (
        f"workspace {wid} never reached running for target {target.name!r}: "
        f"phase={phase!r}"
    )
    return wid


async def test_harness_smoke(
    platform_client: tuple[httpx.AsyncClient, Target],
) -> None:
    """Each target builds an empty workspace, writes a file and reads it back."""
    client, target = platform_client
    suffix = uuid.uuid4().hex[:12]
    track: list[_Created] = []
    try:
        wid = await make_template_workspace(client, target, suffix, track=track)

        marker = f"SMOKE-{target.name}-{suffix}"
        w = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "smoke.txt"},
            json={"content": marker, "encoding": "text"},
        )
        assert w.status_code == 204, w.text

        rd = await client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": "smoke.txt", "encoding": "text"},
        )
        assert rd.status_code == 200, rd.text
        assert rd.json()["content"] == marker
    finally:
        for created in track:
            await created.cleanup()


async def test_seed_inline_file_and_mode(
    platform_client: tuple[httpx.AsyncClient, Target],
) -> None:
    """An inline ``files`` entry lands with its content and mode on every backend.

    The mode is read with ``ls -l`` (``stat`` is not an allowed diagnostic command); the shell starts in the
    workspace root on every backend, so a relative path works everywhere.
    """
    client, target = platform_client
    suffix = uuid.uuid4().hex[:12]
    rel_path = "seed/hello.txt"
    marker = f"INLINE-{target.name}-{suffix}"
    track: list[_Created] = []
    try:
        wid = await make_template_workspace(
            client,
            target,
            suffix,
            files=[
                {
                    "path": rel_path,
                    "source": {"kind": "inline", "content": marker},
                    "mode": "0755",
                }
            ],
            track=track,
        )

        # The content lands verbatim.
        rd = await client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": rel_path, "encoding": "text"},
        )
        assert rd.status_code == 200, rd.text
        assert rd.json()["content"] == marker, rd.text

        diag = await client.post(
            f"/v1/workspaces/{wid}/diagnostic",
            json={"command": f"ls -l {rel_path}", "timeout_seconds": 30},
        )
        assert diag.status_code in (200, 201), diag.text
        body = diag.json()
        assert body["exit_code"] == 0, body
        # 0755.
        mode_applied = "-rwxr-xr-x" in body["stdout"]
        assert mode_applied, (
            f"expected mode 0755 (-rwxr-xr-x) for {rel_path!r} on target "
            f"{target.name!r}, ls -l stdout={body['stdout']!r} "
            f"stderr={body.get('stderr')!r}"
        )
    finally:
        for created in track:
            await created.cleanup()


# The host's node IP as seen from inside the cluster: the in-cluster platform fetches the seed url from a pod,
# so 127.0.0.1 would not reach this process. The in-cluster target needs PRIMER_K8S_HOST_NODE_IP.
_HOST_NODE_IP = os.environ.get("PRIMER_K8S_HOST_NODE_IP", "localhost")


@dataclass
class _UrlServer:
    """A running local HTTP server serving fixed bytes at ``/seed-content``."""

    port: int
    body: bytes

    def url_for(self, target: Target) -> str:
        """Host targets fetch over loopback; the in-cluster pod uses the host's node IP."""
        host = _HOST_NODE_IP if target.platform == "incluster" else "127.0.0.1"
        return f"http://{host}:{self.port}/seed-content"


@pytest.fixture(scope="module")
def url_file_server() -> Iterator[_UrlServer]:
    """Fixed bytes at ``/seed-content``, bound on ``0.0.0.0`` so a pod can reach it too."""
    token = uuid.uuid4().hex[:12]
    body = f"URL-SOURCED-{token}".encode()

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path != "/seed-content":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:  # silence access logging
            return

    server = ThreadingHTTPServer(("0.0.0.0", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield _UrlServer(port=port, body=body)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


async def test_seed_url_file(
    platform_client: tuple[httpx.AsyncClient, Target],
    url_file_server: _UrlServer,
) -> None:
    """A ``url`` entry lands the fetched bytes on every backend.

    The platform fetches the url itself. In-cluster only, a pod that cannot reach the host server skips the test,
    because that is the cluster's network; host targets fail.
    """
    client, target = platform_client
    suffix = uuid.uuid4().hex[:12]
    rel_path = "seed/from-url.txt"
    expected = url_file_server.body.decode()
    url = url_file_server.url_for(target)
    track: list[_Created] = []
    try:
        try:
            wid = await make_template_workspace(
                client,
                target,
                suffix,
                files=[
                    {
                        "path": rel_path,
                        "source": {"kind": "url", "url": url},
                    }
                ],
                track=track,
            )
        except AssertionError as exc:
            # A pod that cannot reach the host server is the environment's fault: skip in-cluster only.
            if target.platform != "incluster":
                raise
            msg = str(exc).lower()
            reachability_markers = (
                "connection",
                "connect",
                "timed out",
                "timeout",
                "refused",
                "unreachable",
                "no route",
                "resolve",
                "fetch",
                url.lower(),
                _HOST_NODE_IP,
            )
            if any(m in msg for m in reachability_markers):
                pytest.skip(
                    f"cluster cannot reach the host url server at "
                    f"{_HOST_NODE_IP}:{url_file_server.port}: {exc}"
                )
            raise

        rd = await client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": rel_path, "encoding": "text"},
        )
        assert rd.status_code == 200, rd.text
        assert rd.json()["content"] == expected, rd.text
    finally:
        for created in track:
            await created.cleanup()


async def test_env_injection(
    platform_client: tuple[httpx.AsyncClient, Target],
) -> None:
    """A template ``env`` entry is visible to processes on every backend.

    The diagnostic runs one program with no shell, so ``echo $VAR`` cannot expand it; ``printenv NAME`` prints it.
    """
    client, target = platform_client
    suffix = uuid.uuid4().hex[:12]
    marker = f"ENV-{target.name}-{suffix}"
    track: list[_Created] = []
    try:
        wid = await make_template_workspace(
            client,
            target,
            suffix,
            env={"PRIMER_SMK_VAR": marker},
            track=track,
        )

        diag = await client.post(
            f"/v1/workspaces/{wid}/diagnostic",
            json={"command": "printenv PRIMER_SMK_VAR", "timeout_seconds": 30},
        )
        assert diag.status_code in (200, 201), diag.text
        body = diag.json()
        assert body["exit_code"] == 0, body
        stdout = body["stdout"]
        assert marker in stdout, (
            f"expected env marker {marker!r} in printenv stdout for target "
            f"{target.name!r}, got stdout={stdout!r} "
            f"stderr={body.get('stderr')!r}"
        )
    finally:
        for created in track:
            await created.cleanup()


async def test_init_commands(
    platform_client: tuple[httpx.AsyncClient, Target],
) -> None:
    """``init_commands`` run once after the files land, in a shell at the workspace root, on every backend."""
    client, target = platform_client
    suffix = uuid.uuid4().hex[:12]
    rel_path = "init-marker.txt"
    track: list[_Created] = []
    try:
        wid = await make_template_workspace(
            client,
            target,
            suffix,
            init_commands=["echo INIT-OK > init-marker.txt"],
            track=track,
        )

        rd = await client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": rel_path, "encoding": "text"},
        )
        assert rd.status_code == 200, (
            f"init_commands marker file {rel_path!r} not readable on target "
            f"{target.name!r}: status={rd.status_code} body={rd.text}"
        )
        assert rd.json()["content"].strip() == "INIT-OK", rd.text
    finally:
        for created in track:
            await created.cleanup()


async def test_resources_materializes(
    platform_client: tuple[httpx.AsyncClient, Target],
) -> None:
    """A template with cpu and memory limits reaches running and takes a write and a read.

    The cgroup is not read. The limits are modest: a tight memory limit would OOM-kill the runtime.
    """
    client, target = platform_client
    suffix = uuid.uuid4().hex[:12]
    track: list[_Created] = []
    try:
        wid = await make_template_workspace(
            client,
            target,
            suffix,
            resources={"cpu_cores": 0.5, "memory_bytes": 268435456},
            track=track,
        )

        # A write and a read prove the limited workspace works.
        marker = f"RES-{target.name}-{suffix}"
        w = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "res.txt"},
            json={"content": marker, "encoding": "text"},
        )
        assert w.status_code == 204, w.text
        rd = await client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": "res.txt", "encoding": "text"},
        )
        assert rd.status_code == 200, rd.text
        assert rd.json()["content"] == marker, rd.text
    finally:
        for created in track:
            await created.cleanup()


def _only_targets(*names: str) -> list[Target]:
    """TARGETS whose name is in ``names``, in order."""
    wanted = set(names)
    return [t for t in TARGETS if t.name in wanted]


async def _build_for(
    target: Target,
    track: list[_Created],
    suffix: str,
    **kwargs: Any,
) -> tuple[httpx.AsyncClient, str]:
    """A client and a workspace id for one named target, with the same skip rules as ``platform_client``."""
    if target.requires is not None and not caps().has(target.requires):
        pytest.skip(
            f"target {target.name!r} requires capability {target.requires!r}, "
            f"which is not available"
        )
    if target.provider == "kubernetes" and not os.environ.get("PRIMER_TEST_K8S_KUBECONFIG"):
        pytest.skip(
            "PRIMER_TEST_K8S_KUBECONFIG is not set: this target contacts a real cluster and reads its kubeconfig "
            "path only from that variable, with no fallback to KUBECONFIG or ~/.kube/config"
        )
    base_url = _base_url_for(target)
    if target.platform == "incluster":
        try:
            async with httpx.AsyncClient(
                base_url=base_url, timeout=httpx.Timeout(5.0, connect=5.0)
            ) as probe:
                health = await probe.get("/v1/health")
            if health.status_code != 200:
                pytest.skip(
                    f"in-cluster platform health at {base_url} returned "
                    f"{health.status_code}"
                )
        except httpx.HTTPError as exc:
            pytest.skip(f"in-cluster platform at {base_url} unreachable: {exc!r}")

    client = httpx.AsyncClient(
        base_url=base_url, timeout=httpx.Timeout(60.0, connect=10.0)
    )
    await _authenticate(client)
    wid = await make_template_workspace(client, target, suffix, track=track, **kwargs)
    return client, wid


@pytest.mark.parametrize(
    "target", _only_targets("container"), ids=lambda t: t.name
)
async def test_container_workdir(target: Target) -> None:
    """A non-default workdir is the container runtime and diagnostic root."""
    suffix = uuid.uuid4().hex[:12]
    workdir = "/srv/work"
    track: list[_Created] = []
    client: httpx.AsyncClient | None = None
    try:
        client, wid = await _build_for(target, track, suffix, workdir=workdir)

        diag = await client.post(
            f"/v1/workspaces/{wid}/diagnostic",
            json={"command": "pwd", "timeout_seconds": 30},
        )
        assert diag.status_code in (200, 201), diag.text
        body = diag.json()
        assert body["exit_code"] == 0, body
        assert body["stdout"].strip() == workdir, (
            f"expected pwd == {workdir!r} for the container workdir override, "
            f"got stdout={body['stdout']!r} stderr={body.get('stderr')!r}"
        )
    finally:
        for created in track:
            await created.cleanup()
        if client is not None:
            await client.aclose()
        if client is not None:
            await client.aclose()


@pytest.mark.parametrize(
    "target",
    _only_targets("container", "kubernetes-gateway", "kubernetes-incluster"),
    ids=lambda t: t.name,
)
async def test_entrypoint_launches(target: Target) -> None:
    """The recipe's entrypoint launches the runtime: a write and a read work on container and both k8s targets."""
    suffix = uuid.uuid4().hex[:12]
    track: list[_Created] = []
    client: httpx.AsyncClient | None = None
    try:
        client, wid = await _build_for(target, track, suffix)
        marker = f"ENTRY-{target.name}-{suffix}"
        w = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "entry.txt"},
            json={"content": marker, "encoding": "text"},
        )
        assert w.status_code == 204, w.text
        rd = await client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": "entry.txt", "encoding": "text"},
        )
        assert rd.status_code == 200, rd.text
        assert rd.json()["content"] == marker, rd.text
    finally:
        for created in track:
            await created.cleanup()
        if client is not None:
            await client.aclose()


@dataclass
class _Collection:
    """A collection and document, with embedder and vector store, for teardown."""

    client: httpx.AsyncClient
    collection_id: str | None = None
    document_id: str | None = None
    embedder_id: str | None = None
    ssp_id: str | None = None

    async def cleanup(self) -> None:
        # Delete in dependency order: document -> collection -> ssp -> embedder.
        if self.document_id is not None:
            with contextlib.suppress(Exception):
                await self.client.delete(f"/v1/documents/{self.document_id}")
        if self.collection_id is not None:
            with contextlib.suppress(Exception):
                await self.client.delete(f"/v1/collections/{self.collection_id}")
        if self.ssp_id is not None:
            with contextlib.suppress(Exception):
                await self.client.delete(f"/v1/ssp/{self.ssp_id}")
        if self.embedder_id is not None:
            with contextlib.suppress(Exception):
                await self.client.delete(
                    f"/v1/embedding_providers/{self.embedder_id}"
                )


async def _make_document(
    client: httpx.AsyncClient, suffix: str, marker: str, tracker: _Collection
) -> tuple[str, str]:
    """Create a collection and a document whose body is ``marker``.

    The document needs a body: a metadata-only row cannot back a template file. The embedder is a placeholder,
    needed only to enable search.
    """
    eid = f"emb-doc-{suffix}"
    er = await client.post(
        "/v1/embedding_providers",
        json={
            "id": eid,
            "provider": "huggingface",
            "models": [
                {"name": "sentence-transformers/all-MiniLM-L6-v2", "dim": 384}
            ],
            "config": {"token": "hf-placeholder"},
            "limits": {"max_concurrency": 1},
        },
    )
    assert er.status_code in (200, 201), er.text
    tracker.embedder_id = eid

    sid = f"ssp-doc-{suffix}"
    lance_path = Path(os.environ.get("TMPDIR", "/tmp")) / f"primer-wsp-doc-{suffix}"
    sr = await client.post(
        "/v1/ssp",
        json={"id": sid, "provider": "lance", "config": {"path": str(lance_path)}},
    )
    assert sr.status_code in (200, 201), sr.text
    tracker.ssp_id = sid

    cid = f"col-doc-{suffix}"
    cr = await client.post(
        "/v1/collections",
        json={
            "id": cid,
            "description": "wsp-template document-source harness",
            "system": False,
        },
    )
    assert cr.status_code in (200, 201), cr.text
    tracker.collection_id = cid

    er2 = await client.put(
        f"/v1/collections/{cid}/search",
        json={
            "embedder": {
                "provider_id": eid,
                "model": "sentence-transformers/all-MiniLM-L6-v2",
            },
            "vector_store_provider_id": sid,
        },
    )
    assert er2.status_code in (200, 201, 202), er2.text

    dr = await client.post(
        f"/v1/collections/{cid}/docs",
        json={"parent": "", "slug": f"doc-{suffix}", "body": marker},
    )
    assert dr.status_code in (200, 201), dr.text
    did = dr.json()["document"]["id"]
    tracker.document_id = did

    return cid, did


async def test_seed_document_file(
    platform_client: tuple[httpx.AsyncClient, Target],
) -> None:
    """A ``document`` entry lands the document's body on every backend."""
    client, target = platform_client
    suffix = uuid.uuid4().hex[:12]
    rel_path = "seed/from-doc.txt"
    marker = f"doc-body-{target.name}-{suffix}"
    track: list[_Created] = []
    coll = _Collection(client=client)
    try:
        cid, did = await _make_document(client, suffix, marker, coll)

        wid = await make_template_workspace(
            client,
            target,
            suffix,
            files=[
                {
                    "path": rel_path,
                    "source": {
                        "kind": "document",
                        "collection_id": cid,
                        "document_id": did,
                    },
                }
            ],
            track=track,
        )

        rd = await client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": rel_path, "encoding": "text"},
        )
        assert rd.status_code == 200, rd.text
        assert rd.json()["content"] == marker, rd.text
    finally:
        for created in track:
            await created.cleanup()
        await coll.cleanup()


async def test_seed_secret_file(
    platform_client: tuple[httpx.AsyncClient, Target],
) -> None:
    """A ``secret`` entry lands the secret's value on every backend.

    The platform under test reads ``PRIMER_SECRET_WSP_E2E_TOKEN`` from its own environment; set the same value
    for the test, which skips when it is unset.
    """
    client, target = platform_client
    secret_name = "wsp_e2e_token"
    env_var = "PRIMER_SECRET_WSP_E2E_TOKEN"
    expected = os.environ.get(env_var)
    if expected is None:
        pytest.skip(f"{env_var} not set")

    suffix = uuid.uuid4().hex[:12]
    rel_path = "seed/secret.txt"
    track: list[_Created] = []
    try:
        wid = await make_template_workspace(
            client,
            target,
            suffix,
            files=[
                {
                    "path": rel_path,
                    "source": {"kind": "secret", "name": secret_name},
                }
            ],
            track=track,
        )

        rd = await client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": rel_path, "encoding": "text"},
        )
        assert rd.status_code == 200, rd.text
        assert rd.json()["content"] == expected, rd.text
    finally:
        for created in track:
            await created.cleanup()


def _pvc_storage_request(workspace_id: str, kubeconfig: str) -> str | None:
    """The requested storage of the workspace's PVC, or None.

    Matched by the object name inside the PVC name (``primer/workspace/k8s/naming.py``).
    """
    from primer.workspace.k8s.naming import k8s_object_name

    obj_name = k8s_object_name(workspace_id)
    env = {**os.environ, "KUBECONFIG": kubeconfig}
    listing = subprocess.run(
        [
            "kubectl",
            "get",
            "pvc",
            "-n",
            "primer-workspaces",
            "-o",
            "jsonpath={range .items[*]}{.metadata.name}{'\\n'}{end}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert listing.returncode == 0, listing.stderr
    names = [n for n in listing.stdout.splitlines() if obj_name in n]
    if not names:
        return None
    pvc_name = names[0]
    got = subprocess.run(
        [
            "kubectl",
            "get",
            "pvc",
            pvc_name,
            "-n",
            "primer-workspaces",
            "-o",
            "jsonpath={.spec.resources.requests.storage}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert got.returncode == 0, got.stderr
    return got.stdout.strip()


@pytest.mark.parametrize(
    "target",
    _only_targets("kubernetes-gateway", "kubernetes-incluster"),
    ids=lambda t: t.name,
)
async def test_k8s_pvc_size(target: Target) -> None:
    """The default recipe's ``pvc_size="1Gi"`` is what the PVC requests, read with ``kubectl``."""
    suffix = uuid.uuid4().hex[:12]
    track: list[_Created] = []
    client: httpx.AsyncClient | None = None
    try:
        client, wid = await _build_for(target, track, suffix)
        size = _pvc_storage_request(wid, _kubeconfig_path())
        assert size is not None, (
            f"no PVC found in namespace primer-workspaces matching workspace "
            f"{wid!r} (object name derived from naming.k8s_object_name)"
        )
        assert size == "1Gi", (
            f"expected PVC storage request '1Gi' for workspace {wid!r} on target "
            f"{target.name!r}, got {size!r}"
        )
    finally:
        for created in track:
            await created.cleanup()
        if client is not None:
            await client.aclose()
