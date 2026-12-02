"""``system__search_tools`` ranks the live tool catalogue for a few words of query.

An agent that knows what it needs but not which tool does it used to have to walk the catalogue (``list_toolset_tools`` per toolset) or wiki-search the generated
reference pages. This tool answers "which tool does X" in one call: the query words are lower-cased and split on anything but letters and digits, a word longer than
three letters is also tried with one trailing ``s`` removed (``agents`` finds ``create_agent``), and a word found among the parts of a tool's full call name
``<toolset>__<tool>`` split on ``_`` scores 3 against the description scoring 1. Tools that score zero are dropped and the rest sort by score, then call name. It
reads the same catalogue ``describe_tool`` reads (``tool_catalog``), lists every tool whatever the caller's role (the result carries ``required_role``), and is the
discovery first step the seeded prompts name before ``describe_tool``. No regex from the user: plain words only.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from primer.model.chat import Tool
from primer.toolset.system import build_system_toolset
from primer.toolset.tool_catalog import ToolEntry, _query_words, _score_entry, find_tool_entry, search_tool_entries
from tests.mcp.test_required_role_completeness import reserved_provider_registry  # noqa: F401  (the fixture: a registry with every built-in toolset wired)

KEYS = {"tool", "summary", "required_role", "pauses_turn", "needs_workspace"}

SCHEMA = {"type": "object", "properties": {"path": {"type": "string"}}}


def _entry(toolset_id: str, tool_id: str, description: str) -> ToolEntry:
    return ToolEntry(
        toolset_id=toolset_id,
        tool=Tool(id=tool_id, toolset_id=toolset_id, description=description, args_schema=SCHEMA),
        required_role="user",
        pauses_turn=False,
        needs_workspace=False,
        default_gate=None,
    )


@pytest.fixture
def system_toolset(fake_storage_provider, reserved_provider_registry):  # noqa: F811 - the re-exported fixture
    """The system toolset over a registry that knows every built-in toolset (production-shaped)."""
    return build_system_toolset(
        storage_provider=fake_storage_provider,
        provider_registry=reserved_provider_registry,
    )


async def _search(toolset: Any, **arguments: Any) -> dict[str, Any]:
    result = await toolset.call(tool_name="search_tools", arguments=arguments)
    assert not result.is_error, result.output
    return json.loads(result.output)


# ---- the query words and the score (the pure core) -----------------------------------------------------------------


def test_query_words_split_on_anything_but_letters_and_digits():
    assert _query_words("A, b.c 9z!") == ["a", "b", "c", "9z"]
    assert _query_words("  ") == []


def test_a_plural_word_is_tried_as_the_singular_part():
    """``agents`` is tried as ``agent`` too: the ``create_agent`` part and the description's ``agent`` both score, once each."""
    entry = _entry("agents", "create_agent", "Creates an agent.")
    assert _score_entry(entry, _query_words("agents")) == 4  # the name part (three) plus the description (one)


def test_a_singular_word_matches_its_own_part():
    entry = _entry("agents", "create_agent", "Creates an agent.")
    assert _score_entry(entry, _query_words("agent")) == 4


def test_a_word_of_three_letters_or_fewer_gets_no_de_s_form():
    assert _score_entry(_entry("rec", "bu", "x."), _query_words("bus")) == 0  # no ``bu`` form is tried
    assert _score_entry(_entry("rec", "cat", "x."), _query_words("cats")) == 3  # ``cats`` (longer) tries ``cat``


def test_a_word_found_in_a_call_name_part_scores_three():
    entry = _entry("rec", "find_agent_memory", "Recalls things.")
    assert _score_entry(entry, _query_words("memory")) == 3


def test_a_word_found_only_in_the_description_scores_one():
    entry = _entry("rec", "plumbing", "Recalls the stored memory.")
    assert _score_entry(entry, _query_words("memory")) == 1


def test_a_word_only_in_the_toolset_id_finds_that_toolset():
    """``harnesses`` matches the ``harnesses__`` call-name part that only the toolset id contributes."""
    entry = _entry("harnesses", "get_access", "Shows the access.")
    assert _score_entry(entry, _query_words("harnesses")) == 3


def test_a_word_scores_at_most_once_per_field():
    """Both the ``agent`` and the ``agents`` part match the query: still one name hit, one description hit."""
    entry = _entry("rec", "agent_agents", "agents agent")
    assert _score_entry(entry, _query_words("agents")) == 4


