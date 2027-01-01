"""The sandbox of a local workspace's commands (:func:`confine`): ``sandbox-exec`` on macOS, ``bwrap`` on Linux.

The policy is computed at boot (:func:`build_policy`). Admin-``privileged`` templates run unwrapped; a host that cannot
sandbox refuses the rest. The server keeps the workspace folder and the state repo's ``.git`` (it runs git there): a
command may not change or move them, and a folder behind a link, or holding a closed home, is not sandboxed. The sandbox
program is named by full path, and the command env's loader settings reach the command only. A command reaches its own
workspace's Unix sockets and name lookup, no others, and its TMPDIR is its own. A machine serving others closes more
(:class:`ServiceAccess`), and its serving program runs git inside the sandbox.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from primer.common import hardening
from primer.model.providers.storage import StorageProviderType
from primer.model.workspace import LocalTemplateConfig
from primer.workspace.local import rooted

if TYPE_CHECKING:
    from primer.api.config import AppConfig
    from primer.model.workspace import WorkspaceTemplate

#: The default config file: the CLI auto-loads it whatever ``home_dir`` is, so it is the one to deny. A file named with
#: ``--config`` or ``PRIMER_CONFIG_PATH`` is recorded on the AppConfig.
_DEFAULT_CONFIG_YAML = Path("~/.primer/config.yaml")

#: The default embedded SQLite database file (``AppConfig.db`` unset).
_DEFAULT_DB_FILE = "db/data.sqlite"
#: What SQLite keeps beside the database: recent pages live there.
_DB_JOURNALS = ("-wal", "-shm", "-journal")

#: Folders programs run and load from. A home that is one of them, or holds one, is left open: closing it breaks every
#: command.
_SYSTEM_FOLDERS = ("/bin", "/sbin", "/lib", "/lib64", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/local",
                   "/opt/homebrew", "/etc", "/dev", "/proc", "/sys", "/var/empty", "/System", "/Library")

#: /dev/null is opened for writing by name: without it a redirect dies with EPERM. Reads come from the broad system
#: read.
_DEV_NULL = "/dev/null"

#: Env names the dynamic loader and the C library read as a program starts. The sandbox program
#: starts without them; bwrap sets them for the command inside.
_LOADER_PREFIXES = ("LD_", "DYLD_", "GCONV_PATH", "LOCPATH", "GLIBC_TUNABLES")

#: What a host that cannot sandbox answers: it names both fixes, and exec, create and the terminal use the same words.
EXEC_UNAVAILABLE_FIX = (
    "this host cannot sandbox local workspace commands; install bubblewrap "
    "(with user namespaces enabled), or have an admin mark the workspace "
    "template privileged"
)

_BWRAP_CANARY_TIMEOUT_SECONDS = 5

#: The one socket outside its workspace a command may use: name lookup on macOS.
_MACOS_RESOLVER_SOCKET = "/private/var/run/mDNSResponder"

#: Where the short link to a workspace's temp folder lives on macOS.
_MACOS_LINK_BASE = Path("/private/tmp")

#: A socket path holds 103 bytes on macOS, and programs put theirs below
#: TMPDIR; multiprocessing's is the longest we know.
_SOCKET_PATH_MAX = 103
_SOCKET_NAME_ROOM = len("/pymp-12345678/listener-12345678")

#: The host's service sockets and, on Linux, often the resolver's file.
_RUN_DIR = "/run"
_RESOLV_CONF = "/etc/resolv.conf"

#: ``_CS_DARWIN_USER_TEMP_DIR``: Python's ``confstr`` has no name for it.
_DARWIN_USER_TEMP_DIR = 65537

#: A service's terminals on macOS: the extension limits them to those it opened, so another program's stays closed. The
#: read is named on its own, or ``MACOS_OWN_TERMINAL_RULE`` would beat it.
_MACOS_TERMINAL_RULES = (
    "(allow pseudo-tty)",
    '(allow file-read* file-write* file-ioctl (literal "/dev/ptmx"))',
    "(allow file-read* file-read-data file-write* file-ioctl "
    '(require-all (regex #"^/dev/ttys[0-9]+$") (extension "com.apple.sandbox.pty")))',
)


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
    #: Read-only roots under the home that a command reaches at run time past its PATH dir (an interpreter's libraries,
    #: a shim's toolchain, a pipx venv); without them the home deny kills it. Never writable. Known roots only:
    #: ``~/.cargo`` (credentials), ``~/.ssh``, the primer home and the config are never roots.
    toolchain_roots: tuple[Path, ...]
    level: ExecIsolation
    #: ``bwrap``'s full path, found along the server's own PATH at boot.
    bwrap: str = "/usr/bin/bwrap"
    #: Folders neither read nor written, wherever they are. A workspace inside one keeps its own.
    hidden_dirs: tuple[Path, ...] = ()
    #: Close the shared temp folders too: a command has its own.
    private_tmp: bool = False
    #: Closed like ``user_home``: the account's home and primer's, resolved.
    other_homes: tuple[Path, ...] = ()
    #: The config files the server read besides the default one, the key it serves https with and every file that can hold
    #: the encryption key: closed like ``config_path``.
    config_files: tuple[Path, ...] = ()


@dataclass(frozen=True)
class ServiceAccess:
    """What a program that serves a workspace needs beyond a command."""

    #: The one loopback port it may listen on (macOS; Linux shares the network).
    port: int
    #: Read and execute: its interpreter and packages (:func:`own_python_roots`).
    read_roots: tuple[Path, ...] = ()


def own_python_roots() -> tuple[Path, ...]:
    """Where this interpreter and ``primer_runtime`` are: what a runtime started with it reads."""
    package = Path(importlib.util.find_spec("primer_runtime").origin).parent
    return (Path(sys.executable), Path(sys.prefix), Path(sys.base_prefix), package.parent)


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
    """Whether this template's commands run in the sandbox: the stored template decides, and only an admin's
    ``privileged`` mark unwraps them.

    A missing or non-local template is confined. Without an installed policy (boot wiring) nothing is.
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
    """The sandbox this host can provide, found with ``shutil.which`` and a capability probe rather than assumed."""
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


