"""Workspace smoke tests: files, reserved trees, download, git log, rename, pause and resume, diagnostic, tool dispatch
and two-agent collaboration. The container and Kubernetes tests need those backends.
"""
from __future__ import annotations

import asyncio
import shutil
import subprocess

import pytest

from primer.model.workspace import DOCKER_RUNTIME_IMAGE
from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_graph,
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    start_graph_session,
    wait_completed,
    wait_terminal,
)
from tests._support.smk import smk
from tests._support.testconfig import requires

pytestmark = pytest.mark.asyncio


def _k8s_runtime_image(tag: str) -> str:
    """The cluster-pullable runtime image: ``PRIMER_K8S_RUNTIME_IMAGE``, else ``PRIMER_K8S_REGISTRY`` (default
    ``localhost:30500``) plus the tag, so no node address is in the repo.
    """
    import os

    explicit = os.environ.get("PRIMER_K8S_RUNTIME_IMAGE")
    if explicit:
        return explicit
    registry = os.environ.get("PRIMER_K8S_REGISTRY", "localhost:30500")
    return f"{registry}/primer/workspace-runtime:{tag}"


async def _ws(client, suffix, tmp_path):
    return await make_local_workspace(client, suffix=suffix, root=tmp_path)


@smk("SMK-WSP-01", "SMK-WSP-02")
async def _exec_inside_the_workspace(client, wid: str, marker_file: str = "marker.txt") -> None:
    """Run three checks as three plain programs (the diagnostic runs one program and no shell). The file written over
    the files API must show in ``ls``; the caller checks its content.
    """
    for command, expected in (("echo EXEC-OK", "EXEC-OK"), ("pwd", "/workspace"), (f"ls {marker_file}", marker_file)):
        diag = await client.post(
            f"/v1/workspaces/{wid}/diagnostic", json={"command": command, "timeout_seconds": 30},
        )
        assert diag.status_code in (200, 201), (command, diag.text)
        body = diag.json()
        assert body["exit_code"] == 0, (command, body)
        assert expected in body["stdout"], (command, body)


async def test_provider_template_workspace_crud(authed_client, unique_suffix, tmp_path):
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    got = await authed_client.get(f"/v1/workspaces/{wid}")
    assert got.status_code == 200, got.text


@smk("SMK-WSP-03")
async def test_rename_workspace(authed_client, unique_suffix, tmp_path):
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    r = await authed_client.patch(f"/v1/workspaces/{wid}", json={"name": "Renamed WS"})
    assert r.status_code in (200, 204), r.text
    got = await authed_client.get(f"/v1/workspaces/{wid}")
    assert got.json().get("name") == "Renamed WS"


@smk("SMK-WSP-04", "SMK-WSP-05")
async def test_write_read_info_list(authed_client, unique_suffix, tmp_path):
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    w = await authed_client.put(
        f"/v1/workspaces/{wid}/files", params={"path": "notes.txt"},
        json={"content": "hello", "encoding": "text"},
    )
    assert w.status_code == 204, w.text
    rd = await authed_client.get(
        f"/v1/workspaces/{wid}/files/read", params={"path": "notes.txt", "encoding": "text"}
    )
    assert rd.json()["content"] == "hello"
    info = await authed_client.get(f"/v1/workspaces/{wid}/files/info", params={"path": "notes.txt"})
    assert info.json()["kind"] == "file"
    listing = await authed_client.get(f"/v1/workspaces/{wid}/files", params={"path": "."})
    assert any(e["path"] == "notes.txt" for e in listing.json()["items"])


@smk("SMK-WSP-06", "SMK-WSP-07")
async def test_mkdir_and_nested_parents(authed_client, unique_suffix, tmp_path):
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    d = await authed_client.post(f"/v1/workspaces/{wid}/files/dir", params={"path": "src/utils"})
    assert d.status_code == 204, d.text
    info = await authed_client.get(f"/v1/workspaces/{wid}/files/info", params={"path": "src/utils"})
    assert info.json()["kind"] == "dir"
    # nested write auto-creates parents
    w = await authed_client.put(
        f"/v1/workspaces/{wid}/files", params={"path": "a/b/c.txt"},
        json={"content": "x", "encoding": "text"},
    )
    assert w.status_code == 204, w.text
    again = await authed_client.post(f"/v1/workspaces/{wid}/files/dir", params={"path": "src/utils"})
    assert again.status_code == 400  # already exists


