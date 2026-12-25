"""The built-in ``diagnostics`` toolset: the self-repair surface for agents, admin-only.

Installation facts, the in-memory log, metrics and span buffers, the verified-patch store, self-restart and the
GitHub actions. Reserved (its id short-circuits the ``Toolset`` row lookup, like ``misc`` and ``web``) and
built once at startup. Every string a tool returns passes the span mask, so a secret pasted into a log line
never leaves the server here.
"""

from primer.toolset.diagnostics.tools import build_diagnostics_toolset

__all__ = ["build_diagnostics_toolset"]
