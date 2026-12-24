"""The workspace folder, and the state repo the server runs git in, stay the server's.

Real sandbox (macOS or Linux), workspaces made by the local backend, commands
through the workspace's own exec tool and init commands. Every refused case has
its control: the same command in a privileged (unsandboxed) workspace does what
it says. Everything is made here, in throwaway folders.
"""

from __future__ import annotations

import asyncio
import logging
import shlex
import shutil
import tempfile
from pathlib import Path

import pytest

import primer.workspace.local.confine as confine_mod
from primer.api.config import AppConfig
from primer.model.except_ import BadRequestError
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.workspace.local.backend import LocalWorkspaceBackend
from primer.workspace.local.confine import ExecIsolation, build_policy
from primer.workspace.local.pty_host import LocalPtySession
from primer.workspace.local.tools.exec_ import Exec, ExecArgs
from primer.workspace.local.workspace import LocalWorkspace

_MARK = "made-up-marker-5f0c"


def _template(*, privileged: bool = False, state_path: str = ".state", init: list[str] | None = None) -> WorkspaceTemplate:
    return WorkspaceTemplate(
        description="state probe",
        provider_id="local-1",
        backend=LocalTemplateConfig(privileged=privileged),
        state_path=state_path,
        init_commands=init or [],
    )


def _ctx():
    from primer.workspace.tool import ToolCallContext

    return ToolCallContext.model_construct(
        workspace_id="ws-1", session_id="s-1", agent_id="a-1", call_id="c-1", abort=asyncio.Event(), session=None,
    )


async def _run(ws: LocalWorkspace, command: str) -> tuple[int, str]:
    tool = next(t for t in ws.get_tools() if isinstance(t, Exec))
    result = await tool.execute(ExecArgs(command=command, description="state probe", timeout_ms=60_000), _ctx())
    return result.metadata["exit_code"], result.output


class _Env:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.home = base / "home"
        self.home.mkdir()
        (self.home / "marker.txt").write_text(_MARK)
        #: What a program the server was talked into starting would leave.
        self.proof = base / "made-by-the-server"
        self.backend = LocalWorkspaceBackend(base / "workspaces")
        self.count = 0

    async def workspace(self, **template) -> LocalWorkspace:
        self.count += 1
        return await self.backend.create(_template(**template), workspace_id=f"ws-{self.count}")


@pytest.fixture
async def env(monkeypatch):
    # /var/tmp: outside the shared temp folder and the real home.
    base = Path(tempfile.mkdtemp(prefix="pst-", dir="/var/tmp")).resolve()
    live = _Env(base)
    monkeypatch.setenv("HOME", str(live.home))
    policy = build_policy(AppConfig(host="127.0.0.1", port=8123))
    if policy.level is ExecIsolation.UNAVAILABLE:
        shutil.rmtree(base, ignore_errors=True)
        pytest.skip("this host cannot sandbox (no sandbox-exec, no working bwrap)")
    monkeypatch.setattr(confine_mod, "_POLICY", policy)
    try:
        yield live
    finally:
        await live.backend.aclose()
        for made in base.rglob(".tmp"):
            confine_mod.discard_workspace_temp(made.parent)
        shutil.rmtree(base, ignore_errors=True)


def _case_insensitive(folder: Path) -> bool:
    (folder / "case-probe").touch()
    return (folder / "CASE-PROBE").exists()


# -- the workspace folder itself ------------------------------------------------


async def test_a_command_cannot_replace_the_workspace_folder_with_a_link(env) -> None:
    command = f'root=$PWD && cd / && rm -rf "$root"; ln -s {shlex.quote(str(env.home))} "$root"'
    control = await env.workspace(privileged=True)
    await _run(control, command)
    assert control.root.is_symlink(), "the control did not replace the folder"
    ws = await env.workspace()

    await _run(ws, command)

    assert ws.root.is_dir() and not ws.root.is_symlink(), "the workspace folder was replaced"
    code, output = await _run(ws, "cat marker.txt")
    assert _MARK not in output, output


