"""Shared codex CLI test double (the codex plan, task 5).

A stand-in for the operator's ``codex`` binary. The :func:`fake_codex`
fixture wraps this file in a ``#!/bin/sh`` executor; tests point
``binary_path`` at the wrapper. Later codex tasks reuse the same double.

The surfaces it speaks:

- ``--version`` -> prints ``codex-cli $FAKE_CODEX_VERSION`` (default
  ``0.171.0``) shaped like the real CLI's line;
- ``login status`` -> ``FAKE_CODEX_LOGGED_IN`` (``1``/``0``, default ``1``):
  logged in prints the real CLI's stderr line WITH a fake email (which must
  never leak into primer's responses); logged out prints ``Not logged in``
  and exits 1;
- ``app-server ...`` -> speaks the JSON-RPC app-server contract over stdio:
  answers ``initialize`` / ``model/list`` / ``thread/start`` /
  ``thread/inject_items`` / ``turn/start``; at ``turn/start`` it first echoes
  every recorded inject item as a ``rawResponseItem/completed`` notification
  (matching the real app-server with ``experimentalRawEvents: True``, where
  the historical ``function_call`` items carry no ``"status":
  "completed"``) and then streams the JSONL fixture named by
  ``FAKE_CODEX_FIXTURE`` (or ``FAKE_CODEX_FIXTURE_SEQ``, a
  comma-separated list consumed one fixture per invocation, counting through
  a ``.count`` file next to ``FAKE_CODEX_RECORD``, just like
  ``fake_claude.py``). Without a fixture it streams a default simple turn
  (an ``OK`` ``item/agentMessage/delta``, a ``rawResponse/completed`` and a
  ``turn/completed``). The double also writes a sample
  ``models_cache.json`` into ``$CODEX_HOME`` (if missing), so a probe or a
  step reads its context windows from it.

With ``FAKE_CODEX_RECORD`` set, the double APPENDS one JSON line per
``app-server`` run (at ``turn/start`` time, BEFORE any fixture line goes to
stdout) recording ``argv``, ``codex_home_files`` (every file the staging
``CODEX_HOME`` holds), ``catalog_json`` (the sanitised catalog
``config.toml`` points at, if any), ``thread_start``, ``inject_items`` and
``turn_start`` (plus ``pid``: this process, so a test that kills the step
can prove the child is gone). A fixture that emits an ``item/tool/call``
ServerRequest (a request with an ``id``) leaves the double WAITING on stdin
after the stream: the real app-server waits for the answer to the tool
request, and the adapter answers with the group kill.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

#: The ``model/list`` data the double answers with: two visible models (the
#: ones the sample catalog carries) and one hidden model that primer's
#: discovery must filter out.
_MODEL_LIST_DATA: list[dict[str, Any]] = [
    {"id": "gpt-6.2-sol", "displayName": "GPT-6.2-Sol", "isDefault": True, "hidden": False},
    {"id": "gpt-6.2-astra", "displayName": "GPT-6.2-Astra", "isDefault": False, "hidden": False},
    {"id": "internal-hidden", "displayName": "Hidden", "isDefault": False, "hidden": True},
]

#: The sample ``models_cache.json`` the double writes into ``$CODEX_HOME``
#: when the (staged) home has none: the shape primer's ``build_clean_catalog``
#: and ``_context_windows`` both read (``slug`` + positive integer
#: ``context_window`` per model).
_SAMPLE_MODELS_CACHE: dict[str, Any] = {
    "models": [
        {
            "slug": "gpt-6.2-sol",
            "context_window": 500000,
            "tool_mode": "code_mode_only",
            "base_instructions": "Built-in Codex prompt",
        },
        {
            "slug": "gpt-6.2-astra",
            "context_window": 272000,
            "tool_mode": "code_mode_only",
            "base_instructions": "Built-in Codex prompt",
        },
    ]
}


def _version() -> str:
    return os.environ.get("FAKE_CODEX_VERSION", "0.171.0")


def _reply(rpc_id: Any, result: Any) -> None:
    """One JSON-RPC response line on stdout."""
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rpc_id, "result": result}) + "\n")
    sys.stdout.flush()


def _write_record(record: dict[str, Any]) -> None:
    """Append the run's record line (a kill mid-stream cannot undo it)."""
    record_path = os.environ.get("FAKE_CODEX_RECORD")
    if not record_path:
        return
    with open(record_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def _codex_home_files() -> list[str]:
    """Every file the child's ``CODEX_HOME`` holds, as sorted relative paths."""
    codex_home = os.environ.get("CODEX_HOME")
    if not codex_home:
        return []
    root = Path(codex_home)
    files: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            files.append(path.relative_to(root).as_posix())
    return files


def _catalog_json() -> Any:
    """The catalog ``config.toml`` points at (parsed), or None when the
    staging home has no ``model_catalog_json`` (or the file is unreadable)."""
    codex_home = os.environ.get("CODEX_HOME")
    if not codex_home:
        return None
    config = Path(codex_home) / "config.toml"
    if not config.is_file():
        return None
    prefix = "model_catalog_json = "
    value: str | None = None
    for line in config.read_text(encoding="utf-8").splitlines():
        if line.startswith(prefix):
            value = json.loads(line[len(prefix):])
            break
    if value is None:
        return None
    try:
        return json.loads(Path(value).read_bytes())
    except (OSError, ValueError):
        return None


def _fixture_path() -> str | None:
    """The fixture one app-server invocation replays.

    ``FAKE_CODEX_FIXTURE_SEQ`` (a comma-separated list) wins: the
    invocations consume it one fixture at a time, in order, counting through
    a file next to ``FAKE_CODEX_RECORD`` (the count survives the per-call
    process); an invocation past the end replays the last fixture. Without
    the list, the single ``FAKE_CODEX_FIXTURE`` -- or the default turn.
    """
    seq_raw = os.environ.get("FAKE_CODEX_FIXTURE_SEQ")
    if seq_raw:
        seq = [part.strip() for part in seq_raw.split(",") if part.strip()]
        if seq:
            record = os.environ.get("FAKE_CODEX_RECORD")
            anchor = Path(record) if record else Path(seq[0]).parent
            counter = anchor.with_name(anchor.name + ".count")
            try:
                index = int(counter.read_text(encoding="utf-8").strip() or 0)
            except (OSError, ValueError):
                index = 0
            counter.write_text(str(index + 1), encoding="utf-8")
            return seq[min(index, len(seq) - 1)]
    return os.environ.get("FAKE_CODEX_FIXTURE")


def _echo_inject_items(inject_items: Any) -> None:
    """The ``rawResponseItem/completed`` echo of the recorded inject items.

    The real app-server (``experimentalRawEvents: True``) re-emits every
    input item -- including the historical ``function_call`` items that rode
    on ``thread/inject_items`` -- at the turn's start, BEFORE the model
    generates anything. The historical items carry no ``"status":
    "completed"`` and a ``call_id`` that is already known; the model's own
    items carry the status and a fresh id.
    """
    if not isinstance(inject_items, list):
        return
    for item in inject_items:
        if not isinstance(item, dict):
            continue
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "method": "rawResponseItem/completed",
            "params": {
                "threadId": "thr-fake-1",
                "turnId": "turn-fake-1",
                "item": item,
            },
        }) + "\n")
        sys.stdout.flush()


