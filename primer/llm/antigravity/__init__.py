"""The antigravity provider: drives the operator's logged-in ``agy`` CLI.

One fresh CLI process per model step (spec 6.2, agent-runtime edition): the
staged isolated home carries the operator's antigravity-cli state, the step's
agent markdown and the tool gate ride on the worker's scratch directory, the
structured tail rides on stdin, and the CLI's stream-json stdout is translated
onto primer stream events (translate.py). The process dies only via its
process group (SIGKILL) and its temp directory is removed with it, so a step
leaves no live process, no directory and no worker secret behind (process.py).
"""

from primer.llm.antigravity.adapter import AntigravityLLM

__all__ = ["AntigravityLLM"]
