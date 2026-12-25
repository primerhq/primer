"""The antigravity child process layer: one ``agy`` CLI run per model step.

The child runs in a private 0700 staging (``primer-ag-<worker pid>-*``): an
isolated ``HOME`` (only the operator's antigravity state; a non-regular file
is refused, so a planted symlink never leaves the staging), a fresh
``mcp_config.json`` pointing MCP server ``p`` at the step's tool bridge, and
a read-only 0500 ``cwd/`` with the agent markdown and the tool gate, chmod'd
BEFORE the spawn. ``agy`` refreshes ``oauth_creds.json`` and
``jetski_state.pbtxt`` in place; a CHANGED, non-empty regular file is synced
back on the way out (a changed ``oauth_creds.json`` must also be valid JSON)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, BinaryIO

from primer.common import shielded
from primer.common.process_group import kill_process_group
from primer.llm.agent_runtime.process import (
    CLEANUP_WAIT_S,
    NEW_SESSION,
    _PDEATHSIG,
    _STREAM_LINE_LIMIT,
    _worker_is_alive,
    _worker_pid_from_dir,
    child_env as _shared_child_env,
    read_stderr_tail,
    sweep_orphans as _shared_sweep_orphans,
)

__all__ = [
    "CLEANUP_WAIT_S",
    "STEP_AGENT_NAME",
    "TEMP_PREFIX",
    "build_step_hooks",
    "antigravity_child_env",
    "antigravity_step_process",
    "kill_process_group",
    "read_stderr_tail",
    "resolve_source_gemini_home",
    "sweep_orphans",
]

#: Temp-directory name prefix for this provider's crash-sweep entries
#: (keyed by the WORKER pid, like the shared sweep expects).
TEMP_PREFIX = "primer-ag"

#: The agent the step's markdown is staged as (``--agent primer-step``):
#: ``excludeDefaultComponents`` keeps the CLI's default tools out of the
#: model's context; ``inheritMcp`` keeps the bridge's MCP server ``p``.
STEP_AGENT_NAME = "primer-step"

#: The files staged from ``source_home`` into the child's
#: ``.gemini`` (when the source has them as regular files).
_STAGED_ROOT_FILES: tuple[str, ...] = (
    "oauth_creds.json",
    "google_accounts.json",
    "state.json",
)

#: The files staged from ``source_home/antigravity-cli`` into the child's
#: ``.gemini/antigravity-cli`` (when the source has them as regular files).
_STAGED_CLI_FILES: tuple[str, ...] = (
    "jetski_state.pbtxt",
    "installation_id",
    "settings.json",
)

#: Root files staged at 0600 (credentials or account state).
_SECRET_ROOT_FILES: frozenset[str] = frozenset({"oauth_creds.json", "state.json"})

#: CLI files staged at 0600 (session state or settings).
_SECRET_CLI_FILES: frozenset[str] = frozenset({"jetski_state.pbtxt", "settings.json"})


def resolve_source_gemini_home(
    configured: str | None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """The operator's gemini home: ``configured`` (expanded) when non-empty,
    else ``$HOME/.gemini`` of ``env`` (the worker's environment when
    ``None``)."""
    if configured and configured.strip():
        return Path(configured).expanduser()
    worker_env = env if env is not None else os.environ
    return Path(worker_env.get("HOME") or str(Path.home())) / ".gemini"


def antigravity_child_env(
    pass_env: Sequence[str],
    *,
    fake_home: Path | None = None,
) -> dict[str, str]:
    """The agy child environment: the shared scrubbed env, the OS keyring D-Bus
    variables ``agy`` needs on Linux, and ``HOME`` pointed at the staging.

    Without the session bus address the CLI falls back to the keyring and hangs
    mid-step, so ``XDG_RUNTIME_DIR`` and ``DBUS_SESSION_BUS_ADDRESS`` are
    forwarded when present, else derived from the canonical runtime dir when it
    belongs to this uid."""
    extra: dict[str, str] = {}
    if "XDG_RUNTIME_DIR" in os.environ and os.environ["XDG_RUNTIME_DIR"]:
        extra["XDG_RUNTIME_DIR"] = os.environ["XDG_RUNTIME_DIR"]
    elif sys.platform.startswith("linux"):
        candidate = Path(f"/run/user/{os.getuid()}")
        try:
            st = candidate.stat()
            if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid():
                extra["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
        except OSError:
            pass  # no per-user runtime dir: the child runs without it
    if "DBUS_SESSION_BUS_ADDRESS" in os.environ and os.environ["DBUS_SESSION_BUS_ADDRESS"]:
        extra["DBUS_SESSION_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
    elif "XDG_RUNTIME_DIR" in extra:
        bus_sock = Path(extra["XDG_RUNTIME_DIR"]) / "bus"
        if bus_sock.exists():
            extra["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_sock}"
    env = _shared_child_env(pass_env, extra=extra)
    if fake_home is not None:
        env["HOME"] = str(fake_home)
    return env


def _copy_regular(source: Path, destination: Path) -> bool:
    """Copy ``source`` to ``destination`` ONLY when it is a regular file
    (NOT a symlink); False when it is absent or unsafe (refusing symlinks
    the way the codex staging does)."""
    if source.is_symlink() or not source.is_file():
        return False
    try:
        data = source.read_bytes()
    except OSError:
        return False
    try:
        destination.write_bytes(data)
    except OSError:
        return False
    return True


def build_step_hooks() -> dict[str, Any]:
    """The workspace ``.agents/hooks.json`` payload for one step.

    ``PreToolUse`` (matcher ``*``) touches ``$HOME/.primer-saw-tool`` (the
    marker the PostInvocation hook reads; it lives in the 0700 ``$HOME``, never
    the read-only cwd) and denies every call, so no foreign tool ever executes
    inside the CLI. ``PostInvocation`` terminates the turn only when the marker
    exists."""
    return {
        "primer-step-gate": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "command": (
                                'touch "$HOME/.primer-saw-tool" && '
                                'printf \'{"decision":"deny","reason":"primer"}\''
                            ),
                        }
                    ],
                }
            ],
            "PostInvocation": [
                {
                    "command": (
                        'if [ -f "$HOME/.primer-saw-tool" ]; then '
                        'printf \'{"terminationBehavior":"terminate"}\'; '
                        "else printf '{}'; fi"
                    ),
                }
            ],
        }
    }


def build_step_agent_markdown(agent_markdown: str) -> str:
    """The ``agent.md`` staged for the step: the fixed primer frontmatter
    (default components excluded, customizations and MCP inherited) over
    the step's own markdown."""
    return (
        "---\n"
        f"name: {STEP_AGENT_NAME}\n"
        "description: Primer agent-runtime step\n"
        "excludeDefaultComponents: true\n"
        "inheritCustomizations: true\n"
        "inheritMcp: true\n"
        "---\n"
        f"{agent_markdown}\n"
    )


