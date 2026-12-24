"""The guard for the tool-doc registry (docs/dev/architecture/tool-descriptions.md).

Three jobs:

* the layout: :func:`primer.toolset.tool_docs.render_doc` renders purpose,
  ``Use when``, ``Returns:``, ``Errors:`` and the ``Example:`` lines in that
  order, with the examples in the ``render_description`` line format;
* the builders: a tool whose registry doc exists gets the rendered doc as its
  description and the doc's examples (validated against its args_schema), and
  the same tool cannot also carry inline text;
* the guard over the live catalogue: every tool not in ``PENDING`` has a
  complete doc, ``PENDING`` lists exactly the tools without docs, no doc
  names a tool that does not exist, and the three MCP meta tools follow the
  same rule with their own in-band error codes.
"""

from __future__ import annotations

import re
import types

import pytest

from primer.model.chat import ToolExample
from primer.toolset import tool_docs
from primer.toolset._describe import make_tool, render_description
from primer.toolset.tool_docs import (
    ToolDoc,
    ToolErrorDoc,
    all_docs,
    doc_for,
    render_doc,
)
from tests.docs._live_toolsets import reserved_tools
from tests.toolset._tool_docs_pending import PENDING

META_TOOL_NAMES = ("list_tools", "find_tools", "call_tool")

# The error types a doc may name (docs/dev/architecture/tool-descriptions.md,
# "Error types"). The route-tool transport errors are the codes the generated
# REST dispatch answers with (primer/api/route_tools.py).
KNOWN_ERROR_TYPES = frozenset({
    "not-found",
    "bad-request",
    "conflict",
    "forbidden",
    "validation-error",
    "storage-error",
    "provider-error",
    "unavailable",
    "rate-limited",
    "backend-error",
    "internal",
    "workspace-unreachable",
    "machine-offline",
    "tool-error",
    "unsupported-surface",
    "sign-in-required",
    "search-error",
    "not-implemented",
    "approval-required",
    "hop-limit",
    "tool-call-error",
    "route-tool-app-unavailable",
    "route-tool-recursion",
    "route-tool-invalid-path-argument",
    "route-tool-response-encoding-rejected",
    "route-tool-response-too-large",
    "route-tool-stream-failed",
    "route-tool-timeout",
})

# The tools whose pinned facts are what an agent needs to call them correctly,
# so the cap bends rather than the facts: they render longer than the 2000
# default. The three workspace-creation tools carry their provider notes
# (the four provider kinds, admin-only fields, placement, caps, env-name rule,
# docker 503 rule); the toolset create/update tools carry the
# ``${secret:NAME}`` reference facts (stored as-is, served as itself on reads,
# resolved as the row's recorded referrer, the unusable-reference refusal);
# the pinned facts are what an agent needs to call them correctly, so the cap
# bends rather than the facts.
_LONG_DOC_CAPS = {
    # The four-kind note and the provider notes: the three
    # workspace tools render 3124 / 3009 / 3091; the cap covers the largest.
    "workspaces__create_workspace": 3200,
    "workspaces__create_workspace_template": 3200,
    "workspaces__update_workspace_template": 3200,
    "workspaces__create_workspace_session": 3000,
    "workspaces__steer_workspace_session": 3000,
    "system__create_toolset": 3000,
    "system__update_toolset": 3000,
    # The report-back target's save and fire rules (report_to_session_id) are
    # part of the config's contract; the description grew with them.
    "trigger__create_subscription": 3000,
}

# The MCP meta tools answer with fixed in-band codes instead; those join the
# known list for the mcp_endpoint module only.
META_ERROR_TYPES = KNOWN_ERROR_TYPES | frozenset({
    "tool_unavailable",
    "access_denied",
    "invalid_arguments",
    "tool_failed",
    "invalid_cursor",
})

# An error example's ``returns`` starts with ``error <type>:``.
_ERROR_EXAMPLE_RE = re.compile(r"^error [a-z0-9_-]+:")


def _sample_doc() -> ToolDoc:
    return ToolDoc(
        purpose="Do the sample thing.",
        when="Use when you need the sample thing; for the other case, use the other tool.",
        returns="a sample result",
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the arguments are wrong"),
            ToolErrorDoc(type="not-found", meaning="the thing does not exist"),
        ),
        examples=(
            ToolExample(args={"name": "alpha"}, returns="ok"),
            ToolExample(args={}, returns="error bad-request: the name is required"),
        ),
    )


# ---- the layout -------------------------------------------------------------


