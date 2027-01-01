"""The variables and files that tie a browser to a session."""

from __future__ import annotations

import asyncio
import inspect
import os
import sys
from pathlib import Path

import pytest

import primer.workspace  # noqa: F401  (ToolCallContext model_rebuild)
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.workspace import browser
from primer.workspace.browser import EMPTY_STATE, clear_sign_ins, command_env, may_have_a_browser, port_of, sign_in_file
from primer.workspace.local.tools import Exec, ExecArgs, exec_
from primer.workspace.tool import ToolCallContext
from primer_runtime import browser_files

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and os.getuid")

FOLDER = f"primer-browser-{os.getuid() if hasattr(os, 'getuid') else 0}"


_SHIPPED_ROOT = browser.SOCKET_ROOT      # read before the fixture below points it at a folder of the test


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


def _ctx() -> ToolCallContext:
    return ToolCallContext.model_construct(
        workspace_id="ws-1", session_id="s-9", agent_id="a-1", call_id="c-1", abort=asyncio.Event(), session=None,
    )


def test_a_privileged_workspace_names_its_browser_and_makes_private_files(root, sockets) -> None:
    state = sign_in_file(root, _template())
    env = command_env({}, state, "s-1")

    assert env == {
        "AGENT_BROWSER_SESSION": "s-1",
        "AGENT_BROWSER_STATE": str(state),
        "AGENT_BROWSER_SOCKET_DIR": str(sockets / FOLDER),
    }
    assert (state.read_text(), state.stat().st_mode & 0o777) == (EMPTY_STATE, 0o600)
    assert (state.parent / ".gitignore").read_text() == "*\n"
    assert (sockets / FOLDER).stat().st_mode & 0o777 == 0o700


def test_a_socket_folder_the_template_names_is_used_as_it_is(root, sockets) -> None:
    env = command_env({"AGENT_BROWSER_SOCKET_DIR": "/somewhere"}, sign_in_file(root, _template()), "s-1")
    assert env["AGENT_BROWSER_SOCKET_DIR"] == "/somewhere"
    assert list(sockets.iterdir()) == []


def test_only_a_privileged_local_workspace_may_have_a_browser() -> None:
    assert may_have_a_browser(_template())
    assert not may_have_a_browser(_template(privileged=False))


def test_saved_sign_ins_are_kept_until_they_are_cleared(root) -> None:
    state = sign_in_file(root, _template())
    command_env({}, state, "s-1")
    state.write_text("kept")

    command_env({}, state, "s-2")
    assert state.read_text() == "kept"

    clear_sign_ins(state)
    assert (state.read_text(), state.stat().st_mode & 0o777) == (EMPTY_STATE, 0o600)


def test_a_link_in_place_of_the_socket_folder_is_refused(root, sockets, tmp_path) -> None:
    (sockets / FOLDER).symlink_to(tmp_path)
    assert command_env({}, sign_in_file(root, _template()), "s-1") == {}


def test_files_that_cannot_be_made_do_not_fail_the_command(root) -> None:
    (root / ".tmp").write_text("a file where the folder belongs")
    assert command_env({}, sign_in_file(root, _template()), "s-1") == {}


# "mine" stands for this process: a number in a parameter would give each test worker its own test names.
@pytest.mark.parametrize(("text", "pid", "port"), [
    (None, "mine", None), ("", "mine", None), ("abc", "mine", None), ("0", "mine", None), ("70000", "mine", None),
    ("41234", "mine", 41234), ("41234\n", "mine\n", 41234),
    # The tool that wrote the port is gone: no file for its process, or a number that names none.
    ("41234", None, None), ("41234", "999999999", None), ("41234", "0", None), ("41234", "-1", None),
    ("41234", "9" * 30, None),
])
def test_port_of(tmp_path, text, pid, port) -> None:
    if text is not None:
        (tmp_path / "s-1.stream").write_text(text)
    if pid is not None:
        (tmp_path / "s-1.pid").write_text(pid.replace("mine", str(os.getpid())))

    assert port_of(tmp_path, "s-1") == port


def test_a_session_id_that_is_a_path_names_no_browser(tmp_path) -> None:
    folder = tmp_path / "own"
    folder.mkdir()
    (folder / "s-1.stream").write_text("41234")
    (folder / "s-1.pid").write_text(str(os.getpid()))

    assert (port_of(folder, "s-1"), port_of(tmp_path, "own/s-1")) == (41234, None)


@pytest.mark.parametrize("name", ["socket_folder", "_make_private", "clear_sign_ins", "command_env", "port_of"])
def test_the_runtime_holds_the_same_text(name) -> None:
    assert inspect.getsource(getattr(browser, name)) == inspect.getsource(getattr(browser_files, name))
    assert (browser.EMPTY_STATE, _SHIPPED_ROOT) == (browser_files.EMPTY_STATE, browser_files.SOCKET_ROOT)


@pytest.mark.asyncio
async def test_a_command_runs_with_its_sessions_browser_whatever_the_template_says(root) -> None:
    tool = Exec(root, template=_template(), env={"AGENT_BROWSER_SESSION": "mine"})
    result = await tool.execute(ExecArgs(command='echo "$AGENT_BROWSER_SESSION"', description="d"), _ctx())
    assert "s-9" in result.output.split()


@pytest.mark.asyncio
async def test_a_sandboxed_workspaces_command_gets_no_browser(root, monkeypatch) -> None:
    monkeypatch.setattr(exec_, "confinement_applies", lambda _template: False)   # only the variables are at issue
    tool = Exec(root, template=_template(privileged=False))
    result = await tool.execute(ExecArgs(command='echo "${AGENT_BROWSER_SESSION-none}"', description="d"), _ctx())
    assert "none" in result.output.split()
    assert list(root.iterdir()) == []