def _account_home() -> Path | None:
    """The home the password database gives the server's user, if it gives one."""
    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except (ImportError, KeyError, OSError, RuntimeError):
        return None


def _closable(folders: tuple[Path, ...]) -> list[Path]:
    """``folders``, each once, without any that holds a system folder."""
    system = [Path(name).resolve() for name in _SYSTEM_FOLDERS]
    return [f for f in dict.fromkeys(folders) if not any(kept.is_relative_to(f) for kept in system)]


def _homes(policy: ConfinePolicy) -> list[Path]:
    """The homes a command may not open: $HOME, the account's and primer's."""
    return _closable((policy.user_home, *policy.other_homes))


def holds(folder: Path, path: Path) -> bool:
    """Is ``path`` the folder, or inside it? The disk is asked too: it may take a name in any letter case."""
    if path.is_relative_to(folder):
        return True
    try:
        wanted = folder.stat()
    except OSError:
        return False
    for above in (path, *path.parents):
        with contextlib.suppress(OSError):
            if os.path.samestat(above.stat(), wanted):
                return True
    return False


def closed_homes() -> list[Path]:
    """This user's homes that a sandboxed command may not open: $HOME and the account's, where they can be closed."""
    account = _account_home()
    return _closable((Path.home().resolve(), *([account] if account else [])))


def _below(path: Path, folders: list[Path]) -> bool:
    return any(holds(folder, path) for folder in folders)


def _outermost(folders: list[Path]) -> list[Path]:
    # By name on purpose: two names for one folder are both kept, so neither is left out of the rules.
    return [f for f in folders if not any(f != other and f.is_relative_to(other) for other in folders)]


def _denied_files(policy: ConfinePolicy) -> list[Path]:
    """The server's own files: its config and key files, and its database with what SQLite keeps beside it. Resolved for
    every command: a mounted secret is a link that moves when the mount is updated.
    """
    database = [] if policy.db_file is None else [
        policy.db_file, *(Path(f"{policy.db_file}{end}") for end in _DB_JOURNALS)
    ]
    return [path.resolve() for path in (policy.config_path, *policy.config_files, *database) if path is not None]