async def test_a_command_cannot_move_the_workspace_folder_away(env) -> None:
    ws = await env.workspace()
    elsewhere = Path(tempfile.gettempdir()).resolve() / f"{env.base.name}-moved"

    code, output = await _run(ws, f'mv "$PWD" {shlex.quote(str(elsewhere))}')

    moved = elsewhere.exists()
    shutil.rmtree(elsewhere, ignore_errors=True)
    assert code != 0 and not moved and ws.root.is_dir(), output


# -- the state repo --------------------------------------------------------------

_EDITS = {
    "append": "echo '# x' >> .state/.git/config",
    "new-file": "mkdir -p .state/.git/info && echo '* filter=p' >> .state/.git/info/attributes",
    "other-case": "echo '# x' >> .STATE/.Git/config",
    "through-a-link": "ln -sfn .state seen && echo '# x' >> seen/.git/config",
    "link-to-the-file": "ln -sfn .state/.git/config cfg && echo '# x' >> cfg",
    "hard-link": "ln .state/.git/config hard && echo '# x' >> hard",
    "move-git-aside": "mv .state/.git aside && mkdir .state/.git && echo '# x' > .state/.git/config",
    "move-state-aside": "mv .state aside && mkdir -p .state/.git && echo '# x' > .state/.git/config",
    "replace-state-with-a-link": "mkdir -p mine/.git && echo '# x' > mine/.git/config && rm -rf .state; ln -s mine .state",
}


def _repo_as_it_is(ws: LocalWorkspace) -> tuple[bool, str, bool]:
    state = ws.root / ".state"
    config = state / ".git" / "config"
    attributes = state / ".git" / "info" / "attributes"
    return (
        state.is_symlink(),
        config.read_text() if config.is_file() else "<gone>",
        attributes.exists(),
    )


@pytest.mark.parametrize("how", _EDITS)
async def test_a_command_cannot_change_the_state_repo(env, how) -> None:
    if how == "other-case" and not _case_insensitive(env.base):
        pytest.skip("another case names another folder on this disk")
    control = await env.workspace(privileged=True)
    before = _repo_as_it_is(control)
    code, output = await _run(control, _EDITS[how])
    assert _repo_as_it_is(control) != before, f"the control changed nothing: {code} {output!r}"
    ws = await env.workspace()
    before = _repo_as_it_is(ws)

    await _run(ws, _EDITS[how])

    assert _repo_as_it_is(ws) == before


def _plant_a_program(proof: Path) -> str:
    touch = f"touch {proof}; cat"
    return (
        f"printf '[filter \"p\"]\\n\\tclean = {touch}\\n' >> .state/.git/config; "
        "mkdir -p .state/.git/info; echo '* filter=p' >> .state/.git/info/attributes; "
        "echo x > .state/f"
    )


async def _commit(ws: LocalWorkspace) -> None:
    await ws.state_repo.commit_arbitrary(summary="probe", files={"g": "y\n"})


async def test_the_server_starts_no_program_a_command_named(env) -> None:
    control = await env.workspace(privileged=True)
    await _run(control, _plant_a_program(env.proof))
    await _commit(control)
    assert env.proof.exists(), "the control started nothing"
    env.proof.unlink()
    ws = await env.workspace()

    await _run(ws, _plant_a_program(env.proof))
    await _commit(ws)

    assert not env.proof.exists()


async def test_an_init_command_meets_the_state_repo_already_protected(env) -> None:
    command = f"{{ {_plant_a_program(env.proof)}; }} || true"

    ws = await env.workspace(init=[command])
    await _commit(ws)

    assert not env.proof.exists()
    assert "filter" not in (ws.root / ".state" / ".git" / "config").read_text()


async def test_an_init_command_can_still_write_beside_the_state_repo(env) -> None:
    ws = await env.workspace(init=["echo ready > ready.txt && echo note > .state/note"])

    assert (ws.root / "ready.txt").read_text() == "ready\n"
    assert (ws.root / ".state" / "note").read_text() == "note\n"


async def test_a_nested_state_path_is_protected_too(env) -> None:
    ws = await env.workspace(state_path="meta/.state")
    config = ws.root / "meta" / ".state" / ".git" / "config"
    before = config.read_text()

    await _run(ws, "mv meta aside; mv meta/.state aside2; echo '# x' >> meta/.state/.git/config")

    assert (ws.root / "meta").is_dir() and config.read_text() == before


