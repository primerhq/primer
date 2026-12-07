"""The built-in ``diagnostics`` toolset: the self-repair surface for agents.

Admin-only (spec 5.8): the installation facts, the in-memory log, metrics
and span buffers, the verified-patch store, the self-restart and the
GitHub remote actions. Reserved (its id short-circuits the ``Toolset``
row lookup, like ``misc`` and ``web``) and built once at app startup;
every string a tool returns passes the span mask, so a secret a user
pasted into a log line never leaves the server on this surface.
"""

from primer.toolset.diagnostics.tools import build_diagnostics_toolset

__all__ = ["build_diagnostics_toolset"]