def _local_bin_symlink_roots(user_home: Path, homes: list[Path]) -> list[Path]:
    """What the ``~/.local/bin`` links of ``user_home`` expose (without this, a link into a closed home is "command not
    found").

    Only a program (a file this user may execute) is exposed: with its folder where folders hold programs and no home (a
    ``bin``, or a tool's own folder below ``~/.local``), alone anywhere else. Targets outside every home are already
    readable.
    """
    local_bin = user_home / ".local" / "bin"
    try:
        entries = sorted(local_bin.iterdir())
    except OSError:
        return []
    roots: list[Path] = []
    for entry in entries:
        if not entry.is_symlink():
            continue
        try:
            target = entry.resolve()
        except (OSError, RuntimeError):  # a link loop: nothing can run from it
            continue
        owner = max((h for h in homes if target.is_relative_to(h)), key=lambda h: len(h.parts), default=None)
        if owner is None:
            continue
        parts = target.relative_to(owner).parts
        if len(parts) >= 4 and parts[:3] == (".local", "pipx", "venvs"):
            roots.append(
                (owner / ".local" / "pipx" / "venvs" / parts[3]).resolve()
            )
        elif len(parts) >= 4 and parts[:3] == (".local", "share", "uv"):
            continue
        elif not (target.is_file() and os.access(target, os.X_OK)):
            continue  # not a program
        elif (target.parent.name == "bin" or (len(parts) >= 4 and parts[0] == ".local")) and not any(
            h.is_relative_to(target.parent) for h in homes
        ):
            roots.append(target.parent)
        else:
            roots.append(target)
    return roots


def build_policy(config: AppConfig) -> ConfinePolicy:
    """The boot-time policy from the config and the platform."""
    from primer.secret.encryption_key import key_files  # here: this module needs ``primer.api`` for types only

    # Resolved: the sandbox matches a rule against the real path, so a rule naming a
    # link to a file or folder would close nothing.
    user_home = Path.home().resolve()
    primer_home = Path(config.home_dir).expanduser()
    config_path = _DEFAULT_CONFIG_YAML.expanduser().resolve()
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
        try:
            resolved = Path(entry).expanduser().resolve()
        except RuntimeError:  # a link loop: nothing can run from it
            continue
        if resolved.is_dir() and resolved not in toolchains:
            toolchains.append(resolved)
    # Home-installed toolchains reached at run time: uv pythons (venvs link into one, its lib/ beside), pyenv builds and
    # rustup toolchains (the ~/.cargo/bin shims exec into them; ~/.cargo itself is never a root, it can hold
    # credentials).
    account = _account_home()
    others = tuple(path for path in (account, primer_home.resolve()) if path is not None)
    homes = _closable((user_home, *others))
    # The user's own tools are under $HOME, or under the account's home when HOME is another folder.
    owners = dict.fromkeys(path for path in (user_home, account) if path is not None)
    toolchain_roots: list[Path] = []
    for owner in owners:
        for candidate in (
            owner / ".local" / "share" / "uv",
            owner / ".pyenv" / "versions",
            owner / ".rustup",
        ):
            if os.path.isdir(candidate):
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
    # pipx: a ~/.local/bin link into a closed home re-allows the tool's own install directory read-only, never the tree
    # around it.
    for owner in owners:
        for root in _local_bin_symlink_roots(owner, homes):
            if not any(root.is_relative_to(seen) for seen in toolchain_roots):
                toolchain_roots.append(root)
    # A home and what lies above it are never a toolchain, whatever PATH
    # names: allowing one would open the home again.
    toolchains = [folder for folder in toolchains if not any(holds(folder, h) for h in homes)]
    toolchain_roots = [root for root in toolchain_roots if not any(holds(root, h) for h in homes)]
    return ConfinePolicy(
        user_home=user_home,
        primer_home=primer_home,
        config_path=config_path if config_path.is_file() else None,
        db_file=db_file.expanduser().resolve() if db_file is not None else None,
        loopback_ports=tuple(ports),
        toolchain_dirs=tuple(toolchains),
        toolchain_roots=tuple(toolchain_roots),
        level=_detect_level(),
        bwrap=os.path.abspath(shutil.which("bwrap") or "/usr/bin/bwrap"),
        other_homes=others,
        config_files=(
            *config._config_files, *([config.tls_key_file] if config.tls_key_file is not None else []),
            *key_files(config),
        ),
    )