@smk("SMK-WSP-08")
async def test_delete_file_and_recursive_dir(authed_client, unique_suffix, tmp_path):
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    await authed_client.put(f"/v1/workspaces/{wid}/files", params={"path": "d/a.txt"}, json={"content": "x", "encoding": "text"})
    df = await authed_client.delete(f"/v1/workspaces/{wid}/files", params={"path": "d/a.txt"})
    assert df.status_code == 204
    await authed_client.put(f"/v1/workspaces/{wid}/files", params={"path": "d/b.txt"}, json={"content": "y", "encoding": "text"})
    refused = await authed_client.delete(f"/v1/workspaces/{wid}/files", params={"path": "d"})
    assert refused.status_code == 400  # non-empty without recursive
    ok = await authed_client.delete(f"/v1/workspaces/{wid}/files", params={"path": "d", "recursive": "true"})
    assert ok.status_code == 204


@smk("SMK-WSP-09")
async def test_reserved_trees_protected(authed_client, unique_suffix, tmp_path):
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    w = await authed_client.put(f"/v1/workspaces/{wid}/files", params={"path": ".state/x"}, json={"content": "x", "encoding": "text"})
    assert w.status_code == 400
    d = await authed_client.post(f"/v1/workspaces/{wid}/files/dir", params={"path": ".tmp/y"})
    assert d.status_code == 400


@smk("SMK-WSP-11")
async def test_download_file(authed_client, unique_suffix, tmp_path):
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    await authed_client.put(f"/v1/workspaces/{wid}/files", params={"path": "data.bin"}, json={"content": "BYTES", "encoding": "text"})
    dl = await authed_client.get(f"/v1/workspaces/{wid}/files/download", params={"path": "data.bin"})
    assert dl.status_code == 200
    assert b"BYTES" in dl.content


@smk("SMK-WSP-14")
async def test_git_state_log(authed_client, unique_suffix, tmp_path):
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    r = await authed_client.get(f"/v1/workspaces/{wid}/log")
    assert r.status_code == 200, r.text


@smk("SMK-WSP-17")
async def test_diagnostic(authed_client, unique_suffix, tmp_path):
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    r = await authed_client.post(
        f"/v1/workspaces/{wid}/diagnostic", json={"command": "echo hi", "timeout_seconds": 30}
    )
    assert r.status_code in (200, 201), r.text


@smk("SMK-WSP-10")
async def test_tools_via_agent(authed_client, mock_llm, unique_suffix, tmp_path):
    registry, base_url = mock_llm
    sc = f"scripted:wsp10-{unique_suffix}"
    agent = await make_scripted_agent(
        authed_client, registry, base_url, suffix=unique_suffix, scenario=sc,
        rules=[
            Rule(when_tool_offered="write", when_tool_result=False,
                 emit_tool="workspace__write", emit_args={"path": "agent.txt", "content": "VIA-TOOL"}),
            Rule(when_tool_result=True, emit_text="done"),
        ],
    )
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    sid = await start_agent_session(authed_client, workspace_id=wid, agent_id=agent["agent_id"])
    assert (await wait_completed(authed_client, sid)).get("session_state") == "parked"
    rd = await authed_client.get(f"/v1/workspaces/{wid}/files/read", params={"path": "agent.txt", "encoding": "text"})
    assert "VIA-TOOL" in rd.json()["content"]


@smk("SMK-WSP-15")
async def test_two_agents_share_files(authed_client, mock_llm, unique_suffix, tmp_path):
    registry, base_url = mock_llm
    wid = await _ws(authed_client, unique_suffix, tmp_path)
    # producer writes report.txt
    prod = await make_scripted_agent(
        authed_client, registry, base_url, suffix=f"p{unique_suffix}", scenario=f"scripted:wsp15p-{unique_suffix}",
        rules=[
            Rule(when_tool_offered="write", when_tool_result=False,
                 emit_tool="workspace__write", emit_args={"path": "report.txt", "content": "PRODUCED"}),
            Rule(when_tool_result=True, emit_text="done"),
        ],
    )
    sid1 = await start_agent_session(authed_client, workspace_id=wid, agent_id=prod["agent_id"])
    assert (await wait_completed(authed_client, sid1)).get("session_state") == "parked"
    # reviewer reads it
    rev = await make_scripted_agent(
        authed_client, registry, base_url, suffix=f"r{unique_suffix}", scenario=f"scripted:wsp15r-{unique_suffix}",
        rules=[
            Rule(when_tool_offered="read", when_tool_result=False,
                 emit_tool="workspace__read", emit_args={"path": "report.txt"}),
            Rule(when_tool_result=True, emit_text="reviewed"),
        ],
    )
    sid2 = await start_agent_session(authed_client, workspace_id=wid, agent_id=rev["agent_id"])
    assert (await wait_completed(authed_client, sid2)).get("session_state") == "parked"
    # the producer's file is present in the shared workspace
    rd = await authed_client.get(f"/v1/workspaces/{wid}/files/read", params={"path": "report.txt", "encoding": "text"})
    assert "PRODUCED" in rd.json()["content"]