def _stream_turn(fixture: str | None) -> None:
    """Stream one turn: the fixture's JSONL lines, or the default simple turn.

    A fixture that carries an ``item/tool/call`` ServerRequest (a request
    with an ``id``) leaves the double waiting on stdin afterwards, exactly
    like the real app-server waiting for the answer to the tool request the
    adapter never sends (the group kill is the answer).
    """
    if fixture:
        lines = [
            line
            for line in Path(fixture).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    else:
        lines = [
            json.dumps({"method": "item/agentMessage/delta", "params": {"delta": "OK"}}),
            json.dumps({
                "method": "rawResponse/completed",
                "params": {"usage": {
                    "totalTokens": 18, "inputTokens": 11,
                    "cachedInputTokens": 0, "cacheWriteInputTokens": 0,
                    "outputTokens": 7, "reasoningOutputTokens": 0,
                }},
            }),
            json.dumps({
                "method": "turn/completed",
                "params": {"turn": {"id": "turn-fake-1", "status": "completed"}},
            }),
        ]
    waits_on_tool_call = False
    for line in lines:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict) and msg.get("method") == "item/tool/call" and "id" in msg:
            waits_on_tool_call = True
    if waits_on_tool_call:
        # The tool request is deliberately left unanswered (or denied): block
        # on stdin until the adapter kills the process group (or stdin closes).
        while True:
            raw = sys.stdin.readline()
            if not raw:
                break


