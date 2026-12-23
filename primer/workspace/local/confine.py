"""A platform sandbox for a local workspace's commands.

The exec tool, the template init commands and the terminal wrap their
spawn in one builder (:func:`confine`): a macOS ``sandbox-exec`` seatbelt
profile or a Linux ``bwrap`` command line, from a policy computed once at
boot (:func:`build_policy`, installed by the API lifespan). A template
marked ``privileged`` by an admin runs unwrapped exactly as today (the
flag is read from the stored template at spawn time, spec 5.3), and a
host that cannot sandbox refuses a non-privileged command with the named
fix (spec 5.4).

Spec: docs/superpowers/specs/2026-12-09-sandboxed-workspace-exec-design.md
section 5.2. The macOS profile is ordered for seatbelt's last-match-wins
semantics (probed on this platform 2026-12-09): ``(deny default)``, the
system allows, the home deny, and only then the allows for the workspace
root, its per-workspace home, the ``PATH`` toolchains and the temp dir.
A workspace root under the denied home is unreadable if the allows come
before the deny.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from primer.common import hardening
from primer.model.providers.storage import StorageProviderType
from primer.model.workspace import LocalTemplateConfig

if TYPE_CHECKING:
    from primer.api.config import AppConfig
    from primer.model.workspace import WorkspaceTemplate

#: The default config file location, mirroring ``primer.cli._DEFAULT_HOME_YAML``:
#: the CLI auto-loads ``~/.primer/config.yaml`` whatever ``home_dir`` is, so
#: that is the file the server reads by default and the one to deny; a config
#: under the home is denied by the home rule either way. An explicit
#: ``--config`` lives outside AppConfig's knowledge.
_DEFAULT_CONFIG_YAML = Path("~/.primer/config.yaml")

#: The default embedded SQLite database file (``AppConfig.db`` unset).
_DEFAULT_DB_FILE = "db/data.sqlite"

#: A non-privileged command may not write /dev/null (a shell redirect
#: like ``cmd > /dev/null`` otherwise dies with EPERM, probed
#: 2026-12-09); reads are covered by the broad system read.
_DEV_NULL = "/dev/null"

#: The refusal message a host that cannot sandbox answers with (spec
#: 5.4): it names both fixes, so the exec tool, the create path and the
#: terminal all refuse in the same words.
EXEC_UNAVAILABLE_FIX = (
    "this host cannot sandbox local workspace commands; install bubblewrap "
    "(with user namespaces enabled), or have an admin mark the workspace "
    "template privileged"
)

_BWRAP_CANARY_TIMEOUT_SECONDS = 5


class ExecIsolation(StrEnum):
    """The isolation level achieved for a local workspace's commands."""

    PRIVILEGED = "privileged"
    SANDBOX_EXEC = "sandbox-exec"
    BWRAP = "bwrap"
    UNAVAILABLE = "unavailable"


class ExecUnavailable(RuntimeError):
    """A non-privileged command cannot run: the host has no sandbox."""


@dataclass(frozen=True)
class ConfinePolicy:
    """What a non-privileged command may not touch, computed once at boot."""

    user_home: Path
    primer_home: Path
    config_path: Path | None
    db_file: Path | None
    #: The server port, and the DB port when the DB is on loopback.
    loopback_ports: tuple[int, ...]
    #: The server's PATH dirs, resolved at boot (toolchains under the
    #: home included; they are re-allowed over the home deny).
    toolchain_dirs: tuple[Path, ...]
    #: Read-only roots under the home whose trees are resolved at RUNTIME,
    #: past their executable's PATH dir: an interpreter's symlink target
    #: and its sibling lib/ (libpython, the lib-dynload modules), a shim's
    #: toolchain, a pipx venv. The home deny would otherwise kill the
    #: toolchain after its executable (EPERM on exec, SIGABRT in the
    #: loader); these roots are re-allowed read-only over the deny, never
    #: writable (the writes stay in the workspace and its HOME). Known
    #: roots only: ~/.cargo (which can carry credentials), ~/.ssh, the
    #: primer home and the config are never roots.
    toolchain_roots: tuple[Path, ...]
    level: ExecIsolation


_POLICY: ConfinePolicy | None = None


def configure_confine_policy(policy: ConfinePolicy) -> None:
    """Install the boot-time policy (called once from the API lifespan)."""
    global _POLICY
    _POLICY = policy


def current_policy() -> ConfinePolicy:
    """The boot-time policy; the spawn points confine against this."""
    if _POLICY is None:
        raise RuntimeError(
            "confine policy not configured; call build_policy and "
            "configure_confine_policy at boot before any workspace command"
        )
    return _POLICY