def _quoted(path: Path | str) -> str:
    """``path`` as a seatbelt string. A quote or a backslash would end the string
    early, so such a path is refused."""
    text = str(path)
    if '"' in text or "\\" in text:
        raise ExecUnavailable(
            "this workspace cannot be sandboxed: a path it needs holds a quote or a backslash"
        )
    return f'"{text}"'


def _user_folder(base: Path) -> Path:
    return base / f"primer-{os.getuid()}"


def state_folders(root: Path, state_path: str) -> list[Path]:
    """The folders from ``root`` down to the state folder, outermost first."""
    parts = Path(state_path.replace("\\", "/")).parts
    return [root.joinpath(*parts[: depth + 1]) for depth in range(len(parts))]


def _state_git_dir(root: Path, state_path: str) -> Path:
    return root.joinpath(state_path.replace("\\", "/"), ".git")


def _refuse_unsafe_root(root: Path, policy: ConfinePolicy, state_path: str) -> None:
    """``root`` must be the workspace's real folder, as the server made or found it.

    It is taken as it is and never resolved again.
    """
    absolute = Path(os.path.abspath(root))
    refused = "this workspace cannot be sandboxed: "
    if os.path.realpath(root) != str(absolute):
        raise ExecUnavailable(refused + "its folder is reached through a link")
    if any(holds(absolute, kept.resolve()) for kept in (*_homes(policy), policy.primer_home)):
        raise ExecUnavailable(refused + "its folder holds the server user's home or primer's own folder")
    for folder in (*state_folders(absolute, state_path), _state_git_dir(absolute, state_path)):
        if os.path.lexists(folder) and (folder.is_symlink() or not folder.is_dir()):
            raise ExecUnavailable(refused + "its state folder is not a real folder")


def _slot(root: Path) -> str:
    return hashlib.sha256(os.fsencode(root.resolve())).hexdigest()[:12]


def _temp_outside(root: Path) -> Path:
    """The part of a workspace's temp folder that lives outside its root: on
    Linux the folder mounted as ``/tmp`` (a command cannot replace it), on macOS
    the short link to ``.tmp/tmp``."""
    base = _MACOS_LINK_BASE if sys.platform == "darwin" else Path(tempfile.gettempdir()).resolve()
    return _user_folder(base) / _slot(root)


def _own_folder(folder: Path) -> Path:
    """``folder``, made for this user alone. Anything else found there is refused."""
    with contextlib.suppress(FileExistsError):
        folder.mkdir(mode=0o700)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ExecUnavailable(
            f"this workspace cannot be sandboxed: {folder} is not a private folder of the server's user"
        )
    return folder


def _fits(folder: Path) -> bool:
    return len(os.fsencode(folder)) + _SOCKET_NAME_ROOM <= _SOCKET_PATH_MAX


def _sandbox_tmpdir(root: Path, policy: ConfinePolicy) -> str:
    """TMPDIR as a confined command sees it."""
    if policy.level is ExecIsolation.BWRAP:
        return "/tmp"
    own = root.resolve() / ".tmp" / "tmp"
    return str(own if _fits(own) else _temp_outside(root))


def _make_own(root: Path, folder: str) -> None:
    """A folder of the server's own below the root: a link left in its place is removed, never followed."""
    rooted.drop_link(root, folder)
    rooted.makedirs(root, folder)


def prepare_workspace(root: Path, policy: ConfinePolicy) -> None:
    """Make what a confined command expects to exist: its HOME and its temp folder."""
    _make_own(root, ".tmp")
    _make_own(root, ".tmp/home")
    outside = _temp_outside(root)
    if policy.level is ExecIsolation.BWRAP:
        _own_folder(outside.parent)
        _own_folder(outside)
        return
    own = root.resolve() / ".tmp" / "tmp"
    _make_own(root, ".tmp/tmp")
    if _fits(own):
        return
    _own_folder(outside.parent)
    # Made beside it and renamed over it: a link pointing elsewhere is replaced,
    # never followed, and two commands starting at once do not collide.
    fresh = outside.with_name(f"{outside.name}.{os.getpid()}.{threading.get_ident()}")
    fresh.unlink(missing_ok=True)
    fresh.symlink_to(own)
    os.replace(fresh, outside)


def workspace_temp_paths(root: Path) -> list[Path]:
    """What a workspace's temp folder may have outside its root."""
    return [_temp_outside(root)] if hasattr(os, "getuid") else []