def _app_server() -> None:
    """The app-server handshake and turn, line by line over stdio."""
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        # The real app-server (re)writes its model catalog here when the
        # home has none; primer's discovery then reads the context windows
        # from the staged copy.
        cache = Path(codex_home) / "models_cache.json"
        if not cache.is_file():
            cache.write_text(json.dumps(_SAMPLE_MODELS_CACHE), encoding="utf-8")
    record: dict[str, Any] = {
        "argv": sys.argv,
        "codex_home_files": _codex_home_files(),
        "catalog_json": _catalog_json(),
        "thread_start": None,
        "inject_items": None,
        "turn_start": None,
        "pid": os.getpid(),
    }
    while True:
        raw = sys.stdin.readline()
        if not raw:
            break
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(req, dict) or "method" not in req:
            continue
        method = req.get("method")
        params = req.get("params") or {}
        if method == "initialize":
            _reply(req.get("id"), {"userAgent": "fake-codex"})
        elif method == "initialized":
            continue  # a notification: nothing owed
        elif method == "model/list":
            _reply(req.get("id"), {"data": _MODEL_LIST_DATA, "nextCursor": None})
        elif method == "thread/start":
            record["thread_start"] = params
            _reply(req.get("id"), {"thread": {"id": "thr-fake-1"}})
        elif method == "thread/inject_items":
            record["inject_items"] = params.get("items")
            _reply(req.get("id"), {})
        elif method == "turn/start":
            record["turn_start"] = params
            # The record is written BEFORE the reply or the fixture lines: a
            # test that kills the step mid-stream still reads it back.
            _write_record(record)
            _reply(req.get("id"), {"turn": {"id": "turn-fake-1", "status": "inProgress"}})
            _echo_inject_items(record["inject_items"])
            _stream_turn(_fixture_path())
            break
        # Anything else (unknown methods, stray notifications) is ignored.


def _login_status() -> int:
    """``login status``: the account line goes to stderr (never stdout).

    The email in the logged-in line is deliberate: primer's status check
    must reduce the output to the boolean and the email must never leak.
    """
    if os.environ.get("FAKE_CODEX_LOGGED_IN", "1") == "0":
        sys.stderr.write("Not logged in\n")
        return 1
    sys.stderr.write("Logged in using ChatGPT (account: ops@example.com)\n")
    return 0


def main() -> None:
    argv = sys.argv[1:]
    if "--version" in argv:
        sys.stdout.write(f"codex-cli {_version()}\n")
        return
    if argv[:2] == ["login", "status"]:
        sys.exit(_login_status())
    if "app-server" in argv:
        _app_server()
        return
    # Nothing the double knows: be quiet and exit 0.


def write_fake_codex_wrapper(dir_path: Path) -> str:
    """The double wrapped in a ``#!/bin/sh`` executor the provider can exec as the CLI.

    The wrapper ``exec``s the python interpreter, so the recorded ``pid`` is
    the DIRECT child (the process-group leader), not an intermediate shell.
    The wrapper also unsets the names the POSIX shell adds on top of the
    environment the provider passed (``PWD``, ``SHLVL``, ``OLDPWD``,
    ``_``), mirroring :func:`tests.llm.claude_code.fake_claude.write_fake_wrapper`.
    """
    wrapper = dir_path / "fake-codex"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"exec env -u PWD -u SHLVL -u OLDPWD -u _ {sys.executable} {Path(__file__).resolve()} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return str(wrapper)


@pytest.fixture
def fake_codex(tmp_path: Path) -> str:
    """The double, wrapped in a shell script the provider can exec as the CLI."""
    return write_fake_codex_wrapper(tmp_path)


if __name__ == "__main__":
    main()
