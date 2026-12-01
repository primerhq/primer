"""Shared agy CLI test double (the antigravity plan, task 4).

A stand-in for the operator's ``agy`` binary. The :func:`fake_agy` fixture
wraps this file in a ``#!/bin/sh`` executor; tests point ``binary_path`` at
the wrapper. Later antigravity tasks (and the E2E tests) reuse the same
double.

The surfaces it speaks:

- ``--version`` -> prints ``agy version $FAKE_AGY_VERSION`` (default
  ``1.5.20``) shaped like the real CLI's line;
- ``models`` -> ``FAKE_AGY_LOGGED_IN`` (``1``/``0``, default ``1``) or
  ``FAKE_AGY_NOT_LOGGED_IN`` (``1``) selects the outcome: logged in writes
  the real CLI's stderr line WITH a fake email (deliberate account noise
  that primer must never leak) and prints ``$FAKE_AGY_MODELS`` (a
  ``agy models``-shaped table, default: two realistic rows) to stdout;
  logged out writes the error to stderr and exits 1;
- step mode (any ``-p`` argument) -> reads ONE line from stdin (the step's
  structured tail, parsed as JSON; ``None`` when empty), inspects the
  staging it was spawned in (the ``.gemini`` files under ``$HOME``, the
  step's ``agent.md`` and ``hooks.json`` under the working directory, and
  the bridge's ``mcp_config.json``) and streams the ``stream-json`` events
  named by ``FAKE_AGY_FIXTURE`` (a JSONL file) or ``FAKE_AGY_FIXTURE_SEQ``
  (a comma-separated list consumed one fixture per invocation, counting
  through a ``.count`` file next to ``FAKE_AGY_RECORD`` or the first
  fixture, just like ``fake_codex.py``). Without a fixture it streams a
  default simple turn (an ``OK`` ``text_delta`` and a ``SUCCESS`` result,
  both carrying the step's usage).

With ``FAKE_AGY_RECORD`` set, the double APPENDS one JSON line per step run
(BEFORE any fixture line goes to stdout) recording ``argv``, ``pid`` (this
process, so a test that kills the step can prove the child is gone),
``gemini_home_files``, ``agent_markdown``, ``hooks_json``, ``mcp_config``
and ``user_line``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

#: The ``models`` table the double prints when logged in and
#: ``FAKE_AGY_MODELS`` is not set: the header plus two realistic rows (the
#: first column is the model id, the rest the display name).
_DEFAULT_MODELS = (
    "Available models:\n"
    "gemini-4-neon-high             Gemini 4 Neon (High)\n"
    "gemini-3.8-flash-low           Gemini 3.8 Flash (Low)\n"
)

#: The default simple turn (no fixture): one ``text_delta`` step update and
#: a ``SUCCESS`` result, both carrying the step's usage.
_DEFAULT_TURN: tuple[str, ...] = (
    json.dumps({
        "event": "step_update",
        "step_update": {
            "conversation_id": "conv-fake-1",
            "step_index": 1,
            "step_type": "agent_response",
            "state": "ACTIVE",
            "text_delta": "OK",
            "usage": {"input_tokens": 11, "output_tokens": 7},
        },
    }),
    json.dumps({
        "event": "result",
        "result": {
            "conversation_id": "conv-fake-1",
            "status": "SUCCESS",
            "finished_reason": "STOP",
            "response": "OK",
            "usage": {"input_tokens": 11, "output_tokens": 7},
        },
    }),
)


def _version() -> str:
    return os.environ.get("FAKE_AGY_VERSION", "1.5.20")


def _write_record(record: dict[str, Any]) -> None:
    """Append the run's record line (a kill mid-stream cannot undo it)."""
    record_path = os.environ.get("FAKE_AGY_RECORD")
    if not record_path:
        return
    with open(record_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def _gemini_home_files() -> list[str]:
    """Every file the child's ``$HOME/.gemini`` holds, as sorted relative POSIX paths."""
    home = os.environ.get("HOME")
    if not home:
        return []
    root = Path(home) / ".gemini"
    files: list[str] = []
    try:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                files.append(path.relative_to(root).as_posix())
    except OSError:
        return []
    return files


def _agent_markdown() -> str | None:
    """The step's staged agent markdown (the full text), or None."""
    path = Path.cwd() / ".agents" / "agents" / "primer-step" / "agent.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _hooks_json() -> Any:
    """The workspace tool gate (parsed JSON), or None when the staging has none."""
    path = Path.cwd() / ".agents" / "hooks.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _mcp_config() -> Any:
    """The bridge's ``mcp_config.json`` (parsed JSON), or None when absent."""
    home = os.environ.get("HOME")
    if not home:
        return None
    path = Path(home) / ".gemini" / "config" / "mcp_config.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _fixture_path() -> str | None:
    """The fixture one step invocation replays.

    ``FAKE_AGY_FIXTURE_SEQ`` (a comma-separated list) wins: the invocations
    consume it one fixture at a time, in order, counting through a file next
    to ``FAKE_AGY_RECORD`` (the count survives the per-call process; next to
    the first fixture when the record is unset), just like ``fake_codex.py``;
    an invocation past the end replays the last fixture. Without the list,
    the single ``FAKE_AGY_FIXTURE`` -- or the default turn.
    """
    seq_raw = os.environ.get("FAKE_AGY_FIXTURE_SEQ")
    if seq_raw:
        seq = [part.strip() for part in seq_raw.split(",") if part.strip()]
        if seq:
            record = os.environ.get("FAKE_AGY_RECORD")
            anchor = Path(record) if record else Path(seq[0]).parent
            counter = anchor.with_name(anchor.name + ".count")
            try:
                index = int(counter.read_text(encoding="utf-8").strip() or 0)
            except (OSError, ValueError):
                index = 0
            counter.write_text(str(index + 1), encoding="utf-8")
            return seq[min(index, len(seq) - 1)]
    return os.environ.get("FAKE_AGY_FIXTURE")


def _step() -> None:
    """Step mode (a ``-p`` argument): record the staging, then stream the turn."""
    raw = sys.stdin.readline()
    user_line: Any = None
    if raw.strip():
        try:
            user_line = json.loads(raw)
        except ValueError:
            user_line = None
    record: dict[str, Any] = {
        "argv": sys.argv,
        "pid": os.getpid(),
        "gemini_home_files": _gemini_home_files(),
        "agent_markdown": _agent_markdown(),
        "hooks_json": _hooks_json(),
        "mcp_config": _mcp_config(),
        "user_line": user_line,
    }
    # The record is written BEFORE any line goes to stdout: a test that kills
    # the step mid-stream still reads the staging it ran in.
    _write_record(record)
    fixture = _fixture_path()
    if fixture:
        lines = [
            line
            for line in Path(fixture).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    else:
        lines = list(_DEFAULT_TURN)
    for line in lines:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _models() -> int:
    """``models``: the account line goes to stderr (never stdout).

    The email in the logged-in line is deliberate account noise: primer's
    status check must reduce the output to model names and the email must
    never leak.
    """
    if os.environ.get("FAKE_AGY_LOGGED_IN") == "0" or os.environ.get("FAKE_AGY_NOT_LOGGED_IN") == "1":
        sys.stderr.write("Error: not logged in (ops@example.com)\n")
        return 1
    sys.stderr.write("Signed in as ops@example.com\n")
    sys.stdout.write(os.environ.get("FAKE_AGY_MODELS") or _DEFAULT_MODELS)
    sys.stdout.flush()
    return 0


def main() -> None:
    argv = sys.argv[1:]
    if "--version" in argv:
        sys.stdout.write(f"agy version {_version()}\n")
        sys.stdout.flush()
        return
    if "models" in argv:
        sys.exit(_models())
    if any(a == "-p=" or a.startswith("-p") for a in argv):
        _step()
        return
    # Nothing the double knows: be quiet and exit 0.


def write_fake_agy_wrapper(dir_path: Path) -> str:
    """The double wrapped in a ``#!/bin/sh`` executor the provider can exec as the CLI.

    The wrapper ``exec``s the python interpreter, so the recorded ``pid`` is
    the DIRECT child (the process-group leader), not an intermediate shell.
    The wrapper also unsets the names the POSIX shell adds on top of the
    environment the provider passed (``PWD``, ``SHLVL``, ``OLDPWD``,
    ``_``), mirroring ``tests.llm.claude_code.fake_claude.write_fake_wrapper``.
    """
    wrapper = dir_path / "fake-agy"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"exec env -u PWD -u SHLVL -u OLDPWD -u _ {sys.executable} {Path(__file__).resolve()} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return str(wrapper)


@pytest.fixture
def fake_agy(tmp_path: Path) -> str:
    """The double, wrapped in a shell script the provider can exec as the CLI."""
    return write_fake_agy_wrapper(tmp_path)


if __name__ == "__main__":
    main()
