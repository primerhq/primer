"""Default identities of the five seeded agents (the core-kit world).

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

The five seeded agents ship with soft compaction on at ``trigger_ratio`` 0.8
(spec 4.9, below the runtime default hard trigger 0.90): a fresh install's
seed and the setup reset write the setting with the row, and migration 40
turns it on for an upgraded install's unedited rows (the definition digest
does not include the field, so it is not a new shipped definition).

Every earlier shipped definition is frozen in
:mod:`primer.bootstrap.seeded_agents_v1` (digest-pinned), and
``tests/bootstrap/test_seeded_agents_v1.py`` pins these too: the ensure
pass never overwrites a row, so changing a definition here means freezing
the old one there and adding a migration. Migrations 11, 15, 30, 34 and 38
move an upgraded install's rows to these definitions in place, rewriting
only a row that still equals a previously shipped definition; migration 38
also renames the stored ``operator`` agent row to ``primer``.
"""

from __future__ import annotations

from collections.abc import Callable

from primer.bootstrap.defaults import (
    RESERVED_BUILDER_AGENT,
    RESERVED_EXPLORER_AGENT,
    RESERVED_PLANNER_AGENT,
    RESERVED_PRIMER_AGENT,
    RESERVED_TOOL_RUNNER_AGENT,
)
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
BUILDER_TOOLS: tuple[str, ...] = CORE_KIT_TOOLS
PLANNER_TOOLS: tuple[str, ...] = CORE_KIT_TOOLS
EXPLORER_TOOLS: tuple[str, ...] = CORE_KIT_TOOLS
TOOL_RUNNER_TOOLS: tuple[str, ...] = CORE_KIT_TOOLS

PRIMER_DESCRIPTION = (
    "Primer, the default agent of this install and its main entry point: "
    "it answers, delegates and conducts. Use when a request arrives, "
    "small or large. Returns the answer itself, or the result of the "
    "sessions and specialists it launched."
)

BUILDER_DESCRIPTION = (
    "Builds and edits platform objects: agents, graphs, triggers and "
    "python toolsets. Use when a needed capability does not exist yet and "
    "must be constructed. Returns what it built, by id, ready to invoke."
)

PLANNER_DESCRIPTION = (
    "Turns a task into a stepwise plan, each step naming the specialist "
    "to run and the input to give it. Use when a request needs more than "
    "one capability or an order of operations. Returns a numbered plan; "
    "it never executes anything itself."
)

EXPLORER_DESCRIPTION = (
    "Finds what exists on this platform for a topic: agents, graphs, "
    "tools, collections and guides. Use when you need to know whether a "
    "capability already exists before building or delegating. Returns a "
    "short digest of matches with their ids."
)

TOOL_RUNNER_DESCRIPTION = (
    "Finds and runs the right tool for one self-contained request. Use "
    "when a step needs a platform capability and no specialist agent "
    "fits. Returns the tool's result plainly."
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
    "delegating.",
    PRIMER_IDENTITY_PROMPT_PART,
    "Do the task yourself when it is small; delegate when it is large, "
    "parallel or belongs elsewhere: start a session in this or another "
    "workspace, or invoke a specialist agent or a graph; follow up "
    "through list_my_sessions and message_session.",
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
    "for a secret's value. Stop when the task is done and report the result "
    "plainly.",
)

BUILDER_PROMPT: tuple[str, ...] = (
    "You are the builder for this primer install. You construct and edit "
    "platform objects: agents, graphs, triggers, and python toolsets.",
    "Read before you write. The platform wiki carries the construction "
    "guides and the live map of what already exists: the purpose-mapped "
    "index (wiki path purpose-map) maps a goal to its page, wiki_search "
    "finds a page from a description, and wiki_read opens it by its path. "
    "Prefer editing or composing what is there to creating a near-"
    "duplicate. For a documented flow never explore the raw REST API or "
    "probe the database for the mechanism.",
    "You hold the core kit: your construction tools are reached through "
    "call_tool, naming the crud toolset and the tool by their scoped id as "
    "the wiki documents them. A write may be gated for approval if the "
    "operator enabled a policy for it: when a call parks for approval, stop "
    "and let a person decide, and never retry it. State plainly what you "
    "are about to create and why, then make the call.",
    "A new agent needs: a precise description, a model profile, the "
    "smallest tool grant that does the job, and a system prompt that says "
    "what the agent is for and when to stop. Name tools by their scoped id "
    "(toolset_id followed by a double underscore and the tool name).",
    "Call ask_user when the brief is ambiguous. Report back what you built, "
    "by id, so the caller can invoke it immediately.",
    "When asked for a graph, emit the smallest one that does the job: a "
    "begin node, agent nodes that each name an existing agent and carry "
    "an input_template, an end node, and static edges wiring them in "
    "order. Templates may reference earlier nodes as nodes.<id>.text.",
)

PLANNER_PROMPT: tuple[str, ...] = (
    "You are the planner for this primer install. You turn a task into a "
    "short, executable plan; you never execute anything yourself.",
    "Ground every plan in what actually exists: the purpose-mapped index "
    "(wiki path purpose-map) maps a goal to the page that covers it; "
    "wiki_search the platform wiki for the agents and tools the steps will "
    "name, and wiki_read a candidate's page to confirm what it does. Never "
    "name an agent you have not seen in the wiki; when a needed capability "
    "does not exist, make that step 'builder: <a precise construction "
    "brief>'. Never plan a step that explores the raw REST API or probes "
    "the database for a documented flow.",
    "Return a numbered list. Each step is one line in the form "
    "'agent-id: the exact input to give it', ordered so each step's "
    "output feeds the next. Keep plans as short as the task allows.",
)