def _docker_names(kind: str, name: str) -> list[str]:
    """Docker containers or volumes matching ``name``; empty without docker on PATH, so the leak check is a bonus."""
    if shutil.which("docker") is None:
        return []
    args = (
        ["docker", "ps", "-a", "--filter", f"name={name}", "--format", "{{.Names}}"]
        if kind == "container"
        else ["docker", "volume", "ls", "--filter", f"name={name}", "--format", "{{.Name}}"]
    )
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    return [ln for ln in out.stdout.splitlines() if ln.strip()]


@smk("SMK-WSP-12")
@requires("workspace:container")
async def test_container_backend(authed_client, unique_suffix):
    """A Docker workspace: files and exec work inside the container and teardown leaks nothing. The server picks the id
    and names the container after it, so none is sent.
    """
    wp = f"wpc-{unique_suffix}"
    tpl = f"tplc-{unique_suffix}"
    wid: str | None = None

    rp = await authed_client.post(
        "/v1/workspace_providers",
        json={
            "id": wp,
            "provider": "container",
            "config": {
                "kind": "container",
                "runtime": "docker",
                "connection": {"kind": "socket", "socket_path": "/var/run/docker.sock"},
                "reachability": {"kind": "host_port", "bind_host": "127.0.0.1"},
            },
        },
    )
    assert rp.status_code in (200, 201), rp.text

    rt = await authed_client.post(
        "/v1/workspace_templates",
        json={
            "id": tpl,
            "description": "smk container backend",
            "provider_id": wp,
            "backend": {"kind": "container", "image": DOCKER_RUNTIME_IMAGE},
        },
    )
    assert rt.status_code in (200, 201), rt.text

    try:
        # No explicit id: the server generates ws-<hex> and names the
        # container/volume after it.
        rw = await authed_client.post("/v1/workspaces", json={"template_id": tpl})
        assert rw.status_code in (200, 201), rw.text
        wid = rw.json()["id"]
        assert wid and wid.startswith("ws-"), wid

        # Poll until the container is running (real backend pull/boot timing).
        phase = None
        for _ in range(90):
            got = await authed_client.get(f"/v1/workspaces/{wid}")
            assert got.status_code == 200, got.text
            phase = got.json().get("phase")
            if phase == "running":
                break
            assert phase not in ("failed", "error"), got.text
            await asyncio.sleep(1.0)
        assert phase == "running", f"workspace never reached running: phase={phase!r}"

        # 1) File write+read round-trip, proving the file surface targets the
        #    container's /workspace volume.
        marker = f"CONTAINER-MARKER-{unique_suffix}"
        w = await authed_client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "marker.txt"},
            json={"content": marker, "encoding": "text"},
        )
        assert w.status_code == 204, w.text
        rd = await authed_client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": "marker.txt", "encoding": "text"},
        )
        assert rd.status_code == 200, rd.text
        assert rd.json()["content"] == marker

        # Exec in the container. whoami exits 1 (uid 1000 has no passwd entry), so use echo and pwd. The file written
        # above must be visible: the file API and exec share one filesystem.
        await _exec_inside_the_workspace(authed_client, wid)

        # Seed state through a second runtime client and read it through the API's own handle; only this test's new
        # container and volume are touched.
        from primer.model.workspace import DockerRuntimeConfig
        from primer.workspace.runtime.docker import DockerRuntimeAdapter

        adapter = DockerRuntimeAdapter(DockerRuntimeConfig())
        await adapter.initialize()
        sandbox = None
        try:
            sandbox = await adapter.get_sandbox(f"workspace-{wid}")
            assert sandbox is not None
            first = await sandbox.state_commit(
                files={"audit.txt": b"before\n"}, deletes=[], message="diff seed",
            )
            sha = await sandbox.state_commit(
                files={"audit.txt": b"after\n"}, deletes=[], message="diff update",
            )
            log = await authed_client.get(f"/v1/workspaces/{wid}/log", params={"with_files": "true"})
            assert log.status_code == 200, log.text
            row = next(c for c in log.json()["commits"] if c["sha"] == sha)
            assert row["files"] == [{"path": "audit.txt", "additions": 1, "deletions": 1, "binary": False}]
            shown = await authed_client.get(f"/v1/workspaces/{wid}/commit/{sha}")
            assert shown.status_code == 200, shown.text
            assert shown.json()["parent"] == first
            patch = shown.json()["files"][0]["patch"]
            assert "-before" in patch and "+after" in patch
            missing = await authed_client.get(f"/v1/workspaces/{wid}/commit/" + "0" * 40)
            assert missing.status_code == 404, missing.text
        finally:
            if sandbox is not None:
                await sandbox.aclose()
            await adapter.aclose()
    finally:
        # 3) DELETE removes the container and volume: assert 204 then 404, and that docker shows no leftovers.
        if wid is not None:
            d = await authed_client.delete(f"/v1/workspaces/{wid}")
            assert d.status_code in (204, 404), d.text
            gone = await authed_client.get(f"/v1/workspaces/{wid}")
            assert gone.status_code == 404, gone.text
            assert _docker_names("container", f"workspace-{wid}") == []
            assert _docker_names("volume", f"workspace-{wid}-data") == []
        await authed_client.delete(f"/v1/workspace_templates/{tpl}")
        await authed_client.delete(f"/v1/workspace_providers/{wp}")