def discard_workspace_temp(root: Path) -> None:
    """Remove what :func:`workspace_temp_paths` names; call it with the workspace."""
    for path in workspace_temp_paths(root):
        if path.is_symlink():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path, ignore_errors=True)


def _shared_temp_folders() -> list[Path]:
    """The temp folders a ``private_tmp`` command does not share. Linux gives each command its own ``/tmp``."""
    if sys.platform == "darwin":
        names = [tempfile.gettempdir(), os.confstr(_DARWIN_USER_TEMP_DIR), "/private/tmp", "/private/var/tmp"]
        return [Path(name).resolve() for name in names if name]
    names = [tempfile.gettempdir(), "/var/tmp"]
    folders = [Path(name).resolve() for name in names]
    return [folder for folder in folders if folder.is_dir() and not folder.is_relative_to("/tmp")]


def _hidden_folders(policy: ConfinePolicy) -> list[Path]:
    """The policy's hidden folders, resolved. Each must be a folder."""
    hidden = list(dict.fromkeys(Path(folder).resolve() for folder in policy.hidden_dirs))
    for folder in hidden:
        if not folder.is_dir():
            raise ExecUnavailable(f"this workspace cannot be sandboxed: {folder}, to be hidden, is not a folder")
    return hidden


def _closed_folders(policy: ConfinePolicy) -> list[Path]:
    """What a confined program may not open, apart from the home: outermost first."""
    shared = _shared_temp_folders() if policy.private_tmp else []
    return sorted(dict.fromkeys([*shared, *_hidden_folders(policy)]), key=lambda f: len(f.parts))


def _refuse_opening_what_is_closed(root: Path, policy: ConfinePolicy, service: ServiceAccess | None) -> None:
    """A rule that opens the workspace or a read root comes after the closing ones, so it must not hold one."""
    root = root.resolve()
    hidden = _hidden_folders(policy)
    refused = "this workspace cannot be sandboxed: "
    if any(holds(root, folder) for folder in hidden):
        raise ExecUnavailable(refused + "a folder to hide lies inside it")
    closed = [*_homes(policy), *_closed_folders(policy)]
    for allowed in service.read_roots if service else ():
        real = allowed.resolve()
        if any(holds(real, folder) for folder in closed):
            raise ExecUnavailable(refused + f"reading {allowed} would open a folder that must stay closed")


def _links_to(path: Path) -> list[Path]:
    """Every link a lookup of ``path`` passes through."""
    links: list[Path] = []
    seen: set[Path] = set()
    todo = [Path(os.path.abspath(path))]
    while todo:
        current = todo.pop()
        for part in (*reversed(current.parents), current):
            if part in seen:
                continue
            seen.add(part)
            if os.path.islink(part):
                links.append(part)
                todo.append(Path(os.path.normpath(part.parent / os.readlink(part))))
    return links


def _macos_closing_rules(root: Path, policy: ConfinePolicy, service: ServiceAccess | None) -> list[str]:
    """Close the hidden and shared temp folders, then reopen the workspace and a service's read roots."""
    closed = _closed_folders(policy)
    rules = []
    for folder in closed:
        rules.append(f"(deny file-read* (subpath {_quoted(folder)}))")
        rules.append(f"(deny file-write* (subpath {_quoted(folder)}))")
    if closed:
        rules.append(f"(allow file-read* (subpath {_quoted(root)}))")
        rules.append(f"(allow file-write* (subpath {_quoted(root)}))")
    kept = [root]
    if policy.private_tmp and not _fits(root / ".tmp" / "tmp"):
        link = _temp_outside(root)
        rules.append(f"(allow file-read* (literal {_quoted(link)}))")
        kept.append(link)
    for allowed in service.read_roots if service else ():
        kept += [allowed, allowed.resolve(), *_links_to(allowed)]
    # A lookup needs to see each folder above what is open: without it ``cd``, ``git init`` and the start of a
    # framework Python fail.
    under = [*_homes(policy), *closed]
    above = dict.fromkeys(a for path in kept for a in path.parents if any(a.is_relative_to(f) for f in under))
    rules += [f"(allow file-read-metadata (literal {_quoted(folder)}))" for folder in above]
    if service is None:
        return rules
    rules.append(f'(allow network-inbound (local tcp "localhost:{service.port}"))')
    rules += _MACOS_TERMINAL_RULES
    for allowed in service.read_roots:
        rules.append(f"(allow file-read* (subpath {_quoted(allowed.resolve())}))")
        rules += [f"(allow file-read* (literal {_quoted(link)}))" for link in _links_to(allowed)]
    return rules


