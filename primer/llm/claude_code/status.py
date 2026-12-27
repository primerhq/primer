"""Host-side status of the claude CLI for the claude_code provider.

The check runs the operator's own CLI the way a worker would reach it: a
short, bounded, process-group-isolated subprocess. Only locally verifiable
facts and model names come back. ``claude auth status`` and the model listing
also print account details (email, org); those are dropped at the source."""

from __future__ import annotations

import asyncio
import json
import socket
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from primer.common.process_group import NEW_SESSION, kill_process_group
from primer.llm.agent_runtime.process import parse_version
from primer.llm.claude_code.process import child_env

#: The minimum claude CLI version the provider runs. The stream-json contract
#: the adapter relies on is pinned to it; older CLIs get a clean 400 instead
#: of a half-working stream.
MINIMUM_VERSION = (2, 1, 322)

#: The stripped stream-json call that lists the models: no turn, so no model call.
_LIST_MODELS_ARGV = (
    "-p",
    "--input-format", "stream-json",
    "--output-format", "stream-json",
    "--verbose",
    "--tools", "",
    "--strict-mcp-config",
    "--setting-sources", "",
    "--no-session-persistence",
    "--disable-slash-commands",
)
_INITIALIZE_LINE = (
    json.dumps({"type": "control_request", "request_id": "models", "request": {"subtype": "initialize"}}) + "\n"
)

#: Each CLI call is bounded; a hung CLI is group-killed and reported as missing.
_CALL_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class RuntimeStatus:
    """What the host can say about the claude CLI.

    Deliberately holds no account data: ``email``, org or any other field the
    CLI's auth output prints is not read."""

    host: str
    installed: bool
    version: str | None
    logged_in: bool
    meets_minimum: bool


def _parse_logged_in(text: str) -> bool:
    """The ``loggedIn`` boolean of the ``auth status`` JSON; False on any miss.

    Nothing else is read from the output."""
    try:
        return bool(json.loads(text).get("loggedIn"))
    except (json.JSONDecodeError, AttributeError):
        return False


def _parse_models(text: str) -> list[dict[str, str]]:
    """The models of the ``initialize`` answer, ``default`` (a pick that moves) left out; [] on any miss.

    The same answer holds the account (email, organisation): nothing else of it is read, and it is never
    logged or put into an error."""
    for line in text.splitlines():
        try:
            entries = json.loads(line)["response"]["response"]["models"]
        except (ValueError, KeyError, TypeError):
            continue
        if not isinstance(entries, list):
            return []
        models: dict[str, dict[str, str]] = {}
        for entry in entries:
            value = entry.get("value") if isinstance(entry, dict) else None
            if isinstance(value, str) and value and value != "default":
                models[value] = {"name": value, "display_name": str(entry.get("displayName") or value)}
        return list(models.values())
    return []


async def _run(
    binary_path: str, *args: str, env: Mapping[str, str], stdin: str | None = None, cwd: str | None = None
) -> str | None:
    """Run ``binary_path *args`` and return its stdout, or None when it cannot be used.

    ``None`` when the binary is missing, it exits non-zero, or it does not finish
    within the bound (its process group is then killed, so a hung CLI leaves no
    residue). A cancel of the caller kills the group the same way, before the
    cancellation propagates. ``env`` replaces the worker's environment
    wholesale."""
    try:
        proc = await asyncio.create_subprocess_exec(
            binary_path,
            *args,
            env=dict(env),
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            **NEW_SESSION,
        )
    except OSError:
        return None  # missing or not executable
    try:
        data = None if stdin is None else stdin.encode("utf-8")
        out, _ = await asyncio.wait_for(proc.communicate(data), timeout=_CALL_TIMEOUT_S)
    except TimeoutError:
        await asyncio.shield(kill_process_group(proc))
        return None  # a hung CLI is group-killed and reported as missing
    except BaseException:
        # A CANCEL (a client disconnect while communicate() is awaited) must not
        # leave the child running: kill the group before the exception goes on,
        # shielded so the cancel cannot interrupt the kill itself.
        await asyncio.shield(kill_process_group(proc))
        raise
    if proc.returncode != 0:
        return None
    return out.decode("utf-8", "replace")


async def runtime_status(binary_path: str, *, env: Mapping[str, str]) -> RuntimeStatus:
    """Check the claude CLI on THIS host: installed, at or above the minimum,
    logged in."""
    host = socket.gethostname()
    version_text = await _run(binary_path, "--version", env=env)
    version = parse_version(version_text) if version_text is not None else None
    installed = version is not None
    logged_in = False
    if installed:
        auth_text = await _run(binary_path, "auth", "status", env=env)
        logged_in = _parse_logged_in(auth_text) if auth_text is not None else False
    version_tuple = tuple(int(part) for part in version.split(".")) if version else None
    meets_minimum = version_tuple is not None and version_tuple >= MINIMUM_VERSION
    return RuntimeStatus(
        host=host,
        installed=installed,
        version=version,
        logged_in=logged_in,
        meets_minimum=meets_minimum,
    )


async def discover_models(
    binary_path: str, *, pass_env: Sequence[str] = ()
) -> tuple[list[dict[str, str]], RuntimeStatus]:
    """The models the operator's claude CLI can serve, on this host.

    ``([], status)`` when the CLI is missing, below the minimum or not logged in. Otherwise the CLI is asked
    itself, in an empty folder so nothing of the server's own is in reach."""
    env = child_env(pass_env)
    st = await runtime_status(binary_path, env=env)
    if not (st.installed and st.meets_minimum and st.logged_in):
        return [], st
    with tempfile.TemporaryDirectory(prefix="primer-cc-models-") as cwd:
        out = await _run(binary_path, *_LIST_MODELS_ARGV, env=env, stdin=_INITIALIZE_LINE, cwd=cwd)
    return ([] if out is None else _parse_models(out)), st
