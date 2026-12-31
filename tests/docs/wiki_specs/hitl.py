"""The human-in-the-loop pages.

One :class:`PageSpec` per page of the section: ``ask-user`` (the pausing
question), ``inform-user`` (the one-way update), ``open-file`` (the file
the user can see in their console), ``artifacts`` (the web pages an agent
makes) and ``artifact-pages`` (what such a page can do).
"""

from tests.docs._wiki_specs import PageSpec, scoped

SPECS = (
    PageSpec("human-in-the-loop/ask-user", "Ask the user",
             "Pause the turn and ask a person a question, with optional multiple-choice options, an answer schema, and timeout.",
             "feature", 1,
             tools=scoped("system", "ask_user"),
             related=("human-in-the-loop/inform-user", "channels/reply-binding", "sessions/control-a-session"),
             must=("response_schema", "choices")),
    PageSpec("human-in-the-loop/inform-user", "Inform the user",
             "Send a person a one-way update and keep working.",
             "feature", 2,
             tools=scoped("misc", "inform_user"),
             related=("human-in-the-loop/ask-user", "channels/reply-binding")),
    PageSpec("human-in-the-loop/open-file", "Open a file for the user",
             "Open a workspace file in the user's console without waiting.",
             "feature", 3,
             tools=scoped("client", "open_file"),
             related=("human-in-the-loop/inform-user", "workspaces/in-session-file-tools")),
    PageSpec("human-in-the-loop/artifacts", "Artifacts",
             "Make a web page from files, publish it at an address of its own, and say who may open it.",
             "feature", 5,
             tools=scoped("artifacts", "create_artifact update_draft publish_artifact unpublish_artifact activate_version list_artifacts "
                                       "get_artifact set_artifact_access delete_artifact"),
             related=("human-in-the-loop/artifact-pages", "human-in-the-loop/canvas", "workspaces/stored-files"),
             must=("`preview_url`", "`needs`", "You can only ask", "2,000 files")),
    PageSpec("human-in-the-loop/artifact-pages", "What an artifact page can do",
             "Write an artifact's page: what the browser allows it, how it asks the viewer, and how it runs tools, agents and graphs.",
             "feature", 6,
             related=("human-in-the-loop/artifacts", "start-here/errors", "approvals/policies"),
             must=("/a/_client/primer.js", "primer.callTool", "primer.runAgent", "primer.runGraph", "primer.fetch", "primer.allow",
                   "`missing-item`", "`rejected`", 'type="module"')),
)
