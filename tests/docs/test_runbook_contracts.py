"""What the runbook pages promise that the other docs tests do not check.

``test_wiki_coverage`` and the call-body tests already check every page's calls against the live schemas, its
links and its tool names, and ``test_runbook_pages`` checks the index. These tables hold what a runbook says
about itself: who may run each tool and which ship gated, the worked definitions a reader copies, the gate read
before a write and the sentences a reader acts on.
"""

from __future__ import annotations

import base64
import io
import json
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

import pytest
from pydantic import TypeAdapter

from primer.api.routers.knowledge import _SearchEnableBody
from primer.model.agent import Agent
from primer.model.graph import Graph
from primer.model.provider import ArtifactStorageProvider
from primer.model.trigger import SubscriptionConfig, TriggerConfig
from primer.model.workspace_session import SessionBinding
from primer.trigger.payload import render_payload
from tests.docs._wiki import repo_wiki, runner_audience, tool_entries
from tests.docs._wiki_specs import call_name, scoped

SECTIONS = ["Goal", "Preconditions", "Roles and gates", "Steps", "Verification", "Refusal and failure", "Related"]
_FENCE_RE = re.compile(r"^[ \t]*```json[ \t]*\n(.*?)\n[ \t]*```[ \t]*$", re.M | re.S)
_STATED_GATE_RE = re.compile(r"`([a-z_]+__[a-z0-9_]+)`(?: \| | - shipped gate: )(none|required)")


@dataclass(frozen=True)
class Runbook:
    admin_tools: tuple[str, ...] = ()  # every other tool the page lists is user-tier
    gated: tuple[str, ...] = ()  # tools that ship with a required gate; every other tool ships ungated
    gate_read_first: tuple[str, ...] = ()  # writes whose live gate the page reads before it calls them
    before: tuple[tuple[str, str], ...] = ()  # (first, then): the order the worked calls must keep
    uncalled: tuple[str, ...] = ()  # listed tools the page deliberately shows no call for
    audience: str = "user"
    runner_line: bool = True  # False: the Roles section gives the role in other words
    sentences: tuple[str, ...] = ()  # a safety rule or a contract a reader acts on


_AGENT_WRITES = scoped("system", "create_agent update_agent delete_agent") + scoped("crud", "create_agent update_agent")
_GRAPH_WRITES = scoped("system", "create_graph update_graph delete_graph") + scoped("crud", "create_graph update_graph")
_SEARCH_WRITES = scoped("collections_api", "enable_collection_search disable_collection_search")
_TRIGGER_WRITES = scoped("trigger", "create update delete")
_ARTIFACT_TOOLS = scoped(
    "system",
    "create_artifact_storage_provider test_artifact_storage_provider set_active_artifact_store "
    "get_active_artifact_store list_artifact_storage_providers get_artifact_storage_provider "
    "delete_artifact_storage_provider",
)

RUNBOOKS: dict[str, Runbook] = {
    "runbooks/manage-a-workspace": Runbook(
        gate_read_first=scoped(
            "workspaces", "create_workspace write_workspace_file create_workspace_session delete_workspace"),
        # Delete is final and never takes the default workspace; a row still "pending" is already usable.
        sentences=("default workspace", "cannot be undone", "do not retry", "usable immediately"),
    ),
    "runbooks/create-an-agent": Runbook(
        gated=_AGENT_WRITES,
        gate_read_first=_AGENT_WRITES + scoped("workspaces", "create_workspace_session"),
        # An update replaces the whole entity; the twin tools are no way round a gate; the live gate may differ.
        sentences=("whole entity", "same required gate", "not a guarantee", "do not retry"),
    ),
    "runbooks/create-and-run-a-graph": Runbook(
        gated=_GRAPH_WRITES,
        gate_read_first=_GRAPH_WRITES + scoped("workspaces", "create_workspace_session"),
        uncalled=scoped("system", "create_graph_thread get_graph_thread"),
        # Runs are sessions, not threads; a delete is refused while referenced and keeps the workspaces.
        sentences=("do not create GraphThread", "in_use_by", "does not delete its workspaces"),
    ),
    "runbooks/enable-collection-search": Runbook(
        admin_tools=scoped("system", "list_embedding_providers list_semantic_search_providers"),
        gated=_SEARCH_WRITES,
        gate_read_first=_SEARCH_WRITES,
        # Who may enable it, and that an HTTP 200 can still carry a failed state.
        sentences=("Full access alone does not permit", "state=error", "do not retry"),
    ),
    "runbooks/ingest-a-knowledge-base": Runbook(
        gated=scoped("collections_api", "import_collection_zip"),
        gate_read_first=scoped("collections_api", "import_collection_zip"),
        uncalled=scoped("system", "create_document"),
        # Who may import; a partial import stays; a metadata-only create stores no content; how to prove search works.
        sentences=(
            "A non-owner with full may import", "earlier writes can remain", "metadata alone", "mode_used=semantic",
        ),
    ),
    "runbooks/onboard-a-channel": Runbook(
        admin_tools=scoped("system", "list_channel_providers create_channel_provider get_channel_provider"),
        gated=scoped("trigger", "create delete"),
        gate_read_first=scoped("trigger", "create delete"),
        uncalled=scoped("system", "create_channel_provider"),  # takes a private credential
        sentences=(
            "do not remove the matcher", "Credentials are deliberately absent", "does not itself prove a live listener",
        ),
    ),
    "runbooks/wire-a-trigger": Runbook(
        runner_line=False,
        gated=_TRIGGER_WRITES,
        gate_read_first=scoped("trigger", "create"),
        sentences=(
            "owner/admin", "masked token is not a credential", "do not retry",
            "does not prove an external webhook sender or a clock tick",
        ),
    ),
    "runbooks/configure-artifact-storage": Runbook(
        audience="admin",
        runner_line=False,
        admin_tools=_ARTIFACT_TOOLS,
        gate_read_first=scoped("system", "set_active_artifact_store"),
        before=(("test_artifact_storage_provider", "set_active_artifact_store"),),
        # A switch moves nothing and a provider holding artifacts cannot be deleted.
        sentences=("every API and worker", "does not migrate", "cascade_blocked", "artifact_provider_holds_artifacts",
                   "original provider_id"),
    ),
    "runbooks/moderate-a-request": Runbook(
        gated=scoped("system", "create_agent"),
        gate_read_first=scoped("workspaces", "create_workspace"),
        uncalled=scoped("system", "create_agent"),
        sentences=("do not retry",),
    ),
    "runbooks/workspace-status": Runbook(
        # A resting session is not necessarily blocked; the session list pages past its cap.
        sentences=("without a park key", "takes `offset`"),
    ),
}