def test_render_doc_layout():
    doc = _sample_doc()
    out = render_doc(doc)
    lines = out.splitlines()
    assert lines[0] == "Do the sample thing."
    assert lines[1] == ""
    assert lines[2].startswith("Use when")
    assert lines[3].startswith("Returns: ")
    assert lines[4].startswith("Errors: ")
    assert lines[4] == (
        "Errors: bad-request means the arguments are wrong; "
        "not-found means the thing does not exist"
    )
    assert lines[5].startswith("Example: ")
    assert lines[6].startswith("Example: ")
    assert len(lines) == 7
    # the example lines are the render_description format, not a second spelling
    assert lines[5:] == render_description("", list(doc.examples)).splitlines()[1:]
    assert "error bad-request:" in lines[6]


# ---- the builders -----------------------------------------------------------


_OPEN_SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}}}


def _install_stub(monkeypatch, doc: ToolDoc, *, tool_id: str = "stub_tool", toolset_id: str = "stubset"):
    module = types.ModuleType(f"primer.toolset.tool_docs.{toolset_id}")
    module.DOCS = {tool_id: doc}
    monkeypatch.setitem(tool_docs._loaded_modules, toolset_id, module)


def test_builder_uses_the_registry(monkeypatch):
    doc = _sample_doc()
    _install_stub(monkeypatch, doc)
    tool = make_tool(id="stub_tool", toolset_id="stubset", args_schema=_OPEN_SCHEMA)
    assert tool.description == render_doc(doc)
    assert tool.examples == list(doc.examples)


def test_builder_rejects_two_sources(monkeypatch):
    _install_stub(monkeypatch, _sample_doc())
    with pytest.raises(ValueError, match="has a registry doc and inline text"):
        make_tool(
            id="stub_tool",
            toolset_id="stubset",
            purpose="Inline purpose.",
            when="Use when inline.",
            args_schema=_OPEN_SCHEMA,
        )
    with pytest.raises(ValueError, match="has a registry doc and inline text"):
        make_tool(
            id="stub_tool",
            toolset_id="stubset",
            examples=[ToolExample(args={"name": "alpha"})],
            args_schema=_OPEN_SCHEMA,
        )


def test_example_args_are_validated(monkeypatch):
    doc = ToolDoc(
        purpose="Do the stub thing.",
        when="Use when you need the stub thing.",
        returns="a stub result",
        errors=(ToolErrorDoc(type="bad-request", meaning="the arguments are wrong"),),
        examples=(ToolExample(args={"name": 42}, returns="ok"),),
    )
    _install_stub(monkeypatch, doc)
    with pytest.raises(ValueError, match=r"tool stubset__stub_tool"):
        make_tool(id="stub_tool", toolset_id="stubset", args_schema=_OPEN_SCHEMA)


def test_validation_error_example_with_valid_args_is_refused(monkeypatch):
    # A validation-error example must prove a real validation error, so its
    # args must fail the schema; args that pass could not trigger one.
    doc = ToolDoc(
        purpose="Do the stub thing.",
        when="Use when you need the stub thing.",
        returns="a stub result",
        errors=(ToolErrorDoc(type="validation-error", meaning="the arguments are missing"),),
        examples=(
            ToolExample(args={"name": "alpha"}, returns="ok"),
            ToolExample(
                args={"name": "alpha"},
                returns="error validation-error: the name is required",
            ),
        ),
    )
    _install_stub(monkeypatch, doc)
    with pytest.raises(ValueError, match="validation-error example args pass the schema"):
        make_tool(id="stub_tool", toolset_id="stubset", args_schema=_OPEN_SCHEMA)


def test_non_validation_error_example_with_invalid_args_is_refused(monkeypatch):
    # Every other example, including the other error examples, must pass the
    # schema: a not-found example with schema-invalid args is refused.
    doc = ToolDoc(
        purpose="Do the stub thing.",
        when="Use when you need the stub thing.",
        returns="a stub result",
        errors=(ToolErrorDoc(type="not-found", meaning="the thing does not exist"),),
        examples=(
            ToolExample(args={"name": "alpha"}, returns="ok"),
            ToolExample(args={"name": 42}, returns="error not-found: the thing does not exist"),
        ),
    )
    _install_stub(monkeypatch, doc)
    with pytest.raises(ValueError, match=r"tool stubset__stub_tool"):
        make_tool(id="stub_tool", toolset_id="stubset", args_schema=_OPEN_SCHEMA)


