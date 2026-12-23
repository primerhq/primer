"""The docs name only tools and endpoints that exist (finding A-19 of the 2026-10-08 review).

The agent-facing docs (``docs/wiki/``) are written into the ``system`` collection and served to agents by search, so a tool name in them is
acted on: ``docs/wiki/workspaces.md`` told an agent to bind a workspace to a channel with ``system::set_workspace_channel_association`` and
``system::clear_workspace_channel_association``, neither of which has been a tool since the field became a reply binding
(``set_reply_binding`` / ``clear_reply_binding``), and three docs sent the agent to ``trigger::subscribe_to_trigger``, a yielding tool that lives in
the ``workspace_ext`` toolset (``workspace_ext::subscribe_to_trigger``). Nothing checked, so nothing noticed. Two checks:

* every ``<toolset>::<tool>`` or ``<toolset>__<tool>`` in ``docs/wiki/``, ``docs/wiki/`` and ``docs/dev/`` (not the vision documents) whose
  toolset is built in here is a tool that toolset has. A name that ends in ``_`` is a documented stem (``find_<kind>``), not a tool;
* every ``METHOD /v1/...`` in ``docs/`` and ``AGENTS.md`` is an operation of the live OpenAPI schema, with ``{id}`` and ``<name>`` placeholders
  compared as one wildcard. Not checked, with the reason: the vision documents (``docs/dev/vision/``: the origin story and design
  philosophy, not a contract), placeholder paths the docs use to describe the factory (``/v1/{plural}``, ``/v1/x``), ``POST /v1/mcp`` (a mount
  outside the schema), and the test-mode ``/v1/_test/*`` routes.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import pytest

from tests.docs._live_toolsets import reserved_tools
from tests.docs._wiki import wiki_dir

REPO = Path(__file__).resolve().parents[2]
# The wiki pages name tools too (the scoped ids in the frontmatter and the call examples), as the dev docs do
# (``workspace_ext__invoke_graph``); the vision documents are not a contract.
WIKI_DOCS = sorted(p for p in wiki_dir().rglob("*.md") if not p.name.startswith("_"))
DEV_DOCS = sorted(p for p in (REPO / "docs" / "dev").rglob("*.md") if "vision" not in p.relative_to(REPO / "docs" / "dev").parts)
TOOL_DOCS = [*WIKI_DOCS, *DEV_DOCS]


# ---- tools ----------------------------------------------------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _built_in_tools() -> dict[str, frozenset[str]]:
    """``{toolset id: {every spelling of each tool's name}}`` for the whole reserved union: the curated
    built-ins plus the generated REST-backed providers (see ``_live_toolsets.reserved_tools``). A doc that
    cites a generated tool is checked like any other: a stale citation is a red suite (W1-08b)."""
    return {toolset_id: frozenset(spellings) for toolset_id, spellings in reserved_tools().items()}


def _tool_refs_in(text: str) -> list[tuple[int, str, str]]:
    """``(line, toolset id, tool name)`` for every reference to a tool of a toolset that is built here.

    The toolset id must be the WHOLE token: a user toolset named ``deploy-tools`` cited as
    ``deploy-tools__deploy_prod`` is not a reference to the built-in ``tools`` toolset (the hyphen
    boundary is the tell; built-in ids carry none). A name that ends in ``_`` is a documented stem
    (``find_<kind>``), not a tool.
    """
    toolsets = _built_in_tools()
    pattern = re.compile(r"(?<![\w-])(" + "|".join(sorted(toolsets)) + r")(?:::|__)([a-z][a-z0-9_]*)")
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        for toolset_id, name in pattern.findall(line):
            if not name.endswith("_"):  # a stem such as ``find_``, written as ``find_<kind>``
                found.append((number, toolset_id, name))
    return found


def _tool_references(doc: Path) -> list[tuple[int, str, str]]:
    return _tool_refs_in(doc.read_text(encoding="utf-8"))


def test_the_built_in_toolsets_are_not_empty_so_the_check_cannot_pass_vacuously() -> None:
    tools = _built_in_tools()
    assert {"system", "workspaces", "workspace_ext", "trigger", "crud", "web", "misc"} <= set(tools)
    # the generated union is merged in too (M3): a guard that only saw the curated nine would pass
    # vacuously for every doc that cites a generated tool
    from primer.api.registries.provider_registry import RESERVED_TOOLSET_IDS

    assert set(RESERVED_TOOLSET_IDS) <= set(tools)
    assert "agents" in tools and "sessions" in tools and "channels" in tools
    # the session and client scopes carry real tools the docs cite (workspace__read, client__open_file)
    assert "workspace" in tools and "client" in tools
    empty = [toolset_id for toolset_id, names in tools.items() if not names]
    assert not empty, f"these toolsets built with no tools, so every doc reference to them would read as stale: {empty}"
    assert len(tools["system"]) > 50 and "set_reply_binding" in tools["system"]


@pytest.mark.parametrize("doc", TOOL_DOCS, ids=lambda p: str(p.relative_to(REPO)))
def test_docs_name_only_tools_that_exist(doc: Path) -> None:
    tools = _built_in_tools()
    missing = [
        f"  line {number}: {toolset_id}::{name}"
        for number, toolset_id, name in _tool_references(doc)
        if name not in tools[toolset_id]
    ]
    assert not missing, (
        f"{doc.relative_to(REPO)} names tools that the {sorted(tools)} toolsets do not have (an agent is told to call them):\n"
        + "\n".join(missing)
    )


def test_the_tool_reference_scan_finds_references_at_all() -> None:
    """The scan must see the references it is meant to check: a regex that stopped matching would pass every doc."""
    total = sum(len(_tool_references(doc)) for doc in WIKI_DOCS)
    assert total > 100, f"only {total} tool references found in docs/wiki/"


def test_the_wiki_is_scanned_for_tool_names() -> None:
    assert any("docs/wiki" in p.as_posix() for p in TOOL_DOCS)


# The citation rule (docs/wiki/runbooks/conventions.md): a tool is cited by its exact scoped id AND
# linked to its exact generated reference page, e.g. [`system__describe_tool`](reference/tools/system/describe_tool).
# Two halves are enforced on every reference-page link: the target is the page reference_path(toolset, tool)
# of a tool the live catalogue has (a target the catalogue no longer has is a stale citation, a red suite,
# W1-08b), and, when the label backticks a scoped id, the target is that id's OWN page (a real id linked to
# another real tool's page is still a wrong citation). A label that cites no tool ([reference](...)) is
# checked for target existence only.
_REF_LINK = re.compile(
    r"\[(?P<label>[^\]]*)\]\(\s*reference/tools/(?P<toolset>[a-z0-9_]+)/(?P<tool>[a-z0-9_]+)(?:#[^)\s]*)?\s*\)"
)
_BACKTICKED_SCOPED_ID = re.compile(r"`([a-z0-9_]+)__([a-z0-9_]+)`")


def _reference_links_in(text: str) -> list[tuple[int, str, str, str]]:
    """``(line, label, toolset id, tool name)`` for every markdown link whose target is a generated reference page."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        for match in _REF_LINK.finditer(line):
            found.append((number, match.group("label"), match.group("toolset"), match.group("tool")))
    return found


def _mismatched_pairs_in(text: str) -> list[tuple[int, str, str]]:
    """``(line, cited id, target)`` for every reference-page link whose label backticks a scoped id that the
    target is not the page of (the exact-pair half of the citation rule)."""
    mismatched = []
    for number, label, toolset_id, name in _reference_links_in(text):
        cited = [f"{ts}__{tool}" for ts, tool in _BACKTICKED_SCOPED_ID.findall(label)]
        if cited and f"{toolset_id}__{name}" not in cited:
            mismatched.append((number, ", ".join(cited), f"{toolset_id}/{name}"))
    return mismatched


@pytest.mark.parametrize("doc", TOOL_DOCS, ids=lambda p: str(p.relative_to(REPO)))
def test_docs_link_only_reference_pages_of_tools_that_exist(doc: Path) -> None:
    tools = _built_in_tools()
    stale = [
        f"  line {number}: {toolset_id}__{name}"
        for number, _, toolset_id, name in _reference_links_in(doc.read_text(encoding="utf-8"))
        if toolset_id not in tools or name not in tools[toolset_id]
    ]
    assert not stale, (
        f"{doc.relative_to(REPO)} links reference pages whose tool the live catalogue does not have "
        "(the citation's link target is not the exact page of a real tool):\n" + "\n".join(stale)
    )


@pytest.mark.parametrize("doc", TOOL_DOCS, ids=lambda p: str(p.relative_to(REPO)))
def test_docs_pair_each_cited_scoped_id_with_its_own_reference_page(doc: Path) -> None:
    mismatched = _mismatched_pairs_in(doc.read_text(encoding="utf-8"))
    assert not mismatched, (
        f"{doc.relative_to(REPO)} cites a scoped id and links another tool's page (the target must be "
        "reference/tools/<same toolset>/<same tool>):\n"
        + "\n".join(f"  line {number}: {cited} -> reference/tools/{target}" for number, cited, target in mismatched)
    )


def test_the_pair_scan_has_real_citations_to_check() -> None:
    """The pairing rule must not be vacuous: some doc backticks a scoped id in a reference-page link's label."""
    cited = [
        str(doc.relative_to(REPO))
        for doc in TOOL_DOCS
        if any(_BACKTICKED_SCOPED_ID.search(label) for _, label, _, _ in _reference_links_in(doc.read_text(encoding="utf-8")))
    ]
    assert cited, "no doc backticks a scoped id in a reference-page link; the exact-pair scan would pass nothing"


def test_the_reference_link_scan_finds_references_at_all() -> None:
    """The scan must see the links it is meant to check: a regex that stopped matching would pass every doc."""
    total = sum(len(_reference_links_in(doc.read_text(encoding="utf-8"))) for doc in TOOL_DOCS)
    assert total > 10, f"only {total} reference-page links found in the docs"


def test_a_reference_link_to_an_invented_tool_is_reported() -> None:
    """The typo'd target is reported, the exact one is not (the check is exact, not prefix or fuzzy)."""
    text = (
        "exact call: [`agents__get_access`](reference/tools/agents/get_access) and "
        "the stale one [`agents__get_access`](reference/tools/agents/get_acess).\n"
    )
    tools = _built_in_tools()
    refs = _reference_links_in(text)
    assert [(toolset, name) for _, _, toolset, name in refs] == [
        ("agents", "get_access"), ("agents", "get_acess"),
    ]
    stale = [
        f"{toolset_id}__{name}"
        for _, _, toolset_id, name in refs
        if toolset_id not in tools or name not in tools[toolset_id]
    ]
    assert stale == ["agents__get_acess"]


def test_a_cited_id_linked_to_a_different_real_page_is_reported() -> None:
    """A real scoped id pointing at a different real tool's page is a wrong pairing: the target exists, so
    only the exact-pair half catches it."""
    text = (
        "mismatched: [`system__create_agent`](reference/tools/agents/get_access) and "
        "paired: [`system__create_agent`](reference/tools/system/create_agent).\n"
    )
    tools = _built_in_tools()
    refs = _reference_links_in(text)
    assert [(toolset, name) for _, _, toolset, name in refs] == [
        ("agents", "get_access"), ("system", "create_agent"),
    ]
    # both targets are real tools of the live catalogue, so the existence half passes ...
    assert all(toolset_id in tools and name in tools[toolset_id] for _, _, toolset_id, name in refs)
    # ... and the exact-pair half reports the mismatch (and only the mismatch)
    assert _mismatched_pairs_in(text) == [(1, "system__create_agent", "agents/get_access")]


# ---- endpoints ------------------------------------------------------------------------------------------------------------------

# One or more methods, joined by "," "/" "and" "or" or "&" and optionally backticked ("`GET` and `POST /v1/x`"), then the path they share.
_METHOD = r"\b(?:GET|POST|PUT|PATCH|DELETE)\b"
_ROUTE = re.compile(
    rf"(?P<methods>{_METHOD}`?(?:\s*(?:,|/|and|or|&)\s*`?{_METHOD}`?)*)\s+`?(?P<path>/v1/[A-Za-z0-9_\-/{{}}<>.:*]+)"
)
_METHOD_WORD = re.compile(r"GET|POST|PUT|PATCH|DELETE")
_METHODS = ("get", "post", "put", "patch", "delete")

# Documents that describe intent, not the contract.
_NOT_A_CONTRACT = ("docs/dev/vision/",)
# ``POST /v1/mcp`` is a mount outside the OpenAPI schema; ``/v1/_test/*`` exists only when the test-endpoints switch is on.
# ``GET /v1/events/stream`` exists but stays out of the schema on purpose: it
# is an open-ended SSE tail for the console, not a request/response operation
# (include_in_schema=False in primer/api/routers/events.py).
# The remote machine's own routes carry their own credential (a join token, the
# machine's key, or a signed internal ticket), not a login cookie or an API
# token, and are not request/response operations in the OpenAPI contract
# (include_in_schema=False in primer/api/routers/runners.py).
_OUTSIDE_THE_SCHEMA = {
    ("POST", "/v1/mcp"),
    ("GET", "/v1/events/stream"),
    ("POST", "/v1/runners/join"),
    ("POST", "/v1/internal/runners/{}/calls"),
}
_OUTSIDE_THE_SCHEMA_PREFIXES = ("/v1/_test/",)


def _normalise(path: str) -> str:
    return re.sub(r"\{[^}]*\}|<[^>]*>", "{}", path).rstrip("/.,;:)`'\"")


def _is_a_placeholder(path: str) -> bool:
    """Paths the docs write to describe the factory (``/v1/{plural}``, ``/v1/x``, a truncated ``/v1/{llm``) and not an operation."""
    first = path.split("/")[2] if path.count("/") >= 2 else ""
    return path.count("{") != path.count("}") or first.startswith(("{", "<")) or first == "x"


@lru_cache(maxsize=1)
def _live_operations() -> frozenset[tuple[str, str]]:
    from fastapi import FastAPI

    from primer.api._app_routes import _mount_routers

    app = FastAPI()
    _mount_routers(app)
    paths = app.openapi()["paths"]
    return frozenset((method.upper(), _normalise(path)) for path, operations in paths.items() for method in operations if method in _METHODS)


def _doc_files() -> list[Path]:
    files = [REPO / "AGENTS.md", *sorted((REPO / "docs").rglob("*.md"))]
    return [f for f in files if f.exists() and "superpowers" not in f.parts]


def _route_refs_in(text: str) -> list[tuple[int, str, str]]:
    """``(line, METHOD, normalised path)`` for every endpoint a document names that the live schema is expected to have."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        for match in _ROUTE.finditer(line):
            normalised = _normalise(match["path"])
            for method in _METHOD_WORD.findall(match["methods"]):
                if _is_a_placeholder(normalised) or (method, normalised) in _OUTSIDE_THE_SCHEMA:
                    continue
                if normalised.startswith(_OUTSIDE_THE_SCHEMA_PREFIXES):
                    continue
                found.append((number, method, normalised))
    return found


def _route_references(doc: Path) -> list[tuple[int, str, str]]:
    if str(doc.relative_to(REPO)).startswith(_NOT_A_CONTRACT):
        return []
    return _route_refs_in(doc.read_text(encoding="utf-8"))


def test_the_live_schema_is_not_empty_so_the_route_check_cannot_pass_vacuously() -> None:
    live = _live_operations()
    assert len(live) > 200 and ("PUT", "/v1/workspaces/{}/reply_binding") in live


@pytest.mark.parametrize("doc", _doc_files(), ids=lambda p: str(p.relative_to(REPO)))
def test_docs_name_only_endpoints_that_exist(doc: Path) -> None:
    live = _live_operations()
    missing = [f"  line {number}: {method} {path}" for number, method, path in _route_references(doc) if (method, path) not in live]
    assert not missing, f"{doc.relative_to(REPO)} names endpoints that are not in the OpenAPI schema:\n" + "\n".join(missing)


def test_the_route_reference_scan_finds_references_at_all() -> None:
    total = sum(len(_route_references(doc)) for doc in _doc_files())
    assert total > 80, f"only {total} endpoint references found in the docs"


# ---- the scans themselves -------------------------------------------------------------------------------------------------------


def test_both_spellings_of_a_scoped_tool_are_found() -> None:
    """``toolset::tool`` is how the docs write a tool, ``toolset__tool`` how an agent's ``tools`` list does; both are checked."""
    found = _tool_refs_in("call system::nope_one, then list system__nope_two in `tools`")

    assert [(toolset, name) for _, toolset, name in found] == [("system", "nope_one"), ("system", "nope_two")]


def test_a_documented_stem_and_a_toolset_not_built_here_are_not_references() -> None:
    assert _tool_refs_in("system::find_<kind> and system::get_ and search::search_agents and kb::anything") == []


def test_a_route_is_normalised_so_placeholder_names_do_not_matter() -> None:
    assert _route_refs_in("`PUT /v1/workspaces/{workspace_id}/reply_binding` and `PUT /v1/workspaces/<wid>/reply_binding`.") == [
        (1, "PUT", "/v1/workspaces/{}/reply_binding"),
        (1, "PUT", "/v1/workspaces/{}/reply_binding"),
    ]


def test_placeholders_the_mcp_mount_and_the_test_routes_are_not_expected_in_the_schema() -> None:
    text = "GET /v1/{plural}/{id} POST /v1/<resource> GET /v1/x POST /v1/mcp GET /v1/_test/anything GET /v1/{llm"

    assert _route_refs_in(text) == []


def test_an_invented_route_is_reported_with_its_line() -> None:
    assert _route_refs_in("fine\nDELETE /v1/nope/{id}.") == [(2, "DELETE", "/v1/nope/{}")]


def test_a_vision_document_is_not_a_contract() -> None:
    vision = next((REPO / "docs" / "dev" / "vision").glob("09-*.md"))

    assert _route_refs_in(vision.read_text(encoding="utf-8")), "the fixture must name a route, or this test proves nothing"
    assert _route_references(vision) == []


def test_methods_that_share_a_path_are_each_checked() -> None:
    """Prose such as "`GET` and `POST /v1/x`" names two operations on one path; each is a reference."""
    refs = _route_refs_in("see `GET` and `POST /v1/nope/{id}` and PUT, DELETE /v1/other and `PATCH` or `GET /v1/third`")

    assert sorted((method, path) for _, method, path in refs) == [
        ("DELETE", "/v1/other"), ("GET", "/v1/nope/{}"), ("GET", "/v1/third"), ("PATCH", "/v1/third"),
        ("POST", "/v1/nope/{}"), ("PUT", "/v1/other"),
    ]
