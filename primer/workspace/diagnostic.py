"""What a workspace diagnostic command may be: one short program, never a shell string.

The route calls :func:`parse_diagnostic_command` with the allowlist (which program), every backend calls it again
without one: the string is split with ``shlex`` into an argv LIST run WITHOUT a shell, and anything a shell would act on
is refused, inert or not, so a mistake is not hidden and a backend that used a shell stays safe.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence

# The route's allowlist. ``printenv`` takes exactly ONE named variable, never none, so it cannot dump the environment.
DIAGNOSTIC_COMMANDS: frozenset[str] = frozenset({"echo", "pwd", "whoami", "uname", "ls", "printenv"})
_ENV_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Characters a shell would act on, plus the escape character. Any argv element containing one is refused.
_SHELL_METACHARACTERS = frozenset(";&|<>`$()\\")
# A line break or NUL inside the raw command is refused before it is split (``shlex`` would treat a newline as a space).
_CONTROL_CHARACTERS = frozenset("\n\r\x00")


class DiagnosticCommandError(ValueError):
    """Not an acceptable diagnostic: ``code`` is ``command_not_whitelisted`` (``head``) or ``command_rejected``."""

    def __init__(self, message: str, *, code: str = "command_rejected", head: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.head = head


def parse_diagnostic_command(
    command: str | Sequence[str], *, allowed: frozenset[str] | None = None,
) -> list[str]:
    """The argv of ``command``, or :class:`DiagnosticCommandError`.

    No element may hold a shell metacharacter or control character, no raw string a line break; with ``allowed``,
    argv[0] in it.
    """
    if isinstance(command, str):
        if any(c in command for c in _CONTROL_CHARACTERS):
            raise DiagnosticCommandError("the command contains a line break or control character")
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            raise DiagnosticCommandError(f"the command cannot be parsed: {exc}") from exc
    else:
        argv = list(command)
        if not all(isinstance(a, str) for a in argv):
            raise DiagnosticCommandError("every argument must be a string")
    if not argv:
        raise DiagnosticCommandError("the command is empty")
    for arg in argv:
        if any(c in _CONTROL_CHARACTERS for c in arg):
            raise DiagnosticCommandError("an argument contains a line break or control character")
        bad = sorted(c for c in arg if c in _SHELL_METACHARACTERS)
        if bad:
            raise DiagnosticCommandError(
                f"the command contains shell syntax ({' '.join(repr(c) for c in bad)}); "
                "it is run as a plain program with arguments, never through a shell"
            )
    if allowed is not None and argv[0] not in allowed:
        raise DiagnosticCommandError(
            f"diagnostic command {argv[0]!r} is not on the allowlist; allowed commands are: {sorted(allowed)}",
            code="command_not_whitelisted", head=argv[0],
        )
    if allowed is not None and argv[0] == "printenv" and (len(argv) != 2 or not _ENV_VARIABLE.fullmatch(argv[1])):
        raise DiagnosticCommandError("printenv takes exactly one variable name (it never dumps the whole environment)")
    return argv


__all__ = ["DIAGNOSTIC_COMMANDS", "DiagnosticCommandError", "parse_diagnostic_command"]