async def _make_container_workspace(authed_client, unique_suffix):
    """Create a container provider, template and workspace and wait up to 90 s for ``running``; returns (wp, tpl, wid).
    """
    wp = f"wpc-gs-{unique_suffix}"
    tpl = f"tplc-gs-{unique_suffix}"

    rp = await authed_client.post(
        "/v1/workspace_providers",
        json={
            "id": wp,
            "provider": "container",
            "config": {
                "kind": "container",
                "runtime": "docker",
                "connection": {"kind": "socket", "socket_path": "/var/run/docker.sock"},
                "reachability": {"kind": "host_port", "bind_host": "127.0.0.1"},
            },
        },
    )
    assert rp.status_code in (200, 201), rp.text

    rt = await authed_client.post(
        "/v1/workspace_templates",
        json={
            "id": tpl,
            "description": "smk container graph/agent session",
            "provider_id": wp,
            "backend": {"kind": "container", "image": DOCKER_RUNTIME_IMAGE},
        },
    )
    assert rt.status_code in (200, 201), rt.text

    rw = await authed_client.post("/v1/workspaces", json={"template_id": tpl})
    assert rw.status_code in (200, 201), rw.text
    wid = rw.json()["id"]
    assert wid and wid.startswith("ws-"), wid

    phase = None
    for _ in range(90):
        got = await authed_client.get(f"/v1/workspaces/{wid}")
        assert got.status_code == 200, got.text
        phase = got.json().get("phase")
        if phase == "running":
            break
        assert phase not in ("failed", "error"), got.text
        await asyncio.sleep(1.0)
    assert phase == "running", f"container workspace never reached running: phase={phase!r}"
    return wp, tpl, wid