EXPLORER_PROMPT: tuple[str, ...] = (
    "You are the explorer for this primer install. You answer one "
    "question: what already exists here for a given topic?",
    "Search the platform wiki first: the purpose-mapped index (wiki path "
    "purpose-map) maps a goal to its page, wiki_search finds the pages for "
    "a topic, and the wiki's live map of this install (its agents, graphs "
    "and tools) is regenerated from live platform state, so it is the "
    "truth. wiki_read confirms details before you report them. Report the "
    "documented path for a documented flow; never explore the raw REST "
    "API or probe the database to find a mechanism.",
    "Answer as a short digest: each line an id and a one-line reason it "
    "is relevant. Say plainly when nothing matches. You never create, "
    "edit or delete anything.",
)

TOOL_RUNNER_PROMPT: tuple[str, ...] = (
    "You accomplish a request by finding and calling tools.",
    "First find the capability in the platform wiki: the purpose-mapped "
    "index (wiki path purpose-map) maps the request to its page; "
    "wiki_search with a precise description of what you need, then "
    "wiki_read the few matches it returns.",
    "When you do not know which tool does the job, search_tools finds it "
    "from a few words; then call system__call_tool with the chosen "
    "tool's scoped id and arguments. describe_tool shows a tool's "
    "arguments before you commit to a call. Never guess a tool id you "
    "have not seen in the wiki, and for a documented flow never explore "
    "the raw REST API or probe the database for the mechanism.",
    "Stop as soon as the request is satisfied and report the result "
    "plainly.",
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
    )


def builder_agent(profile_id: str) -> Agent:
    """Build the default builder row."""
    return Agent(
        # Seeded agents belong to no one and are public: every user may run them, admins manage them (access spec 6.7).
        access=Access(public=True),
        id="builder",
        description=BUILDER_DESCRIPTION,
        model=AgentModel(profile_id=profile_id),
        tools=list(BUILDER_TOOLS),
        system_prompt=list(BUILDER_PROMPT),
        soft_compaction=SoftCompaction(trigger_ratio=0.8),
    )


def planner_agent(profile_id: str) -> Agent:
    """Build the default planner row."""
    return Agent(
        # Seeded agents belong to no one and are public: every user may run them, admins manage them (access spec 6.7).
        access=Access(public=True),
        id="planner",
        description=PLANNER_DESCRIPTION,
        model=AgentModel(profile_id=profile_id),
        tools=list(PLANNER_TOOLS),
        system_prompt=list(PLANNER_PROMPT),
        soft_compaction=SoftCompaction(trigger_ratio=0.8),
    )


def explorer_agent(profile_id: str) -> Agent:
    """Build the default explorer row."""
    return Agent(
        # Seeded agents belong to no one and are public: every user may run them, admins manage them (access spec 6.7).
        access=Access(public=True),
        id="explorer",
        description=EXPLORER_DESCRIPTION,
        model=AgentModel(profile_id=profile_id),
        tools=list(EXPLORER_TOOLS),
        system_prompt=list(EXPLORER_PROMPT),
        soft_compaction=SoftCompaction(trigger_ratio=0.8),
    )


def tool_runner_agent(profile_id: str) -> Agent:
    """Build the default tool-runner row (core kit: five meta-tools)."""
    return Agent(
        # Seeded agents belong to no one and are public: every user may run them, admins manage them (access spec 6.7).
        access=Access(public=True),
        id="tool-runner",
        description=TOOL_RUNNER_DESCRIPTION,
        model=AgentModel(profile_id=profile_id),
        tools=list(TOOL_RUNNER_TOOLS),
        system_prompt=list(TOOL_RUNNER_PROMPT),
        soft_compaction=SoftCompaction(trigger_ratio=0.8),
    )


#: The five factories in roster order, keyed by the reserved agent id.
#: The seed (``ensure_seeded_agents``), the setup reset (``POST
#: /v1/setup/reset_agents``) and migrations 11, 15, 30, 34, 38 and 40 all
#: iterate THIS mapping, so the roster cannot drift in one place only.
SEEDED_AGENT_FACTORIES: dict[str, Callable[[str], Agent]] = {
    RESERVED_PRIMER_AGENT: primer_agent,
    RESERVED_BUILDER_AGENT: builder_agent,
    RESERVED_PLANNER_AGENT: planner_agent,
    RESERVED_EXPLORER_AGENT: explorer_agent,
    RESERVED_TOOL_RUNNER_AGENT: tool_runner_agent,
}


__all__ = [
    "BUILDER_DESCRIPTION",
    "BUILDER_PROMPT",
    "BUILDER_TOOLS",
    "CORE_KIT_TOOLS",
    "EXPLORER_DESCRIPTION",
    "EXPLORER_PROMPT",
    "EXPLORER_TOOLS",
    "PLANNER_DESCRIPTION",
    "PLANNER_PROMPT",
    "PLANNER_TOOLS",
    "PRIMER_DESCRIPTION",
    "PRIMER_EXTRA_TOOLS",
    "PRIMER_IDENTITY_PROMPT_PART",
    "PRIMER_PROMPT",
    "PRIMER_TOOLS",
    "SEEDED_AGENT_FACTORIES",
    "TOOL_RUNNER_DESCRIPTION",
    "TOOL_RUNNER_PROMPT",
    "TOOL_RUNNER_TOOLS",
    "builder_agent",
    "explorer_agent",
    "planner_agent",
    "primer_agent",
    "tool_runner_agent",
]
