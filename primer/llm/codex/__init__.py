"""The codex agent-runtime provider: drives the operator's logged-in codex CLI.

See the per-step process in ``primer/llm/codex/adapter.py``; the rest of this
package is the app-server wire (``wire``), the child lifecycle (``process``),
the event translation (``translate``) and the host status check (``status``).
"""

from primer.llm.codex.adapter import CodexLLM

__all__ = ["CodexLLM"]