def test_builder_without_a_doc_is_unchanged():
    tool = make_tool(
        id="plain_tool",
        toolset_id="stubset",
        purpose="Do the plain thing.",
        when="Use when you need the plain thing.",
        args_schema=_OPEN_SCHEMA,
        examples=[ToolExample(args={"name": "alpha"}, returns="ok")],
    )
    assert tool.description == render_description(
        "Do the plain thing.\n\nUse when you need the plain thing.",
        tool.examples,
    )
    with pytest.raises(ValueError):
        make_tool(id="plain_tool", toolset_id="stubset", args_schema=_OPEN_SCHEMA)


def test_inline_unless_documented_is_empty_for_a_documented_tool(monkeypatch):
    # A factory passes its inline template through this helper: once the
    # registry owns the tool, nothing goes through (make_tool refuses two
    # sources); otherwise the template kwargs pass through unchanged.
    _install_stub(monkeypatch, _sample_doc())
    assert (
        tool_docs.inline_unless_documented(
            "stubset", "stub_tool", purpose="Inline.", when="Use when inline.", examples=[],
        )
        == {}
    )
    assert tool_docs.inline_unless_documented(
        "stubset", "other_tool", purpose="Inline.", when="Use when inline.", examples=[],
    ) == {"purpose": "Inline.", "when": "Use when inline.", "examples": []}


def test_crud_factory_defers_one_tool_to_its_registry_doc(monkeypatch):
    # One entity's six CRUD tools: a stub doc on one of them makes that tool
    # build from the doc while the other five keep the factory's template.
    from pydantic import BaseModel

    from primer.toolset._system_crud import _crud_tools_for

    class _StubRow(BaseModel):
        id: str
        label: str = "channel"

    class _StubStorage:
        def get_storage(self, model_cls):
            return object()

    doc = ToolDoc(
        purpose="Fetch one channel by id.",
        when="Use when you know the exact channel id.",
        returns="the channel",
        errors=(ToolErrorDoc(type="not-found", meaning="the channel does not exist"),),
        examples=(ToolExample(args={"id": "channel-1"}, returns="the channel"),),
    )
    _install_stub(monkeypatch, doc, tool_id="get_channel", toolset_id="system")
    tools = _crud_tools_for(
        entity_label="channel",
        entity_label_plural="channels",
        model_cls=_StubRow,
        storage_provider=_StubStorage(),
    )
    get_tool = tools["get_channel"][0]
    assert get_tool.description == render_doc(doc)
    assert get_tool.examples == list(doc.examples)
    assert "rows as a page object" in tools["list_channels"][0].description
    assert "Delete a" in tools["delete_channel"][0].description


def test_access_and_web_factories_defer_to_registry_docs(monkeypatch):
    # The other multi-tool factories pass their templates through the same
    # helper: with no doc the inline text stands; with a stub doc the
    # registry wins and the template is dropped. The registry lookup is
    # stubbed (both the helper's and make_tool's copies of it) so the
    # assertions hold in every tree, whatever its branch documents.
    from primer.toolset import _describe
    from primer.toolset._system_access import access_tools
    from primer.toolset._system_web import web_active_config_tools

    class _StubStorage:
        def get_storage(self, model_cls):
            return object()

    sp = _StubStorage()
    monkeypatch.setattr(tool_docs, "doc_for", lambda toolset_id, tool_id: None)
    monkeypatch.setattr(_describe, "doc_for", lambda toolset_id, tool_id: None)
    access = access_tools(storage_provider=sp)
    assert "Read who an agent" in access["get_entity_access"][0].description
    web = web_active_config_tools(storage_provider=sp)
    assert "Read where web searches go" in web["get_web_search_active_config"][0].description

    doc = ToolDoc(
        purpose="Documented access read.",
        when="Use when documented.",
        returns="the sharing",
        errors=(ToolErrorDoc(type="not-found", meaning="the entity does not exist"),),
        examples=(
            ToolExample(args={"kind": "agent", "id": "agent-1"}, returns="the sharing"),
            ToolExample(args={}, returns="error validation-error: kind is required"),
        ),
    )
    def _stub(toolset_id, tool_id):
        return doc if (toolset_id, tool_id) == ("system", "get_entity_access") else None

    monkeypatch.setattr(tool_docs, "doc_for", _stub)
    monkeypatch.setattr(_describe, "doc_for", _stub)
    access = access_tools(storage_provider=sp)
    assert access["get_entity_access"][0].description == render_doc(doc)
    assert access["get_entity_access"][0].examples == list(doc.examples)