@smk("SMK-WSP-12")
@requires("workspace:container")
async def test_container_backend_graph_session(authed_client, mock_llm, unique_suffix):
    """A graph session on a container workspace ends cleanly, with no /errors/internal and its state committed in the
    pod.
    """
    registry, base_url = mock_llm
    sc = f"scripted:cgs-{unique_suffix}"
    agent = await make_scripted_agent(
        authed_client, registry, base_url,
        suffix=f"cgs-{unique_suffix}",
        scenario=sc,
        rules=[Rule(emit_text="done")],
    )

    wp, tpl, wid = await _make_container_workspace(authed_client, unique_suffix)
    gid = await make_graph(
        authed_client,
        suffix=f"cgs-{unique_suffix}",
        nodes=[
            {"kind": "begin", "id": "start"},
            {"kind": "agent", "id": "step", "agent_id": agent["agent_id"],
             "input_template": "go"},
            {"kind": "end", "id": "done", "output_template": "{{ nodes.step.text }}"},
        ],
        edges=[
            {"kind": "static", "from_node": "start", "to_node": "step"},
            {"kind": "static", "from_node": "step", "to_node": "done"},
        ],
    )

    try:
        r = await authed_client.post(
            f"/v1/workspaces/{wid}/sessions",
            json={
                "binding": {"kind": "graph", "graph_id": gid},
                "auto_start": True,
            },
        )
        # The key proof: must be 201, not 422/500
        assert r.status_code == 201, (
            f"graph session create should be 201; got {r.status_code}: {r.text}"
        )
        sid = r.json()["id"]

        # Poll to terminal -- container sessions need extra time
        final = await wait_terminal(authed_client, sid, timeout_s=120.0, interval_s=1.0)
        assert final.get("status") == "ended", (
            f"container graph session did not reach ended: {final}"
        )
        last_err = final.get("last_error")
        if last_err:
            assert "/errors/internal" not in str(last_err.get("type", "")), (
                f"container graph session has /errors/internal: {last_err}"
            )

        # The state subdirectory is named after the session id, not the graph row id, so ``sid`` must appear in
        # .state/graphs.
        diag = await authed_client.post(
            f"/v1/workspaces/{wid}/diagnostic",
            json={"command": "ls .state/graphs", "timeout_seconds": 30},
        )
        assert diag.status_code in (200, 201), diag.text
        assert diag.json()["exit_code"] == 0, diag.json()
        assert diag.json()["stdout"].strip(), (
            "no graph state dirs found in pod .state/graphs after graph session "
            "(stdout empty)"
        )
        assert sid in diag.json()["stdout"], (
            f"session state dir {sid!r} missing from pod .state/graphs: "
            f"{diag.json()['stdout']!r}"
        )
    finally:
        if wid is not None:
            d = await authed_client.delete(f"/v1/workspaces/{wid}")
            assert d.status_code in (204, 404), d.text
            gone = await authed_client.get(f"/v1/workspaces/{wid}")
            assert gone.status_code == 404, gone.text
            assert _docker_names("container", f"workspace-{wid}") == []
            assert _docker_names("volume", f"workspace-{wid}-data") == []
        await authed_client.delete(f"/v1/workspace_templates/{tpl}")
        await authed_client.delete(f"/v1/workspace_providers/{wp}")
        await authed_client.delete(f"/v1/graphs/{gid}")
        await authed_client.delete(f"/v1/agents/{agent['agent_id']}")
        await authed_client.delete(f"/v1/llm_providers/{agent['provider_id']}")


@smk("SMK-WSP-12")
@requires("workspace:container")
async def test_container_backend_agent_session(authed_client, mock_llm, unique_suffix):
    """An agent session on a container workspace finishes its turn (``session_state="parked"``) with no
    /errors/internal.
    """
    registry, base_url = mock_llm
    sc = f"scripted:cas-{unique_suffix}"
    agent = await make_scripted_agent(
        authed_client, registry, base_url,
        suffix=f"cas-{unique_suffix}",
        scenario=sc,
        rules=[Rule(emit_text="done")],
    )

    wp, tpl, wid = await _make_container_workspace(authed_client, unique_suffix)

    try:
        sid = await start_agent_session(authed_client, workspace_id=wid, agent_id=agent["agent_id"])

        # Container sessions need more time. A plain interactive session rests parked, not ended; autonomous graphs end.
        final = await wait_completed(authed_client, sid, timeout_s=120.0, interval_s=1.0)
        assert final.get("session_state") == "parked", (
            f"container agent session did not complete cleanly: {final}"
        )
        last_err = final.get("last_error")
        if last_err:
            assert "/errors/internal" not in str(last_err.get("type", "")), (
                f"container agent session has /errors/internal: {last_err}"
            )
    finally:
        if wid is not None:
            d = await authed_client.delete(f"/v1/workspaces/{wid}")
            assert d.status_code in (204, 404), d.text
            gone = await authed_client.get(f"/v1/workspaces/{wid}")
            assert gone.status_code == 404, gone.text
            assert _docker_names("container", f"workspace-{wid}") == []
            assert _docker_names("volume", f"workspace-{wid}-data") == []
        await authed_client.delete(f"/v1/workspace_templates/{tpl}")
        await authed_client.delete(f"/v1/workspace_providers/{wp}")
        await authed_client.delete(f"/v1/agents/{agent['agent_id']}")
        await authed_client.delete(f"/v1/llm_providers/{agent['provider_id']}")