#: Pages outside runbooks/ that the purpose map must route to; their content is pinned by their page specs.
ROUTED_PAGES = ("collaboration/coordinator-pattern", "collaboration/other-patterns", "agents/wiki-driven-agent")


@lru_cache
def _entries() -> dict:
    return {entry.scoped_id: entry for entry in tool_entries()}


def _calls(page: str) -> list[dict]:
    return [json.loads(block) for block in _FENCE_RE.findall(repo_wiki().pages[page].body)]


def _runnable(value: dict) -> None:
    Graph.model_validate(value).assert_runnable()


def _zip_holds_utf8_markdown(arguments: dict) -> bool:
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(arguments["body"]["file"], validate=True))) as archive:
        names = archive.namelist()
        return bool(names) and all(name.endswith(".md") and archive.read(name).decode() for name in names)


#: (page, tool, argument, load): the definition a worked call sends must load as the real model.
DEFINITIONS: tuple[tuple[str, str, str, Callable], ...] = (
    ("runbooks/create-an-agent", "create_agent", "entity", Agent.model_validate),
    ("runbooks/create-an-agent", "update_agent", "entity", Agent.model_validate),
    ("runbooks/create-and-run-a-graph", "create_graph", "entity", _runnable),
    ("runbooks/create-and-run-a-graph", "update_graph", "entity", _runnable),
    ("runbooks/create-and-run-a-graph", "create_workspace_session", "binding",
     TypeAdapter(SessionBinding).validate_python),
    ("runbooks/enable-collection-search", "enable_collection_search", "body", _SearchEnableBody.model_validate),
    ("runbooks/onboard-a-channel", "create_channel_binding", "config", TypeAdapter(SubscriptionConfig).validate_python),
    ("runbooks/wire-a-trigger", "create", "config", TypeAdapter(TriggerConfig).validate_python),
    ("runbooks/wire-a-trigger", "create_subscription", "config", TypeAdapter(SubscriptionConfig).validate_python),
    ("runbooks/configure-artifact-storage", "create_artifact_storage_provider", "entity",
     ArtifactStorageProvider.model_validate),
    ("runbooks/moderate-a-request", "create_workspace_session", "binding", TypeAdapter(SessionBinding).validate_python),
)

#: (page, tool, rule, holds): what makes a worked example safe to copy. Every call of the tool must hold it.
SAFE_EXAMPLES: tuple[tuple[str, str, str, Callable[[dict], bool]], ...] = (
    ("runbooks/create-an-agent", "create_agent", "one read tool and a turn cap",
     lambda a: a["entity"]["tools"] == ["system__wiki_read"] and a["entity"].get("max_tool_turns") is not None),
    ("runbooks/enable-collection-search", "enable_collection_search", "state and error stay the server's",
     lambda a: not {"state", "error"} & set(a["body"])),
    ("runbooks/ingest-a-knowledge-base", "import_collection_zip", "never overwrites",
     lambda a: a["conflict"] == "fail"),
    ("runbooks/ingest-a-knowledge-base", "import_collection_zip", "a real zip of UTF-8 markdown",
     _zip_holds_utf8_markdown),
    ("runbooks/onboard-a-channel", "create_channel_binding", "only matching messages fire, answered in their thread",
     lambda a: bool(a["event_matcher"].get("text_pattern")) and a["reply_target"] == "source_thread"),
    ("runbooks/onboard-a-channel", "create_channel_binding", "the message text reaches the agent",
     lambda a: render_payload(a["payload_template"], {"event": {"text": "help: request"}}) == "help: request"),
    ("runbooks/wire-a-trigger", "create", "the server mints the webhook token",
     lambda a: a["config"]["kind"] != "webhook" or "token" not in a["config"]),
    ("runbooks/wire-a-trigger", "create_subscription", "created disabled", lambda a: a["enabled"] is False),
)


