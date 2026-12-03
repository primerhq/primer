"""The docs for the ``workspace_events`` toolset: the generated REST tool that backfills
a workspace's recent tap events (batch 1).

The doc is written from the route in ``primer/api/routers/workspaces.py`` (list_workspace_events)
and the exception handlers in ``primer/api/errors.py`` (404 not-found, 500 storage-error).
The route reads the most-recent ``limit`` tap events across all of the workspace's
sessions, oldest-first, from the tail of each session's message log (the same reader the
live tap SSE stream uses), and the access guard answers not-found for a workspace the
caller's person holds no level on. Example args validate against the live args_schema at
catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

#: The sentence a tool that names a workspace adds to its ``when``: what the caller's
#: access decides (``_require_workspace`` in the router).
_ACCESS = (
    " A workspace you hold no access to answers type=not-found, as an unknown id does; "
    "a level below the one the tool needs answers type=forbidden."
)

DOCS: dict[str, ToolDoc] = {
    "list_workspace_events": ToolDoc(
        purpose="Read the most-recent tap events across all of a workspace's sessions (a bounded backfill).",
        when=(
            "Use when a panel opens after a workspace's events already happened: the "
            "live tap stream connects live-from-now, so it would see nothing, and this "
            "bounded backfill seeds the activity view; the live tap then tails from now "
            "and the two dedupe the seam by (session_id, seq). Not for one session's "
            "transcript (use ``read_workspace_session_messages``) or for the live stream "
            "itself. Needs read access on the workspace." + _ACCESS
        ),
        returns=(
            "``{items: [TapEvent, ...]}``: the most-recent ``limit`` events (1 to 500, "
            "default 200) across the workspace's sessions, oldest-first, each a wire-shape "
            "TapEvent (``class``, ``ts``, ``seq``, ``session_id``, ``payload``); a "
            "session whose log has not flushed yet contributes nothing rather than "
            "erroring."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such workspace, or you hold no access to it"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access on the workspace"),
            ToolErrorDoc(type="validation-error", meaning="``limit`` is outside 1 to 500"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the session logs"),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "limit": 50},
                returns="{items: [the 50 most-recent tap events, oldest-first]}",
            ),
            ToolExample(
                args={"workspace_id": "nope", "limit": 50},
                returns="error not-found: the workspace does not exist",
            ),
        ),
    ),
}
