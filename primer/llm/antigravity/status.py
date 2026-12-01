"""Host-side status of the agy CLI for the antigravity provider.

The check runs the operator's own CLI the way a worker would reach it: a
short, bounded, process-group-isolated subprocess in a scrubbed environment
whose ``HOME`` is a throwaway staging carrying only the operator's staged
antigravity state (nothing the probe touches stays in the real home). Only
the facts a worker can verify locally come back -- installed, version,
logged in, meets minimum. The CLI's ``models`` output is reduced to a list
of model names (``parse_models_output``), so nothing downstream (the API
route, a tool, a log line) can carry account data.
"""

from __future__ import annotations

import asyncio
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
from primer.llm.antigravity.process import (
    _STAGED_CLI_FILES,
    _STAGED_ROOT_FILES,
    _copy_regular,
    antigravity_child_env,
    resolve_source_gemini_home,
)

#: The minimum agy CLI version the provider runs. The stream-json contract
#: the adapter relies on is pinned to it; older CLIs get a clean failure
#: instead of a half-working stream.
MINIMUM_VERSION = (1, 5, 0)

_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")

#: A model id token: lowercase, alphanumeric, ``.``, ``_`` or ``-`` (the id
#: is the first column of the ``agy models`` table).
_MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

#: ANSI escape sequences the CLI may interleave with the table rows.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

#: Each CLI call is bounded; a hung CLI is group-killed and reported as missing.
_CALL_TIMEOUT_S = 10.0

#: The models probe is bounded: a hung CLI must not hold a provider probe open.
_MODELS_TIMEOUT_S = 15.0


@dataclass(frozen=True)
class RuntimeStatus:
    """What the host can say about the agy CLI.

    Deliberately holds no account data: any field the CLI's output prints
    (an email, a plan, a workspace) is not read -- it stays on the child's
    stdout/stderr and dies with it.
    """

    host: str
    installed: bool
    version: str | None
    logged_in: bool
    meets_minimum: bool


def parse_models_output(text: str) -> list[dict[str, Any]]:
    """The model names of an ``agy models`` stdout.

    Ignores blank lines, ANSI/spinner ``\\r`` fragments and header or
    progress lines. A model line is either TWO OR MORE whitespace-separated
    tokens whose first matches :data:`_MODEL_ID_RE` and contains a ``-`` or
    ``.`` (``gemini-4-neon-high             Gemini 4 Neon (High)``), or a
    SINGLE token matching :data:`_MODEL_ID_RE` (a test double that prints
    bare ids). Model ids are deduplicated in order. No invented
    ``context_length``: the CLI prints none, so neither is made up.
    """
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for fragment in re.split(r"[\r\n]", text):
        row = _ANSI_RE.sub("", fragment).strip()
        if not row:
            continue
        tokens = row.split()
        first = tokens[0]
        if not _MODEL_ID_RE.match(first):
            continue  # a header, a progress line, a spinner redraw
        if len(tokens) >= 2 and ("-" in first or "." in first):
            model_id = first
        elif len(tokens) == 1 and _MODEL_ID_RE.match(first):
            model_id = first
        else:
            continue
        if model_id in seen:
            continue
        seen.add(model_id)
        models.append({"name": model_id})
    return models


