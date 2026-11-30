"""Host-side status of the codex CLI for the codex provider.

The check runs the operator's own CLI the way a worker would reach it: a
short, bounded, process-group-isolated subprocess in a scrubbed environment.
Only the facts a worker can verify locally come back -- installed, version,
logged in, meets minimum. ``codex login status`` prints account details (the
ChatGPT plan, and with some CLIs an email); those are dropped at the source
(see :func:`_parse_logged_in`), so nothing downstream (the API route, a tool,
a log line) can carry them.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from primer.common.process_group import NEW_SESSION, kill_process_group
from primer.llm.codex.process import (
    child_env,
    codex_step_process,
    resolve_source_codex_home,
)

#: The minimum codex CLI version the provider runs. The app-server JSON-RPC
#: contract the adapter relies on is pinned to it; older CLIs get a clean
#: failure instead of a half-working stream.
MINIMUM_VERSION = (0, 171, 0)

_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")

#: Each CLI call is bounded; a hung CLI is group-killed and reported as missing.
_CALL_TIMEOUT_S = 10.0

#: The model discovery handshake is bounded: a hung app-server must not hold
#: a provider probe open.
_DISCOVER_TIMEOUT_S = 20.0

#: The clientInfo the primer handshake advertises.
_CLIENT_INFO = {"name": "primer", "version": "0.6.0"}


@dataclass(frozen=True)
class RuntimeStatus:
    """What the host can say about the codex CLI.

    Deliberately holds no account data: the email, workspace or any other
    field the CLI's ``login status`` output prints is not read (see
    :func:`_parse_logged_in`).
    """

    host: str
    installed: bool
    version: str | None
    logged_in: bool
    meets_minimum: bool


def _parse_version(text: str) -> str | None:
    """The first ``X.Y.Z`` of the ``--version`` line, or None."""
    match = _VERSION_RE.search(text)
    return match.group(0) if match else None


def _parse_logged_in(returncode: int, combined: str) -> bool:
    """Whether the ``login status`` output says logged in; False on any miss.

    True iff the exit code is 0 AND either the text says ``logged in``
    (and not ``not logged in``) or the output is the JSON
    ``{"loggedIn": true}``. Everything else is dropped -- the CLI's account
    lines (the plan, an email, a workspace) are never read or stored: they
    stay on the child's stdout/stderr and die with it.
    """
    if returncode != 0:
        return False
    lowered = combined.lower()
    if "logged in" in lowered and "not logged in" not in lowered:
        return True
    for candidate in (combined, *combined.splitlines()):
        candidate = candidate.strip()
        if not candidate.startswith("{"):
            continue
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("loggedIn") is True:
            return True
    return False


async def _run(
    binary_path: str, *args: str, env: Mapping[str, str]
) -> tuple[int, str] | None:
    """Run ``binary_path *args`` and return ``(returncode, stdout+stderr)``,
    or None when it cannot be used.

    ``None`` when the binary is missing, or it does not finish within the
    bound (its process group is then killed, so a hung CLI leaves no
    residue). A cancel of the caller kills the group the same way, before
    the cancellation propagates. ``env`` replaces the worker's environment
    wholesale -- the caller builds it (e.g. ``process.child_env``).
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            binary_path,
            *args,
            env=dict(env),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **NEW_SESSION,
        )
    except OSError:
        return None  # missing or not executable
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=_CALL_TIMEOUT_S)
    except TimeoutError:
        await asyncio.shield(kill_process_group(proc))
        return None  # a hung CLI is group-killed and reported as missing
    except BaseException:
        # A CANCEL (a client disconnect while communicate() is awaited) must not
        # leave the child running: kill the group before the exception goes on,
        # shielded so the cancel cannot interrupt the kill itself.
        await asyncio.shield(kill_process_group(proc))
        raise
    return proc.returncode, (out + err).decode("utf-8", "replace")


async def _logged_in(
    binary_path: str, *, codex_home: str | None = None, env: Mapping[str, str]
) -> bool:
    """``codex login status`` in a staged, throwaway Codex home.

    A temporary 0700 directory is the child's ``HOME``/``CODEX_HOME`` (the
    staged ``auth.json`` copied from the operator's home when it has one,
    nothing else): the probe cannot touch the real home, and its output is
    reduced to the boolean before the directory (and the text) is removed.
    """
    staging = Path(tempfile.mkdtemp(prefix="primer-cx-status-"))
    try:
        os.chmod(staging, 0o700)
        fake_home = staging / "home"
        staged_codex = staging / "codex_home"
        fake_home.mkdir()
        os.chmod(fake_home, 0o700)
        staged_codex.mkdir()
        os.chmod(staged_codex, 0o700)
        source_auth = resolve_source_codex_home(codex_home, env) / "auth.json"
        if source_auth.is_file() and not source_auth.is_symlink():
            shutil.copy2(source_auth, staged_codex / "auth.json")
        probe_env = dict(env)
        probe_env["HOME"] = str(fake_home)
        probe_env["CODEX_HOME"] = str(staged_codex)
        result = await _run(binary_path, "login", "status", env=probe_env)
        if result is None:
            return False
        returncode, combined = result
        return _parse_logged_in(returncode, combined)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


