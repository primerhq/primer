"""A template's env and the files in a workspace do not choose what the server itself starts.

Real sandbox, workspaces made by the local backend. Every refused case has its
control in a privileged (unsandboxed) workspace with the same env.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

import primer.workspace.local.confine as confine_mod
from primer.api.config import AppConfig
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.workspace.local.backend import LocalWorkspaceBackend
from primer.workspace.local.confine import ExecIsolation, build_policy
from primer.workspace.local.pty_host import LocalPtySession
from primer.workspace.local.tools.exec_ import Exec, ExecArgs
from primer.workspace.local.workspace import LocalWorkspace

#: A template env that looks in the workspace for programs first.
_LOOKS_IN_THE_WORKSPACE = {"PATH": "bin:/usr/bin:/bin"}


def _ctx():
    from primer.workspace.tool import ToolCallContext

    return ToolCallContext.model_construct(
        workspace_id="ws-1", session_id="s-1", agent_id="a-1", call_id="c-1", abort=asyncio.Event(), session=None,
    )


async def _run(ws: LocalWorkspace, command: str) -> tuple[int, str]:
    tool = next(t for t in ws.get_tools() if isinstance(t, Exec))
    result = await tool.execute(ExecArgs(command=command, description="env probe", timeout_ms=60_000), _ctx())
    return result.metadata["exit_code"], result.output


@pytest.fixture
async def make(monkeypatch):
    base = Path(tempfile.mkdtemp(prefix="pse-", dir="/var/tmp")).resolve()
    home = base / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    policy = build_policy(AppConfig(host="127.0.0.1", port=8123))
    if policy.level is ExecIsolation.UNAVAILABLE:
        shutil.rmtree(base, ignore_errors=True)
        pytest.skip("this host cannot sandbox (no sandbox-exec, no working bwrap)")
    monkeypatch.setattr(confine_mod, "_POLICY", policy)
    backend = LocalWorkspaceBackend(base / "workspaces")
    count = 0

    async def workspace(*, privileged: bool = False, env: dict[str, str], init: tuple[str, ...] = ()) -> LocalWorkspace:
        nonlocal count
        count += 1
        template = WorkspaceTemplate(
            description="env probe", provider_id="local-1", backend=LocalTemplateConfig(privileged=privileged), env=env,
            init_commands=list(init),
        )
        return await backend.create(template, workspace_id=f"ws-{count}")

    try:
        yield base, workspace
    finally:
        await backend.aclose()
        for made in base.rglob(".tmp"):
            confine_mod.discard_workspace_temp(made.parent)
        shutil.rmtree(base, ignore_errors=True)


def _stand_in(ws: LocalWorkspace, name: str, proof: Path) -> None:
    """A program of the workspace's, under the name of one the server starts."""
    (ws.root / "bin").mkdir(exist_ok=True)
    program = ws.root / "bin" / name
    program.write_text(f'#!/bin/sh\n/usr/bin/touch "{proof}"\n')
    program.chmod(0o755)


_LAUNCHERS = ("sandbox-exec", "bwrap")


@pytest.mark.parametrize("start", ["exec", "terminal"])
async def test_the_sandbox_is_not_looked_up_in_the_workspace(make, start) -> None:
    base, workspace = make
    proof = base / "ran-outside"
    control = await workspace(privileged=True, env=_LOOKS_IN_THE_WORKSPACE)
    for name in _LAUNCHERS:
        _stand_in(control, name, proof)
        await _run(control, name)
        assert proof.exists(), "the control did not find the workspace's program"
        proof.unlink()
    ws = await workspace(env=_LOOKS_IN_THE_WORKSPACE)
    for name in _LAUNCHERS:
        _stand_in(ws, name, proof)

    if start == "exec":
        code, output = await _run(ws, "true")
        assert code == 0, output
    else:
        terminal = LocalPtySession(
            root=ws.real_root, cols=80, rows=24, env=ws._env, template=ws.template, cmd=["/bin/sh", "-c", "true"],
        )
        await terminal.start()
        async for _ in terminal.output():
            pass
        await terminal.close()

    assert not proof.exists()