async def _run(
    binary_path: str,
    *args: str,
    env: Mapping[str, str],
    timeout: float = _CALL_TIMEOUT_S,
) -> tuple[int, str] | None:
    """Run ``binary_path *args`` and return ``(returncode, stdout+stderr)``,
    or None when it cannot be used.

    ``None`` when the binary is missing, or it does not finish within
    ``timeout`` (its process group is then killed, so a hung CLI leaves no
    residue). A cancel of the caller kills the group the same way, before
    the cancellation propagates. ``env`` replaces the worker's environment
    wholesale -- the caller builds it (e.g. :func:`antigravity_child_env`).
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
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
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


def _parse_version(text: str) -> str | None:
    """The first ``X.Y.Z`` of the ``--version`` line, or None."""
    match = _VERSION_RE.search(text)
    return match.group(0) if match else None


def _stage_probe_home(staging: Path, gemini_home: str | None) -> Path:
    """The probe's fake ``HOME``: 0700, with the operator's antigravity
    state staged (a source that is not a regular file is refused, so a
    planted symlink never leaves the staging)."""
    fake_home = staging / "home"
    staged_gemini = fake_home / ".gemini"
    staged_cli = staged_gemini / "antigravity-cli"
    fake_home.mkdir()
    os.chmod(fake_home, 0o700)
    staged_gemini.mkdir()
    os.chmod(staged_gemini, 0o700)
    staged_cli.mkdir()
    os.chmod(staged_cli, 0o700)
    source_home = resolve_source_gemini_home(gemini_home)
    for name in _STAGED_ROOT_FILES:
        _copy_regular(source_home / name, staged_gemini / name)
    for name in _STAGED_CLI_FILES:
        _copy_regular(source_home / "antigravity-cli" / name, staged_cli / name)
    return fake_home


async def _probe(
    binary_path: str,
    *,
    gemini_home: str | None = None,
    pass_env: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], RuntimeStatus]:
    """One staged probe of the agy CLI on this host.

    Stages a minimal isolated 0700 temp ``HOME`` (see
    :func:`_stage_probe_home`), runs ``<binary> --version`` (bounded,
    process-group killed on timeout or cancel) and, when the version meets
    the minimum, ``<binary> models`` (same bounds). Logged in iff the
    models probe exits 0 and parses to at least one model. The temp
    directory is removed either way.
    """
    host = socket.gethostname()
    staging = Path(tempfile.mkdtemp(prefix="primer-ag-status-"))
    try:
        os.chmod(staging, 0o700)
        fake_home = _stage_probe_home(staging, gemini_home)
        env = antigravity_child_env(pass_env, fake_home=fake_home)
        version_result = await _run(binary_path, "--version", env=env)
        version = _parse_version(version_result[1]) if version_result is not None else None
        if version is None:
            return [], RuntimeStatus(host=host, installed=False, version=None, logged_in=False, meets_minimum=False)
        version_tuple = tuple(int(part) for part in version.split("."))
        meets_minimum = version_tuple >= MINIMUM_VERSION
        st = RuntimeStatus(
            host=host,
            installed=True,
            version=version,
            logged_in=False,
            meets_minimum=meets_minimum,
        )
        if not meets_minimum:
            return [], st
        models_result = await _run(
            binary_path, "models", env=env, timeout=_MODELS_TIMEOUT_S
        )
        if models_result is not None and models_result[0] == 0:
            models = parse_models_output(models_result[1])
            if models:
                return models, RuntimeStatus(
                    host=host,
                    installed=True,
                    version=version,
                    logged_in=True,
                    meets_minimum=meets_minimum,
                )
        return [], st
    finally:
        shutil.rmtree(staging, ignore_errors=True)


async def runtime_status(
    binary_path: str,
    *,
    gemini_home: str | None = None,
    pass_env: Sequence[str] = (),
) -> RuntimeStatus:
    """Check the agy CLI on THIS host: installed, at or above the minimum,
    logged in.

    ``host`` is ``socket.gethostname()`` -- the worker answering, which is
    what a "your CLI is not logged in ON <host>" error must name.
    """
    _models, st = await _probe(
        binary_path, gemini_home=gemini_home, pass_env=pass_env
    )
    return st


async def discover_models(
    binary_path: str,
    *,
    gemini_home: str | None = None,
    pass_env: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], RuntimeStatus]:
    """The models the operator's agy CLI can serve, on this host.

    Fails cleanly (``([], status)``) when the CLI is missing, below the
    minimum or not logged in. Otherwise the bounded ``agy models`` probe
    (a staged throwaway home, see :func:`_probe`) comes back as a list of
    ``{"name": <id>}`` (deduplicated, no invented ``context_length``).
    """
    return await _probe(
        binary_path, gemini_home=gemini_home, pass_env=pass_env
    )
