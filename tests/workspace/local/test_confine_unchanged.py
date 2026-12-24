"""With no service and no new policy option, the profile and the argument list are the stored copies."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from primer.workspace.local import confine as c


MACOS_PROFILE = (
    "(version 1)"
    "(deny default)"
    "(allow process-exec)"
    "(allow process-fork)"
    "(allow signal (target same-sandbox))"
    "(allow sysctl-read)"
    "(deny process-info-pidinfo)"
    "(allow process-info-pidinfo (target same-sandbox))"
    '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))'
    "(allow file-read*)"
    '(deny file-read-data (regex #"^/dev/(tty|pty|cu\\.)."))'
    '(allow file-write* (literal "/dev/null"))'
    "(allow network-outbound)"
    '(deny network-outbound (remote tcp "localhost:8000"))'
    '(deny network-outbound (remote tcp "localhost:5432"))'
    "(deny network-outbound (remote unix-socket))"
    '(allow network-outbound (remote unix-socket (subpath "{T}/ws")))'
    '(allow network-outbound (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))'
    '(allow network-bind (local unix-socket (subpath "{T}/ws")))'
    '(allow file-read* (subpath "{TEMP}"))'
    '(allow file-write* (subpath "{TEMP}"))'
    '(deny file-read* (subpath "{T}/home"))'
    '(deny file-write* (subpath "{T}/home"))'
    '(allow file-read* (subpath "{T}/toolchain"))'
    '(allow process-exec (subpath "{T}/toolchain"))'
    '(allow file-read* (subpath "{T}/ws"))'
    '(allow file-write* (subpath "{T}/ws"))'
    '(allow file-read* (subpath "{T}/ws/.tmp/home"))'
    '(allow file-write* (subpath "{T}/ws/.tmp/home"))'
    '(allow file-read* (subpath "{T}/tools/bin"))'
    '(deny file-write-unlink (require-all (subpath "{TEMP}") (vnode-type SOCKET)))'
    '(deny file-write-unlink (require-all (subpath "{TEMP}") (vnode-type DIRECTORY)))'
    '(deny file-write-unlink (require-all (subpath "{TEMP}") (vnode-type SYMLINK)))'
    '(allow file-write-unlink (subpath "{T}/ws"))'
    '(deny file-write* (subpath "{LINKS}"))'
    '(deny file-write-unlink (literal "{T}/ws"))'
    '(deny file-write-unlink (literal "{T}/ws/.state"))'
    '(deny file-write* (subpath "{T}/ws/.state/.git"))'
    '(deny file-write-unlink (subpath "{T}/ws/.state/.git"))'
    '(deny file-read* (literal "{T}/config.yaml"))'
    '(deny file-write* (literal "{T}/config.yaml"))'
    '(deny file-read* (literal "{T}/db.sqlite"))'
    '(deny file-write* (literal "{T}/db.sqlite"))'
    '(deny file-read* (literal "{T}/db.sqlite-wal"))'
    '(deny file-write* (literal "{T}/db.sqlite-wal"))'
    '(deny file-read* (literal "{T}/db.sqlite-shm"))'
    '(deny file-write* (literal "{T}/db.sqlite-shm"))'
    '(deny file-read* (literal "{T}/db.sqlite-journal"))'
    '(deny file-write* (literal "{T}/db.sqlite-journal"))'
)
BWRAP_ARGV = [
    "/usr/bin/bwrap",
    "--unshare-user",
    "--unshare-pid",
    "--die-with-parent",
    "--ro-bind", "/", "/",
    "--proc", "/proc",
    "--dev", "/dev",
    "--tmpfs", "/run",
    "--bind", "{TEMP}/{OWNED}/{SLOT}", "/tmp",
    "--tmpfs", "{T}/home",
    "--ro-bind", "{T}/tools/bin", "{T}/tools/bin",
    "--ro-bind", "{T}/toolchain", "{T}/toolchain",
    "--bind", "{T}/ws", "{T}/ws",
    "--bind-try", "{T}/ws/.state", "{T}/ws/.state",
    "--ro-bind-try", "{T}/ws/.state/.git", "{T}/ws/.state/.git",
    "--setenv", "LD_PRELOAD", "x.so", "/bin/sh", "-c", "echo hi",
]


def build(monkeypatch: pytest.MonkeyPatch, base: Path, platform: str, level: c.ExecIsolation) -> list[str]:
    """The argv for a fixed policy, with what differs between hosts replaced by names."""
    base = base.resolve()
    root = base / "ws"
    (root / ".state" / ".git").mkdir(parents=True)
    (base / "home").mkdir()
    monkeypatch.setattr(c.sys, "platform", platform)
    monkeypatch.setattr(c, "_RESOLV_CONF", str(base / "no-resolv.conf"))
    policy = c.ConfinePolicy(
        user_home=base / "home",
        primer_home=base / "primer-home",
        config_path=base / "config.yaml",
        db_file=base / "db.sqlite",
        loopback_ports=(8000, 5432),
        toolchain_dirs=(base / "tools" / "bin",),
        toolchain_roots=(base / "toolchain",),
        level=level,
        bwrap="/usr/bin/bwrap",
    )
    argv = c.confine("echo hi", workspace_root=root, policy=policy, shell=True, env={"LD_PRELOAD": "x.so"})
    temp = str(Path(tempfile.gettempdir()).resolve())
    owned = f"primer-{os.getuid()}"
    names = (
        (str(base), "{T}"),
        (f"/private/tmp/{owned}", "{LINKS}"),
        (f"{temp}/{owned}", "{TEMP}/{OWNED}"),
        (f'"{temp}"', '"{TEMP}"'),
        (c._slot(root), "{SLOT}"),
    )
    out = []
    for word in argv:
        for old, new in names:
            word = word.replace(old, new)
        out.append(word)
    return out


def test_the_macos_profile_is_the_stored_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    argv = build(monkeypatch, tmp_path, "darwin", c.ExecIsolation.SANDBOX_EXEC)

    assert argv[:2] == [c.hardening.MACOS_SANDBOX_EXEC, "-p"]
    assert argv[3:] == ["/bin/sh", "-c", "echo hi"]
    assert argv[2] == MACOS_PROFILE


def test_the_bwrap_arguments_are_the_stored_ones(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    argv = build(monkeypatch, tmp_path, "linux", c.ExecIsolation.BWRAP)

    assert argv == BWRAP_ARGV
