"""Unit tests for the confine() sandbox builder.

These tests pin the argv/profile construction and the env
rewrite only; the live spawn tests live elsewhere
(tests/workspace/test_sandbox_live.py).

The macOS profile order is pinned, not just its rules: seatbelt is
last-match-wins (probed 2026-12-09), so the home deny must precede the
workspace allows, or a workspace root under the denied home is
unreadable. A reorder of the rules fails the order assertions.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

import primer.workspace.local.confine as confine
from primer.api.config import AppConfig
from primer.common import hardening
from primer.model.providers.storage import (
    PostgresConfig,
    SqliteConfig,
    StorageProviderConfig,
    StorageProviderType,
)
from primer.workspace.local.confine import (
    ConfinePolicy,
    ExecIsolation,
    ExecUnavailable,
    confined_env,
    configure_confine_policy,
    current_policy,
)
from tests.runner._primer import certificates


def make_policy(
    home: Path,
    *,
    config_path: Path | None = None,
    db_file: Path | None = None,
    ports: tuple[int, ...] = (),
    toolchains: tuple[Path, ...] = (),
    roots: tuple[Path, ...] = (),
    level: ExecIsolation = ExecIsolation.SANDBOX_EXEC,
) -> ConfinePolicy:
    return ConfinePolicy(
        user_home=home,
        primer_home=home / ".primer",
        config_path=config_path,
        db_file=db_file,
        loopback_ports=ports,
        toolchain_dirs=toolchains,
        toolchain_roots=roots,
        level=level,
    )


@pytest.fixture
def macos_env(tmp_path):
    """A home with a config file and DB, a workspace root and a link to it, two
    toolchain dirs (one under the home, one outside) and two home-installed
    toolchain roots (a uv root and a pipx venv)."""
    home = tmp_path / "home"
    (home / ".primer" / "db").mkdir(parents=True)
    (home / ".primer" / "config.yaml").write_text("k: v")
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    os.symlink(real, link)
    tc_home = home / "toolchain"
    tc_home.mkdir()
    tc_out = tmp_path / "tc-out"
    tc_out.mkdir()
    uv_root = home / ".local" / "share" / "uv"
    uv_root.mkdir(parents=True)
    pipx_venv = home / ".local" / "pipx" / "venvs" / "uv"
    pipx_venv.mkdir(parents=True)
    policy = make_policy(
        home,
        config_path=home / ".primer" / "config.yaml",
        db_file=home / ".primer" / "db" / "data.sqlite",
        ports=(8123, 5544),
        toolchains=(tc_home.resolve(), tc_out.resolve()),
        roots=(uv_root.resolve(), pipx_venv.resolve()),
    )
    return policy, real.resolve(), home, tc_home, tc_out, uv_root, pipx_venv


def test_macos_profile_order_and_rules(macos_env):
    """The home deny precedes every workspace allow (last-match-wins),
    and the toolchain roots ride over the deny read-only."""
    policy, real, home, tc_home, tc_out, uv_root, pipx_venv = macos_env
    argv = confine.confine(
        "echo hi", workspace_root=real, policy=policy, shell=True
    )
    assert argv[0] == "/usr/bin/sandbox-exec"
    assert argv[1] == "-p"
    assert argv[3:] == ["/bin/sh", "-c", "echo hi"]
    profile = argv[2]
    assert profile.startswith("(version 1)(deny default)")

    workspace_home = real / ".tmp" / "home"
    tmpdir = Path(tempfile.gettempdir()).resolve()
    home_deny_read = profile.index(f'(deny file-read* (subpath "{home}"))')
    home_deny_write = profile.index(f'(deny file-write* (subpath "{home}"))')
    workspace_allows = (
        profile.index(f'(allow file-read* (subpath "{real}"))'),
        profile.index(f'(allow file-write* (subpath "{real}"))'),
        profile.index(f'(allow file-read* (subpath "{workspace_home}"))'),
        profile.index(f'(allow file-write* (subpath "{workspace_home}"))'),
        profile.index(f'(allow file-read* (subpath "{tc_home}"))'),
        profile.index(f'(allow file-read* (subpath "{tc_out}"))'),
    )
    # The server's temp folder is opened before the homes are closed: a closed home inside it stays closed.
    assert profile.index(f'(allow file-read* (subpath "{tmpdir}"))') < home_deny_read
    assert profile.index(f'(allow file-write* (subpath "{tmpdir}"))') < home_deny_write
    # The toolchain roots: read and process-exec allowed over the deny
    # (a reorder fails the same way the workspace allows do), and never
    # writable (the writes stay in the workspace and its HOME).
    root_allows = ()
    for root in (uv_root, pipx_venv):
        root_allows += (
            profile.index(f'(allow file-read* (subpath "{root}"))'),
            profile.index(f'(allow process-exec (subpath "{root}"))'),
        )
        assert f'(allow file-write* (subpath "{root}"))' not in profile
    # A reorder fails here: every allow that re-allows home territory
    # sits AFTER the home deny.
    for deny_pos in (home_deny_read, home_deny_write):
        for allow_pos in workspace_allows + root_allows:
            assert deny_pos < allow_pos, (
                "seatbelt is last-match-wins: the home deny must precede "
                "every workspace and toolchain-root allow, or a root under "
                "the home is unreadable"
            )

    assert str(real) in profile

    # Network: the allow precedes each per-port deny, in the localhost
    # host form (seatbelt rejects IP-literal hosts, probed 2026-12-09).
    net_allow = profile.index("(allow network-outbound)")
    for port in (8123, 5544):
        deny_pos = profile.index(
            f'(deny network-outbound (remote tcp "localhost:{port}"))'
        )
        assert net_allow < deny_pos

    # /dev/null is writable (a shell redirect like `cmd > /dev/null`
    # otherwise dies with EPERM, probed 2026-12-09).
    assert '(allow file-write* (literal "/dev/null"))' in profile

    # The config and DB file denies ride LAST: nothing re-allows them,
    # wherever they live.
    for lit in (policy.config_path, policy.db_file):
        for op in ("file-read*", "file-write*"):
            deny_pos = profile.index(f"(deny {op} (literal \"{lit}\"))")
            assert deny_pos > max(workspace_allows + root_allows)


def test_macos_profile_closes_the_process_info_read_right_after_sysctl_read(macos_env):
    """The shared process-info rules ride immediately after the existing
    ``(allow sysctl-read)``, in order (last-match-wins)."""
    policy, real, *_ = macos_env
    argv = confine.confine(
        "echo hi", workspace_root=real, policy=policy, shell=True
    )
    profile = argv[2]
    anchor = "(allow sysctl-read)"
    expected = anchor + "".join(hardening.MACOS_PROCESS_INFO_RULES)
    assert expected in profile
    assert "(allow file-read*)" + hardening.MACOS_OWN_TERMINAL_RULE in profile


def test_bwrap_argv_layers_and_flags(tmp_path):
    """bwrap is allow-by-mount: RO host root, a tmpfs over ``/run`` and the
    home, then the re-binds on top (mounts layer in listed order)."""
    home = tmp_path / "home"
    home.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    tc = home / "tc"
    tc.mkdir()
    uv_root = home / ".local" / "share" / "uv"
    uv_root.mkdir(parents=True)
    policy = make_policy(
        home,
        toolchains=(tc.resolve(),),
        roots=(uv_root.resolve(),),
        level=ExecIsolation.BWRAP,
    )
    argv = confine.confine(
        ["/bin/echo", "hi"], workspace_root=real, policy=policy, shell=False
    )
    assert argv[0] == policy.bwrap and os.path.isabs(argv[0])
    assert "--unshare-user" in argv
    assert "--unshare-pid" in argv
    assert "--die-with-parent" in argv
    # The network stays shared: no net unshare.
    assert "--unshare-net" not in argv
    # A fresh /proc and a minimal /dev ride on top of the RO host root:
    # without them --ro-bind / / carries the host's submounts.
    assert argv[argv.index("--proc") + 1] == "/proc"
    assert argv[argv.index("--dev") + 1] == "/dev"

    base_i = argv.index("--ro-bind")
    assert argv[base_i + 1 : base_i + 3] == ["/", "/"]
    tmpfs_i = argv.index(str(home))
    assert argv[tmpfs_i - 1] == "--tmpfs"
    assert base_i < tmpfs_i

    # A toolchain under the home is re-bound RO on top of the home tmpfs.
    tc_i = argv.index(str(tc))
    assert argv[tc_i - 1] == "--ro-bind"
    # A home-installed toolchain root is too (the runtime-resolved trees
    # sit under the tmpfs-covered home like the toolchains do).
    tr_i = argv.index(str(uv_root))
    assert argv[tr_i - 1] == "--ro-bind"
    # The workspace root (resolved) is re-bound RW on top of the tmpfs.
    root_i = argv.index(str(real))
    assert argv[root_i - 1] == "--bind"
    # The shared temp folder is not bound back: the workspace gets its own. (On Linux that folder is
    # /tmp, which is also where the workspace's own one is mounted, so only the sources are checked.)
    sources = [argv[i + 1] for i, word in enumerate(argv) if word in ("--bind", "--bind-try", "--ro-bind", "--ro-bind-try")]
    assert str(Path(tempfile.gettempdir()).resolve()) not in sources
    for rebind in (tc_i, tr_i, root_i):
        assert tmpfs_i < rebind

    # The command rides at the tail, unwrapped.
    assert argv[-2:] == ["/bin/echo", "hi"]


@pytest.mark.parametrize("level", [ExecIsolation.SANDBOX_EXEC, ExecIsolation.BWRAP])
@pytest.mark.parametrize("root", ["a-link", "below-a-link", "the-home", "above-the-home", "state-is-a-link", "git-is-a-file"])
def test_confine_refuses_a_folder_it_cannot_sandbox_safely(tmp_path, level, root) -> None:
    """The folder handed in is taken as it is, never followed, and one that holds the server user's home is not a workspace."""
    home = tmp_path / "users" / "home"
    home.mkdir(parents=True)
    real = tmp_path / "real"
    (real / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(real)
    state_link = tmp_path / "ws-state-link"
    state_link.mkdir()
    (state_link / ".state").symlink_to(real)
    git_file = tmp_path / "ws-git-file"
    (git_file / ".state").mkdir(parents=True)
    (git_file / ".state" / ".git").write_text("gitdir: elsewhere\n")
    chosen = {
        "a-link": tmp_path / "link",
        "below-a-link": tmp_path / "link" / "sub",
        "the-home": home,
        "above-the-home": home.parent,
        "state-is-a-link": state_link,
        "git-is-a-file": git_file,
    }[root]

    with pytest.raises(confine.ExecUnavailable, match="cannot be sandboxed"):
        confine.confine("true", workspace_root=chosen, policy=make_policy(home, level=level), shell=True)


def test_macos_profile_lets_a_lookup_see_the_folders_above_each_opened_tool(tmp_path) -> None:
    """Seen, not listed: each folder above an opened tool folder, only those inside a closed home, literally."""
    base = tmp_path.resolve()
    home, root, outside = base / "home", base / "ws", base / "opt" / "tool" / "bin"
    venv_bin, uv_root = home / "dev" / "app" / ".venv" / "bin", home / ".local" / "share" / "uv"
    for folder in (venv_bin, uv_root, outside, root):
        folder.mkdir(parents=True)
    policy = make_policy(home, toolchains=(venv_bin, outside), roots=(uv_root,))

    profile = confine.confine(["x"], workspace_root=root, policy=policy, shell=False)[2]

    seen = re.findall(r'\(allow file-read-metadata \(literal "([^"]*)"\)\)', profile)
    above_venv = [home, home / "dev", home / "dev" / "app", home / "dev" / "app" / ".venv"]
    assert sorted(seen) == sorted(map(str, [*above_venv, home / ".local", home / ".local" / "share"]))
    closed = profile.index(f'(deny file-read* (subpath "{home}"))')
    for folder in seen:
        assert profile.index(f'(allow file-read-metadata (literal "{folder}"))') > closed, folder
        for read in ("file-read*", "file-read-data"):  # no listing, and nothing beside the tool is opened
            assert f'(allow {read} (subpath "{folder}"))' not in profile, folder
            assert f'(allow {read} (literal "{folder}"))' not in profile, folder


@pytest.mark.parametrize("level", [ExecIsolation.SANDBOX_EXEC, ExecIsolation.BWRAP])
def test_confine_keeps_the_folder_and_its_state_repo(tmp_path, level) -> None:
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "ws"
    (root / "meta" / ".state" / ".git").mkdir(parents=True)
    git = root / "meta" / ".state" / ".git"

    argv = confine.confine(
        "true", workspace_root=root, policy=make_policy(home, level=level), shell=True, state_path="meta/.state",
    )

    if level is ExecIsolation.BWRAP:
        binds = [(argv[i], argv[i + 1]) for i, word in enumerate(argv) if word in ("--bind", "--bind-try", "--ro-bind-try")]
        order = [
            ("--bind", str(root)),
            ("--bind-try", str(root / "meta")),
            ("--bind-try", str(root / "meta" / ".state")),
            ("--ro-bind-try", str(git)),
        ]
        assert [b for b in binds if b in order] == order, argv
        return
    profile = argv[2]
    after = profile.index(f'(allow file-write-unlink (subpath "{root}"))')
    for rule in (
        f'(deny file-write-unlink (literal "{root}"))',
        f'(deny file-write-unlink (literal "{root}/meta"))',
        f'(deny file-write-unlink (literal "{root}/meta/.state"))',
        f'(deny file-write* (subpath "{git}"))',
        f'(deny file-write-unlink (subpath "{git}"))',
    ):
        assert profile.index(rule) > after, rule


@pytest.mark.parametrize("level", [ExecIsolation.SANDBOX_EXEC, ExecIsolation.BWRAP])
def test_loader_settings_reach_the_command_and_not_the_sandbox_program(tmp_path, level) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    env = {"GCONV_PATH": "g", "LOCPATH": "l", "GLIBC_TUNABLES": "t",
           "LD_LIBRARY_PATH": "lib", "DYLD_INSERT_LIBRARIES": "x", "SEEN": "1"}
    (tmp_path / "home").mkdir()
    policy = make_policy(tmp_path / "home", level=level)

    argv = confine.confine(["true"], workspace_root=root, policy=policy, shell=False, env=env)
    out = confined_env(env, workspace_root=root, policy=policy)

    assert set(env) - set(out) == set(env) - {"SEEN"}
    assert out["SEEN"] == "1"
    inside = level is ExecIsolation.BWRAP
    assert (argv[argv.index("true") - 3 : argv.index("true")] == ["--setenv", "DYLD_INSERT_LIBRARIES", "x"]) is inside
    assert ("LD_LIBRARY_PATH" in argv) is inside and "SEEN" not in argv


def test_confined_env_overrides_template_home_last(tmp_path):
    """A template env that sets HOME gets the per-workspace HOME, and TMPDIR is the workspace's; the rest of the env is
    unchanged
    and the input is not mutated."""
    root = tmp_path / "ws"
    root.mkdir()
    real_home = tmp_path / "realhome"
    env = {"PATH": "/a:/b", "HOME": str(real_home), "TMPDIR": "/t", "FOO": "bar"}
    out = confined_env(env, workspace_root=root, policy=make_policy(tmp_path / "h"))
    assert out["HOME"] == str(root / ".tmp" / "home")
    assert out["PATH"] == "/a:/b"
    assert out["TMPDIR"] != "/t"
    assert out["FOO"] == "bar"
    assert env["HOME"] == str(real_home)


def test_confined_env_points_the_toolchain_shims_at_their_roots(tmp_path):
    """The shims resolve their toolchains under RUSTUP_HOME / PYENV_ROOT,
    defaulting to HOME - the per-workspace home, which holds neither tree
    (the Linux runner's cargo failure: the rustup shim ran, found no
    settings under its HOME, and refused). When the policy makes the real
    trees toolchain roots, confined_env points the variables at them (a
    template env cannot bring its own RUSTUP_HOME back, as for HOME);
    CARGO_HOME is never set: ~/.cargo stays denied for its credentials.
    Without a root, the env is unchanged."""
    root = tmp_path / "ws"
    root.mkdir()
    home = tmp_path / "home"
    rustup = home / ".rustup"
    pyenv_versions = home / ".pyenv" / "versions"
    rustup.mkdir(parents=True)
    pyenv_versions.mkdir(parents=True)

    out = confined_env(
        {"PATH": "/a", "RUSTUP_HOME": "/template-evil"},
        workspace_root=root,
        policy=make_policy(home, roots=(rustup, pyenv_versions)),
    )
    assert out["RUSTUP_HOME"] == str(rustup)
    assert out["PYENV_ROOT"] == str(home / ".pyenv")
    assert "CARGO_HOME" not in out

    # a policy without the roots: no shim variables (the pre-fix env)
    out = confined_env({"PATH": "/a"}, workspace_root=root, policy=make_policy(home))
    assert "RUSTUP_HOME" not in out and "PYENV_ROOT" not in out


def test_unavailable_refuses_with_the_named_fix(tmp_path):
    policy = make_policy(tmp_path / "h", level=ExecIsolation.UNAVAILABLE)
    with pytest.raises(ExecUnavailable) as exc:
        confine.confine("hi", workspace_root=tmp_path, policy=policy, shell=True)
    message = str(exc.value)
    assert "bubblewrap" in message
    assert "privileged" in message


def test_privileged_policy_wraps_nothing(tmp_path):
    policy = make_policy(tmp_path / "h", level=ExecIsolation.PRIVILEGED)
    argv = confine.confine(
        ["/bin/echo", "hi"], workspace_root=tmp_path, policy=policy, shell=False
    )
    assert argv == ["/bin/echo", "hi"]


def test_shell_and_argv_mismatch_is_a_type_error(tmp_path):
    policy = make_policy(tmp_path / "h")
    with pytest.raises(TypeError):
        confine.confine("hi", workspace_root=tmp_path, policy=policy, shell=False)
    with pytest.raises(TypeError):
        confine.confine(
            ["/bin/echo"], workspace_root=tmp_path, policy=policy, shell=True
        )


def test_build_policy_default_sqlite_and_loopback_server(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    (home / ".primer").mkdir(parents=True)
    (home / ".primer" / "config.yaml").write_text("k: v")
    tc1 = home / "toolchains" / "bin"
    tc1.mkdir(parents=True)
    tc2 = tmp_path / "brew"
    tc2.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{tc1}:{tc2}:does-not-exist:relative-entry")
    monkeypatch.setattr(confine, "_detect_level", lambda: ExecIsolation.SANDBOX_EXEC)
    policy = confine.build_policy(AppConfig(host="127.0.0.1", port=8123))
    assert policy.user_home == Path.home() == home
    assert policy.primer_home == home / ".primer"
    assert policy.config_path == home / ".primer" / "config.yaml"
    assert policy.db_file == (home / ".primer" / "db" / "data.sqlite").resolve()
    assert policy.loopback_ports == (8123,)
    # Resolved at boot; missing and relative PATH entries are skipped.
    assert policy.toolchain_dirs == (tc1.resolve(), tc2.resolve())
    assert policy.level is ExecIsolation.SANDBOX_EXEC


def test_build_policy_home_toolchain_roots(tmp_path, monkeypatch) -> None:
    """The runtime-resolved toolchain roots: existing known roots only, the
    narrow pipx variant for ~/.local/bin symlinks, and the never-allowed
    trees (~/.cargo can carry credentials; pyenv/rustup absent stay out)."""
    home = tmp_path / "home"
    (home / ".primer").mkdir(parents=True)
    (home / ".primer" / "config.yaml").write_text("k: v")
    uv = home / ".local" / "share" / "uv"
    uv.mkdir(parents=True)
    # No ~/.pyenv/versions and no ~/.rustup here: they must not appear.
    pipx_venv = home / ".local" / "pipx" / "venvs" / "uv"
    (pipx_venv / "bin").mkdir(parents=True)
    local_bin = home / ".local" / "bin"
    local_bin.mkdir()
    # pipx: the symlink exposes the tool's own venv, not all of pipx.
    os.symlink(pipx_venv / "bin" / "uv", local_bin / "uv")
    # A uv tool: the ~/.local/share/uv root already covers it.
    os.symlink(
        home / ".local" / "share" / "uv" / "tools" / "ruff" / "bin" / "ruff",
        local_bin / "ruff",
    )
    # A symlink out of the home: already readable under the broad allow.
    os.symlink(tmp_path / "brew" / "bin" / "thing", local_bin / "thing")
    # ~/.cargo can carry credentials: never a root, whatever it holds.
    (home / ".cargo" / "bin").mkdir(parents=True)
    (home / ".cargo" / "credentials").write_text("token")
    base = tmp_path / "base-prefix"
    base.mkdir()
    monkeypatch.setattr(confine, "_account_home", lambda: None)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(local_bin))
    monkeypatch.setattr(sys, "base_prefix", str(base))
    monkeypatch.setattr(confine, "_detect_level", lambda: ExecIsolation.SANDBOX_EXEC)
    policy = confine.build_policy(AppConfig(host="127.0.0.1", port=8123))
    assert policy.toolchain_roots == (uv.resolve(), base.resolve(), pipx_venv.resolve())
    for root in policy.toolchain_roots:
        assert home / ".cargo" not in root.parents


def _linked_program(owner: Path, target: str, mode: int = 0o755) -> Path:
    """A file in ``owner`` and a link to it in the owner's ``.local/bin``."""
    path = owner / target
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(mode)
    (owner / ".local" / "bin").mkdir(parents=True, exist_ok=True)
    (owner / ".local" / "bin" / target.replace("/", "-")).symlink_to(path)
    return path


@pytest.mark.parametrize(
    "target, mode, root",
    [
        ("projects/tool/tool", 0o755, "projects/tool/tool"),  # the file alone
        ("projects/tool/bin/tool", 0o755, "projects/tool/bin"),  # a folder that holds programs
        (".local/share/tool/v1/tool", 0o755, ".local/share/tool/v1"),
        (".local/share/tool/tool", 0o755, ".local/share/tool"),  # a tool's own folder
        (".local/share/tool", 0o755, ".local/share/tool"),  # .local/share holds every tool's data: the file alone
        (".local/tool", 0o755, ".local/tool"),  # its folder is .local itself, not below it
        (".LOCAL/share/tool/tool", 0o755, ".LOCAL/share/tool/tool"),  # other letters open less
        ("projects/tool/BIN/tool", 0o755, "projects/tool/BIN/tool"),
        (".ssh/key", 0o600, None),  # not a program: nothing
        (".local/share/tool/notes", 0o644, None),
    ],
)
def test_a_link_in_local_bin_opens_a_program_not_the_folder_around_it(tmp_path, target, mode, root) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir()
    _linked_program(home, target, mode)

    assert confine._local_bin_symlink_roots(home, [home]) == ([] if root is None else [home / root])


def test_a_link_in_local_bin_to_a_folder_opens_nothing(tmp_path) -> None:
    home = tmp_path.resolve() / "home"
    (home / "projects" / "tool").mkdir(parents=True)
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "tool").symlink_to(home / "projects" / "tool")

    assert confine._local_bin_symlink_roots(home, [home]) == []


