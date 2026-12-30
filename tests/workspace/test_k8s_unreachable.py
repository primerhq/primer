"""A Kubernetes workspace that is there but cannot be used now is unreachable, never "not found" and no refusal."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from kubernetes_asyncio.client.exceptions import ApiException

from primer.model.except_ import ConfigError, WorkspaceUnreachableError
from primer.workspace.k8s import backend as k8s_backend

from tests.workspace.test_k8s_client_is_closed_when_the_build_does_not_finish import (
    _backend,
    _reattach,
)


async def test_a_pod_that_does_not_run_yet_is_unreachable() -> None:
    backend = _backend()
    backend._wait_for_pod_running = AsyncMock(side_effect=ConfigError("timed out"))
    with pytest.raises(WorkspaceUnreachableError):
        await _reattach(backend)
    backend._apps_v1.patch_namespaced_stateful_set_scale.assert_awaited_once()


@pytest.mark.parametrize("status", [0, 429, 500, 503])
async def test_an_api_server_that_cannot_answer_is_unreachable(status: int) -> None:
    backend = _backend()
    backend._apps_v1.read_namespaced_stateful_set = AsyncMock(
        side_effect=ApiException(status=status, reason="x"),
    )
    with pytest.raises(WorkspaceUnreachableError):
        await _reattach(backend)


async def test_a_missing_stateful_set_is_not_found() -> None:
    backend = _backend()
    backend._apps_v1.read_namespaced_stateful_set = AsyncMock(
        side_effect=ApiException(status=404, reason="x"),
    )
    assert await _reattach(backend) is None


@pytest.mark.parametrize("step", ["the pod", "the scale", "the token"])
async def test_an_api_server_that_goes_away_during_the_reconnect_is_unreachable(step: str) -> None:
    backend = _backend()
    away = AsyncMock(side_effect=ApiException(status=503, reason="x"))
    if step == "the pod":
        backend._wait_for_pod_running = away
    elif step == "the scale":
        backend._wait_for_pod_running = AsyncMock(side_effect=ConfigError("timed out"))
        backend._apps_v1.patch_namespaced_stateful_set_scale = away
    else:
        backend._core_v1.read_namespaced_secret = away
    with pytest.raises(WorkspaceUnreachableError):
        await _reattach(backend)


async def test_a_runtime_that_does_not_answer_yet_is_unreachable(monkeypatch) -> None:
    class _Refused:
        async def connect(self) -> None:
            raise ConnectionRefusedError("refused")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(k8s_backend, "RuntimeClient", lambda **_: _Refused())
    monkeypatch.setattr(k8s_backend, "_RUNTIME_READY_TIMEOUT_S", 0.0)
    with pytest.raises(WorkspaceUnreachableError):
        await _reattach(_backend())


@pytest.mark.parametrize(("status", "gone"), [(None, False), (404, True), (0, False), (503, False)])
async def test_a_workspace_is_gone_only_when_the_cluster_says_so(status: int | None, gone: bool) -> None:
    backend = _backend()
    if status is not None:
        backend._apps_v1.read_namespaced_stateful_set = AsyncMock(side_effect=ApiException(status=status, reason="x"))
    assert await backend._is_gone("ws-1") is gone