def test_workspace_paths_agree_with_a_registry_doc(monkeypatch):
    # The tool-manager descriptor and the session catalogue resolve the
    # workspace tools through the same helper: with a registry doc, both
    # paths return the same description and examples.
    from pathlib import Path

    from primer.agent.tool_manager import _workspace_tool_descriptor
    from primer.toolset import tool_catalog
    from primer.workspace.local.tools.ls import Ls

    doc = ToolDoc(
        purpose="List the contents of a directory.",
        when="Use when you need a directory listing; use the read tool for file contents.",
        returns="the directory listing",
        errors=(ToolErrorDoc(type="not-found", meaning="the path is not a directory"),),
        examples=(
            ToolExample(args={"path": "src"}, returns="entries in src"),
            ToolExample(args={"path": "src"}, returns="error not-found: the path does not exist"),
        ),
    )
    _install_stub(monkeypatch, doc, tool_id="ls", toolset_id="workspace")
    catalog_tool = next(t for t in tool_catalog.session_tool_descriptors() if t.id == "ls")
    manager_tool = _workspace_tool_descriptor(Ls(Path("/tmp")), scoped_id="workspace__ls")
    assert catalog_tool.description == render_doc(doc)
    assert catalog_tool.examples == list(doc.examples)
    assert manager_tool.description == catalog_tool.description
    assert manager_tool.examples == catalog_tool.examples


def test_workspace_paths_without_a_doc_are_unchanged(monkeypatch):
    # Without a doc both paths keep the class text: the same description and
    # examples the class carries, so landing the workspace docs later flips
    # both at once.
    from pathlib import Path

    from primer.agent.tool_manager import _workspace_tool_descriptor
    from primer.toolset import tool_catalog
    from primer.workspace.local.tools.ls import Ls

    monkeypatch.setitem(tool_docs._loaded_modules, "workspace", None)
    catalog_tool = next(t for t in tool_catalog.session_tool_descriptors() if t.id == "ls")
    manager_tool = _workspace_tool_descriptor(Ls(Path("/tmp")), scoped_id="workspace__ls")
    assert catalog_tool.description == manager_tool.description
    assert catalog_tool.examples == list(Ls.examples)
    assert manager_tool.examples == list(Ls.examples)


# ---- the guard over the live catalogue ---------------------------------------


def _live_scoped_ids() -> frozenset[str]:
    ids: set[str] = set()
    for toolset_id, spellings in reserved_tools().items():
        prefix = f"{toolset_id}__"
        ids.update(key for key in spellings if key.startswith(prefix))
    return frozenset(ids)


def _meta_scoped_ids() -> frozenset[str]:
    return frozenset(f"mcp_endpoint__{name}" for name in META_TOOL_NAMES)


def _doc_scoped_ids() -> frozenset[str]:
    return frozenset(f"{toolset_id}__{tool_id}" for toolset_id, tool_id in all_docs())


def _doc_for_scoped(scoped_id: str) -> ToolDoc | None:
    toolset_id, tool_id = scoped_id.split("__", 1)
    return doc_for(toolset_id, tool_id)


def _assert_complete(doc: ToolDoc, scoped_id: str, *, error_types: frozenset[str]) -> None:
    assert doc.purpose.strip(), f"{scoped_id}: empty purpose"
    assert doc.returns.strip(), f"{scoped_id}: empty returns"
    assert doc.when.startswith("Use when"), (
        f"{scoped_id}: when must start with 'Use when', got {doc.when[:40]!r}"
    )
    rendered = render_doc(doc)
    assert "REST operation is needed" not in rendered, (
        f"{scoped_id}: the generated fallback phrase was copied into the doc"
    )
    assert len(doc.errors) >= 1, f"{scoped_id}: no errors declared"
    unknown = [e.type for e in doc.errors if e.type not in error_types]
    assert not unknown, f"{scoped_id}: unknown error types {sorted(unknown)}"
    assert len(doc.examples) >= 2, f"{scoped_id}: needs at least two examples"
    assert any(_ERROR_EXAMPLE_RE.match(ex.returns or "") for ex in doc.examples), (
        f"{scoped_id}: no example shows an error result"
    )
    cap = _LONG_DOC_CAPS.get(scoped_id, 2000)
    assert len(rendered) <= cap, (
        f"{scoped_id}: rendered description is {len(rendered)} chars (cap {cap})"
    )


def test_every_tool_has_a_complete_doc_or_is_pending():
    for scoped_id in sorted(_live_scoped_ids() - PENDING):
        doc = _doc_for_scoped(scoped_id)
        assert doc is not None, f"{scoped_id} is not pending and has no registry doc"
        _assert_complete(doc, scoped_id, error_types=KNOWN_ERROR_TYPES)