async def runtime_status(
    binary_path: str, *, codex_home: str | None = None, env: Mapping[str, str]
) -> RuntimeStatus:
    """Check the codex CLI on THIS host: installed, at or above the minimum,
    logged in.

    Runs ``<binary> --version`` and ``<binary> login status`` in ``env``
    (the status probe in a staged home, see :func:`_logged_in`). ``host`` is
    ``socket.gethostname()`` -- the worker answering, which is what a "your
    CLI is not logged in ON <host>" error must name.
    """
    host = socket.gethostname()
    version_result = await _run(binary_path, "--version", env=env)
    version = _parse_version(version_result[1]) if version_result is not None else None
    installed = version is not None
    logged_in = False
    if installed:
        logged_in = await _logged_in(binary_path, codex_home=codex_home, env=env)
    version_tuple = tuple(int(part) for part in version.split(".")) if version else None
    meets_minimum = version_tuple is not None and version_tuple >= MINIMUM_VERSION
    return RuntimeStatus(
        host=host,
        installed=installed,
        version=version,
        logged_in=logged_in,
        meets_minimum=meets_minimum,
    )


async def _send(stdin: asyncio.StreamWriter, obj: dict[str, Any]) -> None:
    """One JSON-RPC line on the app-server's stdin."""
    stdin.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
    await stdin.drain()


async def _read_response(
    stdout: asyncio.StreamReader, wanted: int, buffer: list[dict[str, Any]]
) -> dict[str, Any]:
    """Read until the RESPONSE to request ``wanted`` (raise on its JSON-RPC
    error or an early EOF); anything else (a notification or a server request
    that arrived early) goes to ``buffer`` so the caller can feed it later.
    """
    while True:
        raw = await stdout.readline()
        if not raw:
            raise RuntimeError(
                f"the codex app-server closed stdout before answering request {wanted}"
            )
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        if "method" not in msg and msg.get("id") == wanted:
            error = msg.get("error")
            if error is not None:
                detail = error.get("message") if isinstance(error, dict) else str(error)
                raise RuntimeError(
                    f"the codex app-server rejected request {wanted}: {detail}"
                )
            return msg.get("result") or {}
        buffer.append(msg)


def _context_windows(models_cache_path: Path) -> dict[str, int]:
    """The ``slug -> context_window`` of a ``models_cache.json`` (positive
    integer windows only; empty when the file is missing or unreadable)."""
    try:
        data = json.loads(models_cache_path.read_bytes())
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    windows: dict[str, int] = {}
    for entry in data.get("models") or []:
        if not isinstance(entry, dict):
            continue
        slug = entry.get("slug")
        window = entry.get("context_window")
        if isinstance(slug, str) and isinstance(window, int) and not isinstance(window, bool) and window > 0:
            windows[slug] = window
    return windows


async def discover_models(
    binary_path: str,
    *,
    codex_home: str | None = None,
    pass_env: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], RuntimeStatus]:
    """The models the operator's codex CLI can serve, on this host.

    Fails cleanly (``([], status)``) when the CLI is missing, below the
    minimum or not logged in. Otherwise one bounded app-server probe
    (``initialize`` -> ``initialized`` -> paged ``model/list``) lists them;
    a ``models_cache.json`` (the staging's, else the operator home's) adds
    the ``context_length``. Every model item that is not hidden comes back
    as ``{"name": <id>, "context_length": <window>}`` (the ``id`` or
    ``model`` field, deduplicated).
    """
    st = await runtime_status(binary_path, codex_home=codex_home, env=child_env(pass_env))
    if not (st.installed and st.meets_minimum and st.logged_in):
        return [], st
    items: list[dict[str, Any]] = []
    async with asyncio.timeout(_DISCOVER_TIMEOUT_S):
        async with codex_step_process(
            binary_path,
            codex_home=codex_home,
            pass_env=pass_env,
            sanitize_catalog=False,
        ) as (proc, tmp):
            if proc.stdin is None or proc.stdout is None:
                raise RuntimeError("the codex app-server was spawned without its stdio pipes")
            buffer: list[dict[str, Any]] = []
            await _send(proc.stdin, {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": _CLIENT_INFO, "capabilities": {"experimentalApi": True}},
            })
            await _read_response(proc.stdout, 1, buffer)
            await _send(proc.stdin, {"jsonrpc": "2.0", "method": "initialized"})
            cursor: str | None = None
            next_id = 2
            while True:
                params: dict[str, Any] = {}
                if cursor is not None:
                    params["cursor"] = cursor
                await _send(proc.stdin, {
                    "jsonrpc": "2.0",
                    "id": next_id,
                    "method": "model/list",
                    "params": params,
                })
                result = await _read_response(proc.stdout, next_id, buffer)
                next_id += 1
                items.extend(result.get("data") or result.get("models") or [])
                cursor = result.get("nextCursor")
                if cursor is None:
                    break
            cache_path = tmp / "codex_home" / "models_cache.json"
            if not cache_path.is_file():
                cache_path = resolve_source_codex_home(codex_home) / "models_cache.json"
            windows = _context_windows(cache_path)
    models_out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or item.get("hidden"):
            continue
        mid = item.get("id") or item.get("model")
        if not isinstance(mid, str) or not mid or mid in seen:
            continue
        seen.add(mid)
        ctx = windows.get(mid)
        models_out.append({"name": mid, **({"context_length": ctx} if ctx else {})})
    return models_out, st