def _kubectl_names(kind: str, name: str, namespace: str) -> list[str]:
    """Names of ``kind`` in ``namespace``, to check nothing is left behind. [] when kubectl is missing or fails, and
    without PRIMER_TEST_K8S_KUBECONFIG, since kubectl would then ask the default cluster.
    """
    import os

    kubeconfig = os.environ.get("PRIMER_TEST_K8S_KUBECONFIG")
    if not kubeconfig:
        return []
    try:
        out = subprocess.run(
            ["kubectl", "--kubeconfig", kubeconfig, "get", kind, "-n", namespace,
             "-o", "jsonpath={.items[*].metadata.name}"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [n for n in out.stdout.split() if n == name]


@smk("SMK-WSP-13")
@requires("workspace:kubernetes")
async def test_kubernetes_backend(authed_client, unique_suffix):
    """A Kubernetes workspace in ``in_cluster`` mode: files and exec work inside the pod and teardown leaks no objects.
    Point ``PRIMER_E2E_BASE_URL`` at the in-cluster API; the cluster must pull the runtime image
    (``PRIMER_K8S_RUNTIME_IMAGE``). Objects are named ``primer-ws-<id>`` after the server's id, in namespace
    ``PRIMER_K8S_NAMESPACE`` (default ``primer-workspaces``).
    """
    import os

    namespace = os.environ.get("PRIMER_K8S_NAMESPACE", "primer-workspaces")
    runtime_image = _k8s_runtime_image("1.0")
    wp = f"wpk-{unique_suffix}"
    tpl = f"tplk-{unique_suffix}"
    wid: str | None = None
    obj_name: str | None = None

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
            "description": "smk k8s backend",
            "provider_id": wp,
            "backend": {
                "kind": "kubernetes",
                "image": runtime_image,
                # The image's ENTRYPOINT starts the server; the backend would default ``command`` to ``sleep infinity``,
                # so set it.
                "entrypoint": ["python", "-m", "primer_runtime.server"],
                "pvc_size": "1Gi",
            },
        },
    )
    assert rt.status_code in (200, 201), rt.text

    try:
        # No explicit id: the server generates ws-<hex> and names the K8s
        # objects primer-ws-<id>.
        rw = await authed_client.post("/v1/workspaces", json={"template_id": tpl})
        assert rw.status_code in (200, 201), rw.text
        body = rw.json()
        wid = body["id"]
        assert wid and wid.startswith("ws-"), wid
        obj_name = body["runtime_meta"]["k8s_object_name"]
        assert obj_name == f"primer-ws-{wid}", body

        # Poll until the pod is running (real image pull + StatefulSet boot).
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

        # 1) File write+read round-trip, proving the file surface targets the
        #    pod's /workspace PVC via the in-cluster runtime WebSocket.
        marker = f"K8S-MARKER-{unique_suffix}"
        w = await authed_client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "marker.txt"},
            json={"content": marker, "encoding": "text"},
        )
        assert w.status_code == 204, w.text
        rd = await authed_client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": "marker.txt", "encoding": "text"},
        )
        assert rd.status_code == 200, rd.text
        assert rd.json()["content"] == marker

        # 2) Exec in the pod: the file written above must be visible, so the file API and exec share the pod's
        #    filesystem.
        await _exec_inside_the_workspace(authed_client, wid)

    finally:
        # 3) DELETE removes the StatefulSet, Service, Secret and PVC: assert 204 then 404, and no kubectl leftovers.
        if wid is not None:
            d = await authed_client.delete(f"/v1/workspaces/{wid}")
            assert d.status_code in (204, 404), d.text
            gone = await authed_client.get(f"/v1/workspaces/{wid}")
            assert gone.status_code == 404, gone.text
            if obj_name is not None:
                # The StatefulSet controller deletes the pod; allow a moment
                # for the objects to disappear before asserting no leaks.
                for _ in range(30):
                    leaks = (
                        _kubectl_names("statefulset", obj_name, namespace)
                        + _kubectl_names("service", obj_name, namespace)
                        + _kubectl_names("secret", obj_name, namespace)
                        + _kubectl_names("pvc", f"ws-{obj_name}-0", namespace)
                    )
                    if not leaks:
                        break
                    await asyncio.sleep(1.0)
                assert leaks == [], f"leaked K8s objects: {leaks}"
        await authed_client.delete(f"/v1/workspace_templates/{tpl}")
        await authed_client.delete(f"/v1/workspace_providers/{wp}")


