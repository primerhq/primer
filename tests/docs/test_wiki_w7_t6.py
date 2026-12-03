"""T6 worked calls validate against the actual current catalogue."""

import json
import re

import jsonschema
import pytest

from tests.docs._wiki import repo_wiki, tool_entries

PAGES = ("runbooks/configure-artifact-storage",)
ARTIFACT = tuple("system__" + n for n in ("create_artifact_storage_provider", "test_artifact_storage_provider", "set_active_artifact_store",
    "get_active_artifact_store", "list_artifact_storage_providers", "get_artifact_storage_provider", "delete_artifact_storage_provider"))
TOOLS = {PAGES[0]: (*ARTIFACT, "system__describe_tool")}


def calls(page):
    return [json.loads(b) for b in re.findall(r"```json\n(.*?)\n```", repo_wiki().pages[page].body, re.S)]


def _name(call: dict) -> str:
    """The bare tool name a ``call_tool`` envelope runs (its ``tool`` scoped id after the last ``__``)."""
    return call["tool"].rsplit("__", 1)[1]


@pytest.mark.parametrize("page", PAGES)
def test_runbook_calls_citations_structure_and_index_rows(page):
    pages = repo_wiki().pages;guide = pages[page];entries = {e.scoped_id: e for e in tool_entries()}
    assert guide.kind == "guide" and guide.meta["audience"] == "admin" and guide.meta["tools"] == list(TOOLS[page])
    assert re.findall(r"^## (.+)$", guide.body, re.M) == ["Goal", "Preconditions", "Roles and gates", "Steps", "Verification", "Refusal and failure", "Related"]
    seen = set()
    for call in calls(page):
        scoped = call["tool"]
        assert scoped in TOOLS[page];seen.add(scoped)
        jsonschema.validate(call, entries["system__call_tool"].tool.args_schema)
        jsonschema.validate(call["arguments"], entries[scoped].tool.args_schema)
    assert seen == set(TOOLS[page])
    for scoped in TOOLS[page]:
        path = "reference/tools/" + scoped.replace("__", "/")
        assert path in pages and f"]({path})" in guide.body
    assert pages["purpose-map"].body.count(f"]({page})") == 2 and f"]({page})" in pages["runbooks"].body


def test_artifact_test_before_selection_and_byte_routing_recovery_are_explicit():
    values = calls(PAGES[0]);body = repo_wiki().pages[PAGES[0]].body
    assert next(i for i, c in enumerate(values) if _name(c) == "test_artifact_storage_provider") < next(i for i, c in enumerate(values) if _name(c) == "set_active_artifact_store")
    provider = next(c["arguments"]["entity"] for c in values if _name(c) == "create_artifact_storage_provider")
    assert provider["provider"] == "filesystem" and provider["config"] == {"root": "/srv/primer-artifacts"}
    for text in ("every API and worker", ".primer-artifact-root", "does not migrate", "byte-for-byte", "cascade_blocked",
                 "artifact_provider_holds_artifacts", "original provider_id", "both access_key/secret_key or neither", "no generic artifact-upload tool", "default workspace"):
        assert text in body
