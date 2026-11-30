"""The codex child process layer: one ``codex app-server`` per model step.

The app-server speaks JSON-RPC over stdio and is a LONG-LIVED process, so each
step gets its own isolated staging instead of the shared single-file child
(``primer.llm.agent_runtime.process``):

* an isolated ``HOME`` (``home/``): the app-server never sees the worker's
  dotfiles, and status probes (``login status``) read only what primer staged;
* an isolated ``CODEX_HOME`` (``codex_home/``): only ``auth.json``,
  ``installation_id`` and ``models_cache.json`` are copied in (a source that
  is not a regular file is refused, so a planted symlink never leaves the
  staging), plus a fresh ``config.toml`` and the ``skills/.system`` marker
  that keeps the app-server from unpacking its bundled ``.system`` skills
  into the prompt;
* a read-only working directory (``cwd/``, 0500): the step's sandbox
  (``read-only``) is enforced by the app-server, and the 0500 directory is
  the kernel-side backstop (the child cannot write to its own cwd);
* when ``sanitize_catalog`` is on and a ``models_cache.json`` was staged, a
  sanitised catalog (``catalog.json``: ``tool_mode = "direct"`` and the shell,
  patch, image, skills, plugins, apps, hooks, multi-agent and browser surfaces
  disabled) is written and pointed at by ``model_catalog_json``, so the
  app-server advertises every model exactly the way primer talks to it.

The child runs in its own session and process group (plus the Linux
``prctl`` death signal when resolvable); the crash sweep (:func:`sweep_orphans`)
owns only ``primer-cx`` directories and restores the 0500 working directory to
0700 before the shared sweep removes it.

``auth.json`` and ``models_cache.json`` are the two files the app-server
refreshes in place (a login it performs, a catalog it downloads): on the way
out, a CHANGED, still-valid ``auth.json`` is synced back to the operator's
Codex home (the original bytes are remembered at staging time, and a file
that is not valid JSON is never installed), and a ``models_cache.json`` the
home did not have is copied back so the next step can build its catalog.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import BinaryIO

from primer.common import shielded
from primer.llm.agent_runtime.process import (
    CLEANUP_WAIT_S,
    NEW_SESSION,
    _PDEATHSIG,
    _STREAM_LINE_LIMIT,
    _worker_is_alive,
    _worker_pid_from_dir,
    child_env,
    kill_process_group,
    read_stderr_tail,
    sweep_orphans as _shared_sweep_orphans,
)

__all__ = [
    "CLEANUP_WAIT_S",
    "DISABLE_FEATURES",
    "TEMP_PREFIX",
    "NEW_SESSION",
    "_PDEATHSIG",
    "_STREAM_LINE_LIMIT",
    "build_app_server_argv",
    "build_clean_catalog",
    "child_env",
    "codex_step_process",
    "kill_process_group",
    "read_stderr_tail",
    "resolve_source_codex_home",
    "sweep_orphans",
]

#: Temp-directory name prefix for this provider's crash-sweep entries
#: (keyed by the WORKER pid, like the shared sweep expects).
TEMP_PREFIX = "primer-cx"

#: The app-server feature flags primer refuses, whatever the CLI's defaults.
#: Each one is a ``--disable <name>``: the shell and patch surfaces (primer
#: owns tool execution), image in/out, the node REPL, skills, apps, plugins,
#: hooks, multi-agent, the browser and computer, goals and the guardian.
DISABLE_FEATURES: tuple[str, ...] = (
    "code_mode",
    "code_mode_only",
    "code_mode_host",
    "shell_tool",
    "unified_exec",
    "unified_exec_tty",
    "view_image",
    "image_generation",
    "sleep_tool",
    "tool_suggest",
    "skill_search",
    "apps",
    "plugins",
    "remote_plugin",
    "hooks",
    "multi_agent",
    "multi_agent_v2",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "goals",
    "guardian_approval",
    "memories",
    "collaboration_modes",
)

#: The files staged into the child's ``CODEX_HOME`` (when the source home has
#: them as regular files). ``config.toml`` is written by primer itself.
_STAGED_FILES: tuple[str, ...] = ("auth.json", "installation_id", "models_cache.json")


def resolve_source_codex_home(
    configured: str | None,
    worker_env: Mapping[str, str] | None = None,
) -> Path:
    """The operator's Codex home: ``configured`` (expanded), else the
    ``CODEX_HOME`` of ``worker_env`` (the worker's environment when ``None``)
    when non-empty, else ``~/.codex``."""
    if configured:
        return Path(configured).expanduser()
    env = worker_env if worker_env is not None else os.environ
    value = env.get("CODEX_HOME")
    if value:
        return Path(value).expanduser()
    return Path.home() / ".codex"


def _copy_regular(source: Path, destination: Path) -> bool:
    """Copy ``source`` to ``destination`` when it is a regular file (NOT a
    symlink) readable by this uid; False when it is absent or unsafe."""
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


def build_clean_catalog(models_cache_bytes: bytes) -> str | None:
    """The app-server's ``models_cache.json`` rewritten the way primer talks.

    Every model entry is copied with the surfaces primer does not use forced
    off (``tool_mode = "direct"``, no shell or patch tool, no experimental
    tools, no multi-agent, no search, no skills/apps/plugins usage text, no
    node REPL, no baked-in model messages or base instructions). Returns the
    JSON text of ``{"models": [...]}``, or ``None`` when the bytes are not a
    ``{"models": [dict, ...]}`` document (the caller keeps the catalog
    out of the config in that case).
    """
    try:
        data = json.loads(models_cache_bytes)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    models = data.get("models")
    if not isinstance(models, list):
        return None
    cleaned: list[dict] = []
    for entry in models:
        if not isinstance(entry, dict):
            return None
        entry = dict(entry)
        entry["tool_mode"] = "direct"
        entry["supports_parallel_tool_calls"] = True
        entry["apply_patch_tool_type"] = None
        entry["shell_type"] = "disabled"
        entry["experimental_supported_tools"] = []
        entry["multi_agent_version"] = None
        entry["supports_search_tool"] = False
        entry["include_skills_usage_instructions"] = False
        entry["include_apps_usage_instructions"] = False
        entry["include_plugin_usage_instructions"] = False
        entry["node_repl_disabled"] = True
        entry["model_messages"] = None
        entry["base_instructions"] = ""
        entry["collaboration_modes"] = None
        cleaned.append(entry)
    return json.dumps({"models": cleaned})


def build_app_server_argv(binary_path: str) -> list[str]:
    """The child's argv: the app-server on stdio, skill discovery off the host
    and every :data:`DISABLE_FEATURES` flag disabled."""
    return [
        binary_path,
        "app-server",
        "--listen",
        "stdio://",
        "--enable",
        "skip_host_skill_discovery",
        *(flag for feature in DISABLE_FEATURES for flag in ("--disable", feature)),
    ]


def _sync_back_auth(
    staged_codex: Path,
    source_home: Path | None,
    initial_auth_bytes: bytes | None,
) -> None:
    """A refreshed ``auth.json`` goes back to the operator's Codex home.

    Only when primer staged one (a home the app-server authenticated FROM: a
    login the app-server performs or revokes is the operator's, not primer's),
    the staged file is still there, its bytes CHANGED and it still parses as
    JSON. The write is atomic (a sibling temp file, ``os.replace``) and 0600;
    every error is swallowed (the refresh then stays in the dead staging
    directory and the next step re-stages the home as it is).
    """
    if initial_auth_bytes is None or source_home is None:
        return
    auth = staged_codex / "auth.json"
    if not auth.is_file():
        return
    try:
        data = auth.read_bytes()
    except OSError:
        return
    if data == initial_auth_bytes:
        return
    try:
        json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return  # never install a file that is not valid JSON
    try:
        destination = source_home / "auth.json"
        temp = destination.with_name(f"{destination.name}.primer-{os.getpid()}")
        temp.write_bytes(data)
        os.chmod(temp, 0o600)
        os.replace(temp, destination)
    except OSError:
        pass


def _sync_back_cache(staged_codex: Path, source_home: Path | None, had_models_cache: bool) -> None:
    """A ``models_cache.json`` the app-server DOWNLOADED (the home had none)
    goes back, so the next step's catalog does not need a fresh probe."""
    if had_models_cache or source_home is None or not source_home.is_dir():
        return
    cache = staged_codex / "models_cache.json"
    if not cache.is_file():
        return
    try:
        shutil.copy2(cache, source_home / "models_cache.json")
    except OSError:
        pass


async def _cleanup(
    proc: asyncio.subprocess.Process | None,
    tmp: Path,
    *,
    source_home: Path | None,
    initial_auth_bytes: bytes | None,
    had_models_cache: bool,
) -> None:
    """SIGKILL the app-server's group, sync the refreshed files back to the
    operator's home, and remove the staging directory."""
    if proc is not None:
        await kill_process_group(proc)
    staged_codex = tmp / "codex_home"
    _sync_back_auth(staged_codex, source_home, initial_auth_bytes)
    _sync_back_cache(staged_codex, source_home, had_models_cache)
    try:
        # A 0500 directory cannot be rmtree'd while it is still read-only (on
        # any platform): restore it so the removal below is clean.
        os.chmod(tmp / "cwd", 0o700)
    except OSError:
        pass  # the working directory may already be gone
    shutil.rmtree(tmp, ignore_errors=True)


@asynccontextmanager
async def codex_step_process(
    binary_path: str,
    *,
    codex_home: str | None = None,
    pass_env: Sequence[str] = (),
    sanitize_catalog: bool = True,
    line_limit: int = _STREAM_LINE_LIMIT,
) -> AsyncIterator[tuple[asyncio.subprocess.Process, Path]]:
    """Run one ``codex app-server`` child for the lifetime of the ``async
    with`` block, staged into a private 0700 directory.

    Creates ``tmp`` named ``primer-cx-<worker pid>-*`` holding ``home/``
    (0700, the child's ``HOME``), ``codex_home/`` (0700, the child's
    ``CODEX_HOME``: the staged files, the fresh ``config.toml`` and the
    ``skills/.system`` marker) and ``cwd/`` (0500, the child's working
    directory: empty and read-only, so the child cannot write into it);
    resolves the operator's home with :func:`resolve_source_codex_home` and
    copies its ``auth.json`` (0600), ``installation_id`` and
    ``models_cache.json`` into the staging; spawns ``codex app-server --listen
    stdio://`` (every :data:`DISABLE_FEATURES` flag disabled) in ``cwd`` in
    its own session and process group (plus the Linux ``prctl`` death signal
    when resolvable) with the scrubbed :func:`child_env` environment
    (``HOME`` and ``CODEX_HOME`` pointing at the staging); and records
    ``child.json`` (``{"pid": int, "pgid": int}``) for the crash sweep.

    Yields ``(proc, tmp)``. On ANY way out of the block (normal return, an
    error, a failed spawn, a cancel) the shielded cleanup SIGKILLs the whole
    process group, syncs a refreshed ``auth.json`` (only: changed, valid
    JSON, staged FROM an existing one) and a downloaded ``models_cache.json``
    (only: the home had none) back to the operator's home, restores
    ``cwd/`` to 0700 and removes ``tmp``. ``line_limit`` is the child's
    stdout readline limit (``_STREAM_LINE_LIMIT`` by default).
    """
    tmp = Path(tempfile.mkdtemp(prefix=f"{TEMP_PREFIX}-{os.getpid()}-"))
    proc: asyncio.subprocess.Process | None = None
    source_home: Path | None = None
    initial_auth_bytes: bytes | None = None
    had_models_cache = False
    stderr_log: BinaryIO | None = None
    try:
        os.chmod(tmp, 0o700)  # mkdtemp already uses 0700; keep it explicit and umask-proof
        fake_home = tmp / "home"
        staged_codex = tmp / "codex_home"
        work_cwd = tmp / "cwd"
        fake_home.mkdir()
        os.chmod(fake_home, 0o700)
        staged_codex.mkdir()
        os.chmod(staged_codex, 0o700)
        work_cwd.mkdir()
        os.chmod(work_cwd, 0o500)
        source_home = resolve_source_codex_home(codex_home)
        had_models_cache = (source_home / "models_cache.json").is_file()
        for name in _STAGED_FILES:
            if _copy_regular(source_home / name, staged_codex / name):
                if name == "auth.json":
                    os.chmod(staged_codex / name, 0o600)
                    initial_auth_bytes = (staged_codex / name).read_bytes()
        system_skills = staged_codex / "skills" / ".system"
        system_skills.mkdir(parents=True)
        os.chmod(system_skills, 0o700)
        marker = system_skills / ".codex-system-skills.marker"
        source_marker = source_home / "skills" / ".system" / ".codex-system-skills.marker"
        # The marker stops the app-server unpacking its bundled ``.system``
        # skills into the prompt; a home that already marks them is copied
        # through, an unmarked one gets the minimal marker.
        if not _copy_regular(source_marker, marker):
            marker.write_bytes(b"v1\n")
        lines = [
            "suppress_unstable_features_warning = true",
            'web_search = "disabled"',
            "include_permissions_instructions = false",
            "include_environment_context = false",
            "include_apps_instructions = false",
            "include_collaboration_mode_instructions = false",
            "",
            "[mcp_servers]",
        ]
        if sanitize_catalog and (staged_codex / "models_cache.json").is_file():
            clean = build_clean_catalog((staged_codex / "models_cache.json").read_bytes())
            if clean is not None:
                catalog = tmp / "catalog.json"
                catalog.write_text(clean, encoding="utf-8")
                # model_catalog_json is a PATH (TOML string), so the quoting is
                # JSON's of the path, not of the file's bytes.
                lines.insert(0, f"model_catalog_json = {json.dumps(str(catalog))}")
        (staged_codex / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
        env = child_env(pass_env, extra={"HOME": str(fake_home), "CODEX_HOME": str(staged_codex)})
        stderr_log = (tmp / "stderr.log").open("wb")
        kwargs: dict[str, object] = dict(NEW_SESSION)
        if _PDEATHSIG is not None:
            # preexec_fn runs between fork and exec in a (threaded) worker: it must stay
            # async-signal-safe (the single prctl call is), or a second thread can deadlock the fork.
            kwargs["preexec_fn"] = _PDEATHSIG
        proc = await asyncio.create_subprocess_exec(
            *build_app_server_argv(binary_path),
            env=env,
            cwd=work_cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr_log,
            limit=line_limit,
            **kwargs,
        )
        # The child holds its own copy of the stderr fd from here on; the
        # parent's handle is done (a file, not a pipe: nobody drains it while
        # the stream is read, so a chatty app-server would block on the pipe).
        stderr_log.close()
        stderr_log = None
        # ``start_new_session`` makes the child the leader of a new group whose id is
        # its pid, so ``pgid == pid``; the crash sweep reads this back.
        (tmp / "child.json").write_text(
            json.dumps({"pid": proc.pid, "pgid": proc.pid}), encoding="utf-8"
        )
        yield proc, tmp
    finally:
        if stderr_log is not None:
            try:
                stderr_log.close()
            except OSError:
                pass  # the spawn (or the close above) already dealt with it
        # Shielded: if this task is cancelled again while the cleanup runs, the
        # cleanup keeps running to the end (primer.common.shielded holds it).
        await shielded.run_in_background(
            _cleanup(proc, tmp, source_home=source_home,
                     initial_auth_bytes=initial_auth_bytes,
                     had_models_cache=had_models_cache),
            what=f"codex app-server child {proc.pid if proc is not None else 'unspawned'}",
            verb="cleanup",
            wait_s=CLEANUP_WAIT_S,
        )


async def sweep_orphans(tmp_root: Path | None = None) -> int:
    """Clean up codex children of dead workers.

    Before the shared sweep removes a dead worker's ``primer-cx-<pid>-*``
    directory, its 0500 ``cwd`` subdirectory is restored to 0700 (best effort,
    our uid only): a read-only directory blocks the removal, and a leftover
    the sweep cannot delete is a leak the next sweep retries.
    """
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
            if entry.lstat().st_uid != os.getuid():
                continue
            os.chmod(entry / "cwd", 0o700)
        except OSError:
            pass  # the cwd may already be gone; the shared sweep decides
    return await _shared_sweep_orphans(tmp_root, prefix=TEMP_PREFIX)
