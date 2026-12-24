"""Local workspaces: one confined ``primer_runtime.server`` per workspace, on a loopback port (spec 5.7).

The workspace is the folder ``<root>/<id>``. ``local/<id>.json`` in the runner's folder keeps what the record does
not hold: whether the template was privileged, and the subprocess deadline. A sandboxed workspace can neither read
nor write it. Nothing secret is on disk: a token lives in this process and in its runtime's.

A runtime starts at the first use and again after it ended. The sandbox hides the runner's own folder and the other
workspaces, gives the runtime its own temp folder, one port and its own terminals, and closes the rest as for a
local workspace on a server.

Windows has no sandbox: it takes privileged templates only, its commands run in Git's ``sh``, and its folders are
inside the user's own profile.
"""

from __future__ import annotations

import asyncio
import functools
import importlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlsplit

from primer.api.config import AppConfig
from primer.model.except_ import ConfigError, NotFoundError
from primer.model.runner import CreateResult
from primer.runner import policy
from primer.runner.local_runtime import RunningRuntime, free_port, start_runtime, stop_runtime
from primer.runner.policy import NOT_SUPPORTED, KindUnavailable, PolicyRefusal
from primer.runner.policy_local import check_local_template
from primer.runner.settings import RunnerSettings, _is_loopback_host
from primer.workspace.local import rooted
from primer.workspace.local.confine import (
    ConfinePolicy,
    ExecIsolation,
    ExecUnavailable,
    ServiceAccess,
    build_policy,
    confine,
    confined_env,
    discard_workspace_temp,
    own_python_roots,
    prepare_workspace,
)
from primer.workspace.local.tools._common import _curated_subprocess_env

if TYPE_CHECKING:
    from primer.model.runner import CreateParams
    from primer.model.workspace import WorkspaceResourceOverrides, WorkspaceTemplate
    from primer.runner.workspaces import WorkspaceRecord

log = logging.getLogger(__name__)

_SWITCHED_OFF = "Switched off by the owner of this machine (local.enabled)"
_NO_PRIVILEGED = "This machine does not allow privileged workspaces (local.allow_privileged)"
_NO_SANDBOX = (
    "This machine has no working sandbox. Set one up (bubblewrap with user namespaces on Linux, sandbox-exec on "
    "macOS), or allow privileged workspaces (local.allow_privileged)"
)
_NO_SANDBOX_WINDOWS = (
    "Local workspaces on Windows have no sandbox: allow privileged workspaces (local.allow_privileged)"
)
_PRIVILEGED_ONLY = "privileged templates only"
_ROOT_OUTSIDE = "The workspaces folder must be inside your user folder on Windows, so that only you can read it (root)"
_NO_GIT = (
    "Local workspaces need Git for Windows: install it from https://gitforwindows.org, "
    "then start the runner again"
)
_GIT_BROKEN = "Git for Windows did not run a command here; repair or reinstall it, then start the runner again"
_REMOVE_WAIT_S = 5.0
_STOPPING = "This machine is stopping"
_NOT_REMOVED = "The workspace could not be removed completely"
_NO_RUNTIME = "This machine cannot run local workspaces: the primer-runtime package cannot be imported"
_CANNOT_SANDBOX = "This machine cannot sandbox this workspace now; the runner's log says why"
_TRIAL_S = 30.0
_DEFAULT_PORTS = {"http": 80, "https": 443}
_BOOT = (
    "import runpy, sys; sys.path.append(sys.argv.pop(1)); "
    "runpy.run_module('primer_runtime.server', run_name='__main__')"
)
_IMPORTS = "import sys; sys.path.append(sys.argv[1]); import primer_runtime.server"


def _python(*args: str) -> list[str]:
    """This interpreter, isolated (``-I``): no ``PYTHON*`` settings, no working folder and no user site on the import
    path. A runtime's HOME is inside its workspace, so its user site is the workspace's to write."""
    return [sys.executable, "-I", *args]


def _supported() -> bool:
    return sys.platform in ("darwin", "win32") or sys.platform.startswith("linux")


