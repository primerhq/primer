"""The profile, the bwrap line and the temp folder behind the socket rules.

The behaviour itself is pinned by ``test_confine_sockets_live.py``; these run
on every platform and also cover Linux from a macOS host.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import replace
from pathlib import Path

import pytest

import primer.workspace.local.confine as confine
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.workspace.local.confine import (
    ConfinePolicy,
    ExecIsolation,
    ExecUnavailable,
    confined_env,
    prepare_workspace,
)
from primer.workspace.local.tools.exec_ import Exec, ExecArgs
from primer.workspace.tool import ToolCallContext


def _policy(home: Path, level: ExecIsolation = ExecIsolation.SANDBOX_EXEC) -> ConfinePolicy:
    return ConfinePolicy(
        user_home=home, primer_home=home / ".primer", config_path=None, db_file=None,
        loopback_ports=(), toolchain_dirs=(), toolchain_roots=(), level=level,
    )


def _argv(root: Path, home: Path, level: ExecIsolation) -> list[str]:
    home.mkdir(exist_ok=True)  # a command needs a home that is there
    return confine.confine("true", workspace_root=root, policy=_policy(home, level), shell=True)


def test_the_profile_refuses_other_sockets_after_it_allows_the_network(tmp_path) -> None:
    root = (tmp_path / "ws").resolve()
    profile = _argv(root, tmp_path / "home", ExecIsolation.SANDBOX_EXEC)[2]

    order = [
        profile.index(rule)
        for rule in (
            "(allow network-outbound)",
            "(deny network-outbound (remote unix-socket))",
            f'(allow network-outbound (remote unix-socket (subpath "{root}")))',
            '(allow network-outbound (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))',
        )
    ]

    assert order == sorted(order), profile
    assert f'(allow network-bind (local unix-socket (subpath "{root}")))' in profile
    assert profile.count("(allow network-bind") == 1


def test_the_places_a_command_may_write_are_these_and_no_more(tmp_path, monkeypatch) -> None:
    """A command can move a socket only out of a place it may write, so a new writable place needs its own answer:
    what keeps another program's sockets from being moved out of it."""
    monkeypatch.setattr(confine.tempfile, "tempdir", str(tmp_path / "shared"))
    (tmp_path / "shared").mkdir()
    root, tool = tmp_path / "ws", tmp_path / "tool"
    (tmp_path / "home").mkdir()  # a command needs a home that is there
    policy = replace(
        _policy(tmp_path / "home"), config_path=tmp_path / "config.yaml", db_file=tmp_path / "data.db",
        toolchain_dirs=(tool,), toolchain_roots=(tool,),
    )
    profile = confine.confine("true", workspace_root=root, policy=policy, shell=True)[2]

    allowed = re.findall(r'\(allow file-write\S* \((subpath|literal) "([^"]*)"\)\)', profile)
    assert len(allowed) == profile.count("(allow file-write"), "a writable place this test cannot read"
    assert set(allowed) == {
        ("literal", "/dev/null"),  # a device, not a folder: nothing to move out of it
        ("subpath", str(root.resolve())),  # the workspace's own, its HOME and temp folder included
        ("subpath", str(root.resolve() / ".tmp" / "home")),
        ("subpath", str((tmp_path / "shared").resolve())),  # the shared temp folder: the move rules hold it
    }

    argv = _argv(root, tmp_path / "home", ExecIsolation.BWRAP)
    writable = [argv[i + 2] for i, word in enumerate(argv) if word == "--bind"]
    assert writable == ["/tmp", str(root.resolve())]  # the workspace's own temp folder and root


@pytest.mark.parametrize("name", ['a"b', "a\\b"], ids=["quote", "backslash"])
def test_a_path_that_would_end_the_profile_string_is_refused(tmp_path, name) -> None:
    with pytest.raises(ExecUnavailable, match="quote or a backslash"):
        _argv(tmp_path / name, tmp_path / "home", ExecIsolation.SANDBOX_EXEC)


def test_bwrap_hides_run_and_mounts_the_workspaces_temp_folder_before_its_binds(tmp_path) -> None:
    root = (tmp_path / "ws").resolve()
    argv = _argv(root, tmp_path / "home", ExecIsolation.BWRAP)

    run_at = argv.index("/run")
    temp_at = argv.index("/tmp")
    home_at = argv.index(str(tmp_path / "home"))
    root_at = argv.index(str(root))

    assert argv[run_at - 1] == "--tmpfs"
    assert argv[temp_at - 2] == "--bind"
    assert not Path(argv[temp_at - 1]).is_relative_to(root), "a command must not be able to replace it"
    assert argv[home_at - 1] == "--tmpfs"
    assert run_at < temp_at < home_at < root_at


@pytest.mark.parametrize("in_run", [True, False], ids=["under-run", "elsewhere"])
def test_bwrap_keeps_the_resolvers_file_when_it_lies_under_run(tmp_path, monkeypatch, in_run) -> None:
    run = (tmp_path / "run").resolve()
    target = (run if in_run else tmp_path.resolve()) / "stub-resolv.conf"
    target.parent.mkdir(exist_ok=True)
    target.write_text("nameserver 127.0.0.53\n")
    link = tmp_path / "resolv.conf"
    link.symlink_to(target)
    monkeypatch.setattr(confine, "_RUN_DIR", str(run))
    monkeypatch.setattr(confine, "_RESOLV_CONF", str(link))

    argv = _argv(tmp_path / "ws", tmp_path / "home", ExecIsolation.BWRAP)

    bound = str(target) in argv
    assert bound is in_run, argv
    if bound:
        at = argv.index(str(target))
        assert argv[at - 1] == "--ro-bind" and at > argv.index(str(run)), argv