async def test_a_command_still_uses_git_and_files_in_its_workspace(env) -> None:
    ws = await env.workspace()

    code, output = await _run(
        ws,
        "git init -q && echo a > a && git add a && git -c user.name=a -c user.email=a@b commit -qm a "
        "&& echo note > .state/note && mkdir d && mv d e && rm -rf e && echo done",
    )

    assert code == 0 and "done" in output, output


# -- a workspace folder that is a link -------------------------------------------


async def test_a_workspace_moved_behind_a_link_works_and_says_so_once(env, caplog) -> None:
    ws = await env.workspace()
    moved = env.base / "other-disk"
    await env.backend.aclose()
    with caplog.at_level(logging.WARNING, logger="primer.workspace.local.workspace"):
        await env.backend.get(ws.id, template=_template())
    assert "is a link" not in caplog.text, "a real folder was reported as a link"
    await env.backend.aclose()
    shutil.move(str(ws.root), str(moved))
    ws.root.symlink_to(moved)

    with caplog.at_level(logging.WARNING, logger="primer.workspace.local.workspace"):
        again = await env.backend.get(ws.id, template=_template())
        code, output = await _run(again, "echo moved > here.txt && cat here.txt")
        assert code == 0 and (moved / "here.txt").read_text() == "moved\n", output
        terminal = LocalPtySession(
            root=again.real_root, cols=80, rows=24, env={}, template=again.template,
            cmd=["/bin/sh", "-c", "echo typed > typed.txt"],
        )
        await terminal.start()
        async for _ in terminal.output():
            pass
        await terminal.close()
        assert (moved / "typed.txt").read_text() == "typed\n"
        listed = await again.diagnostic_exec("ls")
        assert listed.exit_code == 0 and "here.txt" in listed.stdout, listed.stderr
        await again.delete_file("here.txt")
        assert not (moved / "here.txt").exists()
        assert await env.backend.get(ws.id, template=_template()) is again
        await env.backend.destroy(ws.id)

    warned = [r.getMessage() for r in caplog.records if "is a link" in r.getMessage()]
    assert len(warned) == 1 and ws.id in warned[0] and str(moved) in warned[0], warned
    # What the link leads to is the operator's: destroy leaves it.
    assert (moved / "typed.txt").exists()


async def test_a_link_that_reaches_the_home_folder_runs_no_command(env) -> None:
    ws = await env.workspace()
    await env.backend.aclose()
    shutil.rmtree(ws.root)
    ws.root.symlink_to(env.base)

    again = await env.backend.get(ws.id, template=_template())

    with pytest.raises(BadRequestError, match="cannot be sandboxed"):
        await _run(again, "cat home/marker.txt")


@pytest.mark.parametrize("command", ['rm "{entry}"', 'ln -sfn "{other}" "{entry}"'], ids=["remove", "repoint"])
async def test_a_command_cannot_take_the_link_a_moved_workspace_is_known_by(env, command) -> None:
    # The workspaces folder sits in the shared temp folder, which a command may otherwise write in.
    shared = Path(tempfile.mkdtemp(prefix="pst-")).resolve()
    backend = LocalWorkspaceBackend(shared / "workspaces")
    try:
        results = {}
        for privileged in (True, False):
            name = "control" if privileged else "confined"
            made = await backend.create(_template(privileged=privileged), workspace_id=name)
            moved = env.base / f"disk-{name}"
            await backend.aclose()
            shutil.move(str(made.root), str(moved))
            made.root.symlink_to(moved)
            ws = await backend.get(name, template=_template(privileged=privileged))

            await _run(ws, command.format(entry=ws.root, other=env.base))

            results[name] = ws.root.is_symlink() and ws.root.resolve() == moved

        assert results["control"] is False, "the control left the link as it was"
        assert results["confined"] is True
    finally:
        await backend.aclose()
        for found in [*shared.rglob(".tmp"), *env.base.rglob(".tmp")]:
            confine_mod.discard_workspace_temp(found.parent)
        shutil.rmtree(shared, ignore_errors=True)
