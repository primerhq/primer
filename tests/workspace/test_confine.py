"""Unit tests for the confine() sandbox builder (plan Task 2).

Spec docs/superpowers/specs/2026-12-09-sandboxed-workspace-exec-design.md
section 5.2. These tests pin the argv/profile construction and the env
rewrite only; the live spawn tests are Task 3
(tests/workspace/test_sandbox_live.py).

The macOS profile order is pinned, not just its rules: seatbelt is
last-match-wins (probed 2026-12-09), so the home deny must precede the
workspace allows, or a workspace root under the denied home is
unreadable. A reorder of the rules fails the order assertions.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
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
    """A home with a config file and DB, a symlinked workspace root, two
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
    return policy, link, home, tc_home, tc_out, uv_root, pipx_venv


def test_macos_profile_order_and_rules(macos_env):
    """The home deny precedes every workspace allow (last-match-wins),
    and the toolchain roots ride over the deny read-only."""
    policy, ws_link, home, tc_home, tc_out, uv_root, pipx_venv = macos_env
    argv = confine.confine(
        "echo hi", workspace_root=ws_link, policy=policy, shell=True
    )
    assert argv[0] == "sandbox-exec"
    assert argv[1] == "-p"
    assert argv[3:] == ["/bin/sh", "-c", "echo hi"]
    profile = argv[2]
    assert profile.startswith("(version 1)(deny default)")

    real = ws_link.resolve()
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
        profile.index(f'(allow file-read* (subpath "{tmpdir}"))'),
        profile.index(f'(allow file-write* (subpath "{tmpdir}"))'),
    )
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

    # The workspace root is carried RESOLVED (Review Focus 1): the symlink
    # name never appears, only the real path.
    assert str(real) in profile
    assert str(ws_link) not in profile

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
    policy, ws_link, *_ = macos_env
    argv = confine.confine(
        "echo hi", workspace_root=ws_link, policy=policy, shell=True
    )
    profile = argv[2]
    anchor = "(allow sysctl-read)"
    expected = anchor + "".join(hardening.MACOS_PROCESS_INFO_RULES)
    assert expected in profile


def test_bwrap_argv_layers_and_flags(tmp_path):
    """bwrap is allow-by-mount: RO host root, a tmpfs over the home, then
    the re-binds on top (mounts layer in listed order)."""
    home = tmp_path / "home"
    home.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    os.symlink(real, link)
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
        ["/bin/echo", "hi"], workspace_root=link, policy=policy, shell=False
    )
    assert argv[0] == "bwrap"
    assert "--unshare-user" in argv
    assert "--unshare-pid" in argv
    assert "--die-with-parent" in argv
    # The network stays shared (decision 4): no net unshare.
    assert "--unshare-net" not in argv
    # A fresh /proc and a minimal /dev ride on top of the RO host root:
    # without them --ro-bind / / carries the host's submounts.
    assert argv[argv.index("--proc") + 1] == "/proc"
    assert argv[argv.index("--dev") + 1] == "/dev"

    base_i = argv.index("--ro-bind")
    assert argv[base_i + 1 : base_i + 3] == ["/", "/"]
    tmpfs_i = argv.index("--tmpfs")
    assert argv[tmpfs_i + 1] == str(home)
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
    # The temp dir is RW.
    tmp_i = argv.index(str(Path(tempfile.gettempdir()).resolve()))
    assert argv[tmp_i - 1] == "--bind"
    for rebind in (tc_i, tr_i, root_i, tmp_i):
        assert tmpfs_i < rebind

    # The command rides at the tail, unwrapped.
    assert argv[-2:] == ["/bin/echo", "hi"]


def test_confined_env_overrides_template_home_last(tmp_path):
    """A template env that sets HOME gets the per-workspace HOME (Review
    Focus 2); the rest of the env is unchanged and the input is not
    mutated."""
    root = tmp_path / "ws"
    root.mkdir()
    real_home = tmp_path / "realhome"
    env = {"PATH": "/a:/b", "HOME": str(real_home), "TMPDIR": "/t", "FOO": "bar"}
    out = confined_env(env, workspace_root=root, policy=make_policy(tmp_path / "h"))
    assert out["HOME"] == str(root / ".tmp" / "home")
    assert out["PATH"] == "/a:/b"
    assert out["TMPDIR"] == "/t"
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
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(local_bin))
    monkeypatch.setattr(sys, "base_prefix", str(base))
    monkeypatch.setattr(confine, "_detect_level", lambda: ExecIsolation.SANDBOX_EXEC)
    policy = confine.build_policy(AppConfig(host="127.0.0.1", port=8123))
    assert policy.toolchain_roots == (uv.resolve(), base.resolve(), pipx_venv.resolve())
    for root in policy.toolchain_roots:
        assert home / ".cargo" not in root.parents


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
    # at all (spec 5.2) and the loopback server port is the reachable one.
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
