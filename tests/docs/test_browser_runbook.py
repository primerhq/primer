"""The browser runbook (docs/superpowers/plans/2026-12-12-workspace-browser.md, task 3): every
``agent-browser`` command in ``runbooks/use-a-browser`` goes through the workspace-local wrapper,
no password reaches a command line, and the pages that point agents at it actually link it.
"""

from __future__ import annotations

import json
import re

from tests.docs._wiki import repo_wiki

PAGES = repo_wiki().pages
PATH = "runbooks/use-a-browser"

_FENCE = re.compile(r"```(?P<info>[^\n`]*)\n(?P<body>.*?)```", re.DOTALL)
_BARE_AGENT_BROWSER = re.compile(r"(?<![\w/-])agent-browser\b")
_ALLOWED_BARE_COMMANDS = {"npm install -g agent-browser"}


def _commands(body: str) -> list[str]:
    """Every shell command the page shows: a ``workspace__exec`` JSON block's ``command`` value, or a bare
    line of a non-json fenced block (such as the human-typed login line).

    A JSON block that parses as an object is a tool call, never a shell script: its ``content`` or other
    argument values may themselves mention ``agent-browser`` in prose (the wrapper's own source), which is
    not a command line to check."""
    commands = []
    for match in _FENCE.finditer(body):
        block = match.group("body").strip()
        try:
            obj = json.loads(block)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            if obj.get("name") == "workspace__exec":
                command = obj.get("arguments", {}).get("command")
                if isinstance(command, str):
                    commands.append(command)
            continue
        for line in block.splitlines():
            line = line.strip()
            if line:
                commands.append(line)
    return commands


def test_the_browser_runbook_exists_with_a_runbook_block():
    assert PATH in PAGES, f"{PATH} is not in the built wiki"
    assert PAGES[PATH].meta.get("runbook", {}).get("kind"), f"{PATH} carries no runbook.kind"


def test_every_agent_browser_command_goes_through_the_wrapper():
    body = PAGES[PATH].body
    offenders = [
        command
        for command in _commands(body)
        if _BARE_AGENT_BROWSER.search(command) and command.strip() not in _ALLOWED_BARE_COMMANDS
    ]
    assert not offenders, f"bare agent-browser command(s), not through bin/agent-browser: {offenders}"


def test_no_password_reaches_a_command_line():
    body = PAGES[PATH].body
    assert not re.search(r"--password \S", body), "a --password value appears on a command line; use --password-stdin"
    commands = _commands(body)
    assert not any("${secret:" in command for command in commands), "a ${secret: placeholder appears in an agent-browser command"


def test_the_pointers_link_the_runbook():
    target = "](runbooks/use-a-browser)"
    missing = [path for path in ("start-here/user", "runbooks", "web/search-and-fetch") if target not in PAGES[path].body]
    assert not missing, f"does not link {PATH}: {', '.join(missing)}"