def test_a_program_in_a_folder_that_holds_a_home_is_opened_alone(tmp_path) -> None:
    account = tmp_path.resolve() / "account"
    tool = _linked_program(account, "work/bin/tool")
    inner = tool.parent / "home"
    inner.mkdir()

    assert confine._local_bin_symlink_roots(account, [account, inner]) == [tool]


def test_build_policy_follows_the_links_of_both_homes_by_one_rule(tmp_path, monkeypatch) -> None:
    account = tmp_path.resolve() / "account"
    home = account / "instance"
    made = [
        (_linked_program(owner, "projects/tool/tool"), _linked_program(owner, ".local/share/other/v1/other"))
        for owner in (account, home)
    ]
    monkeypatch.setattr(confine, "_account_home", lambda: account)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin")

    roots = confine.build_policy(AppConfig(host="127.0.0.1", port=8123)).toolchain_roots

    for alone, in_a_program_folder in made:
        assert alone in roots and alone.parent not in roots
        assert in_a_program_folder.parent in roots


def test_build_policy_a_custom_home_dir_moves_the_primer_root(
    tmp_path, monkeypatch
) -> None:
    user_home = tmp_path / "user"
    (user_home / ".primer").mkdir(parents=True)
    (user_home / ".primer" / "config.yaml").write_text("k: v")
    primer_home = tmp_path / "e2e" / "home"
    primer_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setattr(confine, "_detect_level", lambda: ExecIsolation.BWRAP)
    policy = confine.build_policy(
        AppConfig(host="127.0.0.1", port=8123, home_dir=str(primer_home))
    )
    # The e2e/browser case: PRIMER_HOME_DIR pinned elsewhere moves the DB
    # root, but the CLI auto-loads its default config whatever home_dir is,
    # so the denied config stays at that CLI default under the user home.
    assert policy.user_home == user_home
    assert policy.primer_home == primer_home
    assert policy.config_path == user_home / ".primer" / "config.yaml"
    assert policy.db_file == (primer_home / "db" / "data.sqlite").resolve()


