"""The variables and files that tie a browser to a session."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

import primer.workspace  # noqa: F401  (ToolCallContext model_rebuild)
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.workspace import browser
from primer.workspace.browser import EMPTY_STATE, clear_sign_ins, command_env, port_of, sign_in_file
from primer.workspace.local.tools import Exec, ExecArgs
from primer.workspace.local.workspace import LocalWorkspace
from primer.workspace.tool import ToolCallContext

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and os.getuid")

FOLDER = f"primer-browser-{os.getuid() if hasattr(os, 'getuid') else 0}"


def _template(*, privileged: bool = True) -> WorkspaceTemplate:
    return WorkspaceTemplate(
        description="t", provider_id="local-1", backend=LocalTemplateConfig(privileged=privileged),
    )


@pytest.fixture(autouse=True)
def sockets(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "sockets"
    root.mkdir()
    monkeypatch.setattr(browser, "SOCKET_ROOT", root)
    return root


@pytest.fixture
def root(tmp_path) -> Path:
    path = tmp_path / "ws"
    path.mkdir()
    return path


def test_a_privileged_workspace_names_its_browser_and_makes_private_files(root, sockets) -> None:
    env = command_env(_template(), None, root, "s-1")

    state = sign_in_file(root, _template())
    assert env == {
        "AGENT_BROWSER_SESSION": "s-1",
        "AGENT_BROWSER_STATE": str(state),
        "AGENT_BROWSER_SOCKET_DIR": str(sockets / FOLDER),
    }
    assert (state.read_text(), state.stat().st_mode & 0o777) == (EMPTY_STATE, 0o600)
    assert (state.parent / ".gitignore").read_text() == "*\n"
    assert (sockets / FOLDER).stat().st_mode & 0o777 == 0o700


def test_a_socket_folder_the_template_names_is_used_as_it_is(root, sockets) -> None:
    env = command_env(_template(), {"AGENT_BROWSER_SOCKET_DIR": "/somewhere"}, root, "s-1")
    assert env["AGENT_BROWSER_SOCKET_DIR"] == "/somewhere"
    assert list(sockets.iterdir()) == []


def test_a_sandboxed_workspace_gets_nothing(root) -> None:
    assert command_env(_template(privileged=False), None, root, "s-1") == {}
    assert list(root.iterdir()) == []


def test_saved_sign_ins_are_kept_until_they_are_cleared(root) -> None:
    command_env(_template(), None, root, "s-1")
    state = sign_in_file(root, _template())
    state.write_text("kept")

    command_env(_template(), None, root, "s-2")
    assert state.read_text() == "kept"

    clear_sign_ins(root, _template())
    assert (state.read_text(), state.stat().st_mode & 0o777) == (EMPTY_STATE, 0o600)


def test_a_link_in_place_of_the_socket_folder_is_refused(root, sockets, tmp_path) -> None:
    (sockets / FOLDER).symlink_to(tmp_path)
    assert command_env(_template(), None, root, "s-1") == {}


def test_files_that_cannot_be_made_do_not_fail_the_command(root) -> None:
    (root / ".tmp").write_text("a file where the folder belongs")
    assert command_env(_template(), None, root, "s-1") == {}


# "mine" stands for this process: a number in a parameter would give each test worker its own test names.
@pytest.mark.parametrize(("text", "pid", "port"), [
    (None, "mine", None), ("", "mine", None), ("abc", "mine", None), ("0", "mine", None), ("70000", "mine", None),
    ("41234", "mine", 41234), ("41234\n", "mine\n", 41234),
    # The tool that wrote the port is gone: no file for its process, or a number that names none.
    ("41234", None, None), ("41234", "999999999", None), ("41234", "0", None), ("41234", "-1", None),
    ("41234", "9" * 30, None),
])
@pytest.mark.parametrize("own_folder", [False, True])
def test_port_of(tmp_path, sockets, own_folder, text, pid, port) -> None:
    folder = tmp_path / "own" if own_folder else sockets / FOLDER
    folder.mkdir()
    if text is not None:
        (folder / "s-1.stream").write_text(text)
    if pid is not None:
        (folder / "s-1.pid").write_text(pid.replace("mine", str(os.getpid())))
    workspace = LocalWorkspace.__new__(LocalWorkspace)
    workspace._template = _template()
    workspace._env = {"AGENT_BROWSER_SOCKET_DIR": str(folder)} if own_folder else {}

    assert port_of(workspace, "s-1") == port


@pytest.mark.asyncio
async def test_a_command_runs_with_its_sessions_browser_whatever_the_template_says(root) -> None:
    tool = Exec(root, template=_template(), env={"AGENT_BROWSER_SESSION": "mine"})
    ctx = ToolCallContext.model_construct(
        workspace_id="ws-1", session_id="s-9", agent_id="a-1", call_id="c-1", abort=asyncio.Event(), session=None,
    )
    result = await tool.execute(ExecArgs(command='echo "$AGENT_BROWSER_SESSION"', description="d"), ctx)
    assert "s-9" in result.output.split()