def _no_sandbox() -> str:
    return _NO_SANDBOX_WINDOWS if policy.WINDOWS else _NO_SANDBOX


def _runtime_packages() -> str | None:
    """Where ``primer_runtime`` is, for a runtime started without this process's ``PYTHONPATH``; None when it
    cannot be imported (not installed, or something it needs is not)."""
    try:
        server = importlib.import_module("primer_runtime.server")
    except ImportError:
        return None
    return str(Path(server.__file__).parent.parent)


def _prepare_root(path: Path) -> tuple[Path | None, str | None]:
    """The workspaces folder, resolved once, or why this machine cannot use it."""
    if policy.outside_own_profile(path):
        return None, _ROOT_OUTSIDE
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        root = path.resolve(strict=True)
        info = root.stat()
    except OSError as exc:
        return None, f"This machine cannot use its workspaces folder: {type(exc).__name__} (root)"
    if not policy.WINDOWS and (info.st_uid != os.getuid() or info.st_mode & 0o022):
        return None, "The workspaces folder must belong to the runner's user and not be writable by others (root)"
    return root, None


def _require_own_folder(folder: Path) -> None:
    info = folder.lstat()
    # Windows has no owner ids. A junction there, like a link, is not the folder that create() made.
    taken = os.path.isjunction(folder) if policy.WINDOWS else info.st_uid != os.getuid()
    if not stat.S_ISDIR(info.st_mode) or taken:
        raise ConfigError("The workspace's folder is no longer a folder of the runner's user (root)")


def _shell_problem() -> str | None:
    """Why this Windows machine cannot run a workspace's commands, None when Git's ``sh`` runs one."""
    from primer_runtime import winjob  # asked on Windows only, after primer_runtime was found to import
    from primer_runtime.ops import OpError

    try:
        sh = winjob.find_sh()
        if sh is None:
            return _NO_GIT
        subprocess.run(
            [sh, "-c", "true"], stdin=subprocess.DEVNULL, capture_output=True, timeout=_TRIAL_S, check=True
        )
    except (OpError, OSError, subprocess.SubprocessError) as exc:
        log.warning("Git's sh did not run a command: %s", type(exc).__name__)
        return _GIT_BROKEN
    return None


def _machine_policy(settings: RunnerSettings, root: Path, folder: Path) -> ConfinePolicy:
    """A local workspace's policy on a server, plus: the runner's folder and the other workspaces are hidden, the
    temp folder is its own, and the only port it may not reach is primer's, when primer runs on this machine."""
    primer = urlsplit(settings.primer_url)
    own = (primer.port or _DEFAULT_PORTS[primer.scheme],) if _is_loopback_host(primer.hostname) else ()
    hidden = tuple(path for path in (root, folder) if path.is_dir())
    policy = build_policy(AppConfig.model_construct())
    return replace(policy, loopback_ports=own, hidden_dirs=hidden, private_tmp=True)


def _tried(policy: ConfinePolicy, root: Path, packages: str) -> ExecIsolation:
    """The isolation this machine really gives: the sandbox is started once, importing the runtime."""
    if policy.level is ExecIsolation.UNAVAILABLE:
        return policy.level
    with tempfile.TemporaryDirectory(prefix=".trial-", dir=root) as name:
        folder = Path(name)
        try:
            prepare_workspace(folder, policy)
            argv = confine(
                _python("-c", _IMPORTS, packages), workspace_root=folder, policy=policy,
                shell=False, service=ServiceAccess(free_port(), own_python_roots()),
            )
            env = confined_env(_curated_subprocess_env(), workspace_root=folder, policy=policy)
            subprocess.run(argv, cwd=folder, env=env, capture_output=True, timeout=_TRIAL_S, check=True)
        except subprocess.CalledProcessError as exc:
            log.warning("the sandbox does not work here: %s", exc.stderr.decode(errors="replace")[-500:])
            return ExecIsolation.UNAVAILABLE
        except (ExecUnavailable, OSError, subprocess.TimeoutExpired) as exc:
            log.warning("the sandbox does not work here: %s", type(exc).__name__)
            return ExecIsolation.UNAVAILABLE
        finally:
            discard_workspace_temp(folder)
    return policy.level