def test_pending_lists_exactly_the_tools_without_docs():
    universe = _live_scoped_ids() | _meta_scoped_ids()
    without_docs = universe - _doc_scoped_ids()
    assert PENDING == without_docs, (
        f"PENDING drifted from the registry: only in PENDING {sorted(PENDING - without_docs)[:5]}..."
        f"; only without a doc {sorted(without_docs - PENDING)[:5]}..."
    )


def test_no_doc_for_a_tool_that_does_not_exist():
    stale = _doc_scoped_ids() - (_live_scoped_ids() | _meta_scoped_ids())
    assert not stale, f"docs for tools that do not exist: {sorted(stale)}"


def test_meta_tool_docs_follow_pending():
    for name in META_TOOL_NAMES:
        scoped_id = f"mcp_endpoint__{name}"
        doc = doc_for("mcp_endpoint", name)
        if scoped_id in PENDING:
            assert doc is None, f"{scoped_id} is pending but has a doc"
            continue
        assert doc is not None, f"{scoped_id} is not pending but has no doc"
        _assert_complete(doc, scoped_id, error_types=META_ERROR_TYPES)


# ---------------------------------------------------------------------------
# The system toolset package: one module per area, merged with a duplicate guard
# ---------------------------------------------------------------------------

import contextlib  # noqa: E402
import importlib  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

_AREA_TEMPLATE = """from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS = {
    "TOOL_ID": ToolDoc(
        purpose="A temporary area doc for the merge test.",
        when="Use when testing the system package merge.",
        returns="`{ok}`: always true.",
        errors=(ToolErrorDoc(type="backend-error", meaning="an internal failure"),),
        examples=(
            ToolExample(args={}, returns='{"ok":true}'),
            ToolExample(args={}, returns="error backend-error: internal error"),
        ),
    ),
}
"""


def _reset_system_package_imports() -> None:
    """Forget the imported system package (and any area modules) so the merge re-runs."""
    for name in list(sys.modules):
        if name == "primer.toolset.tool_docs.system" or name.startswith(
            "primer.toolset.tool_docs.system."
        ):
            del sys.modules[name]
    tool_docs._loaded_modules.pop("system", None)


@contextlib.contextmanager
def _temporary_system_areas(files: dict[str, str], tmp_dir: Path):
    """Expose temporary area modules to the system package without touching the source tree.

    The merge runs at package import time and scans the package's ``__path__``,
    so the helper writes the modules to a tmp dir, appends it to ``__path__``
    and re-runs the merge on the live package; on exit it restores the
    package so the real DOCS come back. No file under primer/ is ever
    written, so coverage sees no source-tree module and no other xdist
    worker can import a fake area.
    """
    for name, source in files.items():
        (tmp_dir / f"{name}.py").write_text(source, encoding="utf-8")
    pkg = importlib.import_module("primer.toolset.tool_docs.system")
    pkg.__path__.append(str(tmp_dir))
    try:
        pkg.DOCS = pkg.merge_area_docs(pkg._area_docs())
        tool_docs._loaded_modules.pop("system", None)
        yield
    finally:
        pkg.__path__.remove(str(tmp_dir))
        for name in list(sys.modules):
            if name.startswith("primer.toolset.tool_docs.system.zz_"):
                del sys.modules[name]
        _reset_system_package_imports()


def test_an_area_module_doc_is_found_by_doc_for_and_listed_by_all_docs(tmp_path: Path):
    with _temporary_system_areas(
        {"zz_test_area": _AREA_TEMPLATE.replace("TOOL_ID", "zz_test_tool")},
        tmp_path,
    ):
        doc = doc_for("system", "zz_test_tool")
        assert doc is not None, "the area module's doc is missing from doc_for"
        assert "temporary area doc" in doc.purpose
        assert ("system", "zz_test_tool") in all_docs()


def test_a_duplicate_id_across_two_system_area_modules_raises(tmp_path: Path):
    with pytest.raises(
        ValueError,
        match="tool system__zz_test_tool: documented in both zz_test_area_a and zz_test_area_b",
    ):
        with _temporary_system_areas(
            {
                "zz_test_area_a": _AREA_TEMPLATE.replace("TOOL_ID", "zz_test_tool"),
                "zz_test_area_b": _AREA_TEMPLATE.replace("TOOL_ID", "zz_test_tool"),
            },
            tmp_path,
        ):
            pass