def test_tmpdir_is_tmp_on_linux_and_follows_into_tmp_and_temp(tmp_path) -> None:
    out = confined_env(
        {"TMP": "/shared", "PATH": "/bin"}, workspace_root=tmp_path, policy=_policy(tmp_path, ExecIsolation.BWRAP),
    )

    assert (out["TMPDIR"], out["TMP"]) == ("/tmp", "/tmp")
    assert "TEMP" not in out


@pytest.fixture
def link_base(monkeypatch):
    """A short folder of its own standing in for ``/private/tmp``."""
    import shutil
    import tempfile

    base = Path(tempfile.mkdtemp(prefix="psl-", dir="/var/tmp")).resolve()
    monkeypatch.setattr(confine, "_MACOS_LINK_BASE", base)
    monkeypatch.setattr(confine.sys, "platform", "darwin")
    yield base
    shutil.rmtree(base, ignore_errors=True)


def test_a_short_root_uses_its_own_folder_and_makes_no_link(link_base) -> None:
    root = link_base / "ws"
    root.mkdir()
    policy = _policy(link_base)

    prepare_workspace(root, policy)

    assert confined_env({}, workspace_root=root, policy=policy)["TMPDIR"] == str(root / ".tmp" / "tmp")
    assert (root / ".tmp" / "tmp").is_dir()
    assert not any(os.path.lexists(p) for p in confine.workspace_temp_paths(root))


@pytest.fixture
def deep_root(link_base):
    root = link_base / ("deep-workspace-" * 4) / "ws"
    root.mkdir(parents=True)
    return root


def test_a_deep_root_gets_a_short_link_and_a_wrong_link_is_replaced_not_followed(link_base, deep_root) -> None:
    policy = _policy(link_base)
    [link] = confine.workspace_temp_paths(deep_root)
    elsewhere = link_base / "elsewhere"
    elsewhere.mkdir()
    link.parent.mkdir(mode=0o700)
    link.symlink_to(elsewhere)

    prepare_workspace(deep_root, policy)
    prepare_workspace(deep_root, policy)

    tmpdir = confined_env({}, workspace_root=deep_root, policy=policy)["TMPDIR"]
    assert tmpdir == str(link)
    assert len(tmpdir) + len("/pymp-12345678/listener-12345678") <= 103
    assert os.readlink(link) == str(deep_root / ".tmp" / "tmp")
    assert list(elsewhere.iterdir()) == []
    assert sorted(p.name for p in link.parent.iterdir()) == [link.name]


@pytest.mark.parametrize("found", ["open-to-others", "a-link"])
def test_a_link_folder_that_is_not_private_is_refused(link_base, deep_root, found) -> None:
    folder = confine.workspace_temp_paths(deep_root)[0].parent
    if found == "a-link":
        (link_base / "other").mkdir(mode=0o700)
        folder.symlink_to(link_base / "other")
    else:
        folder.mkdir()
        folder.chmod(0o777)

    with pytest.raises(ExecUnavailable, match="not a private folder"):
        prepare_workspace(deep_root, _policy(link_base))


def test_discarding_removes_the_link_and_not_what_it_points_to(link_base, deep_root) -> None:
    prepare_workspace(deep_root, _policy(link_base))
    kept = deep_root / ".tmp" / "tmp" / "kept"
    kept.write_text("x")

    confine.discard_workspace_temp(deep_root)

    assert not any(os.path.lexists(p) for p in confine.workspace_temp_paths(deep_root))
    assert kept.read_text() == "x"


def test_on_linux_the_temp_folder_is_made_private_and_discarded(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(confine.sys, "platform", "linux")
    monkeypatch.setattr(confine.tempfile, "gettempdir", lambda: str(tmp_path))
    root = tmp_path / "ws"
    root.mkdir()

    prepare_workspace(root, _policy(tmp_path, ExecIsolation.BWRAP))
    [folder] = confine.workspace_temp_paths(root)

    assert folder.is_dir() and not folder.is_relative_to(root)
    assert folder.stat().st_mode & 0o077 == 0
    (folder / "left").write_text("x")
    confine.discard_workspace_temp(root)
    assert not folder.exists()


async def test_a_privileged_command_keeps_the_servers_temp_folder(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(confine, "_POLICY", _policy(tmp_path / "home"))
    monkeypatch.setenv("TMPDIR", "/the/servers/own")
    template = WorkspaceTemplate(
        description="privileged", provider_id="local-1", backend=LocalTemplateConfig(privileged=True),
    )
    context = ToolCallContext.model_construct(
        workspace_id="ws-1", session_id="s-1", agent_id="a-1", call_id="c-1", abort=asyncio.Event(), session=None,
    )
    result = await Exec(tmp_path, template=template).execute(
        ExecArgs(command='echo "$TMPDIR"', description="temp folder", timeout_ms=30_000), context,
    )
    assert result.metadata["exit_code"] == 0 and "/the/servers/own" in result.output
    assert [made.name for made in (tmp_path / ".tmp").iterdir()] == ["browser"], "no temp folder or home of its own"