def confinement_applies(template: "WorkspaceTemplate | None") -> bool:
    """True when this template's commands must run in the sandbox.

    The stored template decides (spec 5.3): a template an admin marked
    ``privileged`` runs unwrapped; every other one is confined. A
    template with no local config to read (``None``, or a non-local
    backend) reads as non-privileged -- a caller that cannot name a
    stored template gets the sandbox, not an exception.

    A process without an installed policy confines nothing: the policy
    is boot wiring (the API lifespan installs it), and its absence keeps
    the pre-sandbox behaviour instead of failing every command.
    """
    if _POLICY is None:
        return False
    backend = getattr(template, "backend", None)
    return not (isinstance(backend, LocalTemplateConfig) and backend.privileged)


def _is_loopback(host: str) -> bool:
    return host in {"127.0.0.1", "localhost", "::1"} or host.startswith("127.")


def _is_wildcard(host: str) -> bool:
    # A wildcard bind also listens on loopback, so its port is deniable.
    return host in {"", "0.0.0.0", "::"}


def _bwrap_canary(bwrap: str) -> bool:
    """User namespaces work: bwrap can unshare user and pid and run."""
    try:
        probe = subprocess.run(
            [
                bwrap,
                "--unshare-user",
                "--unshare-pid",
                "--ro-bind",
                "/",
                "/",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "true",
            ],
            capture_output=True,
            timeout=_BWRAP_CANARY_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def _detect_level() -> ExecIsolation:
    """Which sandbox this host can actually provide.

    The ``runners.py:108-119`` pattern: a ``shutil.which`` plus a
    capability probe, reporting what is achieved rather than assumed.
    """
    if sys.platform == "darwin":
        if shutil.which("sandbox-exec"):
            return ExecIsolation.SANDBOX_EXEC
        return ExecIsolation.UNAVAILABLE
    if sys.platform.startswith("linux"):
        bwrap = shutil.which("bwrap")
        if bwrap is not None and _bwrap_canary(bwrap):
            return ExecIsolation.BWRAP
        return ExecIsolation.UNAVAILABLE
    return ExecIsolation.UNAVAILABLE


def _local_bin_symlink_roots(user_home: Path) -> list[Path]:
    """The install directories a ``~/.local/bin`` symlink exposes.

    A PATH lookup resolves a symlink before the sandbox check, so a
    ``~/.local/bin`` entry pointing into the denied home is invisible
    (rc 127, "command not found") without this. pipx keeps every tool
    under ``~/.local/pipx/venvs/<name>`` and uv tools under
    ``~/.local/share/uv/tools/<name>`` (the ``~/.local/share/uv`` root
    already covers the latter); anything else under the home exposes the
    directory holding the executable. Targets outside the home are
    already readable under the broad allow.
    """
    local_bin = user_home / ".local" / "bin"
    if not local_bin.is_dir():
        return []
    roots: list[Path] = []
    for entry in sorted(local_bin.iterdir()):
        if not entry.is_symlink():
            continue
        try:
            target = entry.resolve()
        except OSError:
            continue
        try:
            rel = target.relative_to(user_home)
        except ValueError:
            continue
        parts = rel.parts
        if len(parts) >= 4 and parts[:3] == (".local", "pipx", "venvs"):
            roots.append(
                (user_home / ".local" / "pipx" / "venvs" / parts[3]).resolve()
            )
        elif len(parts) >= 4 and parts[:3] == (".local", "share", "uv"):
            continue
        else:
            roots.append(target.parent)
    return roots


def build_policy(config: AppConfig) -> ConfinePolicy:
    """The boot-time policy from the config and the platform (spec 5.2)."""
    user_home = Path.home()
    primer_home = Path(config.home_dir).expanduser()
    config_path = _DEFAULT_CONFIG_YAML.expanduser()
    db_file: Path | None = primer_home / _DEFAULT_DB_FILE
    db_port: int | None = None
    if config.db is not None:
        if config.db.provider is StorageProviderType.SQLITE:
            db_file = config.db.config.path
        else:
            db_file = None
            if _is_loopback(config.db.config.hostname):
                db_port = config.db.config.port
    ports: list[int] = []
    if _is_loopback(config.host) or _is_wildcard(config.host):
        ports.append(config.port)
    if db_port is not None and db_port not in ports:
        ports.append(db_port)
    toolchains: list[Path] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip()
        if not entry or not os.path.isabs(entry):
            continue
        resolved = Path(entry).expanduser().resolve()
        if resolved.is_dir() and resolved not in toolchains:
            toolchains.append(resolved)
    # The home-installed toolchains a command reaches at RUNTIME, past
    # their executable's PATH dir: uv-managed pythons (every primer venv
    # symlinks into one; its sibling lib/ carries libpython and the
    # lib-dynload modules the interpreter loads at startup), pyenv
    # builds, and rustup toolchains (the ~/.cargo/bin shims exec into
    # them; ~/.cargo itself is never a root - it can carry credentials).
    toolchain_roots: list[Path] = []
    for candidate in (
        user_home / ".local" / "share" / "uv",
        user_home / ".pyenv" / "versions",
        user_home / ".rustup",
    ):
        if candidate.is_dir():
            resolved = candidate.resolve()
            if resolved not in toolchain_roots:
                toolchain_roots.append(resolved)
    # The interpreter running this process: base_prefix is the install
    # every venv here symlinks into, wherever it lives.
    base_prefix = Path(sys.base_prefix).resolve()
    if base_prefix.is_dir() and not any(
        base_prefix.is_relative_to(seen) for seen in toolchain_roots
    ):
        toolchain_roots.append(base_prefix)
    # The narrow pipx variant: a ~/.local/bin symlink into the home is
    # invisible to a PATH lookup (the kernel resolves it into the denied
    # home); the tool's own install directory is re-allowed read-only,
    # never the tree around it.
    for root in _local_bin_symlink_roots(user_home):
        if not any(root.is_relative_to(seen) for seen in toolchain_roots):
            toolchain_roots.append(root)
    return ConfinePolicy(
        user_home=user_home,
        primer_home=primer_home,
        config_path=config_path if config_path.is_file() else None,
        db_file=db_file.resolve() if db_file is not None else None,
        loopback_ports=tuple(ports),
        toolchain_dirs=tuple(toolchains),
        toolchain_roots=tuple(toolchain_roots),
        level=_detect_level(),
    )


def _macos_profile(root: Path, policy: ConfinePolicy) -> str:
    """A seatbelt profile for one workspace root.

    Ordered for seatbelt's last-match-wins: the home deny precedes the
    workspace allows, or a root under the home is unreadable. Toolchains
    are read only (execute rides on process-exec; writes land in the
    per-workspace HOME, decision 5); the home-installed toolchain roots
    (``toolchain_roots``) are re-allowed read-only over the deny too: a
    toolchain resolved at runtime - an interpreter's symlink target and
    its sibling lib/, a shim's toolchain, a pipx venv - would otherwise
    die under the deny. The config and DB file denies ride last so
    nothing re-allows them.
    """
    root = root.resolve()
    workspace_home = root / ".tmp" / "home"
    tmpdir = Path(tempfile.gettempdir()).resolve()
    rules = [
        "(version 1)",
        "(deny default)",
        # -- system allows --
        "(allow process-exec)",
        "(allow process-fork)",
        hardening.MACOS_OWN_SIGNALS_RULE,
        "(allow sysctl-read)",
        *hardening.MACOS_PROCESS_INFO_RULES,
        # Broad read: without it the dynamic loader cannot read its own
        # libraries and the command aborts at start (the python runner's
        # profile carries the same rule).
        "(allow file-read*)",
        f'(allow file-write* (literal "{_DEV_NULL}"))',
        "(allow network-outbound)",
    ]
    for port in policy.loopback_ports:
        # The localhost host form is the only per-port deny seatbelt
        # accepts (IP literals are rejected), and it blocks 127.0.0.1.
        rules.append(
            f'(deny network-outbound (remote tcp "localhost:{port}"))'
        )
    # -- the home deny --
    rules.append(f'(deny file-read* (subpath "{policy.user_home}"))')
    rules.append(f'(deny file-write* (subpath "{policy.user_home}"))')
    # -- the home-installed toolchains, read-only, over the deny --
    # A toolchain resolves past its PATH dir at runtime (an interpreter's
    # symlink target, its sibling lib/ with libpython and the lib-dynload
    # modules, a shim's toolchain, a pipx venv); without these the command
    # dies there (EPERM on exec, SIGABRT in the loader). Read-only: the
    # writes stay in the workspace and its HOME.
    for toolchain_root in policy.toolchain_roots:
        rules.append(f'(allow file-read* (subpath "{toolchain_root}"))')
        rules.append(f'(allow process-exec (subpath "{toolchain_root}"))')
    # -- the workspace allows, after the deny --
    rules.append(f'(allow file-read* (subpath "{root}"))')
    rules.append(f'(allow file-write* (subpath "{root}"))')
    rules.append(f'(allow file-read* (subpath "{workspace_home}"))')
    rules.append(f'(allow file-write* (subpath "{workspace_home}"))')
    for toolchain in policy.toolchain_dirs:
        rules.append(f'(allow file-read* (subpath "{toolchain.resolve()}"))')
    rules.append(f'(allow file-read* (subpath "{tmpdir}"))')
    rules.append(f'(allow file-write* (subpath "{tmpdir}"))')
    # -- the denied files, wherever they live --
    for denied in (policy.config_path, policy.db_file):
        if denied is not None:
            rules.append(f'(deny file-read* (literal "{denied}"))')
            rules.append(f'(deny file-write* (literal "{denied}"))')
    return "".join(rules)


def _bwrap_argv(root: Path, policy: ConfinePolicy) -> list[str]:
    """A bwrap command line for one workspace root.

    Allow-by-mount: the host root is read-only, the user's home is
    covered by a tmpfs, and only the toolchains and the home-installed
    toolchain roots (read-only), the workspace root and the temp dir
    (read-write) are bound back on top. Mounts layer in listed order, so
    the tmpfs precedes the re-binds. The network stays shared (decision
    4): bwrap cannot filter by port. A config_path or db_file outside
    the user's home stays read-only: bwrap cannot hide a single file
    without a parent-level mount, so the macOS literal denies have no
    Linux counterpart.
    """
    root = root.resolve()
    tmpdir = Path(tempfile.gettempdir()).resolve()
    argv = [
        "bwrap",
        # Unprivileged hosts need the user namespace for the rest.
        "--unshare-user",
        # ps sees only the command's own tree; --die-with-parent kills
        # the whole tree when the exec timeout kills the group outside.
        "--unshare-pid",
        "--die-with-parent",
        "--ro-bind",
        "/",
        "/",
        # A fresh /proc (so ps cannot list the host's processes) and a
        # minimal /dev; --ro-bind / / alone carries the host's submounts.
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        str(policy.user_home),
    ]
    for toolchain in policy.toolchain_dirs:
        toolchain = toolchain.resolve()
        argv += ["--ro-bind", str(toolchain), str(toolchain)]
    # The home-installed toolchains, resolved at runtime past their PATH
    # dirs: the same read-only binds over the home tmpfs (the same gap as
    # macOS).
    for toolchain_root in policy.toolchain_roots:
        toolchain_root = toolchain_root.resolve()
        argv += ["--ro-bind", str(toolchain_root), str(toolchain_root)]
    argv += ["--bind", str(root), str(root)]
    argv += ["--bind", str(tmpdir), str(tmpdir)]
    return argv


def confine(
    command: list[str] | str,
    *,
    workspace_root: Path,
    policy: ConfinePolicy,
    shell: bool,
) -> list[str]:
    """Wrap a workspace command in the platform sandbox (spec 5.2).

    ``shell`` must match the shape of ``command``: True for a shell
    string (the exec tool and init commands), False for an argv (the
    terminal). Raises :class:`ExecUnavailable` when the host has no
    sandbox; a PRIVILEGED policy returns the command unwrapped.
    """
    if isinstance(command, str) != shell:
        shape = "a shell string" if isinstance(command, str) else "an argv"
        raise TypeError(f"shell={shell!r} does not match the command shape ({shape})")
    if policy.level is ExecIsolation.UNAVAILABLE:
        raise ExecUnavailable(EXEC_UNAVAILABLE_FIX)
    argv = ["/bin/sh", "-c", command] if shell else list(command)
    if policy.level is ExecIsolation.SANDBOX_EXEC:
        return ["sandbox-exec", "-p", _macos_profile(workspace_root, policy)] + argv
    if policy.level is ExecIsolation.BWRAP:
        return _bwrap_argv(workspace_root, policy) + argv
    return argv


def confined_env(
    env: dict[str, str], *, workspace_root: Path, policy: ConfinePolicy,
) -> dict[str, str]:
    """The command env with HOME pointed at the per-workspace home.

    Applied after the template env merges (all three spawn points merge
    it last today), so a template env cannot bring the real HOME back
    (spec 5.2). The rest of the env is unchanged.

    A shim resolves its toolchain under its own root variable, defaulting
    to HOME - which is now the per-workspace home, holding neither tree:
    rustup under RUSTUP_HOME ($HOME/.rustup) and pyenv under PYENV_ROOT
    ($HOME/.pyenv). When the boot policy makes the real tree a toolchain
    root, the variable points at it (the policy's own record, so no
    filesystem check here): the shim then finds its toolchains read-only,
    which is all running needs. CARGO_HOME is never set: it names
    ~/.cargo, which stays denied for its credentials.
    """
    out = dict(env)
    out["HOME"] = str(workspace_root / ".tmp" / "home")
    rustup = policy.user_home / ".rustup"
    if rustup in policy.toolchain_roots:
        out["RUSTUP_HOME"] = str(rustup)
    pyenv_versions = policy.user_home / ".pyenv" / "versions"
    if pyenv_versions in policy.toolchain_roots:
        out["PYENV_ROOT"] = str(policy.user_home / ".pyenv")
    return out
