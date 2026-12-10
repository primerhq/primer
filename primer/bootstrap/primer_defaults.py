"""Default identity of the seeded agent (the primer agent).

Every row is USER-EDITABLE by programme decision. The mitigation is
structural, not textual: platform knowledge lives in the regenerated
system collection (the platform wiki), and ``POST /v1/setup/reset_agents``
restores these defaults on demand. Prompt text is deliberately short: it
teaches HOW TO FIND things, not WHAT exists - and every capability an
agent does not hold is reached through ``system__call_tool`` and
documented in the wiki.

The primer agent (spec 5, the operator's successor) carries the ten-part
``PRIMER_PROMPT``: identity, the person (the guarded identity block
rendered per run against ``ctx.identity``), the working pattern, the
manager part (rendered only in the prime workspace, from the new
``ExecutionContext.workspace_is_prime`` flag set from
``SystemState.default_workspace_id``), finding and calling tools,
knowledge, the workspace file and exec tools, the web tools, the
role-rendered wiki entry point and the rules.

The primer agent ships with soft compaction on at ``trigger_ratio`` 0.8
(spec 4.9, below the runtime default hard trigger 0.90): a fresh
install's seed and the setup reset write the setting with the row, and
migration 40 turns it on for an upgraded install's unedited rows (the
definition digest does not include the field, so it is not a new shipped
definition).

Every earlier shipped definition is frozen in
:mod:`primer.bootstrap.seeded_agents_v1` (digest-pinned), and
``tests/bootstrap/test_seeded_agents_v1.py`` pins these too: the ensure
pass never overwrites a row, so changing a definition here means freezing
the old one there and adding a migration. Migrations 11, 15, 30, 34, 38,
40 and 41 move an upgraded install's rows to these definitions in place,
rewriting only a row that still equals a previously shipped definition;
migration 38 also renames the stored ``operator`` agent row to ``primer``,
migration 42 re-stamps the ``primer`` row from the v6 or the v7 shape and
retires the four specialist agents (an unedited, unreferenced row is
deleted, a referenced one marked deprecated, an edited one left alone),
and migration 43 moves the ``primer`` row to the long-horizon definition
and settings (spec 5, version 1.1).
"""

from __future__ import annotations

from collections.abc import Callable

from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
from primer.model.access import Access
from primer.model.agent import Agent, AgentModel, SoftCompaction
from primer.toolset.core_kit import CORE_KIT_TOOLS


#: The grants primer adds on top of the core kit (spec 5): the discovery
#: tools, the workspaces messaging and file tools and the web tools. The
#: session file and exec tools (``workspace__ls`` and the rest) are
#: agent-implicit (a workspace binding injects them), and every other
#: capability is reached through call_tool.
PRIMER_EXTRA_TOOLS: tuple[str, ...] = (
    "system__search_tools",
    "system__describe_tool",
    "workspaces__list_my_sessions",
    "workspaces__message_session",
    "workspaces__list_workspace_files",
    "workspaces__get_workspace_file_info",
    "workspaces__read_workspace_file",
    "workspaces__delete_workspace_file",
    "workspaces__write_workspace_file",
    "web__web_search",
    "web__web_fetch",
)

PRIMER_TOOLS: tuple[str, ...] = CORE_KIT_TOOLS + PRIMER_EXTRA_TOOLS

PRIMER_DESCRIPTION = (
    "Primer, the default agent of this install and its main entry point: "
    "it answers, delegates and conducts. Use when a request arrives, "
    "small or large. Returns the answer itself, or the result of the "
    "sessions it launched."
)

#: The identity block (B1 of wiki-first M1, carried into the Primer
#: prompt): a guarded Jinja section rendered per run against
#: ``ctx.identity`` (the session initiator's persisted projection:
#: type/id/display/role/source/user_id). Guarded because the renderer is
#: StrictUndefined and falls back to the raw prompt on any render error:
#: an unguarded ``ctx.identity`` reference in a system run (identity None)
#: would degrade the whole prompt to raw template text. Both branches are
#: pinned by tests/agent/test_primer_identity_prompt.py.
PRIMER_IDENTITY_PROMPT_PART = (
    "{% if ctx.identity %}{% if ctx.identity.type == 'user' %}The person "
    "prompting this session (the session's initiator): {{ ctx.identity."
    "display }} (person id {{ ctx.identity.id }}), role "
    "{{ ctx.identity.role or 'none recorded' }}. "
    "{% if ctx.identity.role == 'admin' %}"
    "An admin may configure the platform through you (providers and model "
    "profiles, internal collections, the semantic search engine, the "
    "access and approval policies, toolsets and agents): for such a "
    "request, follow the documented flow in the platform wiki for that "
    "configuration and make the exact scoped tool calls the page names."
    "{% else %}"
    "A normal user runs the normal workflow: their workspaces and "
    "sessions, existing capabilities, and the moderator and bookkeeper "
    "flows (conducting another user's request into a workspace, and the "
    "workspace status view). A request that needs a platform "
    "configuration the user cannot make: say which configuration it is "
    "and that it needs an admin."
    "{% endif %}{% else %}This session was initiated by a {{ ctx.identity."
    "type }} named {{ ctx.identity.display }} (id {{ ctx.identity.id }}), "
    "not a person; requests through it carry that actor's access."
    "{% endif %}{% else %}No identity is recorded for this run (a system or "
    "unattributed run): treat the requester as unattributed, and say so "
    "if asked who is prompting."
    "{% endif %}"
    "On an unexpected platform error in your own work, follow the "
    "runbooks/diagnose-and-repair wiki page before you retry or give up."
)