def _macos_profile(
    root: Path, policy: ConfinePolicy, state_path: str, service: ServiceAccess | None = None
) -> str:
    """A seatbelt profile for one workspace root. Seatbelt takes the LAST match, so the order is load-bearing.

    The home deny comes before the workspace and toolchain allows (a root under the home would be unreadable), and the
    config and DB denies last. Unix sockets: connect only inside the workspace and to name lookup, bind only inside the
    workspace. Nothing that is a socket, folder or link in the server's temp folder is renamed, moved or removed. The
    system temp lookup is refused, so ``mktemp`` falls back to TMPDIR.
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
        # Broad read: without it the dynamic loader cannot read its own libraries and the command aborts at start.
        "(allow file-read*)",
        hardening.MACOS_OWN_TERMINAL_RULE,
        f'(allow file-write* (literal "{_DEV_NULL}"))',
        "(allow network-outbound)",
    ]
    for port in policy.loopback_ports:
        # The localhost host form is the only per-port deny seatbelt
        # accepts (IP literals are rejected), and it blocks 127.0.0.1.
        rules.append(
            f'(deny network-outbound (remote tcp "localhost:{port}"))'
        )
    # -- Unix sockets: the workspace's own, and name lookup --
    own_sockets = f"(subpath {_quoted(root)})"
    rules.append("(deny network-outbound (remote unix-socket))")
    rules.append(f"(allow network-outbound (remote unix-socket {own_sockets}))")
    rules.append(f'(allow network-outbound (remote unix-socket (path-literal "{_MACOS_RESOLVER_SOCKET}")))')
    rules.append(f"(allow network-bind (local unix-socket {own_sockets}))")
    # -- the server's temp folder, before the home deny: a closed home inside it stays closed --
    rules.append(f"(allow file-read* (subpath {_quoted(tmpdir)}))")
    rules.append(f"(allow file-write* (subpath {_quoted(tmpdir)}))")
    # -- the home deny --
    for home in _outermost(_homes(policy)):
        rules.append(f"(deny file-read* (subpath {_quoted(home)}))")
        rules.append(f"(deny file-write* (subpath {_quoted(home)}))")
    # Home-installed toolchains (ConfinePolicy.toolchain_roots), read-only, over the home deny.
    for toolchain_root in policy.toolchain_roots:
        rules.append(f"(allow file-read* (subpath {_quoted(toolchain_root)}))")
        rules.append(f"(allow process-exec (subpath {_quoted(toolchain_root)}))")
    # -- the workspace allows, after the deny --
    rules.append(f"(allow file-read* (subpath {_quoted(root)}))")
    rules.append(f"(allow file-write* (subpath {_quoted(root)}))")
    rules.append(f"(allow file-read* (subpath {_quoted(workspace_home)}))")
    rules.append(f"(allow file-write* (subpath {_quoted(workspace_home)}))")
    toolchains = [toolchain.resolve() for toolchain in policy.toolchain_dirs]
    rules += [f"(allow file-read* (subpath {_quoted(toolchain)}))" for toolchain in toolchains]
    # A lookup has to see each folder above the workspace and above an opened tool folder, or ``cd``, ``git init`` and
    # the start of a framework Python (python.org's, Homebrew's) fail: seen, not listed.
    homes = _homes(policy)
    opened = (root, *policy.toolchain_roots, *toolchains)
    above = dict.fromkeys(folder for path in opened for folder in path.parents if _below(folder, homes))
    rules += [f"(allow file-read-metadata (literal {_quoted(folder)}))" for folder in above]
    # -- what is in the shared temp folder stays there; the workspace's own moves freely --
    in_tmp = f"(subpath {_quoted(tmpdir)})"
    rules.append(f"(deny file-write-unlink (require-all {in_tmp} (vnode-type SOCKET)))")
    rules.append(f"(deny file-write-unlink (require-all {in_tmp} (vnode-type DIRECTORY)))")
    rules.append(f"(deny file-write-unlink (require-all {in_tmp} (vnode-type SYMLINK)))")
    rules.append(f"(allow file-write-unlink (subpath {_quoted(root)}))")
    # The links to the workspaces' temp folders are the server's.
    if sys.platform == "darwin":
        rules.append(f"(deny file-write* (subpath {_quoted(_user_folder(_MACOS_LINK_BASE))}))")
    if service is not None or policy.hidden_dirs or policy.private_tmp:
        rules += _macos_closing_rules(root, policy, service)
    # -- the folder and the state repo the server runs git in --
    for folder in (root, *state_folders(root, state_path)):
        rules.append(f"(deny file-write-unlink (literal {_quoted(folder)}))")
    # Removing and renaming named on its own: the allow above for this root names it, and a named rule beats ``file-write*``.
    if service is None:  # a service runs git itself, in here
        git_dir = f"(subpath {_quoted(_state_git_dir(root, state_path))})"
        rules.append(f"(deny file-write* {git_dir})")
        rules.append(f"(deny file-write-unlink {git_dir})")
    # -- the denied files, wherever they live --
    for denied in _denied_files(policy):
        rules.append(f"(deny file-read* (literal {_quoted(denied)}))")
        rules.append(f"(deny file-write* (literal {_quoted(denied)}))")
    return "".join(rules)


def _bwrap_read_roots(root: Path, policy: ConfinePolicy, service: ServiceAccess) -> list[str]:
    """Bind a service's read roots, and make again the links on the way to them that a tmpfs covers."""
    real = [allowed.resolve() for allowed in service.read_roots]
    argv = [word for folder in real for word in ("--ro-bind", str(folder), str(folder))]
    bound = [*real, *(p.resolve() for p in (*policy.toolchain_dirs, *policy.toolchain_roots)), root]
    covered = [Path("/tmp"), *_homes(policy), *_closed_folders(policy)]
    links = {link for allowed in service.read_roots for link in _links_to(allowed)}
    for link in sorted(links, key=lambda p: len(p.parts)):
        if any(link.is_relative_to(f) for f in covered) and not any(link.is_relative_to(f) for f in bound):
            argv += ["--symlink", os.readlink(link), str(link)]
    return argv


