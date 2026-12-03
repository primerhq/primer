"""The docs for the ``client`` toolset: the server-defined tools that notify the attached
browser (batch 1).

The doc is written from ``primer/toolset/client.py``: the tool is NOTIFYING, so the
runner answers the call itself with its fixed acknowledgement and the attached clients
execute it best-effort off the workspace tap; an agent can act on the UI without ever
being able to hang on it. Arguments still validate against the args_schema at the
runner, so the only refusal is a schema failure. Example args validate against the live
args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "open_file": ToolDoc(
        purpose="Ask the attached console to open a workspace file in the user's viewer.",
        when=(
            "Use when the user should look at a file you produced or referenced "
            "(``line`` scrolls the viewer to it, 1-based); not for reading the file's "
            "bytes (use ``read``) and not for anything that must finish before you go on: "
            "it is notifying, the answer is the runner's own acknowledgement and the real "
            "open happens in the browser, best-effort."
        ),
        returns=(
            '``{"delivered": true}``: the runner\'s acknowledgement; the file opens in '
            "the console when a client is attached."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="``path`` is missing, or ``line`` is below 1",
            ),
        ),
        examples=(
            ToolExample(
                args={"path": "docs/report.md", "line": 12},
                returns='{"delivered": true}',
            ),
            ToolExample(
                args={"path": "docs/report.md", "line": 0},
                returns="error validation-error: line: input should be greater than or equal to 1",
            ),
        ),
    ),
}