class _Kept(NamedTuple):
    """What ``create`` kept of a workspace. The defaults are what a missing note means: sandboxed."""

    privileged: bool = False
    deadline: float | None = None


def _note(workspace_id: str) -> str:
    return f"local/{workspace_id}.json"


def _remove(root: Path, workspace_id: str) -> None:
    """Delete a workspace's folder and temp folder. A link in the folder's place goes itself, and no link below it
    is followed."""
    folder = root / workspace_id
    if policy.WINDOWS:
        _remove_on_windows(folder)
        return
    if not folder.is_symlink():
        discard_workspace_temp(folder)
    try:
        try:
            rooted.rmtree(root, workspace_id)
        except PermissionError:
            _allow_removal(folder)
            rooted.rmtree(root, workspace_id)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ConfigError(f"{_NOT_REMOVED}: {type(exc).__name__} (root)") from exc


def _remove_on_windows(folder: Path) -> None:
    """Delete a workspace's folder on Windows. A link or a junction in its place goes itself, and none below it is
    followed. A read-only mark is cleared (git marks its objects), and a file another program holds is waited for."""
    deadline = time.monotonic() + _REMOVE_WAIT_S
    while True:
        try:
            if folder.is_symlink() or os.path.isjunction(folder):
                folder.unlink()
            else:
                shutil.rmtree(folder, onexc=_make_writable)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if time.monotonic() >= deadline:
                at_top = not exc.filename or Path(exc.filename) == folder
                held = "the workspace folder" if at_top else os.path.relpath(exc.filename, folder)
                raise ConfigError(
                    f"{_NOT_REMOVED}: {held} could not be deleted; another program may have it open (root)"
                ) from exc
        time.sleep(0.1)


def _make_writable(function: Callable[[str], object], path: str, exc: BaseException) -> None:
    """``rmtree``'s handler on Windows: clear a read-only mark and try that delete once more, never through a link."""
    if (
        function not in (os.unlink, os.rmdir)
        or not isinstance(exc, PermissionError)
        or os.path.islink(path)
        or os.path.isjunction(path)
    ):
        raise exc
    os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) | stat.S_IWRITE)
    function(path)


def _allow_removal(top: Path) -> None:
    """Give the owner back the right to change every folder below *top*: a command may have taken it (some package
    caches are read-only), and such a folder cannot be emptied. Only the owner's own bits are added."""
    # Not through a link: a process still writing the workspace can put one where a folder was just seen, and this
    # runs outside the sandbox. Where chmod cannot be told that (Linux), no sandboxed process is left to do it
    # (bubblewrap's process namespace ends with the runtime), and a privileged one has the user's rights anyway.
    follow = os.chmod not in os.supports_follow_symlinks
    os.chmod(top, 0o700, follow_symlinks=follow)
    for _, folders, _, parent in os.fwalk(top):
        for name in folders:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode) and info.st_mode & 0o700 != 0o700:
                os.chmod(name, stat.S_IMODE(info.st_mode) | 0o700, dir_fd=parent, follow_symlinks=follow)