def test_a_non_matching_word_scores_zero():
    entry = _entry("rec", "quilt", "Stitch.")
    assert _score_entry(entry, _query_words("memory")) == 0


# ---- the tool over the live built-in catalogue ----------------------------------------------------------------------


async def test_the_result_rows_carry_the_contract_keys(system_toolset):
    out = await _search(system_toolset, query="document")
    assert {"tools", "total"} == set(out)
    assert out["tools"], "the live catalogue carries the word 'document'"
    for row in out["tools"]:
        assert KEYS == set(row)


async def test_a_call_name_match_ranks_above_a_description_only_match(system_toolset):
    """'harness' is a part of every harness__ call name (weight 3) but only a description word of the harnesses__ tools (weight 1)."""
    out = await _search(system_toolset, query="harness", limit=50)
    tools = [row["tool"] for row in out["tools"]]
    assert tools[0].startswith("harness__")
    last_harness = max(i for i, t in enumerate(tools) if t.startswith("harness__"))
    if any(t.startswith("harnesses__") for t in tools):
        first_harnesses = min(i for i, t in enumerate(tools) if t.startswith("harnesses__"))
        assert last_harness < first_harnesses  # every name-match ranks before every description-only match


async def test_a_plural_query_finds_the_singular_tool(system_toolset):
    """'agents' is tried as 'agent' too: crud__create_agent scores on its 'agent' part and reaches the top of the result."""
    out = await _search(system_toolset, query="agents", limit=50)
    assert "crud__create_agent" in [row["tool"] for row in out["tools"]]


async def test_a_word_only_in_a_toolset_id_finds_that_toolset(system_toolset):
    out = await _search(system_toolset, query="harnesses", limit=50)
    tools = [row["tool"] for row in out["tools"]]
    assert tools, "the harnesses toolset lists under its own id word"
    assert all(t.startswith("harnesses__") for t in tools[:3])  # the toolset-id hits are the strongest


async def test_case_insensitive(system_toolset):
    assert (await _search(system_toolset, query="HARNESS"))["tools"][0]["tool"] == "harness__fetch"


async def test_limit_caps_and_total_counts_all(system_toolset, reserved_provider_registry):
    out = await _search(system_toolset, query="harness", limit=2)
    assert len(out["tools"]) == 2
    assert out["total"] == len(await search_tool_entries(reserved_provider_registry, "harness"))


async def test_a_query_matching_nothing_returns_an_empty_list(system_toolset):
    out = await _search(system_toolset, query="zzqqxx")
    assert out == {"tools": [], "total": 0}


async def test_a_role_gated_tool_is_listed_with_its_role(system_toolset):
    """``system__get_canvas_settings`` needs admin; search still lists it, and says so."""
    out = await _search(system_toolset, query="canvas", limit=50)
    row = next(row for row in out["tools"] if row["tool"] == "system__get_canvas_settings")
    assert row["required_role"] == "admin"


async def test_the_summary_is_the_first_sentence_of_the_description(system_toolset):
    out = await _search(system_toolset, query="harness")
    row = out["tools"][0]
    assert row["tool"] == "harness__fetch"
    assert row["summary"] == "Enqueue a FETCH operation to load the harness bundle and overrides schema."


@pytest.mark.parametrize("arguments", [
    {"query": ""},
    {"query": "x" * 201},
    {"query": "memory", "limit": 0},
    {"query": "memory", "limit": 51},
])
async def test_bad_arguments_are_a_validation_error(system_toolset, arguments):
    result = await system_toolset.call(tool_name="search_tools", arguments=arguments)
    assert result.is_error
    assert "validation-error" in result.output


async def test_it_works_without_a_run_context(system_toolset):
    result = await system_toolset.call(tool_name="search_tools", arguments={"query": "harness"}, ctx=None)
    assert not result.is_error, result.output
    assert json.loads(result.output)["tools"][0]["tool"] == "harness__fetch"


# ---- the removed read_doc_content tool is gone from the live catalogue (commit 2) -----------------------------------


async def test_the_removed_read_doc_content_tool_is_not_in_the_catalogue(reserved_provider_registry):
    """``system__read_doc_content`` was removed (users move to ``workspace__read``); the catalogue no longer carries it."""
    assert await find_tool_entry(reserved_provider_registry, "system", "read_doc_content") is None