@pytest.mark.parametrize("page", RUNBOOKS)
def test_a_runbook_has_the_seven_sections_and_names_its_runner(page):
    guide, row = repo_wiki().pages[page], RUNBOOKS[page]
    assert guide.kind == "guide"
    assert re.findall(r"^## (.+)$", guide.body, re.M) == SECTIONS
    assert guide.meta.get("audience", "user") == row.audience
    if row.runner_line:
        assert runner_audience(guide.body) == row.audience


@pytest.mark.parametrize("page", RUNBOOKS)
def test_every_listed_tool_has_the_documented_role_and_shipped_gate(page):
    guide, row = repo_wiki().pages[page], RUNBOOKS[page]
    tools = guide.meta["tools"]
    assert set(row.admin_tools + row.gated) <= set(tools), "the table names a tool the page no longer lists"
    for tool in tools:
        entry = _entries()[tool]
        assert entry.required_role == ("admin" if tool in row.admin_tools else "user"), tool
        assert entry.default_gate == ("required" if tool in row.gated else None), tool
        assert entry.via_call_tool, tool
        if tool.startswith("collections_api__"):
            assert entry.tool.read_only is (tool not in row.gated), tool
        assert f"](reference/tools/{tool.replace('__', '/')})" in guide.body, f"{tool}: no reference link"


@pytest.mark.parametrize("page", RUNBOOKS)
def test_a_gate_the_page_states_is_the_shipped_one(page):
    stated = _STATED_GATE_RE.findall(repo_wiki().pages[page].body)
    for tool, gate in stated:
        assert _entries()[tool].default_gate == (None if gate == "none" else gate), tool
    if stated:
        missing = set(RUNBOOKS[page].gate_read_first) - {tool for tool, _ in stated}
        assert not missing, f"the page states gates but not for {missing}"


@pytest.mark.parametrize("page", RUNBOOKS)
def test_every_listed_tool_has_a_worked_call_and_no_other_tool_does(page):
    called = {call["tool"] for call in _calls(page)}
    assert called == set(repo_wiki().pages[page].meta["tools"]) - set(RUNBOOKS[page].uncalled)


@pytest.mark.parametrize("page", [page for page, row in RUNBOOKS.items() if row.gate_read_first])
def test_the_live_gate_is_read_before_each_write_and_the_order_holds(page):
    calls = _calls(page)
    tools = [call["tool"] for call in calls]
    read_at = {}
    for position, call in enumerate(calls):
        if call["tool"] == "system__describe_tool":
            read_at.setdefault(f"{call['arguments']['toolset_id']}__{call['arguments']['tool_name']}", position)
    for write in RUNBOOKS[page].gate_read_first:
        assert write in read_at and read_at[write] < tools.index(write), f"{write}: called before its gate is read"
    names = [call_name(call) for call in calls]
    for first, then in RUNBOOKS[page].before:
        assert names.index(first) < names.index(then), f"{first} must come before {then}"


@pytest.mark.parametrize(("page", "tool", "argument", "load"), DEFINITIONS, ids=[f"{d[0]}-{d[1]}" for d in DEFINITIONS])
def test_a_worked_definition_loads_as_its_model(page, tool, argument, load):
    values = [call["arguments"][argument] for call in _calls(page) if call_name(call) == tool]
    assert values, f"{page} shows no {tool} call"
    for value in values:
        load(value)


@pytest.mark.parametrize(
    ("page", "tool", "rule", "holds"), SAFE_EXAMPLES, ids=[f"{s[1]}: {s[2]}" for s in SAFE_EXAMPLES])
def test_a_worked_example_is_safe_to_copy(page, tool, rule, holds):
    values = [call["arguments"] for call in _calls(page) if call_name(call) == tool]
    assert values, f"{page} shows no {tool} call"
    assert all(holds(value) for value in values), rule


def test_a_worked_seed_runbook_exists():
    pages = repo_wiki().pages
    arguments = [call["arguments"] for page in RUNBOOKS for call in _calls(page)]
    seeds = [value["base_runbook"] for value in arguments if "base_runbook" in value]
    assert seeds and set(seeds) <= set(pages), seeds


@pytest.mark.parametrize(("page", "sentence"), [(p, s) for p, row in RUNBOOKS.items() for s in row.sentences])
def test_a_sentence_a_reader_acts_on(page, sentence):
    assert sentence in repo_wiki().pages[page].body


@pytest.mark.parametrize("page", [*RUNBOOKS, *ROUTED_PAGES])
def test_the_purpose_map_routes_to_the_page(page):
    links = repo_wiki().pages["purpose-map"].body.count(f"]({page})")
    # A runbook has a row in the roles table and one in the runbook set table.
    assert links == 2 if page in RUNBOOKS else links >= 1