class LocalKindDriver:
    """The local kind: the workspaces folder, the machine's sandbox, and the runtimes running now."""

    def __init__(self, settings: RunnerSettings, *, folder: Path) -> None:
        """``folder`` is the runner's own (its key and settings), hidden from every workspace."""
        self._settings = settings
        self._notes = folder
        self._running: dict[str, RunningRuntime] = {}
        self._stopping = False
        self._root: Path | None = None
        self._problem: str | None = NOT_SUPPORTED
        self._policy: ConfinePolicy | None = None
        #: What the machine's report says (``ExecIsolation``), found once, here.
        self.sandbox = ExecIsolation.UNAVAILABLE
        self._packages = _runtime_packages()
        if _supported():
            self._root, self._problem = _prepare_root(settings.root)
        if self._root is not None and self._packages is None:
            self._problem = _NO_RUNTIME
        if self._root is not None and self._packages is not None:
            if policy.WINDOWS:  # no sandbox to build or to try there
                self._problem = _shell_problem()
            else:
                self._policy = _machine_policy(settings, self._root, folder)
                self.sandbox = _tried(self._policy, self._root, self._packages)
        #: What an available kind is limited to, for the machine's report.
        self.limit: str | None = _PRIVILEGED_ONLY if self.sandbox is ExecIsolation.UNAVAILABLE else None

    def __repr__(self) -> str:
        return f"LocalKindDriver(running={sorted(self._running)})"

    # -- policy -------------------------------------------------------------

    def check_policy(
        self, params: CreateParams, *, existing: int
    ) -> tuple[WorkspaceTemplate, WorkspaceResourceOverrides]:
        if not _supported():
            raise KindUnavailable(NOT_SUPPORTED)
        if self._problem:
            raise PolicyRefusal("local", self._problem)
        return check_local_template(
            self._settings, params, root=self._root, existing=existing,
            sandboxed=self.sandbox is not ExecIsolation.UNAVAILABLE,
        )

    def check_switch(self) -> None:
        if not self._settings.local.enabled:
            raise PolicyRefusal("local.enabled", _SWITCHED_OFF)

    async def available(self) -> str | None:
        if not _supported():
            return NOT_SUPPORTED
        if not self._settings.local.enabled:
            return _SWITCHED_OFF
        if self._problem:
            return self._problem
        if self.sandbox is ExecIsolation.UNAVAILABLE and not self._settings.local.allow_privileged:
            return _no_sandbox()
        return None

    # -- the folder ---------------------------------------------------------

    async def open_engine(self) -> None:
        """There is no engine."""

    async def place(self) -> str:
        """The workspaces folder, resolved."""
        if self._root is None:
            raise ConfigError(self._problem)
        return str(self._root)

    async def check_foreign(self, workspace_id: str) -> None:
        if os.path.lexists(self._folder_of(workspace_id)):
            raise PolicyRefusal(
                "root",
                f"the name {workspace_id} is already taken on this machine by something this runner did not make "
                "(root)",
            )

    async def resolve(self, workspace_id: str, record: WorkspaceRecord) -> WorkspaceRecord | None:
        return None if self._made_folder(workspace_id) is None else record

    async def create(
        self,
        workspace_id: str,
        params: CreateParams,
        *,
        checked: WorkspaceTemplate,
        sizes: WorkspaceResourceOverrides,
    ) -> CreateResult:
        """Make the folder. No process is started until the workspace is used."""
        folder = self._folder_of(workspace_id)
        try:
            folder.mkdir(mode=0o700, exist_ok=True)
        except OSError as exc:
            raise ConfigError(f"This machine could not make the folder: {type(exc).__name__} (root)") from exc
        _require_own_folder(folder)
        kept = _Kept(checked.backend.privileged, params.subprocess_timeout_seconds)
        rooted.write(self._notes, _note(workspace_id), json.dumps(kept._asdict()).encode(), mode=0o600)
        return CreateResult(instance_id=workspace_id, workspace_root=str(folder))

    async def confirm_gone(self, workspace_id: str) -> bool:
        running = self._running.get(workspace_id)
        return not os.path.lexists(self._folder_of(workspace_id)) and (running is None or not running.alive)

    async def destroy(self, workspace_id: str) -> None:
        folder = self._folder_of(workspace_id)
        await self._stop(workspace_id)
        await asyncio.to_thread(_remove, self._root, workspace_id)
        if os.path.lexists(folder):
            raise ConfigError(_NOT_REMOVED)
        rooted.unlink(self._notes, _note(workspace_id), missing_ok=True)

    def _folder_of(self, workspace_id: str) -> Path:
        if self._root is None:
            raise ConfigError(self._problem)
        return self._root / workspace_id

    def _made_folder(self, workspace_id: str) -> Path | None:
        """The folder of a recorded workspace, None when it is gone."""
        folder = self._folder_of(workspace_id)
        if not os.path.lexists(folder):
            return None
        _require_own_folder(folder)
        return folder

    def _kept(self, workspace_id: str) -> _Kept:
        try:
            return _Kept(**json.loads(rooted.read_bytes(self._notes, _note(workspace_id))))
        except (OSError, ValueError, TypeError):
            return _Kept()

    # -- the runtime --------------------------------------------------------

    async def runtime(self, workspace_id: str, record: WorkspaceRecord, env: dict[str, str]) -> tuple[str, str]:
        """The URL and token of the workspace's runtime, started when there is none. The caller holds the id's
        lock, so there is one per workspace."""
        folder = self._made_folder(workspace_id)
        if self._problem:
            raise PolicyRefusal("local", self._problem)
        if folder is None:
            raise NotFoundError(f"workspace {workspace_id!r} not found on this machine")
        running = self._running.get(workspace_id)
        if running is not None and running.alive:
            return running.url, running.token
        kept = self._kept(workspace_id)
        privileged = kept.privileged is True
        if privileged and not self._settings.local.allow_privileged:
            raise PolicyRefusal("local.allow_privileged", _NO_PRIVILEGED)
        if not privileged and self.sandbox is ExecIsolation.UNAVAILABLE:
            raise PolicyRefusal("local.allow_privileged", _no_sandbox())
        await self._stop(workspace_id)  # one that ended is let go of
        if self._stopping:
            raise KindUnavailable(_STOPPING)
        command = functools.partial(
            self._command, folder=folder, state_path=record.state_path, env=env, privileged=privileged,
            deadline=kept.deadline,
        )
        try:
            started = await start_runtime(command, cwd=folder)
        except ExecUnavailable as exc:
            log.warning("%s", exc)  # it names folders of this machine, which stay here
            raise ConfigError(_CANNOT_SANDBOX) from exc
        if started is None:
            raise ConfigError("The workspace's runtime did not start on this machine; the runner's log says why")
        if self._stopping:
            await stop_runtime(started)
            raise KindUnavailable(_STOPPING)
        self._running[workspace_id] = started
        return started.url, started.token

    def _program(self) -> list[str]:
        # Unbuffered for the "Running on" line; isolated, so nothing in the workspace takes the runtime's place.
        return _python("-u", "-c", _BOOT, self._packages)

    def _command(
        self,
        port: int,
        *,
        folder: Path,
        state_path: str,
        env: dict[str, str],
        privileged: bool,
        deadline: float | None,
    ) -> tuple[list[str], dict[str, str]]:
        """The arguments and environment of a runtime on *port*: what a local command gets, plus the template's
        values, under the machine's own settings for the runtime."""
        values = {**_curated_subprocess_env(), **env}
        argv = self._program()
        if not privileged:
            prepare_workspace(folder, self._policy)
            argv = confine(
                argv, workspace_root=folder, policy=self._policy, shell=False, state_path=state_path, env=values,
                service=ServiceAccess(port, own_python_roots()),
            )
            values = confined_env(values, workspace_root=folder, policy=self._policy)
        ours = {
            "WORKSPACE_ROOT": str(folder),
            "RUNTIME_HOST": "127.0.0.1",
            "RUNTIME_PORT": str(port),
            "PRIMER_RUNTIME_PARENT_PIPE": "1",
        }
        if sys.platform == "darwin":
            ours["WATCHFILES_FORCE_POLLING"] = "1"
        if deadline is not None:
            ours["PRIMER_SUBPROCESS_TIMEOUT_SECONDS"] = f"{deadline:g}"
        return argv, {**values, **ours}

    async def _stop(self, workspace_id: str) -> None:
        running = self._running.pop(workspace_id, None)
        if running is not None:
            await stop_runtime(running)

    async def aclose(self) -> None:
        self._stopping = True
        running, self._running = self._running, {}
        await asyncio.gather(*(stop_runtime(one) for one in running.values()))


__all__ = ["LocalKindDriver"]
