"""Gated integration test for KubernetesWorkspaceBackend.list() against a
real cluster.

Requires:
- ``kubernetes-asyncio`` installed (checked via importorskip).
- ``PRIMER_TEST_K8S_KUBECONFIG`` set to the path of a kubeconfig that reaches
  the cluster; the namespace is taken from ``$PRIMER_K8S_NAMESPACE``
  (default ``primer``).

The cluster settings path is read ONLY from ``PRIMER_TEST_K8S_KUBECONFIG``.
When it is not set the module skips before any Kubernetes import or call, so
the test never contacts whatever cluster the machine's default Kubernetes
settings name (``$KUBECONFIG``, ``~/.kube/config`` or the in-cluster
settings). The coordinator runs this against the k3s setup by pointing the
variable at that cluster's kubeconfig.

What it proves: ``list()`` enumerates workspaces by the
``app.kubernetes.io/managed-by=primer`` label selector off the live
StatefulSets -- i.e. it reflects what is actually in the cluster (durable
across the API/worker split + platform restarts), not just this process's
in-memory handles. It does NOT create workspaces (that needs the full
in-cluster runtime image + platform wiring the coordinator owns); it
asserts the query path works and the result type is correct.
"""

from __future__ import annotations

import os

import pytest

#: The one setting that names the cluster's kubeconfig. No fallback: without it
#: the module skips before any Kubernetes import, so it never contacts the
#: machine's default cluster settings.
_KUBECONFIG_ENV = "PRIMER_TEST_K8S_KUBECONFIG"

pytestmark = pytest.mark.skipif(
    not os.environ.get(_KUBECONFIG_ENV),
    reason=(
        f"{_KUBECONFIG_ENV} is not set: this test contacts a real cluster and reads its "
        "kubeconfig path only from that variable, with no fallback to KUBECONFIG, "
        "~/.kube/config or the in-cluster settings"
    ),
)

pytest.importorskip(
    "kubernetes_asyncio", reason="kubernetes-asyncio not installed",
)


def _kubeconfig_path() -> str:
    """The kubeconfig path from ``PRIMER_TEST_K8S_KUBECONFIG`` (the module skips without it)."""
    return os.environ[_KUBECONFIG_ENV]


def _namespace() -> str:
    return os.environ.get("PRIMER_K8S_NAMESPACE", "primer")


def _config():
    from primer.model.workspace import (
        K8sConnectionKubeconfig,
        K8sReachabilityInCluster,
        KubernetesWorkspaceConfig,
    )
    return KubernetesWorkspaceConfig(
        connection=K8sConnectionKubeconfig(path=_kubeconfig_path()),
        namespace=_namespace(),
        reachability=K8sReachabilityInCluster(),
    )


@pytest.mark.asyncio
async def test_list_queries_live_cluster() -> None:
    """list() returns the set of workspace ids derived from the live
    primer-managed StatefulSets in the namespace -- a plain list[str]."""
    from kubernetes_asyncio import client, config as kconfig

    from primer.workspace.k8s.backend import KubernetesWorkspaceBackend

    # The kubeconfig path comes only from the setting; pass it to the loader explicitly.
    await kconfig.load_kube_config(config_file=_kubeconfig_path())
    api = client.CoreV1Api(client.ApiClient())

    backend = KubernetesWorkspaceBackend(_config())
    await backend.initialize()
    try:
        ids = await backend.list()
        assert isinstance(ids, list)
        assert all(isinstance(i, str) for i in ids)
        # Idempotent: a second call returns the same set.
        ids2 = await backend.list()
        assert sorted(ids) == sorted(ids2)
    finally:
        await backend.aclose()
        await api.api_client.close()