def _bwrap_argv(
    root: Path, policy: ConfinePolicy, state_path: str, service: ServiceAccess | None = None
) -> list[str]:
    """A bwrap command line for one workspace root: what is not mounted is not there, and later mounts cover earlier
    ones.

    The host root is read-only, ``/run`` and the home are under a tmpfs, ``/tmp`` is the workspace's own folder; then
    the toolchains (read-only) and the root (read-write) are bound back, and a hidden folder is made read-only after
    that. Config and DB files outside the closed homes are covered with ``/dev/null``. bwrap limits mounts only, as they
    are at start: it filters no connections, and the network stays shared.
    """
    root = root.resolve()
    argv = [
        policy.bwrap,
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
        _RUN_DIR,
    ]
    # Without the resolver's file no name can be looked up.
    resolver = os.path.realpath(_RESOLV_CONF)
    if resolver.startswith(_RUN_DIR + "/") and os.path.isfile(resolver):
        argv += ["--ro-bind", resolver, resolver]
    # Before the binds below: the home or the root may lie under /tmp.
    argv += ["--bind", str(_temp_outside(root)), "/tmp"]
    closed = _outermost(_homes(policy))
    for home in closed:
        if os.path.isdir(home):  # else there is nothing to mount over
            argv += ["--tmpfs", str(home)]
    for toolchain in policy.toolchain_dirs:
        toolchain = toolchain.resolve()
        argv += ["--ro-bind", str(toolchain), str(toolchain)]
    # Home-installed toolchains, read-only, over the home tmpfs.
    for toolchain_root in policy.toolchain_roots:
        toolchain_root = toolchain_root.resolve()
        argv += ["--ro-bind", str(toolchain_root), str(toolchain_root)]
    hidden = _hidden_folders(policy)
    for folder in _closed_folders(policy):
        argv += ["--tmpfs", str(folder)]
    if service is not None:
        argv += _bwrap_read_roots(root, policy, service)
    argv += ["--bind", str(root), str(root)]
    # A mount point cannot be renamed or removed: the state folder, and those above it, stay put.
    for folder in state_folders(root, state_path):
        argv += ["--bind-try", str(folder), str(folder)]
    if service is None:  # a service runs git itself, in here
        git_dir = str(_state_git_dir(root, state_path))
        argv += ["--ro-bind-try", git_dir, git_dir]
    # A single file is hidden by mounting /dev/null over it. Under a closed home it is gone already, unless a
    # toolchain, a read root or the workspace opens that place again.
    opened = [root, *policy.toolchain_dirs, *policy.toolchain_roots]
    opened += [allowed.resolve() for allowed in (service.read_roots if service else ())]
    # Below /tmp, /run or a closed folder it is out of sight already, and a mount there would leave an empty file.
    gone = [Path("/tmp"), Path(_RUN_DIR), *closed, *_closed_folders(policy)]
    for denied in _denied_files(policy):
        if os.path.isfile(denied) and (not _below(denied, gone) or _below(denied, opened)):
            argv += ["--ro-bind", "/dev/null", str(denied)]
    for folder in hidden:
        argv += ["--remount-ro", str(folder)]
    return argv