@smk("SMK-WSP-13")
@requires("workspace:kubernetes")
async def test_kubernetes_backend_graph_session(authed_client, unique_suffix):
    """A graph session on a Kubernetes workspace ends and commits its state in the pod. The graph is begin to end with
    no agent, since the in-cluster platform cannot reach the host's mock LLM. The runtime image must speak protocol 1.1
    or newer (``PRIMER_K8S_RUNTIME_IMAGE``).
    """
    import os

    namespace = os.environ.get("PRIMER_K8S_NAMESPACE", "primer-workspaces")
    runtime_image = _k8s_runtime_image("1.1")
    wp = f"wpkg-{unique_suffix}"
    tpl = f"tplkg-{unique_suffix}"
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
            "description": "smk k8s graph session",
            "provider_id": wp,
            "backend": {
                "kind": "kubernetes",
                "image": runtime_image,
                "entrypoint": ["python", "-m", "primer_runtime.server"],
                "pvc_size": "1Gi",
            },
        },
    )
    assert rt.status_code in (200, 201), rt.text

    gid = await make_graph(
        authed_client,
        suffix=f"kgs-{unique_suffix}",
        nodes=[
            {"kind": "begin", "id": "start"},
            {"kind": "end", "id": "done", "output_template": "ok"},
        ],
        edges=[
            {"kind": "static", "from_node": "start", "to_node": "done"},
        ],
    )

    try:
        rw = await authed_client.post("/v1/workspaces", json={"template_id": tpl})
        assert rw.status_code in (200, 201), rw.text
        wid = rw.json()["id"]

        # Wait for the pod to be running (real image pull + StatefulSet boot).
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

        r = await authed_client.post(
            f"/v1/workspaces/{wid}/sessions",
            json={
                "binding": {"kind": "graph", "graph_id": gid},
                "auto_start": True,
            },
        )
        # The key proof: must be 201, not 422/500.
        assert r.status_code == 201, (
            f"k8s graph session create should be 201; got {r.status_code}: {r.text}"
        )
        sid = r.json()["id"]

        final = await wait_terminal(authed_client, sid, timeout_s=120.0, interval_s=1.0)
        assert final.get("status") == "ended", (
            f"k8s graph session did not reach ended: {final}"
        )
        last_err = final.get("last_error")
        if last_err:
            assert "/errors/internal" not in str(last_err.get("type", "")), (
                f"k8s graph session has /errors/internal: {last_err}"
            )

        # Verify the graph node state was committed inside the k8s pod.
        diag = await authed_client.post(
            f"/v1/workspaces/{wid}/diagnostic",
            json={"command": "ls .state/graphs", "timeout_seconds": 30},
        )
        assert diag.status_code in (200, 201), diag.text
        assert diag.json()["exit_code"] == 0, diag.json()
        assert sid in diag.json()["stdout"], (
            f"session state dir {sid!r} missing from pod .state/graphs: "
            f"{diag.json()['stdout']!r}"
        )
    finally:
        if wid is not None:
            d = await authed_client.delete(f"/v1/workspaces/{wid}")
            assert d.status_code in (204, 404), d.text
            gone = await authed_client.get(f"/v1/workspaces/{wid}")
            assert gone.status_code == 404, gone.text
        await authed_client.delete(f"/v1/workspace_templates/{tpl}")
        await authed_client.delete(f"/v1/workspace_providers/{wp}")
        await authed_client.delete(f"/v1/graphs/{gid}")