def _sync_back(staged: Path, source: Path, initial_bytes: bytes | None, *, require_json: bool = False) -> None:
    """A file the CLI REFRESHED in place goes back to the operator's home.

    Only when primer staged one, the staged file is still there as a non-empty
    regular file (no symlink), its bytes CHANGED and, for ``oauth_creds.json``,
    it still parses as JSON."""
    if initial_bytes is None:
        return
    if staged.is_symlink() or not staged.is_file():
        return
    try:
        data = staged.read_bytes()
    except OSError:
        return
    if not data or data == initial_bytes:
        return
    if require_json:
        try:
            json.loads(data)
        except (ValueError, UnicodeDecodeError):
            return  # never install a file that is not valid JSON
    try:
        source.parent.mkdir(parents=True, exist_ok=True)
        temp = source.with_name(f"{source.name}.primer-{os.getpid()}")
        temp.write_bytes(data)
        os.chmod(temp, 0o600)
        os.replace(temp, source)
    except OSError:
        pass


def _restore_cwd_modes(work_cwd: Path) -> None:
    """Best-effort 0700/0600 over ``work_cwd`` (and everything under it).

    A 0500 directory cannot be rmtree'd while it is still read-only (on any
    platform), and neither can a 0400 file inside a non-writable directory."""
    for dirpath, _dirnames, filenames in os.walk(work_cwd):
        base = Path(dirpath)
        for name in filenames:
            try:
                os.chmod(base / name, 0o600)
            except OSError:
                pass
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass  # the working directory may already be gone