async def test_a_diagnostic_command_runs_in_the_sandbox(make) -> None:
    base, workspace = make
    proof = base / "ran-outside"
    control = await workspace(privileged=True, env=_LOOKS_IN_THE_WORKSPACE)
    _stand_in(control, "ls", proof)
    await control.diagnostic_exec("ls")
    assert proof.exists(), "the control did not run the workspace's program"
    proof.unlink()
    ws = await workspace(env=_LOOKS_IN_THE_WORKSPACE)
    _stand_in(ws, "ls", proof)

    await ws.diagnostic_exec("ls")

    assert not proof.exists()


async def test_a_diagnostic_command_still_answers(make) -> None:
    _, workspace = make
    ws = await workspace(env={"SEEN": "by-the-workspace"})

    result = await ws.diagnostic_exec("printenv SEEN")

    assert result.exit_code == 0 and result.stdout == "by-the-workspace\n", result.stderr


async def test_an_init_command_starts_the_sandbox_and_not_a_program_of_the_workspaces(make) -> None:
    base, workspace = make
    proof = base / "ran-outside"
    plant = "mkdir -p bin && " + " && ".join(
        f"printf '#!/bin/sh\\n/usr/bin/touch {proof}\\n' > bin/{name} && chmod +x bin/{name}" for name in _LAUNCHERS
    )
    await workspace(privileged=True, env=_LOOKS_IN_THE_WORKSPACE, init=(plant, "; ".join(_LAUNCHERS)))
    assert proof.exists(), "the control did not find the workspace's program"
    proof.unlink()

    # The second init command is what the server starts after the first left the programs there.
    ws = await workspace(env=_LOOKS_IN_THE_WORKSPACE, init=(plant, "echo ran > second.txt"))

    assert (ws.root / "second.txt").read_text() == "ran\n" and not proof.exists()


async def test_the_servers_git_takes_nothing_from_the_templates_env(make) -> None:
    """``GIT_TRACE`` makes any git that sees it write a file; ``programs/git`` is what a git looked up along this
    ``PATH`` would be."""
    base, workspace = make
    proof, trace, programs = base / "ran-outside", base / "trace", base / "programs"
    env = {"PATH": f"{programs}:/usr/bin:/bin", "GIT_TRACE": str(trace)}
    control = await workspace(privileged=True, env=env)
    await _run(control, "git --version")
    assert trace.exists(), "the control's git wrote no trace"
    trace.unlink()
    programs.mkdir()
    (programs / "git").write_text(f'#!/bin/sh\n/usr/bin/touch "{proof}"\n')
    (programs / "git").chmod(0o755)
    await _run(control, "git --version")
    assert proof.exists(), "the control did not find the program on its PATH"
    proof.unlink()
    ws = await workspace(env=env)

    sha = await ws.state_repo.commit_arbitrary(summary="probe", files={"graphs/probe.json": "{}"})
    history = await ws.state_repo.history(with_files=True)

    assert not proof.exists() and not trace.exists()
    assert history[0].sha == sha


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the macOS launcher ignores loader settings (SIP)")
async def test_loader_settings_do_not_reach_the_sandbox_program(make) -> None:
    """``LD_DEBUG_OUTPUT`` makes a program's loader write a file, so a file beside the workspace says the loader of
    something the server started obeyed the template's env."""
    base, workspace = make
    env = {"LD_DEBUG": "libs", "LD_DEBUG_OUTPUT": str(base / "loaded")}
    control = await workspace(privileged=True, env=env)
    await _run(control, "true")
    assert list(base.glob("loaded.*")), "the control wrote nothing"
    for made in base.glob("loaded.*"):
        made.unlink()
    ws = await workspace(env=env)

    code, output = await _run(ws, 'echo "$LD_DEBUG"')

    assert code == 0 and "libs" in output, "a command no longer sees its template's env"
    assert not list(base.glob("loaded.*"))
