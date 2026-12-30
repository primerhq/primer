"""How a runner names a workspace that is there but cannot be used now."""

from __future__ import annotations

import pytest
from kubernetes_asyncio.client.exceptions import ApiException

from primer.model.except_ import ConfigError, WorkspaceUnreachableError
from primer.runner.kinds.docker import DockerKindDriver
from primer.runner.kinds.kubernetes import KubernetesKindDriver
from primer.runner.policy import KindUnavailable

try:
    from aiodocker.exceptions import DockerError
except ImportError:  # pragma: no cover - aiodocker is an optional extra; the drivers only check its TYPE
    class DockerError(Exception):
        def __init__(self, status: int, message: str) -> None:
            super().__init__(message)
            self.status = status


def _unreachable(cause: Exception | None) -> WorkspaceUnreachableError:
    exc = WorkspaceUnreachableError("away")
    exc.__cause__ = cause
    return exc


@pytest.mark.parametrize(
    ("cause", "expected", "text"),
    [
        (DockerError(900, "Cannot connect"), KindUnavailable, None),
        (None, ConfigError, "does not answer"),
        (DockerError(500, "port is already allocated"), ConfigError, "does not answer"),
    ],
    ids=["engine down", "no cause", "engine answered"],
)
def test_docker(cause: Exception | None, expected: type[Exception], text: str | None) -> None:
    driver = DockerKindDriver.__new__(DockerKindDriver)
    with pytest.raises(expected) as raised:
        driver._raise_or_reraise(_unreachable(cause))
    if text is not None:
        assert text in str(raised.value)


@pytest.mark.parametrize(
    ("cause", "expected", "text"),
    [
        (ApiException(status=0, reason="x"), KindUnavailable, None),
        (ConfigError("the pod"), ConfigError, "away"),
    ],
    ids=["api server down", "a ConfigError from the pod"],
)
def test_kubernetes(cause: Exception, expected: type[Exception], text: str | None) -> None:
    driver = KubernetesKindDriver.__new__(KubernetesKindDriver)
    with pytest.raises(expected) as raised:
        driver._raise_or_reraise(_unreachable(cause))
    if text is not None:
        assert text in str(raised.value)