async def _cleanup(
    proc: asyncio.subprocess.Process | None,
    tmp: Path,
    *,
    source_home: Path | None,
    initial_jetski_bytes: bytes | None,
    initial_oauth_bytes: bytes | None,
) -> None:
    """SIGKILL the child's group, sync the refreshed state files back, and remove
    the staging directory."""
    if proc is not None:
        await kill_process_group(proc)
    staged_gemini = tmp / "home" / ".gemini"
    if source_home is not None:
        _sync_back(
            staged_gemini / "antigravity-cli" / "jetski_state.pbtxt",
            source_home / "antigravity-cli" / "jetski_state.pbtxt",
            initial_jetski_bytes,
        )
        _sync_back(
            staged_gemini / "oauth_creds.json",
            source_home / "oauth_creds.json",
            initial_oauth_bytes,
            require_json=True,
        )
    _restore_cwd_modes(tmp / "cwd")
    shutil.rmtree(tmp, ignore_errors=True)


@asynccontextmanager
async def antigravity_step_process(
    binary_path: str,
    *,
    argv: Sequence[str],
    agent_markdown: str,
    mcp_url: str | None = None,
    gemini_home: str | None = None,
    pass_env: Sequence[str] = (),
    line_limit: int = _STREAM_LINE_LIMIT,
) -> AsyncIterator[tuple[asyncio.subprocess.Process, Path]]:
    """Run one ``agy`` child for the lifetime of the ``async with`` block, staged
    into a private 0700 directory.

    Stages the operator's files (0600 for the secrets, remembering initial bytes
    of ``jetski_state.pbtxt`` and ``oauth_creds.json``), writes a fresh
    ``config/mcp_config.json``, spawns ``argv`` in its own session and process
    group with the scrubbed :func:`antigravity_child_env` environment, and yields
    ``(proc, tmp)``. On ANY way out the shielded cleanup SIGKILLs the process
    group, syncs the refreshed ``oauth_creds.json`` and ``jetski_state.pbtxt``
    back, and removes ``tmp``."""
    tmp = Path(tempfile.mkdtemp(prefix=f"{TEMP_PREFIX}-{os.getpid()}-"))
    proc: asyncio.subprocess.Process | None = None
    source_home: Path | None = None
    initial_jetski_bytes: bytes | None = None
    initial_oauth_bytes: bytes | None = None
    stderr_log: BinaryIO | None = None
    try:
        os.chmod(tmp, 0o700)  # mkdtemp already uses 0700; keep it explicit and umask-proof
        fake_home = tmp / "home"
        work_cwd = tmp / "cwd"
        fake_home.mkdir()
        os.chmod(fake_home, 0o700)
        work_cwd.mkdir()
        os.chmod(work_cwd, 0o700)
        source_home = resolve_source_gemini_home(gemini_home)
        staged_gemini = fake_home / ".gemini"
        staged_cli = staged_gemini / "antigravity-cli"
        staged_gemini.mkdir()
        os.chmod(staged_gemini, 0o700)
        staged_cli.mkdir()
        os.chmod(staged_cli, 0o700)
        for name in _STAGED_ROOT_FILES:
            if _copy_regular(source_home / name, staged_gemini / name):
                if name in _SECRET_ROOT_FILES:
                    os.chmod(staged_gemini / name, 0o600)
                if name == "oauth_creds.json":
                    initial_oauth_bytes = (staged_gemini / name).read_bytes()
        for name in _STAGED_CLI_FILES:
            if _copy_regular(source_home / "antigravity-cli" / name, staged_cli / name):
                if name in _SECRET_CLI_FILES:
                    os.chmod(staged_cli / name, 0o600)
                if name == "jetski_state.pbtxt":
                    initial_jetski_bytes = (staged_cli / name).read_bytes()
        mcp_config_dir = staged_gemini / "config"
        mcp_config_dir.mkdir()
        os.chmod(mcp_config_dir, 0o700)
        servers: dict[str, Any] = {"p": {"url": mcp_url}} if mcp_url else {}
        (mcp_config_dir / "mcp_config.json").write_text(
            json.dumps({"mcpServers": servers}), encoding="utf-8"
        )
        agent_dir = work_cwd / ".agents" / "agents" / STEP_AGENT_NAME
        agent_dir.mkdir(parents=True)
        (agent_dir / "agent.md").write_text(
            build_step_agent_markdown(agent_markdown), encoding="utf-8"
        )
        hooks_path = work_cwd / ".agents" / "hooks.json"
        hooks_path.write_text(json.dumps(build_step_hooks()), encoding="utf-8")
        # Read-only BEFORE the spawn: the kernel backstops the sandbox (the
        # child cannot mutate its own cwd or the gate). The hook's deny
        # marker is written inside the 0700 $HOME, not the cwd.
        os.chmod(work_cwd, 0o500)
        os.chmod(work_cwd / ".agents", 0o500)
        os.chmod(agent_dir.parent, 0o500)
        os.chmod(agent_dir, 0o500)
        os.chmod(agent_dir / "agent.md", 0o400)
        os.chmod(hooks_path, 0o400)
        stderr_log = (tmp / "stderr.log").open("wb")
        kwargs: dict[str, object] = dict(NEW_SESSION)
        if _PDEATHSIG is not None:
            # preexec_fn runs between fork and exec in a (threaded) worker: it must stay
            # async-signal-safe (the single prctl call is), or a second thread can deadlock the fork.
            kwargs["preexec_fn"] = _PDEATHSIG
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr_log,
            cwd=str(work_cwd),
            env=antigravity_child_env(pass_env, fake_home=fake_home),
            limit=line_limit,
            **kwargs,
        )
        # The child holds its own copy of the stderr fd from here on; the
        # parent's handle is done (a file, not a pipe: nobody drains it while
        # the stream is read, so a chatty CLI would block on the pipe).
        stderr_log.close()
        stderr_log = None
        # ``start_new_session`` makes the child the leader of a new group whose id is
        # its pid, so ``pgid == pid``; the crash sweep reads this back.
        (tmp / "child.json").write_text(
            json.dumps({"pid": proc.pid, "pgid": proc.pid}), encoding="utf-8"
        )
        yield (proc, tmp)
    finally:
        if stderr_log is not None:
            try:
                stderr_log.close()
            except OSError:
                pass  # the spawn (or the close above) already dealt with it
        # Shielded: if this task is cancelled again while the cleanup runs, the
        # cleanup keeps running to the end (primer.common.shielded holds it).
        await shielded.run_in_background(
            _cleanup(
                proc, tmp, source_home=source_home,
                initial_jetski_bytes=initial_jetski_bytes,
                initial_oauth_bytes=initial_oauth_bytes,
            ),
            what=f"antigravity child {proc.pid if proc is not None else 'unspawned'}",
            verb="cleanup",
            wait_s=CLEANUP_WAIT_S,
        )


async def sweep_orphans(tmp_root: Path | None = None) -> int:
    """Clean up agy children of dead workers.

    Before the shared sweep removes a dead worker's ``primer-ag-<pid>-*``
    directory, its read-only ``cwd`` tree (the 0500 directories and 0400 files)
    is restored to 0700/0600 (best effort, our uid only, no symlinks)."""
    root = tmp_root if tmp_root is not None else Path(tempfile.gettempdir())
    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        pid = _worker_pid_from_dir(entry.name, TEMP_PREFIX)
        if pid is None or _worker_is_alive(pid) or not entry.is_dir():
            continue
        try:
            if entry.is_symlink() or entry.lstat().st_uid != os.getuid():
                continue
        except OSError:
            continue
        _restore_cwd_modes(entry / "cwd")
    return await _shared_sweep_orphans(tmp_root, prefix=TEMP_PREFIX)