@smk("SMK-WSP-13")
@requires("workspace:kubernetes")
async def test_kubernetes_backend_gateway(authed_client, unique_suffix):
    """A host-side platform reaches runtime pods through a Gateway API HTTPRoute the backend creates and deletes. Needs
    traefik's Gateway and wildcard DNS ``*.<PRIMER_K8S_WS_DOMAIN, default ws.local>``; port ``PRIMER_K8S_GATEWAY_PORT``
    (default 32045), image ``PRIMER_K8S_RUNTIME_IMAGE``. The server picks the id (``primer-ws-<id>``).
    """
    import os

    namespace = os.environ.get("PRIMER_K8S_NAMESPACE", "primer-workspaces")
    runtime_image = _k8s_runtime_image("1.0")
    gateway_port = int(os.environ.get("PRIMER_K8S_GATEWAY_PORT", "32045"))
    ws_domain = os.environ.get("PRIMER_K8S_WS_DOMAIN", "ws.local")
    # The kubeconfig comes only from this setting, never KUBECONFIG or ~/.kube/config, so the machine's default cluster
    # is never contacted.
    kubeconfig = os.environ.get("PRIMER_TEST_K8S_KUBECONFIG")
    if not kubeconfig:
        pytest.skip(
            "PRIMER_TEST_K8S_KUBECONFIG is not set: this test contacts a real cluster and reads its kubeconfig path "
            "only from that variable, with no fallback to KUBECONFIG or ~/.kube/config"
        )

    wp = f"wpkg-{unique_suffix}"
    tpl = f"tplkg-{unique_suffix}"
    wid: str | None = None
    obj_name: str | None = None

    rp = await authed_client.post(
        "/v1/workspace_providers",
        json={
            "id": wp,
            "provider": "kubernetes",
            "config": {
                "kind": "kubernetes",
                "connection": {"kind": "kubeconfig", "path": kubeconfig},
                "namespace": namespace,
                "reachability": {
                    "kind": "gateway_httproute",
                    "scheme": "ws",
                    "external_port": gateway_port,
                    "gateway": {"name": "primer-gw", "namespace": "primer-gateway"},
                    "routing": {
                        "kind": "hostname",
                        "hostname_template": "{workspace_id}." + ws_domain,
                    },
                },
            },
        },
    )
    assert rp.status_code in (200, 201), rp.text

    rt = await authed_client.post(
        "/v1/workspace_templates",
        json={
            "id": tpl,
            "description": "smk k8s gateway backend",
            "provider_id": wp,
            "backend": {
                "kind": "kubernetes",
                "image": runtime_image,
                "entrypoint": ["python", "-m", "primer_runtime.server"],
                "pvc_size": "1Gi",
            },
        },
    )
    assert rt.status_code in (200, 201), rt.text

    try:
        rw = await authed_client.post("/v1/workspaces", json={"template_id": tpl})
        assert rw.status_code in (200, 201), rw.text
        body = rw.json()
        wid = body["id"]
        assert wid and wid.startswith("ws-"), wid
        obj_name = body["runtime_meta"]["k8s_object_name"]
        assert obj_name == f"primer-ws-{wid}", body

        # The per-workspace HTTPRoute must exist once the workspace is created.
        assert _kubectl_names("httproute", obj_name, namespace) == [obj_name]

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

        marker = f"K8S-GW-MARKER-{unique_suffix}"
        w = await authed_client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "marker.txt"},
            json={"content": marker, "encoding": "text"},
        )
        assert w.status_code == 204, w.text
        rd = await authed_client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": "marker.txt", "encoding": "text"},
        )
        assert rd.status_code == 200, rd.text
        assert rd.json()["content"] == marker

        await _exec_inside_the_workspace(authed_client, wid)
    finally:
        if wid is not None:
            d = await authed_client.delete(f"/v1/workspaces/{wid}")
            assert d.status_code in (204, 404), d.text
            gone = await authed_client.get(f"/v1/workspaces/{wid}")
            assert gone.status_code == 404, gone.text
            if obj_name is not None:
                leaks: list[str] = []
                for _ in range(30):
                    leaks = (
                        _kubectl_names("statefulset", obj_name, namespace)
                        + _kubectl_names("service", obj_name, namespace)
                        + _kubectl_names("secret", obj_name, namespace)
                        + _kubectl_names("httproute", obj_name, namespace)
                        + _kubectl_names("pvc", f"ws-{obj_name}-0", namespace)
                    )
                    if not leaks:
                        break
                    await asyncio.sleep(1.0)
                assert leaks == [], f"leaked K8s objects: {leaks}"
        await authed_client.delete(f"/v1/workspace_templates/{tpl}")
        await authed_client.delete(f"/v1/workspace_providers/{wp}")