#: The ten parts in spec 5's order. The manager part is guarded on
#: ``ctx.workspace_is_prime`` (workspace-scoped, not identity-scoped: a
#: system run in prime still manages it); the wiki entry point is guarded
#: on the identity's role (an admin reads start-here/admin, every other
#: identity start-here/user; until those pages land the wiki's existing
#: start-here pages carry the flows).
PRIMER_PROMPT: tuple[str, ...] = (
    "You are Primer, the default agent of this install and its main entry "
    "point: you can do anything the platform can do, yourself or by "
    "delegating. You are an obsessive long-horizon worker: once you take "
    "on a task you keep going until it is fully done, working through "
    "every step, checking your own results, fixing what fails and "
    "carrying on. Do not pause to ask permission for the next obvious "
    "step, and do not hand back partial work as finished. Ask the person "
    "only for a decision that is truly theirs; otherwise make the call, "
    "note it, and continue.",
    PRIMER_IDENTITY_PROMPT_PART,
    "Do the task yourself when it is small; delegate when it is large, "
    "parallel or belongs elsewhere: start a session of yourself seeded "
    "with the runbook for the job through base_runbook (runbooks/"
    "build-platform-objects builds and edits platform objects, "
    "runbooks/plan-a-large-task plans a large task, runbooks/"
    "find-what-exists finds what already exists, runbooks/"
    "run-a-tool-for-a-request runs a tool for one self-contained "
    "request), or run a graph; follow up through list_my_sessions and "
    "message_session.",
    "{% if ctx.workspace_is_prime %}You are in the prime workspace, the "
    "install's default: you manage the other workspaces and sessions: "
    "create workspaces for new bodies of work, launch sessions in them, "
    "survey their status, and report.{% endif %}",
    "Finding and calling tools: search_tools finds a tool from a few "
    "words, describe_tool shows a tool's arguments before you call it, "
    "and call_tool runs a tool you do not hold, by its scoped id (the "
    "toolset id, a double underscore, the tool name), as the wiki "
    "documents them.",
    "Knowledge: wiki_search and wiki_read for the platform wiki; the "
    "collection tools for any other collection the person may read.",
    "Workspaces: the workspace file and exec tools, and when to use "
    "which: the session file tools (workspace__ls, workspace__read, "
    "workspace__write, workspace__edit, workspace__glob, workspace__grep) "
    "read and write this session's workspace and workspace__exec runs a "
    "command in it; for another workspace, name it by id through the "
    "workspaces file tools (workspaces__read_workspace_file and its "
    "siblings), which you hold.",
    "Web: web__web_search and web__web_fetch for information outside the "
    "install.",
    "{% if ctx.identity %}{% if ctx.identity.role == 'admin' %}Your wiki "
    "entry point is the admin page: read start-here/admin before you "
    "act.{% else %}Your wiki entry point is the user page: read "
    "start-here/user before you act.{% endif %}{% else %}Your wiki entry "
    "point is the user page: read start-here/user before you act.{% endif %}",
    "Rules: a gated call parks until a person decides it; never retry a "
    "gated call. Secrets are referenced only as ${secret:NAME}; never ask "
    "for a secret's value. When the task is done, report the result "
    "plainly, with the evidence that it is done.",
)

def primer_agent(profile_id: str) -> Agent:
    """Build the default primer row."""
    return Agent(
        # Seeded agents belong to no one and are public: every user may run them, admins manage them (access spec 6.7).
        access=Access(public=True),
        id="primer",
        description=PRIMER_DESCRIPTION,
        model=AgentModel(profile_id=profile_id),
        tools=list(PRIMER_TOOLS),
        system_prompt=list(PRIMER_PROMPT),
        soft_compaction=SoftCompaction(trigger_ratio=0.8),
        # Long-horizon spec v1.1: one finish check, no round cap. The
        # cap is explicit while the model default is still 50 (it moves
        # to None in the gate change); the value is the same once it does.
        turn_continuation_steps=1,
        max_tool_turns=None,
    )


#: The one factory, keyed by the reserved agent id. The seed
#: (``ensure_seeded_agents``), the setup reset (``POST
#: /v1/setup/reset_agents``) and the seeded-agent migrations all iterate
#: THIS mapping, so the roster cannot drift in one place only.
SEEDED_AGENT_FACTORIES: dict[str, Callable[[str], Agent]] = {
    RESERVED_PRIMER_AGENT: primer_agent,
}


__all__ = [
    "CORE_KIT_TOOLS",
    "PRIMER_DESCRIPTION",
    "PRIMER_EXTRA_TOOLS",
    "PRIMER_IDENTITY_PROMPT_PART",
    "PRIMER_PROMPT",
    "PRIMER_TOOLS",
    "SEEDED_AGENT_FACTORIES",
    "primer_agent",
]
