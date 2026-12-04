"""The docs for the ``system`` toolset's prime area: the one admin tool that
restores prime's shipped instructions (batch 7).

Every doc is written from the handler in ``primer/toolset/system.py``
(``_make_reset_prime_instructions_handler``) and the descriptor there: the
returns is the body ``primer.bootstrap.prime.reset_prime_agents_md`` answers,
and the errors are the ``error_type`` values the handler stamps. The example
args validate against the live args_schema at catalogue build (the tool takes
no arguments).
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "reset_prime_instructions": ToolDoc(
        purpose=(
            "Rewrite agents.md in the prime workspace with the platform's "
            "shipped version. Returns ``{workspace_id, path, bytes, "
            "shadows}``. Admin role."
        ),
        when=(
            "Use when prime's instructions were edited into a broken state "
            "and the user asked to restore them; not for editing them (write "
            "the file instead). Overwrites ``agents.md`` in the default "
            "workspace, whatever it holds, and nothing else: an ``AGENTS.md`` "
            "stays, and is not read while ``agents.md`` exists (``shadows`` "
            "is ``\"AGENTS.md\"`` then, else null); a symlinked ``agents.md`` "
            "is written where it points. Needs full access to the default "
            "workspace (prime): a person without it gets type=forbidden and "
            "nothing is written."
        ),
        returns="``{workspace_id, path, bytes, shadows}``.",
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds below full access on the default workspace (prime)",
            ),
            ToolErrorDoc(type="not-found", meaning="there is no default workspace yet"),
            ToolErrorDoc(
                type="conflict",
                meaning="the deployment refuses the default workspace (the topology forbids one)",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="a directory called agents.md is in the way",
            ),
            ToolErrorDoc(
                type="unavailable",
                meaning=(
                    "the workspace does not answer within its timeout (a "
                    "write given up on may still land, with the same shipped "
                    "text) or any other failure of the write"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns="{workspace_id, path, bytes, shadows}",
            ),
            ToolExample(
                args={},
                returns=(
                    "error forbidden: reset_prime_instructions needs full "
                    "access to the default workspace (prime); nothing was "
                    "written"
                ),
            ),
        ),
    ),
}
