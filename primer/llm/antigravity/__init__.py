"""The antigravity provider: drives the operator's logged-in ``agy`` CLI.

One fresh CLI process per model step: the staged isolated home carries the
operator's antigravity-cli state, the agent markdown and tool gate ride on
the worker's scratch directory, the structured tail rides on stdin, and the
CLI's stream-json stdout is translated onto primer stream events
(translate.py). The process dies only via its process group (SIGKILL) and
its temp directory is removed with it, so a step leaves no live process, no
directory and no worker secret behind."""

from primer.llm.antigravity.adapter import AntigravityLLM

__all__ = ["AntigravityLLM"]