def confine(
    command: list[str] | str,
    *,
    workspace_root: Path,
    policy: ConfinePolicy,
    shell: bool,
    state_path: str = ".state",
    env: Mapping[str, str] | None = None,
    service: ServiceAccess | None = None,
) -> list[str]:
    """Wrap a workspace command in the platform sandbox. ``shell`` must match ``command``: True for a shell string,
    False for an argv.

    ``workspace_root`` is the workspace's real folder, ``env`` the command's env before :func:`confined_env`,
    ``service`` the serving program's. Raises :class:`ExecUnavailable` when there is no sandbox or the folder cannot be
    sandboxed safely; a privileged policy returns it unwrapped.
    """
    if isinstance(command, str) != shell:
        shape = "a shell string" if isinstance(command, str) else "an argv"
        raise TypeError(f"shell={shell!r} does not match the command shape ({shape})")
    if policy.level is ExecIsolation.UNAVAILABLE:
        raise ExecUnavailable(EXEC_UNAVAILABLE_FIX)
    argv = ["/bin/sh", "-c", command] if shell else list(command)
    if policy.level is ExecIsolation.PRIVILEGED:
        return argv
    _refuse_unsafe_root(workspace_root, policy, state_path)
    if service is not None or policy.hidden_dirs or policy.private_tmp:
        _refuse_opening_what_is_closed(workspace_root, policy, service)
    if policy.level is ExecIsolation.SANDBOX_EXEC:
        profile = _macos_profile(workspace_root, policy, state_path, service)
        return [hardening.MACOS_SANDBOX_EXEC, "-p", profile] + argv
    if policy.level is ExecIsolation.BWRAP:
        inside = [word for name, value in (env or {}).items() if name.startswith(_LOADER_PREFIXES)
                  for word in ("--setenv", name, value)]
        return _bwrap_argv(workspace_root, policy, state_path, service) + inside + argv
    return argv


def confined_env(
    env: dict[str, str], *, workspace_root: Path, policy: ConfinePolicy,
) -> dict[str, str]:
    """The command env with HOME and TMPDIR (and ``TMP``, ``TEMP`` if set) set to the workspace's own.

    Applied after the template env merge, so a template cannot bring the real HOME back. ``RUSTUP_HOME`` and
    ``PYENV_ROOT`` point at the real trees when those are toolchain roots (read-only is enough to run); ``CARGO_HOME``
    is never set, because ``~/.cargo`` stays denied.
    """
    # The env the sandbox program itself starts with, so without the loader settings.
    out = {name: value for name, value in env.items() if not name.startswith(_LOADER_PREFIXES)}
    out["HOME"] = str(workspace_root / ".tmp" / "home")
    out["TMPDIR"] = _sandbox_tmpdir(workspace_root, policy)
    for name in ("TMP", "TEMP"):
        if name in out:
            out[name] = out["TMPDIR"]
    for home in (*policy.other_homes, policy.user_home):  # $HOME's own wins
        if home / ".rustup" in policy.toolchain_roots:
            out["RUSTUP_HOME"] = str(home / ".rustup")
        if home / ".pyenv" / "versions" in policy.toolchain_roots:
            out["PYENV_ROOT"] = str(home / ".pyenv")
    return out