def test_build_policy_postgres_on_loopback_denies_the_db_port(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    (tmp_path / "h").mkdir()
    monkeypatch.setattr(confine, "_detect_level", lambda: ExecIsolation.BWRAP)
    db = StorageProviderConfig(
        provider=StorageProviderType.POSTGRES,
        config=PostgresConfig(
            hostname="127.0.0.1",
            port=5544,
            username="u",
            password="p",
            database="d",
        ),
    )
    policy = confine.build_policy(AppConfig(host="10.1.2.3", port=8123, db=db))
    # The server bind is not loopback; the DB is, so only its port.
    assert policy.loopback_ports == (5544,)
    assert policy.db_file is None


def test_build_policy_remote_db_adds_no_port(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    (tmp_path / "h").mkdir()
    monkeypatch.setattr(confine, "_detect_level", lambda: ExecIsolation.BWRAP)
    db = StorageProviderConfig(
        provider=StorageProviderType.POSTGRES,
        config=PostgresConfig(
            hostname="db.internal",
            port=5432,
            username="u",
            password="p",
            database="d",
        ),
    )
    policy = confine.build_policy(AppConfig(host="127.0.0.1", port=8123, db=db))
    # Only the server port: the remote DB port cannot be denied on macOS
    # at all and the loopback server port is the reachable one.
    assert policy.loopback_ports == (8123,)


def test_build_policy_custom_sqlite_path(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    (tmp_path / "h").mkdir()
    monkeypatch.setattr(confine, "_detect_level", lambda: ExecIsolation.BWRAP)
    custom = tmp_path / "elsewhere" / "store.sqlite"
    db = StorageProviderConfig(
        provider=StorageProviderType.SQLITE,
        config=SqliteConfig(path=custom),
    )
    policy = confine.build_policy(AppConfig(host="127.0.0.1", port=8123, db=db))
    assert policy.db_file == custom.resolve()
    assert policy.loopback_ports == (8123,)


def test_build_policy_closes_the_key_primer_serves_https_with(tmp_path, monkeypatch) -> None:
    """The file behind a link: that is the name the sandbox sees."""
    monkeypatch.setattr(confine, "_detect_level", lambda: ExecIsolation.BWRAP)
    certificates(tmp_path)
    (tmp_path / "live.pem").symlink_to(tmp_path / "leaf.pem")
    config = AppConfig(tls_cert_file=tmp_path / "live.pem", tls_key_file=tmp_path / "live.pem")
    assert (tmp_path / "leaf.pem").resolve() in confine._denied_files(confine.build_policy(config))


def test_build_policy_names_the_database_the_server_opens(tmp_path, monkeypatch) -> None:
    """A ``~`` in the sqlite path is the home, not a folder with that name."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(confine, "_detect_level", lambda: ExecIsolation.BWRAP)
    db = StorageProviderConfig(provider=StorageProviderType.SQLITE, config=SqliteConfig(path="~/store.sqlite"))
    policy = confine.build_policy(AppConfig(host="127.0.0.1", port=8123, db=db))
    assert policy.db_file == (tmp_path / "store.sqlite").resolve()


def test_build_policy_skips_a_link_loop_on_path_and_in_local_bin(tmp_path, monkeypatch) -> None:
    local_bin = tmp_path / "home" / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "again").symlink_to(local_bin / "again")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", f"{tmp_path / 'loop'}:/usr/bin")
    policy = confine.build_policy(AppConfig(host="127.0.0.1", port=8123))
    assert Path("/usr/bin").resolve() in policy.toolchain_dirs


def test_a_user_id_with_no_account_entry_has_no_account_home(monkeypatch) -> None:
    pwd = pytest.importorskip("pwd")

    def no_entry(uid):
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", no_entry)
    assert confine._account_home() is None


def test_the_toolchains_of_the_accounts_home_are_found_and_named_to_the_shims(tmp_path, monkeypatch) -> None:
    account = tmp_path / "account"
    (account / ".rustup").mkdir(parents=True)
    (account / ".pyenv" / "versions").mkdir(parents=True)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(confine, "_account_home", lambda: account)
    policy = confine.build_policy(AppConfig(host="127.0.0.1", port=8123))

    out = confined_env({}, workspace_root=tmp_path, policy=policy)

    assert out["RUSTUP_HOME"] == str(account / ".rustup") and out["PYENV_ROOT"] == str(account / ".pyenv")


def test_a_workspace_that_holds_a_closed_home_is_not_sandboxed(tmp_path) -> None:
    root = tmp_path / "ws"
    (root / "account").mkdir(parents=True)
    policy = replace(make_policy(tmp_path / "home"), other_homes=(root / "account",))
    with pytest.raises(ExecUnavailable, match="holds"):
        confine.confine("true", workspace_root=root, policy=policy, shell=True)


def test_a_workspace_that_holds_a_closed_home_in_other_letters_is_not_sandboxed(tmp_path) -> None:
    root = tmp_path.resolve() / "ws"
    (root / "account").mkdir(parents=True)
    other = root.with_name("WS")
    if not other.exists():
        pytest.skip("names are case sensitive here")
    (tmp_path / "beside").mkdir()
    policy = replace(make_policy(tmp_path / "home"), other_homes=(root / "account",))

    assert confine.confine("true", workspace_root=tmp_path.resolve() / "beside", policy=policy, shell=True)
    with pytest.raises(ExecUnavailable, match="holds"):
        confine.confine("true", workspace_root=other, policy=policy, shell=True)


def test_bwrap_does_not_mount_over_a_server_file_that_is_out_of_sight_already(tmp_path) -> None:
    """A mount over a file the sandbox does not show would make an empty one in the workspace's temp folder."""
    with tempfile.NamedTemporaryFile(dir="/tmp") as gone, tempfile.NamedTemporaryFile(dir="/var/tmp") as seen:
        gone_file, seen_file = Path(gone.name).resolve(), Path(seen.name).resolve()
        policy = replace(
            make_policy(tmp_path / "home", level=ExecIsolation.BWRAP), config_files=(gone_file, seen_file)
        )

        (tmp_path / "ws").mkdir()
        argv = confine.confine("true", workspace_root=tmp_path / "ws", policy=policy, shell=True)

    assert str(seen_file) in argv
    assert str(gone_file) not in argv


def test_the_key_files_are_closed_like_the_database(tmp_path, monkeypatch) -> None:
    """Beside a database outside the home, or named by the variable: neither read nor written, on both platforms."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    (tmp_path / "ws").mkdir()
    monkeypatch.setattr(confine, "_detect_level", lambda: ExecIsolation.BWRAP)
    # Not under /tmp, which bwrap covers whole.
    with tempfile.TemporaryDirectory(dir="/var/tmp") as folder:
        data = Path(folder).resolve()
        own, before, now, control = (data / name for name in ("encryption.key", "before", "now", "notes.txt"))
        for file in (own, before, now, control):
            file.write_text("x")
        named = data / "mounted-key"
        named.symlink_to(before)
        monkeypatch.setenv("PRIMER_ENCRYPTION_KEY_FILE", str(named))
        db = StorageProviderConfig(provider=StorageProviderType.SQLITE, config=SqliteConfig(path=data / "p.sqlite"))
        files = confine.build_policy(AppConfig(db=db, encryption_key="k" * 32)).config_files
        named.unlink()
        named.symlink_to(now)  # an updated mount: the policy is from the start of the server

        def argv(level: ExecIsolation) -> list[str]:
            policy = replace(make_policy(tmp_path / "home", level=level), config_files=files)
            return confine.confine("true", workspace_root=tmp_path / "ws", policy=policy, shell=True)

        profile, mounts = argv(ExecIsolation.SANDBOX_EXEC)[2], argv(ExecIsolation.BWRAP)

    for key in (own, now):
        assert all(f'(deny {op} (literal "{key}"))' in profile for op in ("file-read*", "file-write*"))
        assert mounts[mounts.index(str(key)) - 2 : mounts.index(str(key))] == ["--ro-bind", "/dev/null"]
    assert str(control) not in profile and str(control) not in mounts
    # A runner builds its policy from a config read from nowhere: only the default of its own machine is named.
    machine = confine.build_policy(AppConfig.model_construct()).config_files
    default = Path.home().resolve() / ".primer" / "db"
    assert machine == (default / "encryption.key", default / "encryption.key.part")


def test_detect_level_darwin_uses_sandbox_exec(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        confine.shutil,
        "which",
        lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None,
    )
    assert confine._detect_level() is ExecIsolation.SANDBOX_EXEC


def test_detect_level_darwin_without_sandbox_exec(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(confine.shutil, "which", lambda name: None)
    assert confine._detect_level() is ExecIsolation.UNAVAILABLE


def test_detect_level_linux_bwrap_canary_passes(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        confine.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )
    monkeypatch.setattr(
        confine.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="", stderr=""),
    )
    assert confine._detect_level() is ExecIsolation.BWRAP


def test_detect_level_linux_canary_refused(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        confine.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )
    monkeypatch.setattr(
        confine.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout="", stderr="EOPNOTSUPP"),
    )
    assert confine._detect_level() is ExecIsolation.UNAVAILABLE


def test_detect_level_linux_canary_times_out(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        confine.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )

    def raise_timeout(*a, **k):
        raise subprocess.TimeoutExpired(cmd="bwrap", timeout=5)

    monkeypatch.setattr(confine.subprocess, "run", raise_timeout)
    assert confine._detect_level() is ExecIsolation.UNAVAILABLE


def test_detect_level_linux_without_bwrap(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(confine.shutil, "which", lambda name: None)
    assert confine._detect_level() is ExecIsolation.UNAVAILABLE


def test_detect_level_other_platforms_cannot_sandbox(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    assert confine._detect_level() is ExecIsolation.UNAVAILABLE


def test_current_policy_requires_configuration(monkeypatch) -> None:
    monkeypatch.setattr(confine, "_POLICY", None)
    with pytest.raises(RuntimeError):
        current_policy()
    policy = make_policy(Path("/h"))
    configure_confine_policy(policy)
    assert current_policy() is policy
