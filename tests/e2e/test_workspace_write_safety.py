"""Concurrent writers never corrupt a container workspace's files, through the REST file API.

Writers of one path leave one writer's whole body, and writers of different paths do not block each other. Exec
write intent is out of reach here (``/diagnostic`` is read-only) and is unit-tested:
``tests/runtime/test_exec_task.py``, ``tests/workspace/sandbox/test_fake_lock_parity.py``,
``tests/workspace/test_local.py``.
"""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio

from primer.model.workspace import DOCKER_RUNTIME_IMAGE


async def _docker_available() -> bool:
    """True if the Docker daemon answers."""
    try:
        import aiodocker as _aiodocker
        docker = _aiodocker.Docker()
        await docker.version()
        await docker.close()
        return True
    except Exception:
        return False


async def _runtime_image_present() -> bool:
    """True if the default runtime image is here."""
    try:
        import aiodocker as _aiodocker
        docker = _aiodocker.Docker()
        await docker.images.inspect(DOCKER_RUNTIME_IMAGE)
        await docker.close()
        return True
    except Exception:
        return False


# Probed once, at collection.
try:
    _DOCKER_AVAILABLE = asyncio.run(_docker_available())
    _IMAGE_PRESENT = asyncio.run(_runtime_image_present())
except Exception:
    _DOCKER_AVAILABLE = False
    _IMAGE_PRESENT = False

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("PRIMER_RUN_E2E") != "1", reason="e2e gated (PRIMER_RUN_E2E)"
    ),
    pytest.mark.skipif(
        not _DOCKER_AVAILABLE or not _IMAGE_PRESENT,
        reason=(
            f"Docker not available or {DOCKER_RUNTIME_IMAGE} not built. "
            f"Run `docker build -t {DOCKER_RUNTIME_IMAGE} runtime/` first."
        ),
    ),
]

_K = 8


@pytest_asyncio.fixture
async def container_ws(client, unique_suffix):
    """A container workspace; torn down with its template and provider."""
    wp = f"wp-wsafe-{unique_suffix}"
    tpl = f"tpl-wsafe-{unique_suffix}"
    rp = await client.post("/v1/workspace_providers", json={
        "id": wp, "provider": "container",
        "config": {"kind": "container", "runtime": "docker",
                   "connection": {"kind": "socket", "socket_path": "/var/run/docker.sock"},
                   "reachability": {"kind": "host_port", "bind_host": "127.0.0.1"}},
    })
    assert rp.status_code in (200, 201), rp.text
    rt = await client.post("/v1/workspace_templates", json={
        "id": tpl, "description": "write-safety e2e", "provider_id": wp,
        "backend": {"kind": "container", "image": DOCKER_RUNTIME_IMAGE},
    })
    assert rt.status_code in (200, 201), rt.text
    rw = await client.post("/v1/workspaces", json={"template_id": tpl})
    assert rw.status_code in (200, 201), rw.text
    wid = rw.json()["id"]
    phase = None
    for _ in range(90):
        got = await client.get(f"/v1/workspaces/{wid}")
        phase = got.json().get("phase")
        if phase == "running":
            break
        assert phase not in ("failed", "error"), got.text
        await asyncio.sleep(1.0)
    assert phase == "running", f"workspace never ran: {phase!r}"
    try:
        yield wid
    finally:
        await client.delete(f"/v1/workspaces/{wid}")
        await client.delete(f"/v1/workspace_templates/{tpl}")
        await client.delete(f"/v1/workspace_providers/{wp}")


async def _write(client, wid, path, content):
    r = await client.put(f"/v1/workspaces/{wid}/files",
                         params={"path": path},
                         json={"content": content, "encoding": "text"})
    assert r.status_code == 204, r.text


async def _read(client, wid, path):
    r = await client.get(f"/v1/workspaces/{wid}/files/read",
                        params={"path": path, "encoding": "text"})
    assert r.status_code == 200, r.text
    return r.json()["content"]


@pytest.mark.asyncio
async def test_concurrent_same_path_writes_well_formed(container_ws, client):
    # K writers race on one path with distinct large bodies; the file must hold exactly one whole body. This shows
    # whole-payload writes (temp file and os.replace), not that the lock is held: the lock is unit-tested
    # (runtime/tests/test_locks.py, tests/workspace/test_locks_local.py).
    bodies = [chr(ord("A") + i) * 100_000 for i in range(_K)]
    d = await client.post(f"/v1/workspaces/{container_ws}/files/dir", params={"path": "d"})
    assert d.status_code == 204, d.text
    await asyncio.gather(*(_write(client, container_ws, "d/f.txt", b) for b in bodies))
    out = await _read(client, container_ws, "d/f.txt")
    assert len(out) == 100_000, f"non-atomic write: content length {len(out)} != 100000"
    assert out in bodies, "content matched none of the writers' payloads (torn/interleaved write)"


@pytest.mark.asyncio
async def test_concurrent_different_path_writes_all_succeed(container_ws, client):
    # K writers on K paths: each reads back whole, with no deadlock or clobbering.
    d = await client.post(f"/v1/workspaces/{container_ws}/files/dir", params={"path": "d2"})
    assert d.status_code == 204, d.text
    paths = [f"d2/f{i}.txt" for i in range(_K)]
    bodies = [str(i) * 100_000 for i in range(_K)]
    await asyncio.gather(*(
        _write(client, container_ws, p, b) for p, b in zip(paths, bodies)
    ))
    for p, b in zip(paths, bodies):
        assert await _read(client, container_ws, p) == b


@pytest.mark.asyncio
async def test_diagnostic_liveness(container_ws, client):
    # The runtime answers through the one exec surface REST has.
    r = await client.post(f"/v1/workspaces/{container_ws}/diagnostic",
                          json={"command": "ls", "timeout_seconds": 10})
    assert r.status_code in (200, 201), r.text
    assert r.json()["exit_code"] == 0, r.json()
